"""Tests for the local build cache (#81): bundle_key, hit/miss, secret exclusion."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import msgspec
import pytest

from fujin.build import (
    BUILT_FILENAME,
    clean_build_cache,
    prebuild,
    project_source_digest,
    run_build,
)
from fujin.config import Config
from fujin.errors import BuildError, DeploymentError
from fujin.manifest import hash_bytes


def make_config(tmp_path: Path, **overrides) -> Config:
    base = {
        "app": "testapp",
        "version": "1.0.0",
        "build_command": "echo building",
        "installation_mode": "python-package",
        "python_version": "3.11",
        "distfile": "dist/testapp-{version}-py3-none-any.whl",
        "hosts": [{"address": "example.com", "user": "deploy"}],
    }
    base.update(overrides)
    return msgspec.convert(base, type=Config)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A fake project: dist dir + a systemd unit."""
    monkeypatch.chdir(tmp_path)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "testapp-1.0.0-py3-none-any.whl").write_bytes(b"wheel-bytes")
    (tmp_path / "pyproject.toml").write_text("[project]\nversion = '1.0.0'\n")
    unit = tmp_path / ".fujin" / "systemd"
    unit.mkdir(parents=True)
    (unit / "testapp.service").write_text(
        "[Unit]\nDescription=testapp\n[Service]\nExecStart=uv run testapp\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )
    return tmp_path


def build_cached_bundles(project: Path) -> int:
    cache = project / ".fujin" / "cache" / "bundles"
    return len([p for p in cache.iterdir() if p.is_dir()])


def test_caddyfile_shared_dir_is_interpolated(project):
    """{shared_dir} resolves in a Caddyfile like any other template variable."""
    from fujin.build import _gather_sources

    (project / ".fujin" / "Caddyfile").write_text(
        "example.com {\n    root * {shared_dir}\n    file_server\n}\n"
    )
    config = make_config(project)

    _sources, _tree, caddyfile, _assets, unresolved = _gather_sources(
        config, host=config.hosts[0], assets=None
    )

    assert unresolved == set()
    assert caddyfile is not None
    assert "root * /opt/fujin/testapp/shared" in caddyfile


def test_caddy_placeholders_are_left_literal(project):
    """Caddy's own ``{host}``/``{uri}`` tokens are not fujin variables.

    They are reported as unresolved and deployed verbatim, exactly like before
    the release-tree layout work: making them fatal would reject valid
    Caddyfiles.
    """
    (project / ".fujin" / "Caddyfile").write_text(
        "example.com {\n    redir https://{host}{uri}\n}\n"
    )
    config = make_config(project)

    pre = prebuild(config, host=config.hosts[0])

    assert pre.caddyfile is not None
    assert "https://{host}{uri}" in pre.caddyfile
    assert pre.unresolved == {"host", "uri"}


def test_build_produces_staging_tree(project):
    config = make_config(project)
    result = run_build(config)

    staging = result.staging_dir
    assert (staging / "systemd" / "testapp-testapp.service").read_text() == (
        (project / ".fujin" / "systemd" / "testapp.service").read_text()
    )
    dist_path = staging / "bin" / "testapp-1.0.0-py3-none-any.whl"
    assert dist_path.read_bytes() == b"wheel-bytes"
    assert result.dist_path == dist_path
    assert (
        result.dist_sha256.startswith(("a", "b", "c")) or len(result.dist_sha256) == 64
    )
    assert len(result.dist_sha256) == 64
    assert result.bundle_key
    assert result.files["bin/testapp-1.0.0-py3-none-any.whl"]


def test_build_command_never_reads_the_deploy_terminal(project, monkeypatch):
    """The build subprocess gets ``stdin=DEVNULL``: an unattended deploy runs
    the build while secret resolution may still prompt, and a build that read
    the terminal's stdin could swallow keystrokes or block on its own."""
    calls: list[dict] = []
    monkeypatch.setattr(
        "fujin.build.subprocess.run",
        lambda *a, **kw: calls.append(kw) or type("R", (), {"returncode": 0})(),
    )

    run_build(make_config(project))

    assert calls
    assert calls[0]["stdin"] is subprocess.DEVNULL


def test_cache_hit_skips_build_command(project, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "fujin.build.subprocess.run",
        lambda *a, **kw: calls.append(1) or type("R", (), {"returncode": 0})(),
    )
    config = make_config(project)
    first = run_build(config)
    assert calls  # miss runs the build command
    calls.clear()

    second = run_build(config)
    assert not calls  # hit skips the build command
    assert second.bundle_key == first.bundle_key
    assert second.dist_sha256 == first.dist_sha256
    assert second.staging_dir == first.staging_dir


def test_cache_hit_reads_each_staged_file_once(project, monkeypatch):
    """Verification bytes are reused: no staged file is read twice on a hit."""
    config = make_config(project)
    first = run_build(config)
    reads: dict[Path, int] = {}
    real_read_bytes = Path.read_bytes
    real_read_text = Path.read_text

    def counting_read_bytes(self):
        reads[self] = reads.get(self, 0) + 1
        return real_read_bytes(self)

    def counting_read_text(self, *args, **kwargs):
        reads[self] = reads.get(self, 0) + 1
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
    monkeypatch.setattr(Path, "read_text", counting_read_text)
    second = run_build(config)
    assert second.bundle_key == first.bundle_key

    staged_reads = {
        path: count
        for path, count in reads.items()
        if first.staging_dir in path.parents
    }
    assert staged_reads, "cache hit did not read the staging tree"
    assert {path: n for path, n in staged_reads.items() if n != 1} == {}


def test_each_input_busts_cache(project):
    config = make_config(project)
    first_key = run_build(config).bundle_key

    # unit source change busts
    unit = project / ".fujin" / "systemd" / "testapp.service"
    unit.write_text(unit.read_text() + "# comment\n")
    assert run_build(config).bundle_key != first_key

    # caddyfile change busts
    caddy = project / ".fujin" / "Caddyfile"
    caddy.write_text("localhost {\n reverse_proxy {testapp}\n}\n")
    keys = {run_build(config).bundle_key}
    caddy.write_text("other.domain {\n reverse_proxy testapp\n}\n")
    keys |= {run_build(config).bundle_key}
    assert len(keys) == 2

    # requirements change busts
    config = make_config(project, requirements="requirements.txt")
    req = project / "requirements.txt"
    req.write_text("flask==1.0\n")
    key_with_req = run_build(config).bundle_key
    req.write_text("flask==2.0\n")
    assert run_build(config).bundle_key != key_with_req

    # config fingerprint busts (build_command change)
    assert run_build(make_config(project, build_command="echo other")).bundle_key != (
        run_build(config).bundle_key
    )


def test_corrupt_cache_rebuilds(project, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "fujin.build.subprocess.run",
        lambda *a, **kw: calls.append(1) or subprocess.CompletedProcess([], 0),
    )
    config = make_config(project)
    first = run_build(config)
    staged_dist = first.dist_path
    # corrupt the staged dist file: hashes no longer match built.json
    staged_dist.write_bytes(b"tampered")
    calls.clear()

    rebuilt = run_build(config)
    assert calls  # verification failure forced a rebuild
    assert rebuilt.bundle_key == first.bundle_key
    assert rebuilt.dist_path.read_bytes() == b"wheel-bytes"
    assert rebuilt.dist_sha256 == first.dist_sha256


def test_no_cache_bypasses(project, monkeypatch):
    calls = []
    real_run = subprocess.run

    def spy(cmd, *a, **kw):
        calls.append(str(cmd))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr("fujin.build.subprocess.run", spy)
    config = make_config(project)
    run_build(config)
    calls.clear()
    result = run_build(config, no_cache=True)
    assert any("echo building" in c for c in calls)
    # staging tree rebuilt in place under the same bundle key
    assert result.files
    assert build_cached_bundles(project) == 1


def test_cache_never_contains_env_or_secrets(project):
    host_env = {
        "address": "example.com",
        "user": "deploy",
        "env": "SECRET_TOKEN=supersecret123\nDB_PASS=dbpass\n",
    }
    config = make_config(project, hosts=[host_env])
    run_build(config)

    cache_root = project / ".fujin" / "cache" / "bundles"
    for bundle in cache_root.iterdir():
        for path in bundle.rglob("*"):
            if path.is_file():
                content = path.read_text(errors="ignore").lower()
                assert "supersecret123" not in content
                assert ".env" not in path.name and path.name != ".env"
                for needle in ("supersecret123", "dbpass"):
                    assert needle not in content
    assert (
        project
        / ".fujin"
        / "cache"
        / "bundles"
        / list(cache_root.iterdir())[0].name
        / BUILT_FILENAME
    ).exists()


def test_unit_tree_uses_deployed_names(project):
    """Local file names are rewritten to the deployed unit identity in the tree."""
    project.joinpath(".fujin/systemd/web.service").write_text("[Service]\n")
    project.joinpath(".fujin/systemd/web.service.d").mkdir()
    project.joinpath(".fujin/systemd/web.service.d/hardening.conf").write_text(
        "[Unit]\n"
    )
    config = make_config(project, replicas={"web": 2})
    result = run_build(config)

    staging = result.staging_dir
    assert (staging / "systemd" / "testapp-web@.service").exists()
    assert (staging / "systemd" / "testapp-web@.service.d" / "hardening.conf").exists()
    assert "systemd/testapp-web@.service" in result.files
    # bundle_key source keys stay local-named
    assert "service/web.service" not in result.files  # tree paths, not sources


def test_missing_distfile_raises(project):
    (project / "dist" / "testapp-1.0.0-py3-none-any.whl").unlink()
    # build_command echo does not create the distfile -> BuildError
    with pytest.raises(BuildError):
        run_build(make_config(project, build_command="true"))


def test_clean_build_cache(project):
    config = make_config(project)
    run_build(config)
    assert build_cached_bundles(project) == 1
    assert clean_build_cache(config) == 1
    assert build_cached_bundles(project) == 0
    assert clean_build_cache(config) == 0


def test_pyproject_change_busts_cache(project):
    """pyproject.toml is a build input: edits that drive a generated
    requirements.txt (or dist metadata) must not cache-hit a stale tree."""
    first_key = run_build(make_config(project)).bundle_key
    (project / "pyproject.toml").write_text(
        '[project]\nversion = "1.0.0"\n[dependency-groups]\nfoo = "pip"\n'
    )
    assert run_build(make_config(project)).bundle_key != first_key


def test_generated_requirements_cache_lands_on_post_build_key(project, monkeypatch):
    """Requirements generated by build_command: the first deploy has no
    pre-build file (hashes as absent); after the build the cache must be
    stored under the key a repeat deploy computes (with the file present
    and its content)."""
    project / "requirements.txt"
    monkeypatch.delenv("GENERATED", raising=False)
    config = make_config(project, requirements="requirements.txt")

    # Simulate: build_command generates the requirements file from
    # pyproject content that is part of the tree.
    monkeypatch.setattr(
        "fujin.build._run_build_command",
        lambda _config: (
            (project / "requirements.txt").write_text("django==5.1\n"),
            (project / "sub" if False else None),
        ),
    )
    first = run_build(config)
    assert (project / "requirements.txt").exists()
    second = run_build(config)
    assert second.bundle_key == first.bundle_key, (
        "a repeat deploy with the generated file present must reuse the "
        "post-build-keyed cache, else every deploy rebuilds"
    )
    staged_req = (second.staging_dir / "requirements.txt").read_text()
    assert staged_req == "django==5.1\n"


def test_host_scoped_build_cache(project):
    """Each selected host gets its own bundle: a dist built for staging is
    never the cache entry reused when deploying prod."""
    config = make_config(
        project,
        hosts=[
            {"name": "staging", "address": "staging.example.com", "user": "deploy"},
            {"name": "prod", "address": "prod.example.com", "user": "deploy"},
        ],
    )
    staging = run_build(config, host=config.select_host("staging"))
    prod = run_build(config, host=config.select_host("prod"))

    assert staging.bundle_key != prod.bundle_key
    assert build_cached_bundles(project) == 2
    # A repeat build for the same host stays a cache hit.
    assert (
        run_build(config, host=config.select_host("staging")).bundle_key
        == staging.bundle_key
    )


def test_run_build_uses_the_shared_prebuild(project):
    """run_build and deploy --dry-run compute the same pre-build key."""
    config = make_config(project)

    pre = prebuild(config)
    result = run_build(config)

    assert result.bundle_key == pre.bundle_key
    assert pre.unit_tree == {
        "systemd/testapp-testapp.service": (
            project / ".fujin/systemd/testapp.service"
        ).read_text()
    }


def test_built_record_stores_the_local_version(project):
    config = make_config(project)
    result = run_build(config)

    record = json.loads((result.staging_dir / BUILT_FILENAME).read_text())
    assert record["version"] == config.local_version


def _git(project: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_project(project: Path) -> None:
    _git(project, "init", "-q")
    _git(project, "config", "user.email", "tests@example.com")
    _git(project, "config", "user.name", "Tests")
    (project / ".gitignore").write_text(".fujin/cache/\ndist/\n.venv/\n")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "initial")


def test_source_change_invalidates_cache_without_version_bump(project, monkeypatch):
    """Editing source must bust the cache even when pyproject version stays put."""
    (project / "app.py").write_text("v1\n")
    _init_git_project(project)
    builds: list[int] = []
    monkeypatch.setattr(
        "fujin.build._run_build_command", lambda _config: builds.append(1)
    )
    config = make_config(project)

    first = run_build(config)
    second = run_build(config)
    assert second.bundle_key == first.bundle_key
    assert len(builds) == 1

    (project / "app.py").write_text("v2\n")
    third = run_build(config)
    assert third.bundle_key != first.bundle_key
    assert len(builds) == 2

    # Returning to the original tree reuses the original bundle again.
    (project / "app.py").write_text("v1\n")
    fourth = run_build(config)
    assert fourth.bundle_key == first.bundle_key
    assert len(builds) == 2


def test_dirty_and_untracked_source_changes_bust_cache(project, monkeypatch):
    (project / "app.py").write_text("v1\n")
    _init_git_project(project)
    builds: list[int] = []
    monkeypatch.setattr(
        "fujin.build._run_build_command", lambda _config: builds.append(1)
    )
    config = make_config(project)

    first = run_build(config)

    # Untracked non-ignored file (not committed, not staged) is source.
    untracked = project / "new_module.py"
    untracked.write_text("value = 1\n")
    second = run_build(config)
    assert second.bundle_key != first.bundle_key
    assert len(builds) == 2

    # Editing that untracked file (dirty working tree) is source too.
    untracked.write_text("value = 2\n")
    third = run_build(config)
    assert third.bundle_key != second.bundle_key
    assert len(builds) == 3


def test_git_source_digest_ignores_ignored_build_outputs(project, monkeypatch):
    _init_git_project(project)
    config = make_config(project)
    builds: list[int] = []
    monkeypatch.setattr(
        "fujin.build._run_build_command", lambda _config: builds.append(1)
    )

    first = run_build(config)
    digest = project_source_digest(config)

    # Ignored outputs and fujin's own cache never change the source digest.
    (project / "dist" / "scratch.txt").write_text("ignored")
    (project / ".fujin" / "cache" / "scratch.txt").write_text("cache")
    venv = project / ".venv"
    venv.mkdir()
    (venv / "python").write_text("ignored")

    assert project_source_digest(config) == digest
    second = run_build(config)
    assert second.bundle_key == first.bundle_key
    assert len(builds) == 1


def test_non_git_source_digest_tracks_source_and_ignores_build_dirs(project):
    config = make_config(project)
    before = project_source_digest(config)

    (project / "app.py").write_text("v1\n")
    with_source = project_source_digest(config)
    assert with_source != before

    (project / "dist" / "scratch.txt").write_text("ignored")
    (project / ".fujin" / "cache").mkdir(parents=True, exist_ok=True)
    (project / ".fujin" / "cache" / "scratch.txt").write_text("cache")
    venv = project / ".venv"
    venv.mkdir()
    (venv / "python").write_text("ignored")

    assert project_source_digest(config) == with_source


def test_built_record_stores_source_digest_and_cache_hit_preserves_version(
    project, monkeypatch
):
    config = make_config(project)
    first = run_build(config)
    record_path = first.staging_dir / BUILT_FILENAME
    record = json.loads(record_path.read_text())

    assert record["source_digest"] == project_source_digest(config)

    # Simulate a bundle produced from an earlier commit hash: hitting the
    # cache must not rewrite the recorded build version/commit.
    record["version"] = "1.0.0-0000000"
    record_path.write_text(json.dumps(record))
    monkeypatch.setattr(
        "fujin.build._run_build_command",
        lambda _config: pytest.fail("cache hit must not rebuild"),
    )

    second = run_build(config)
    assert second.bundle_key == first.bundle_key
    after = json.loads(record_path.read_text())
    assert after["version"] == "1.0.0-0000000"
    assert after["source_digest"] == record["source_digest"]


def test_source_digest_excludes_fujin_config_and_envfiles(project):
    """Env values, env-only config and non-selected host overrides are not
    build inputs (#81) and must never change the source digest."""
    _init_git_project(project)
    hosts = [
        {
            "name": "prod",
            "address": "prod.example.com",
            "user": "deploy",
            "envfile": ".env.prod",
        },
        {
            "name": "staging",
            "address": "staging.example.com",
            "user": "deploy",
            "envfile": ".env.staging",
        },
    ]
    (project / "fujin.toml").write_text('app = "testapp"\n')
    (project / ".env.prod").write_text("SECRET=one\n")
    (project / ".env.staging").write_text("SECRET=two\n")
    (project / ".env.local").write_text("LOCAL=one\n")
    (project / ".env").write_text("DEFAULT=one\n")
    hosts_dir = project / ".fujin" / "hosts"
    hosts_dir.mkdir()
    (hosts_dir / "prod.toml").write_text("env = 'A=1'\n")
    config = make_config(project, envfile=".env.local", hosts=hosts)
    host = config.select_host("prod")

    before = project_source_digest(config)
    before_key = prebuild(config, host=host).bundle_key

    (project / "fujin.toml").write_text(
        'app = "testapp"\n[aliases]\nlogs = "app logs"\n'
    )
    (project / ".env.prod").write_text("SECRET=rotated\n")
    (project / ".env.staging").write_text("SECRET=rotated\n")
    (project / ".env.local").write_text("LOCAL=rotated\n")
    (project / ".env").write_text("DEFAULT=rotated\n")
    (hosts_dir / "prod.toml").write_text("env = 'A=2'\n")

    assert project_source_digest(config) == before
    assert prebuild(config, host=host).bundle_key == before_key


def test_git_digest_excludes_unignored_build_outputs_and_keeps_nested_source(project):
    """Unignored build/venv directories are never source; nested packages
    that happen to be named ``build`` or ``env`` still are."""
    _init_git_project(project)
    (project / ".gitignore").unlink()
    config = make_config(project)
    before = project_source_digest(config)

    for rel, data in (
        (".venv/bin/python", "venv"),
        ("dist/extra.txt", "output"),
        ("build/out.txt", "output"),
        ("node_modules/pkg/index.js", "dep"),
        ("pkg/__pycache__/mod.pyc", "bytecode"),
    ):
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)

    assert project_source_digest(config) == before

    nested_build = project / "src" / "build" / "mod.py"
    nested_build.parent.mkdir(parents=True)
    nested_build.write_text("v1\n")
    with_nested_build = project_source_digest(config)
    assert with_nested_build != before

    nested_env = project / "app" / "env" / "settings.py"
    nested_env.parent.mkdir(parents=True)
    nested_env.write_text("v1\n")
    with_nested_env = project_source_digest(config)
    assert with_nested_env != with_nested_build

    nested_build.write_text("v2\n")
    assert project_source_digest(config) != with_nested_env


@pytest.mark.skipif(os.name != "posix", reason="raw-byte filenames are POSIX-only")
@pytest.mark.parametrize("git_repo", [False, True])
def test_source_digest_handles_non_utf8_filenames(project, git_repo):
    if git_repo:
        _init_git_project(project)
    config = make_config(project)
    path = project / os.fsdecode(b"bad_\xff.py")
    path.write_text("v1\n")

    before = project_source_digest(config)
    path.write_text("v2\n")
    assert project_source_digest(config) != before


@pytest.mark.skipif(os.name != "posix", reason="symlinks are POSIX-only")
def test_source_digest_hashes_symlink_text_without_following(project):
    (project / "a.py").write_text("same\n")
    (project / "b.py").write_text("same\n")
    (project / "link.py").symlink_to("a.py")
    _init_git_project(project)
    config = make_config(project)
    before = project_source_digest(config)

    (project / "link.py").unlink()
    (project / "link.py").symlink_to("b.py")
    assert project_source_digest(config) != before

    external = project.parent / f"{project.name}-outside.txt"
    external.write_text("secret-one\n")
    try:
        (project / "external_link").symlink_to(external)
        linked = project_source_digest(config)
        external.write_text("secret-two\n")
        assert project_source_digest(config) == linked
    finally:
        external.unlink(missing_ok=True)

    (project / "dangling").symlink_to("missing-one")
    dangling_one = project_source_digest(config)
    (project / "dangling").unlink()
    (project / "dangling").symlink_to("missing-two")
    assert project_source_digest(config) != dangling_one


def test_non_git_source_change_invalidates_build_cache(project, monkeypatch):
    (project / "app.py").write_text("v1\n")
    config = make_config(project)
    builds: list[int] = []
    monkeypatch.setattr(
        "fujin.build._run_build_command", lambda _config: builds.append(1)
    )

    first = run_build(config)
    second = run_build(config)
    assert second.bundle_key == first.bundle_key
    assert builds == [1]

    (project / "app.py").write_text("v2\n")
    third = run_build(config)
    assert third.bundle_key != first.bundle_key
    assert builds == [1, 1]


@pytest.mark.skipif(os.name != "posix", reason="symlinks are POSIX-only")
def test_non_git_source_digest_hashes_directory_symlinks_as_links(project):
    (project / "src").mkdir()
    (project / "src" / "a.py").write_text("x\n")
    linked = project / "linked"
    linked.symlink_to("src", target_is_directory=True)
    config = make_config(project)

    before = project_source_digest(config)
    linked.unlink()
    linked.symlink_to("other", target_is_directory=True)
    assert project_source_digest(config) != before


def test_source_digest_framing_and_mode_cannot_collide(project):
    (project / "a").write_bytes(b"x")
    (project / "b").write_bytes(b"y")
    config = make_config(project)
    two_files = project_source_digest(config)

    (project / "b").unlink()
    (project / "a").write_bytes(b"xb\0y")
    assert project_source_digest(config) != two_files

    before_mode = project_source_digest(config)
    (project / "a").chmod(0o755)
    assert project_source_digest(config) != before_mode


def test_source_digest_tracks_nested_git_repositories(project):
    _init_git_project(project)
    nested = project / "vendor" / "nested"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=nested, check=True)
    (nested / "lib.py").write_text("v1\n")
    config = make_config(project)

    untracked = project_source_digest(config)
    (nested / "lib.py").write_text("v2\n")
    assert project_source_digest(config) != untracked

    # Tracked as a gitlink/submodule in the parent: still expanded.
    subprocess.run(
        ["git", "config", "user.email", "tests@example.com"], cwd=nested, check=True
    )
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=nested, check=True)
    subprocess.run(["git", "add", "lib.py"], cwd=nested, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=nested, check=True)
    _git(project, "add", "vendor/nested")
    gitlink = project_source_digest(config)
    (nested / "lib.py").write_text("v3\n")
    assert project_source_digest(config) != gitlink


def test_source_digest_falls_back_when_project_ignored_by_outer_git(tmp_path):
    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
    (outer / ".gitignore").write_text("subproject/\n")
    subproject = outer / "subproject"
    subproject.mkdir()
    (subproject / "app.py").write_text("v1\n")
    config = make_config(subproject)

    before = project_source_digest(config, root=subproject)
    (subproject / "app.py").write_text("v2\n")
    assert project_source_digest(config, root=subproject) != before


def test_generated_source_cache_lands_on_post_build_key(project, monkeypatch):
    config = make_config(project)
    builds: list[int] = []

    def fake_build(_config):
        builds.append(1)
        (project / "generated.py").write_text("VALUE = 1\n")

    monkeypatch.setattr("fujin.build._run_build_command", fake_build)
    pre = prebuild(config)

    first = run_build(config)
    assert first.bundle_key != pre.bundle_key
    # The source tree changed during the first build: it is rebuilt once on
    # the stable post-build tree before caching.
    assert builds == [1, 1]

    second = run_build(config)
    assert second.bundle_key == first.bundle_key
    assert builds == [1, 1]


def test_cache_hit_refresh_preserves_record_metadata(project, monkeypatch):
    config = make_config(project)
    first = run_build(config)
    record_path = first.staging_dir / BUILT_FILENAME
    record = json.loads(record_path.read_text())
    record["version"] = "1.0.0-0000000"
    unit_path = first.staging_dir / "systemd" / "testapp-testapp.service"
    drifted = unit_path.read_text().replace("Description=testapp", "Description=old")
    unit_path.write_text(drifted)
    record["files"]["systemd/testapp-testapp.service"] = hash_bytes(drifted.encode())
    record_path.write_text(json.dumps(record))
    monkeypatch.setattr(
        "fujin.build._run_build_command",
        lambda _config: pytest.fail("cache hit refresh must not rebuild"),
    )

    second = run_build(config)
    assert second.staging_dir == first.staging_dir
    refreshed = unit_path.read_text()
    assert "Description=testapp" in refreshed
    after = json.loads(record_path.read_text())
    assert after["version"] == "1.0.0-0000000"
    assert after["source_digest"] == record["source_digest"]
    assert after["files"]["systemd/testapp-testapp.service"] == hash_bytes(
        refreshed.encode()
    )


@pytest.mark.parametrize("recorded_digest", ["0" * 64, ""])
def test_built_record_source_digest_mismatch_forces_rebuild(
    project, monkeypatch, recorded_digest
):
    config = make_config(project)
    builds: list[int] = []
    monkeypatch.setattr(
        "fujin.build._run_build_command", lambda _config: builds.append(1)
    )
    first = run_build(config)
    record_path = first.staging_dir / BUILT_FILENAME
    record = json.loads(record_path.read_text())
    record["source_digest"] = recorded_digest
    record_path.write_text(json.dumps(record))

    second = run_build(config)
    assert second.bundle_key == first.bundle_key
    assert builds == [1, 1]
    assert json.loads(record_path.read_text())["source_digest"] == (
        project_source_digest(config)
    )


@pytest.mark.parametrize("git_repo", [False, True])
def test_source_digest_includes_root_files_with_reserved_directory_names(
    tmp_path, git_repo
):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("app\n")
    for name in ("build", "env", "dist", "foo.egg-info"):
        (proj / name).write_text(f"{name}-v1\n")
    if git_repo:
        _init_git_project(proj)
    config = make_config(proj)

    for name in ("build", "env", "dist", "foo.egg-info"):
        before = project_source_digest(config, root=proj)
        (proj / name).write_text(f"{name}-v2\n")
        assert project_source_digest(config, root=proj) != before


def test_source_digest_excludes_symlinked_envfile_target(project):
    (project / "secrets.txt").write_text("SECRET=v1\n")
    (project / ".env").symlink_to("secrets.txt")
    _init_git_project(project)
    config = make_config(project, envfile=".env")

    before = project_source_digest(config)
    (project / "secrets.txt").write_text("SECRET=v2\n")
    assert project_source_digest(config) == before


@pytest.mark.skipif(os.name != "posix", reason="symlinks are POSIX-only")
def test_source_digest_excludes_symlinked_local_config_and_cache(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("app\n")
    actual = proj / "actualcfg"
    hosts = actual / "hosts"
    hosts.mkdir(parents=True)
    (hosts / "staging.toml").write_text("env = 'A=1'\n")
    (proj / ".cfg").symlink_to("actualcfg", target_is_directory=True)
    config = make_config(proj, local_config_dir=Path(".cfg"))

    before = project_source_digest(config, root=proj)
    (hosts / "staging.toml").write_text("env = 'A=2'\n")
    cache_file = actual / "cache" / "bundles" / "k" / "staged.txt"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("cached\n")
    assert project_source_digest(config, root=proj) == before

    # Absolute config path routed through a symlinked project path.
    alias = tmp_path / "alias"
    alias.symlink_to(proj, target_is_directory=True)
    abs_config = make_config(proj, local_config_dir=alias / ".cfg")
    abs_before = project_source_digest(abs_config, root=proj)
    cache_file.write_text("cached-v2\n")
    assert project_source_digest(abs_config, root=proj) == abs_before


def test_source_digest_excludes_non_selected_host_override_envfile(project):
    _init_git_project(project)
    (project / ".fujin" / "hosts").mkdir()
    (project / ".fujin" / "hosts" / "staging.toml").write_text(
        'envfile = "secrets/staging.env"\n'
    )
    secret = project / "secrets" / "staging.env"
    secret.parent.mkdir()
    secret.write_text("SECRET=v1\n")
    (project / ".env.prod").write_text("SECRET=prod\n")
    config = make_config(
        project,
        envfile=".env.prod",
        hosts=[
            {
                "name": "prod",
                "address": "prod.example.com",
                "user": "deploy",
                "envfile": ".env.prod",
            },
            {"name": "staging", "address": "staging.example.com", "user": "deploy"},
        ],
    )

    before = project_source_digest(config)
    secret.write_text("SECRET=v2\n")
    assert project_source_digest(config) == before


def test_source_digest_excludes_local_config_when_config_dir_is_root(project):
    config = make_config(project, local_config_dir=Path("."))
    (project / "hosts").mkdir()
    (project / "hosts" / "prod.toml").write_text("env = 'A=1'\n")
    (project / "systemd").mkdir()
    (project / "systemd" / "web.service").write_text("[Unit]\n")
    (project / "Caddyfile").write_text("example.com {\n}\n")
    (project / "cache").mkdir()

    before = project_source_digest(config)
    (project / "hosts" / "prod.toml").write_text("env = 'A=2'\n")
    (project / "systemd" / "web.service").write_text("[Unit]\n# changed\n")
    (project / "Caddyfile").write_text("example.org {\n}\n")
    (project / "cache" / "bundle.txt").write_text("cached\n")
    assert project_source_digest(config) == before

    (project / "app.py").write_text("app\n")
    assert project_source_digest(config) != before


def test_source_digest_outer_git_ignored_project_with_tracked_file(tmp_path):
    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
    (outer / ".gitignore").write_text("subproject/\n")
    subproject = outer / "subproject"
    subproject.mkdir()
    (subproject / "README").write_text("readme\n")
    (subproject / "app.py").write_text("v1\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=outer, check=True)
    subprocess.run(["git", "add", "-f", "subproject/README"], cwd=outer, check=True)
    config = make_config(subproject)

    before = project_source_digest(config, root=subproject)
    (subproject / "app.py").write_text("v2\n")
    assert project_source_digest(config, root=subproject) != before


@pytest.mark.skipif(os.name != "posix", reason="symlinks are POSIX-only")
def test_source_digest_uninitialized_submodule_does_not_recurse(tmp_path):
    sub_repo = tmp_path / "sub"
    sub_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=sub_repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "tests@example.com"],
        cwd=sub_repo,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=sub_repo, check=True)
    (sub_repo / "lib.py").write_text("v1\n")
    subprocess.run(["git", "add", "lib.py"], cwd=sub_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=sub_repo, check=True)

    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
    subprocess.run(
        ["git", "config", "user.email", "tests@example.com"], cwd=outer, check=True
    )
    subprocess.run(["git", "config", "user.name", "Tests"], cwd=outer, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(sub_repo),
            "vendor/sub",
        ],
        cwd=outer,
        check=True,
    )
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=outer, check=True)

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(outer), str(clone)], check=True)
    config = make_config(clone)
    sub_path = clone / "vendor" / "sub"

    # Fresh clone without --recurse-submodules: neither the project root nor
    # the project inside the uninitialized submodule may loop.
    assert len(project_source_digest(config, root=clone)) == 64
    assert len(project_source_digest(config, root=sub_path)) == 64
    (sub_path / "untracked.py").write_text("v1\n")
    before = project_source_digest(config, root=clone)
    (sub_path / "untracked.py").write_text("v2\n")
    assert project_source_digest(config, root=clone) != before

    subprocess.run(
        ["git", "submodule", "deinit", "-f", "vendor/sub"], cwd=clone, check=True
    )
    assert len(project_source_digest(config, root=clone)) == 64


@pytest.mark.parametrize("git_repo", [False, True])
@pytest.mark.parametrize("distfile", ["pocketbase", "out/testapp"])
def test_configured_distfile_is_not_a_source_input(
    project, monkeypatch, git_repo, distfile
):
    if git_repo:
        _init_git_project(project)
    config = make_config(
        project,
        installation_mode="binary",
        distfile=distfile,
        build_command="build",
    )
    calls: list[int] = []

    def fake_build(_config):
        calls.append(1)
        out = project / distfile
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(f"binary-build-{len(calls)}".encode())

    monkeypatch.setattr("fujin.build._run_build_command", fake_build)
    first = run_build(config)
    assert len(calls) == 1
    assert (first.staging_dir / BUILT_FILENAME).is_file()

    (project / "app.py").write_text("source change\n")
    second = run_build(config)
    assert second.bundle_key != first.bundle_key
    assert len(calls) == 2

    third = run_build(config)
    assert third.bundle_key == second.bundle_key
    assert len(calls) == 2


def test_tracked_source_under_root_build_env_dirs_is_hashed(project):
    (project / "env").mkdir()
    (project / "env" / "config.go").write_text("package env\n")
    (project / "build").mkdir()
    (project / "build" / "main.go").write_text("package build\n")
    _init_git_project(project)
    config = make_config(project)

    for rel in ("env/config.go", "build/main.go"):
        before = project_source_digest(config)
        path = project / rel
        path.write_text(path.read_text() + "// changed\n")
        assert project_source_digest(config) != before

    (project / "env" / "generated.out").write_text("v1\n")
    before_untracked = project_source_digest(config)
    (project / "env" / "generated.out").write_text("v2\n")
    assert project_source_digest(config) == before_untracked


def test_source_change_during_build_is_rebuilt_before_caching(project, monkeypatch):
    config = make_config(project)
    calls: list[int] = []

    def fake_build(_config):
        calls.append(1)
        if len(calls) == 1:
            (project / "app.py").write_text("v2\n")

    monkeypatch.setattr("fujin.build._run_build_command", fake_build)
    result = run_build(config)
    assert calls == [1, 1]
    record = json.loads((result.staging_dir / BUILT_FILENAME).read_text())
    assert record["source_digest"] == project_source_digest(config)

    second = run_build(config)
    assert second.bundle_key == result.bundle_key
    assert calls == [1, 1]


def test_build_that_keeps_mutating_source_fails_closed(project, monkeypatch):
    config = make_config(project)
    calls: list[int] = []

    def fake_build(_config):
        calls.append(1)
        (project / "counter.py").write_text(f"v{len(calls)}\n")

    monkeypatch.setattr("fujin.build._run_build_command", fake_build)
    with pytest.raises(BuildError) as exc_info:
        run_build(config)
    assert "kept changing" in str(exc_info.value.message)
    assert len(calls) == 2
    assert not list(project.glob(".fujin/cache/bundles/*/built.json"))


def test_failed_unstable_build_preserves_existing_cache(project, monkeypatch):
    config = make_config(project)
    first = run_build(config)
    record_path = first.staging_dir / BUILT_FILENAME
    original_record = record_path.read_bytes()

    def mutating_build(_config):
        unit = project / ".fujin" / "systemd" / "testapp.service"
        unit.write_text(unit.read_text() + "# mutated\n")

    monkeypatch.setattr("fujin.build._run_build_command", mutating_build)
    with pytest.raises(BuildError) as exc_info:
        run_build(config, no_cache=True)
    assert "kept changing" in str(exc_info.value.message)
    assert record_path.read_bytes() == original_record


def test_build_mutating_pyproject_recomputes_key_on_retry(project, monkeypatch):
    config = make_config(project)
    calls: list[int] = []

    def fake_build(_config):
        calls.append(1)
        if len(calls) == 1:
            (project / "pyproject.toml").write_text(
                "[project]\nversion = '1.0.0'\nname = 'generated'\n"
            )

    monkeypatch.setattr("fujin.build._run_build_command", fake_build)
    result = run_build(config)
    assert calls == [1, 1]
    assert result.bundle_key == prebuild(config).bundle_key
    second = run_build(config)
    assert second.bundle_key == result.bundle_key
    assert calls == [1, 1]


def test_prebuild_and_run_build_reject_empty_systemd_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = make_config(tmp_path)

    with pytest.raises(DeploymentError) as pre_err:
        prebuild(config)
    with pytest.raises(DeploymentError) as build_err:
        run_build(config)

    assert str(pre_err.value.message) == "No systemd units found, nothing to build"
    assert build_err.value.message == pre_err.value.message
    assert build_err.value.code == pre_err.value.code


def test_run_build_locks_by_default(project, monkeypatch):
    """Direct callers get the lock; the deploy flow opts out because it holds
    the same lock around build + transfer."""
    import contextlib

    acquisitions = []

    @contextlib.contextmanager
    def fake_lock(_config):
        acquisitions.append("acquire")
        try:
            yield
        finally:
            acquisitions.append("release")

    monkeypatch.setattr("fujin.build.build_lock", fake_lock)

    run_build(make_config(project), no_cache=True)

    assert acquisitions == ["acquire", "release"]


def test_run_build_lock_false_does_not_acquire(project, monkeypatch):
    """``lock=False`` must not take the lock a second time (nested flock on a
    second descriptor would deadlock)."""

    def exploding_lock(_config):  # pragma: no cover - assertion below
        raise AssertionError("run_build(lock=False) must not take the lock")

    monkeypatch.setattr("fujin.build.build_lock", exploding_lock)

    result = run_build(make_config(project), no_cache=True, lock=False)

    assert result.staging_dir.is_dir()


def test_concurrent_builds_serialize_on_the_local_lock(project, monkeypatch):
    """The cache is written in place, so parallel builds of the same project
    must serialize on ``.fujin/cache/.build.lock`` (no interleaved runs)."""
    import fcntl
    import threading
    import time

    counter_lock = threading.Lock()
    state = {"active": 0, "max_active": 0}
    errors: list[BaseException] = []

    def slow_run(*_a, **_kw):
        with counter_lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        time.sleep(0.2)
        with counter_lock:
            state["active"] -= 1
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr("fujin.build.subprocess.run", slow_run)

    def worker() -> None:
        try:
            run_build(make_config(project), no_cache=True)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors
    assert state["max_active"] == 1, "build commands overlapped despite the lock"
    # Both finished; the lock is released and free to re-acquire.
    lock_path = project / ".fujin" / "cache" / ".build.lock"
    assert lock_path.exists()
    with lock_path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle, fcntl.LOCK_UN)
