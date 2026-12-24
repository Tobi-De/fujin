"""Build orchestration and the local content-addressed build cache (#81).

Produces a *staging tree* (release-tree layout minus ``.env``) plus a
``bundle_key`` over all build inputs. Deploy (#81 wave 3b) consumes the
staging tree / ``files`` spec, renders ``.env`` afterwards, and transfers.

Cache layout (``.fujin/cache/bundles/<bundle_key>/``):

- the staging tree itself (``systemd/``, ``Caddyfile``, ``assets/``, ``bin/``)
- ``built.json``: ``{bundle_key, files: {path: sha256}}`` (NO ``.env``, no
  secret values -- the env is rendered later by deploy).

Design notes:

- Interpolation of systemd/Caddyfile sources is done here, so the cached
  staging tree is exactly what deploy previously assembled; unresolved
  template variables are left as-is (same policy as the pre-existing deploy
  flow) and logged as warnings.
- On a cache hit, staged file hashes are re-verified against ``built.json``;
  any mismatch (corrupted/partial cache) forces a full rebuild.
- Interpolated unit/Caddyfile content can legitimately drift between runs
  (e.g. a ``{version}`` reference) without changing ``bundle_key`` (the key
  hashes raw sources); on a verified hit those files are refreshed in place
  from freshly interpolated source so the staging tree never goes stale.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import logging
import os
import shutil
import stat
import subprocess
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import msgspec

from fujin.config import Config, HostConfig, InstallationMode, get_git_short_hash
from fujin.errors import BuildError, DeploymentError
from fujin.formatting import safe_format
from fujin.manifest import InputFile, bundle_key, hash_bytes

logger = logging.getLogger(__name__)

CACHE_ROOT_DIR = "bundles"  # under ``.fujin/cache/``
BUILD_LOCK_NAME = ".build.lock"  # under ``.fujin/cache/``
BUILT_FILENAME = "built.json"
SYSTEMD_DIR = "systemd"
CADDYFILE_NAME = "Caddyfile"
ASSETS_DIR = "assets"
BIN_DIR = "bin"
REQUIREMENTS_TREE_PATH = "requirements.txt"

#: Directory names that are never application source, at any depth.
_ALWAYS_EXCLUDED_SOURCE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".eggs",
    }
)

#: Directory names excluded only at the project root: nested packages may
#: legitimately be named ``build``/``env`` (e.g. ``src/build/``). In git
#: repositories the build/dist/env heuristic applies to untracked paths only,
#: so tracked source under those names is still hashed.
_ROOT_HEURISTIC_SOURCE_DIRS = frozenset({"dist", "build", "env"})
_ROOT_EXCLUDED_SOURCE_DIRS = (
    _ALWAYS_EXCLUDED_SOURCE_DIRS | {".fujin"} | _ROOT_HEURISTIC_SOURCE_DIRS
)

_DIGEST_CHUNK_SIZE = 1 << 20

# Capture the original runner before tests or callers monkeypatch
# ``subprocess.run``: the digest's ``git ls-files`` probe is bookkeeping, not
# the project's build command, and must never be intercepted by a build
# subprocess mock.
_ORIGINAL_SUBPROCESS_RUN = subprocess.run


class BuildResult(msgspec.Struct, frozen=True):
    """Outcome of :func:`run_build`."""

    #: local staging tree directory (release-tree layout, no ``.env``)
    staging_dir: Path
    #: content-addressed key over all build inputs
    bundle_key: str
    #: release-tree path -> input file spec (what transfer/install consumes)
    files: dict[str, InputFile]
    #: local path of the built dist file inside the staging tree
    dist_path: Path
    #: sha256 of the dist file
    dist_sha256: str


class _BuiltRecord(msgspec.Struct, kw_only=True):
    """Serialized form of ``built.json``."""

    bundle_key: str
    files: dict[str, str]
    #: ``config.local_version`` at build time. Older cache entries lack it;
    #: an empty value means "same as the current local version".
    version: str = ""
    #: digest of the project source tree that produced this bundle. Older
    #: cache entries lack it; new keys always include it.
    source_digest: str = ""


# =============================================================================================
# Project source digest
# =============================================================================================


def _has_git_marker(root: Path) -> bool:
    """Whether *root* (or an ancestor) looks like a git worktree."""
    return any((candidate / ".git").exists() for candidate in (root, *root.parents))


def _decode_git_paths(raw: bytes | str) -> list[str]:
    if isinstance(raw, str):  # pragma: no cover - _ORIGINAL_SUBPROCESS_RUN is binary
        raw = raw.encode("utf-8", "surrogateescape")
    paths: list[str] = []
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        # Keep filesystem bytes round-trippable (non-UTF-8 names use
        # surrogateescape); hashing encodes them back with ``os.fsencode``.
        paths.append(os.fsdecode(entry))
    return paths


def _git_source_paths(root: Path) -> list[tuple[str, bool]] | None:
    """Tracked + untracked non-ignored ``(path, tracked)`` pairs, or None.

    ``git ls-files`` reports paths relative to *root* (git's cwd), so running
    it from the project root naturally scopes the digest even when the repo
    root is higher up. Missing/deleted tracked files are filtered by the
    caller; ignored build outputs never appear. Directory entries (nested
    repositories/submodules) are expanded by :func:`_collect_source_paths`.
    """
    if not _has_git_marker(root):
        return None
    collected: dict[str, bool] = {}
    probes = (
        (True, ["git", "ls-files", "-z", "--cached"]),
        (
            False,
            ["git", "ls-files", "-z", "--others", "--exclude-standard"],
        ),
    )
    for tracked, command in probes:
        try:
            result = _ORIGINAL_SUBPROCESS_RUN(
                command,
                cwd=root,
                capture_output=True,
            )
        except OSError:
            return None
        if result.returncode != 0:
            return None
        raw = result.stdout or b""
        for rel in _decode_git_paths(raw):
            # A path is tracked if any probe reports it as cached.
            collected[rel] = collected.get(rel, False) or tracked
    return list(collected.items())


def _relative_to_root(value: str | Path, root: Path) -> Path | None:
    """Normalize *value* lexically relative to *root*, or return None."""
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = Path(os.path.normpath(str(candidate)))
    try:
        return candidate.relative_to(root)
    except ValueError:
        return None


def _resolved_relative_to_root(value: str | Path, root: Path) -> Path | None:
    """Resolve *value* (following symlinks) relative to resolved *root*."""
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved_root = root.resolve(strict=False)
        resolved = candidate.resolve(strict=False)
        return resolved.relative_to(resolved_root)
    except (OSError, ValueError):
        return None


def _path_relatives(value: str | Path, root: Path) -> set[Path]:
    """Both lexical and symlink-resolved project-relative forms of *value*."""
    rels: set[Path] = set()
    for resolver in (_relative_to_root, _resolved_relative_to_root):
        rel = resolver(value, root)
        if rel is not None:
            rels.add(rel)
    return rels


def _local_config_relative(config: Config, root: Path) -> Path | None:
    """``config.local_config_dir`` relative to *root*, or None if outside it."""
    return _relative_to_root(config.local_config_dir, root)


def _nested_envfile_values(data: object) -> Iterator[str]:
    """Yield every string ``envfile`` value nested in parsed TOML data."""
    if isinstance(data, dict):
        for key, value in data.items():
            if key == "envfile" and isinstance(value, str):
                yield value
            else:
                yield from _nested_envfile_values(value)
    elif isinstance(data, list):
        for item in data:
            yield from _nested_envfile_values(item)


def _configured_envfiles(config: Config, root: Path) -> set[str]:
    """Project-relative envfile paths for all config/override layers.

    Selected ``Config``/``HostConfig`` objects only include the selected
    host's override layer, so scan ``fujin.toml`` and every per-host override
    file as well. A non-selected host's envfile is still secret input and
    must not change this host's source digest.
    """
    raw_paths: list[str | None] = [config._env_file]
    raw_paths.extend(host._env_file for host in config.hosts)

    local_dir = Path(config.local_config_dir)
    if not local_dir.is_absolute():
        local_dir = root / local_dir
    candidates = [root / "fujin.toml"]
    hosts_dir = local_dir / "hosts"
    if hosts_dir.is_dir():
        candidates.extend(sorted(hosts_dir.glob("*.toml")))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        raw_paths.extend(_nested_envfile_values(data))

    rels: set[str] = set()
    for raw in raw_paths:
        if not raw:
            continue
        for rel in _path_relatives(raw, root):
            if rel != Path("."):
                rels.add(rel.as_posix())
    return rels


def _walk_source_paths(
    root: Path,
    config: Config,
    *,
    apply_root_exclusions: bool = True,
    exclude_local_config: bool = True,
) -> list[str]:
    """Fallback source walker for projects that are not git repositories."""
    local_config = (
        _local_config_relative(config, root) if exclude_local_config else None
    )
    local_config_posix = (
        local_config.as_posix()
        if local_config is not None and local_config != Path(".")
        else None
    )
    paths: list[str] = []

    def onerror(exc: OSError) -> None:
        raise BuildError(f"Failed to scan source directory: {exc}") from exc

    for dirpath, dirnames, filenames in os.walk(
        root, followlinks=False, onerror=onerror
    ):
        current = Path(dirpath)
        relative_dir = current.relative_to(root)
        is_root = relative_dir == Path(".")
        kept: list[str] = []
        for name in sorted(dirnames):
            rel_dir = (relative_dir / name).as_posix()
            if (current / name).is_symlink():
                # Symlink targets are hashed as link text, never traversed.
                paths.append(rel_dir)
                continue
            if name in _ALWAYS_EXCLUDED_SOURCE_DIRS or name.endswith(".egg-info"):
                continue
            if is_root and apply_root_exclusions and name in _ROOT_EXCLUDED_SOURCE_DIRS:
                continue
            if local_config_posix is not None and rel_dir == local_config_posix:
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            paths.append((relative_dir / name).as_posix())
    return paths


def _add_local_config_prefixes(prefixes: set[str], rel_posix: str) -> None:
    # A local_config_dir of "." means the root itself is the config dir;
    # exclude only fujin's known subpaths instead of the whole project.
    if rel_posix == ".":
        prefixes.update({"hosts", "systemd", "cache", "Caddyfile"})
        return
    prefixes.add(rel_posix)
    prefixes.add(f"{rel_posix}/cache")


def _source_digest_exclusions(config: Config, root: Path) -> tuple[list[str], set[str]]:
    """Path prefixes/files excluded from the source digest.

    Beyond the cache itself, exclude fujin's local config (host overrides,
    systemd/Caddyfile sources are already hashed individually by
    :func:`bundle_key`), its envfiles and ``fujin.toml``. Env values and
    env-only config fields are not build inputs (#81), and host overrides for
    a non-selected host must not bust this host's cache. Both lexical and
    symlink-resolved paths are excluded so symlinked config dirs/envfiles do
    not leak into the digest (or hash the cache through a symlink).
    """
    prefixes = {".fujin", ".fujin/cache"}
    local_rels = _path_relatives(config.local_config_dir, root)
    if not local_rels:
        # Config dir outside the project tree: only the legacy prefix matters.
        pass
    for rel in local_rels:
        _add_local_config_prefixes(prefixes, rel.as_posix())
    # The configured distfile is a declared build output, not source input.
    # Excluding it prevents a non-deterministic artifact from changing the
    # post-build source digest (which would defeat caching or force retries).
    distfile_rels = _path_relatives(config.get_distfile_path(config.version), root)
    for rel in distfile_rels:
        if rel != Path("."):
            prefixes.add(rel.as_posix())
    return sorted(prefixes), _configured_envfiles(config, root)


def _excluded_from_source_digest(
    rel: str,
    prefixes: list[str],
    envfiles: set[str],
    *,
    tracked: bool = False,
) -> bool:
    """Whether project-relative *rel* is not application source."""
    parts = rel.split("/")
    if not parts or not parts[-1]:
        return True
    if len(parts) > 1:
        first = parts[0]
        if first in _ALWAYS_EXCLUDED_SOURCE_DIRS or first == ".fujin":
            return True
        # Untracked root-level build outputs are never source; a tracked
        # source directory that happens to be named build/env/dist still is.
        if not tracked and (
            first in _ROOT_HEURISTIC_SOURCE_DIRS or first.endswith(".egg-info")
        ):
            return True
    if any(
        part in _ALWAYS_EXCLUDED_SOURCE_DIRS
        or (not tracked and part.endswith(".egg-info"))
        for part in parts[:-1]
    ):
        return True
    if rel == "fujin.toml":
        return True
    if len(parts) == 1 and (parts[0] == ".env" or parts[0].startswith(".env.")):
        return True
    if rel in envfiles:
        return True
    return any(rel == prefix or rel.startswith(prefix + "/") for prefix in prefixes)


def _git_root_ignored(root: Path) -> bool:
    """Whether *root* itself is ignored by an enclosing git repository."""
    if (root / ".git").exists() or not _has_git_marker(root):
        return False
    try:
        result = _ORIGINAL_SUBPROCESS_RUN(
            ["git", "check-ignore", "--no-index", "-q", "--", "."],
            cwd=root,
            capture_output=True,
        )
    except OSError:
        return False
    return result.returncode == 0


def _collect_source_paths(
    config: Config,
    root: Path,
    *,
    prefixes: list[str],
    envfiles: set[str],
    prefix: str = "",
    active_dirs: set[Path] | None = None,
) -> list[tuple[str, bool]]:
    """Collect project-relative source paths, expanding nested repositories."""
    if active_dirs is None:
        active_dirs = set()
    resolved_root = root.resolve(strict=False)
    if resolved_root in active_dirs:
        return []
    active_dirs.add(resolved_root)
    try:
        if not prefix and _git_root_ignored(root):
            # A project directory inside an outer repo that ignores the whole
            # project can still have force-tracked files; git ls-files alone
            # would hide every ignored source file, so walk the project.
            walked: list[tuple[str, bool]] = []
            for rel in _walk_source_paths(root, config):
                combined = f"{prefix}/{rel}" if prefix else rel
                if not _excluded_from_source_digest(
                    combined, prefixes, envfiles, tracked=False
                ):
                    walked.append((combined, False))
            return walked

        git_paths = _git_source_paths(root)
        if git_paths is None:
            walked = []
            for rel in _walk_source_paths(root, config):
                combined = f"{prefix}/{rel}" if prefix else rel
                if not _excluded_from_source_digest(
                    combined, prefixes, envfiles, tracked=False
                ):
                    walked.append((combined, False))
            return walked

        paths: list[tuple[str, bool]] = []
        for raw_rel, tracked in git_paths:
            rel = raw_rel.rstrip("/")
            normalized = os.path.normpath(rel) if rel else ""
            if normalized in ("", ".") or normalized.startswith("../"):
                continue
            # Preserve POSIX separators in the digest; normpath leaves
            # non-UTF-8 surrogate escapes untouched.
            rel = normalized
            combined = f"{prefix}/{rel}" if prefix else rel
            if _excluded_from_source_digest(
                combined, prefixes, envfiles, tracked=tracked
            ):
                continue
            full = root / rel
            try:
                is_symlink = full.is_symlink()
                is_dir = full.is_dir() and not is_symlink
            except OSError:
                is_symlink = False
                is_dir = False
            if (raw_rel.endswith("/") or is_dir) and not is_symlink:
                # ``git ls-files`` reports a nested repository/gitlink as one
                # directory entry; recurse so its source is part of the digest.
                resolved_full = full.resolve(strict=False)
                if resolved_full == resolved_root:
                    continue
                try:
                    resolved_full.relative_to(resolved_root)
                except ValueError:
                    continue
                paths.extend(
                    _collect_source_paths(
                        config,
                        full,
                        prefixes=prefixes,
                        envfiles=envfiles,
                        prefix=combined,
                        active_dirs=active_dirs,
                    )
                )
            else:
                paths.append((combined, tracked))

        if not paths and not (root / ".git").exists():
            walked_paths = _walk_source_paths(
                root,
                config,
                apply_root_exclusions=not prefix,
                exclude_local_config=not prefix,
            )
            for walked_rel in walked_paths:
                combined = f"{prefix}/{walked_rel}" if prefix else walked_rel
                if not _excluded_from_source_digest(
                    combined, prefixes, envfiles, tracked=False
                ):
                    paths.append((combined, False))
        return paths
    finally:
        active_dirs.discard(resolved_root)


def _hash_field(hasher: Any, value: bytes) -> None:
    """Length-prefixed framing so file data cannot be confused with entries."""
    hasher.update(len(value).to_bytes(8, "big"))
    hasher.update(value)


def _hash_source_entry(hasher: Any, root: Path, rel: str) -> None:
    """Hash one regular file or symlink (link text, not target contents)."""
    path = root / rel
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise BuildError(f"Failed to stat source file '{rel}': {exc}") from exc

    mode = f"{stat.S_IMODE(st.st_mode):o}".encode("ascii")
    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(path)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as exc:
            if exc.errno == errno.EINVAL:
                return
            raise BuildError(f"Failed to read source symlink '{rel}': {exc}") from exc
        marker = b"l"
        content_digest = hashlib.sha256(os.fsencode(target)).digest()
    elif stat.S_ISREG(st.st_mode):
        marker = b"f"
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(path, flags)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENXIO):
                # Path was replaced by a symlink/special file between lstat
                # and open; treat it as absent for this snapshot.
                return
            raise BuildError(f"Failed to read source file '{rel}': {exc}") from exc
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                return
            mode = f"{stat.S_IMODE(opened.st_mode):o}".encode("ascii")
            file_hasher = hashlib.sha256()
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                while chunk := handle.read(_DIGEST_CHUNK_SIZE):
                    file_hasher.update(chunk)
        except OSError as exc:
            raise BuildError(f"Failed to read source file '{rel}': {exc}") from exc
        finally:
            if fd >= 0:
                os.close(fd)
        content_digest = file_hasher.digest()
    else:
        # Directories, sockets, FIFOs and devices are not source files.
        return

    _hash_field(hasher, marker)
    _hash_field(hasher, os.fsencode(rel))
    _hash_field(hasher, mode)
    _hash_field(hasher, content_digest)


def project_source_digest(config: Config, *, root: Path | None = None) -> str:
    """Deterministic sha256 digest of the project's application source tree.

    In a git worktree this hashes tracked + untracked non-ignored files
    (working-tree bytes, so committed, staged and dirty changes all count),
    expanding nested repositories/submodules. Non-git projects fall back to a
    directory walk. Source means regular files and symlink text; fujin's
    local config, envfiles, cache and common ignored/build-output directories
    are excluded. File contents are streamed and each entry is framed with
    its path, type, mode and content hash, keeping the digest unambiguous.
    """
    project_root = (root if root is not None else Path.cwd()).resolve()
    prefixes, envfiles = _source_digest_exclusions(config, project_root)
    candidates = _collect_source_paths(
        config, project_root, prefixes=prefixes, envfiles=envfiles
    )

    hasher = hashlib.sha256()
    unique: dict[str, bool] = {}
    for rel, tracked in candidates:
        unique[rel] = unique.get(rel, False) or tracked
    for rel in sorted(unique, key=os.fsencode):
        _hash_source_entry(hasher, project_root, rel)
    return hasher.hexdigest()


# =============================================================================================
# Source gathering
# =============================================================================================


def _interpolation_context(config: Config, host: HostConfig) -> dict[str, object]:
    """Variables available to unit/Caddyfile templates (deploy parity)."""
    context: dict[str, object] = {
        "app_name": config.app_name,
        "app_user": config.app_user,
        "version": config.version,
        "app_dir": config.app_dir,
        # Persistent app data, outside the immutable release tree (#74).
        "shared_dir": f"{config.app_dir}/shared",
        "user": host.user,
    }
    # Add unit names to context for cross-service references (e.g., After={web_socket});
    # mirror deploy.py: singleton socket/timer units always, plus service units only
    # when there is no socket/timer and the service is not a replica template.
    for du in config.deployed_units:
        if du.socket_file:
            context[f"{du.name}_socket"] = du.template_socket_name
        if du.timer_file:
            context[f"{du.name}_timer"] = du.template_timer_name
        if not du.socket_file and not du.timer_file and not du.is_template:
            context[f"{du.name}"] = du.template_service_name
    return context


def _gather_sources(
    config: Config,
    *,
    host: HostConfig,
    assets: dict[str, str | bytes] | None,
) -> tuple[
    dict[str, str],  # raw unit/dropin sources, stable keys
    dict[str, str],  # interpolated unit/dropin tree content: "systemd/<name>" -> text
    str | None,  # interpolated Caddyfile
    dict[str, str],  # interpolated asset content: "assets/<name>" -> text
    set[str],  # unresolved template variables
]:
    """Collect and interpolate every client-known non-code input.

    The raw sources are what ``bundle_key`` hashes; interpolation is a pure
    rendering step that never changes the cache key. Unresolved variables are
    reported for the caller to fail closed on.
    """
    context = _interpolation_context(config, host)

    # Staging tree paths use the DEPLOYED unit identity (``{app_name}-{name}[].service``),
    # not the local file names: the tree naming must match what lands in
    # /etc/systemd/system/ and in manifest.json (store unit identity). Local file
    # names are kept as ``unit_sources`` keys, which are the bundle_key inputs.
    unit_sources: dict[str, str] = {}
    unit_tree: dict[str, str] = {}
    unresolved: set[str] = set()

    def resolve(raw: str) -> str:
        resolved, found = safe_format(raw, **context)
        unresolved.update(found)
        return resolved

    for du in config.deployed_units:
        raw = du.service_file.read_text()
        unit_sources[f"service/{du.service_file.name}"] = raw
        unit_tree[f"{SYSTEMD_DIR}/{du.template_service_name}"] = resolve(raw)
        for unit_file, template_name in (
            (du.socket_file, du.template_socket_name),
            (du.timer_file, du.template_timer_name),
        ):
            if unit_file is None:
                continue
            raw = unit_file.read_text()
            unit_sources[f"unit/{unit_file.name}"] = raw
            unit_tree[f"{SYSTEMD_DIR}/{template_name}"] = resolve(raw)

    local_systemd = config.local_config_dir / SYSTEMD_DIR
    common_dir = local_systemd / "common.d"
    if common_dir.exists():
        for dropin in common_dir.glob("*.conf"):
            key = f"dropin/common.d/{dropin.name}"
            unit_sources[key] = dropin.read_text()
            unit_tree[f"{SYSTEMD_DIR}/common.d/{dropin.name}"] = resolve(
                unit_sources[key]
            )

    # Per-service dropin dirs are named after the LOCAL unit file
    # ("{name}.service.d"); the staging tree uses the deployed unit identity.
    for du in config.deployed_units:
        local_dropin_dir = local_systemd / f"{du.name}.service.d"
        if not local_dropin_dir.is_dir():
            continue
        for dropin in local_dropin_dir.glob("*.conf"):
            key = f"dropin/{du.name}.service.d/{dropin.name}"
            unit_sources[key] = dropin.read_text()
            unit_tree[f"{SYSTEMD_DIR}/{du.template_service_name}.d/{dropin.name}"] = (
                resolve(unit_sources[key])
            )

    caddyfile: str | None = None
    if config.caddyfile_exists:
        caddyfile = resolve(config.caddyfile_path.read_text())

    asset_tree: dict[str, str] = {}
    for name, content in (assets or {}).items():
        text = content.decode("utf-8") if isinstance(content, bytes) else content
        asset_tree[f"{ASSETS_DIR}/{name}"] = resolve(text)

    return unit_sources, unit_tree, caddyfile, asset_tree, unresolved


def _requirements_content(config: Config, *, after_build: bool) -> str:
    """Read the requirements file.

    A missing file is only fatal after the build ran: deploy parity is that
    build commands may generate the requirements file (see deploy.py).
    """
    if not config.requirements:
        return ""
    req_path = Path(config.requirements)
    if not req_path.exists():
        if after_build:
            raise BuildError(
                f"Requirements file not found: {config.requirements}\n\n"
                "Troubleshooting:\n"
                "  - Ensure your build_command generates the requirements file\n"
                "  - Check that the 'requirements' path in fujin.toml is correct\n"
                f"  - Try running: uv pip compile pyproject.toml -o {config.requirements}"
            )
        return ""
    return req_path.read_text()


# =============================================================================================
# Build command
# =============================================================================================


def _run_build_command(config: Config) -> None:
    """Run ``build_command`` with the invocation semantics of the deploy flow
    (shell, non-maskable errors, ``build_timeout``)."""
    try:
        logger.debug("Build command: %s", config.build_command)
        subprocess.run(
            config.build_command,
            check=True,
            shell=True,
            timeout=config.build_timeout,
            env=_build_command_env(config),
            # The build must never read the deploy's terminal: in an
            # unattended (``--no-input``) run it overlaps secret resolution,
            # and a build that consumed stdin could swallow keystrokes or
            # block on a prompt of its own. A build that truly needs stdin is
            # not deployable anyway.
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise BuildError("Build timed out", command=config.build_command) from None
    except subprocess.CalledProcessError as e:
        raise BuildError("Build failed", command=config.build_command) from e


def _build_command_env(config: Config) -> dict[str, str]:
    """Environment for the build command. Inherits ``os.environ`` exactly like
    the pre-existing deploy flow so local build tooling keeps working."""
    return dict(os.environ)


# =============================================================================================
# Staging tree
# =============================================================================================


def _assemble_staging(
    cache_dir: Path,
    config: Config,
    *,
    unit_tree: dict[str, str],
    caddyfile: str | None,
    asset_tree: dict[str, str],
    requirements: str,
) -> tuple[dict[str, InputFile], Path, str]:
    """(Re)assemble the staging tree inside ``cache_dir``.

    Returns ``(files, dist_path, dist_sha256)``. ``files`` is the client-known
    InputFile spec keyed by release-tree path.
    """
    if cache_dir.exists():
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True)

    files: dict[str, InputFile] = {}
    for tree_path, content in unit_tree.items():
        full = cache_dir / tree_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content)
        files[tree_path] = InputFile(content=content.encode("utf-8"))

    if caddyfile is not None:
        (cache_dir / CADDYFILE_NAME).write_text(caddyfile)
        files[CADDYFILE_NAME] = InputFile(content=caddyfile.encode("utf-8"))

    for tree_path, content in asset_tree.items():
        full = cache_dir / tree_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content)
        files[tree_path] = InputFile(content=content.encode("utf-8"))

    distfile_path = config.get_distfile_path(config.version)
    if not distfile_path.exists():
        raise BuildError(
            f"Distfile not found after build: {distfile_path}\n\n"
            "Troubleshooting:\n"
            "  - Verify your build_command in fujin.toml is correct\n"
            "  - Check that the 'distfile' path in fujin.toml matches the build output"
        )

    dist_name = _distfile_name_for(config)
    dist_tree_path = f"{BIN_DIR}/{dist_name}"
    dist_target = cache_dir / dist_tree_path
    dist_target.parent.mkdir()
    shutil.copy(distfile_path, dist_target)
    dist_content = dist_target.read_bytes()
    dist_path, dist_sha256 = dist_target, hash_bytes(dist_content)
    files[dist_tree_path] = InputFile(content=dist_content, mode=0o755)

    if requirements:
        (cache_dir / REQUIREMENTS_TREE_PATH).write_text(requirements)
        files[REQUIREMENTS_TREE_PATH] = InputFile(
            content=requirements.encode("utf-8"), mode=0o644
        )

    return files, dist_path, dist_sha256


def _distfile_name_for(config: Config) -> str:
    """Dist file name in the staging tree: binary mode installs it as
    ``bin/{app_name}``; python mode keeps the distfile's own name."""
    if config.installation_mode is InstallationMode.BINARY:
        return config.app_name
    return config.get_distfile_path(config.version).name


# =============================================================================================
# built.json bookkeeping
# =============================================================================================


def _write_built_record(
    cache_dir: Path,
    bundle_key: str,
    files: dict[str, InputFile],
    version: str,
    source_digest: str = "",
):
    record = _BuiltRecord(
        bundle_key=bundle_key,
        version=version,
        source_digest=source_digest,
        files={
            path: hash_bytes(spec.content or b"")
            for path, spec in sorted(files.items())
        },
    )
    (cache_dir / BUILT_FILENAME).write_bytes(msgspec.json.encode(record))


def _load_built_record(
    cache_dir: Path, *, source_digest: str | None = None
) -> _BuiltRecord | None:
    record_path = cache_dir / BUILT_FILENAME
    if not record_path.exists():
        return None
    try:
        record = msgspec.json.decode(record_path.read_bytes(), type=_BuiltRecord)
    except (msgspec.ValidationError, msgspec.DecodeError):
        return None
    if record.bundle_key != cache_dir.name:
        return None
    # Defense in depth: the key includes the source digest, but a corrupted
    # or older record whose recorded digest does not match the current tree
    # must not be accepted as a cache hit. New keys always include the
    # digest, so an empty legacy value is a mismatch when one is expected.
    if source_digest is not None and record.source_digest != source_digest:
        return None
    return record


def _verify_staged_files(
    cache_dir: Path, record: _BuiltRecord
) -> dict[str, bytes] | None:
    """sha256 re-check of every staged file against ``built.json``.

    Returns ``{tree_path: content}`` on success (each file read exactly once,
    so a cache hit does not read the same bytes again), or None on any
    missing/mismatching entry.
    """
    verified: dict[str, bytes] = {}
    for tree_path, expected in record.files.items():
        staged = cache_dir / tree_path
        if not staged.is_file():
            return None
        content = staged.read_bytes()
        if hash_bytes(content) != expected:
            return None
        verified[tree_path] = content
    return verified


def _find_cached_dist(
    files: dict[str, InputFile], staging_dir: Path
) -> tuple[Path, str]:
    """Find the ``bin/...`` dist entry in the cached staging tree."""
    for tree_path in sorted(files):
        if tree_path.startswith(BIN_DIR + "/"):
            spec = files[tree_path]
            content = spec.content if spec.content is not None else b""
            return staging_dir / tree_path, hash_bytes(content)
    raise BuildError(
        "Cached bundle is missing its dist file; clear the build cache and retry"
    )  # pragma: no cover


# =============================================================================================
# Entry point
# =============================================================================================


@dataclass(frozen=True)
class Prebuild:
    """Everything computable about a build before ``build_command`` runs.

    :func:`prebuild` is the single pre-build computation shared by
    :func:`run_build` and ``deploy --dry-run``. It also owns the
    "nothing to build" guard, so both paths fail identically.
    """

    host: HostConfig
    bundle_key: str
    source_digest: str
    unit_sources: dict[str, str]
    unit_tree: dict[str, str]
    caddyfile: str | None
    caddyfile_source: str | None
    asset_tree: dict[str, str]
    assets: dict[str, str | bytes] | None
    requirements: str
    pyproject_text: str | None
    unresolved: set[str]

    def key_with_requirements(
        self,
        config: Config,
        requirements: str,
        *,
        source_digest: str | None = None,
    ) -> str:
        """Recompute the key with post-build inputs that may have changed."""
        return _compute_bundle_key(
            config,
            self.host,
            unit_sources=self.unit_sources,
            assets=self.assets,
            caddyfile_source=self.caddyfile_source,
            requirements=requirements,
            pyproject_text=self.pyproject_text,
            source_digest=(
                self.source_digest if source_digest is None else source_digest
            ),
        )


def _compute_bundle_key(
    config: Config,
    host: HostConfig,
    *,
    unit_sources: dict[str, str],
    assets: dict[str, str | bytes] | None,
    caddyfile_source: str | None,
    requirements: str,
    pyproject_text: str | None,
    source_digest: str = "",
) -> str:
    return bundle_key(
        config,
        host,
        unit_sources=dict(unit_sources),
        assets=assets,
        caddyfile=caddyfile_source,
        requirements=requirements,
        pyproject=pyproject_text,
        source_digest=source_digest,
    )


def prebuild(
    config: Config,
    *,
    host: HostConfig | None = None,
    assets: dict[str, str | bytes] | None = None,
) -> Prebuild:
    """Gather build inputs and compute the pre-build bundle key.

    Raises :class:`DeploymentError` when there is nothing to build, exactly
    like a real deploy (the dry run uses this same call).
    """
    if not config.deployed_units:
        raise DeploymentError("No systemd units found, nothing to build")

    host = host if host is not None else config.select_host(None)
    (
        unit_sources,
        unit_tree,
        caddyfile,
        asset_tree,
        unresolved,
    ) = _gather_sources(config, host=host, assets=assets)
    if unresolved:
        logger.warning(
            "Found unresolved variables in configuration files: %s\n"
            "Available variables: %s\n"
            "These will be left as-is (e.g., {variable_name}) in deployed files.",
            ", ".join(sorted(unresolved)),
            ", ".join(sorted(_interpolation_context(config, host))),
        )

    requirements = _requirements_content(config, after_build=False)
    pyproject_path = Path("pyproject.toml")
    pyproject_text = pyproject_path.read_text() if pyproject_path.exists() else None
    caddyfile_source = None if caddyfile is None else config.caddyfile_path.read_text()
    source_digest = project_source_digest(config)
    return Prebuild(
        host=host,
        bundle_key=_compute_bundle_key(
            config,
            host,
            unit_sources=unit_sources,
            assets=assets,
            caddyfile_source=caddyfile_source,
            requirements=requirements,
            pyproject_text=pyproject_text,
            source_digest=source_digest,
        ),
        source_digest=source_digest,
        unit_sources=dict(unit_sources),
        unit_tree=dict(unit_tree),
        caddyfile=caddyfile,
        caddyfile_source=caddyfile_source,
        asset_tree=dict(asset_tree),
        assets=assets,
        requirements=requirements,
        pyproject_text=pyproject_text,
        unresolved=set(unresolved),
    )


@contextlib.contextmanager
def build_lock(config: Config):
    """Serialize concurrent local builds of the same project.

    The cache is written in place (``_assemble_staging`` replaces the bundle
    directory), so two builds of the same project racing on
    ``.fujin/cache/bundles/<key>/`` can corrupt each other. An exclusive
    ``flock`` on ``.fujin/cache/.build.lock`` serializes them; the lock is
    advisory and scope-local to this project's cache directory.
    """
    lock_dir = config.local_config_dir / "cache"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / BUILD_LOCK_NAME).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def run_build(
    config: Config,
    *,
    no_cache: bool = False,
    host: HostConfig | None = None,
    assets: dict[str, str | bytes] | None = None,
    lock: bool = True,
) -> BuildResult:
    """Build the app (or reuse the local build cache) and return the staging tree.

    Concurrent builds of the same project (e.g. two deploys) serialize on
    :func:`build_lock`; ``--no-cache`` still rebuilds from scratch.

    ``lock=False`` is for a caller that already holds :func:`build_lock`
    (the deploy flow keeps it across build + transfer): ``flock`` is per open
    file description, so acquiring it again on a second descriptor would
    deadlock. Direct callers keep ``lock=True``.
    """
    if not lock:
        return _run_build_locked(config, no_cache=no_cache, host=host, assets=assets)
    with build_lock(config):
        return _run_build_locked(config, no_cache=no_cache, host=host, assets=assets)


def _run_build_locked(
    config: Config,
    *,
    no_cache: bool = False,
    host: HostConfig | None = None,
    assets: dict[str, str | bytes] | None = None,
) -> BuildResult:
    """Build the app (or reuse the local build cache) and return the staging tree.

    ``host`` defaults to the first configured host and scopes the bundle key
    (the config fingerprint is per host, so each target has its own cache
    entry); it is also used for template interpolation of the deploy user.
    ``assets`` is None for now -- the config has no ``[assets]`` section yet
    (#81 note: supported gracefully). Raises BuildError / DeploymentError
    (cappa.Exit subclasses) on failure.
    """
    pre = prebuild(config, host=host, assets=assets)
    host = pre.host
    if commit := get_git_short_hash():
        logger.debug("Git commit: %s", commit)

    key = pre.bundle_key
    cache_dir = config.local_config_dir / "cache" / CACHE_ROOT_DIR / key

    if not no_cache:
        record = _load_built_record(cache_dir, source_digest=pre.source_digest)
        verified = (
            _verify_staged_files(cache_dir, record) if record is not None else None
        )
        if record is not None and verified is not None:
            logger.debug("Build cache hit: %s", key)
            # The verification pass already read every file once: reuse those
            # bytes instead of reading the staging tree a second time.
            files: dict[str, InputFile] = {
                tree_path: InputFile(
                    content=content,
                    mode=0o755 if tree_path.startswith(BIN_DIR + "/") else None,
                )
                for tree_path, content in verified.items()
            }
            dist_path, dist_sha256 = _find_cached_dist(files, cache_dir)
            # Refresh interpolated unit/Caddyfile/asset content that drifted
            # without busting the key (the hashed sources did not change).
            refreshed_any = False
            for tree_path in (*pre.unit_tree, *pre.asset_tree):
                refreshed = (
                    pre.asset_tree[tree_path]
                    if tree_path in pre.asset_tree
                    else pre.unit_tree[tree_path]
                )
                current = verified.get(tree_path)
                if current is None or current.decode("utf-8") != refreshed:
                    (cache_dir / tree_path).write_bytes(refreshed.encode("utf-8"))
                    files[tree_path] = InputFile(content=refreshed.encode("utf-8"))
                    refreshed_any = True
            if record.version and record.version != config.local_version:
                logger.warning(
                    "Build cache bundle %s was built from %s; current tree is %s",
                    key,
                    record.version,
                    config.local_version,
                )
            if refreshed_any:
                # Keep the recorded build version/commit intact: refreshing
                # rendered files must not rewrite which tree produced the
                # bundle. Only the file inventory changed.
                _write_built_record(
                    cache_dir,
                    key,
                    files,
                    record.version or config.local_version,
                    record.source_digest or pre.source_digest,
                )
            return BuildResult(
                staging_dir=cache_dir,
                bundle_key=key,
                files=files,
                dist_path=dist_path,
                dist_sha256=dist_sha256,
            )
        if record is not None:
            logger.warning("Build cache verification failed; rebuilding")

    logger.debug("Build cache miss; building")
    # The build may generate requirements/source files or rewrite
    # configuration, and an editor may change source while it runs. Recompute
    # the key from the post-build tree; if any build input moved, the artifact
    # cannot safely be cached or deployed under the new state until a build
    # completes on a stable tree, so rebuild once on the updated inputs. If
    # inputs still move, fail closed rather than returning or caching a mixed
    # staging tree.
    requirements = ""
    for attempt in range(2):
        _run_build_command(config)
        requirements = _requirements_content(config, after_build=True)
        post = prebuild(config, host=host, assets=assets)
        if post.bundle_key == pre.bundle_key:
            break
        if attempt == 0:
            logger.info(
                "Build inputs changed during build; rebuilding on the updated tree"
            )
            pre = post
            key = pre.bundle_key
            cache_dir = config.local_config_dir / "cache" / CACHE_ROOT_DIR / key
            continue
        raise BuildError(
            "Build inputs kept changing during the build; "
            "refusing to deploy or cache an inconsistent result"
        )
    files, dist_path, dist_sha256 = _assemble_staging(
        cache_dir,
        config,
        unit_tree=pre.unit_tree,
        caddyfile=pre.caddyfile,
        asset_tree=pre.asset_tree,
        requirements=requirements,
    )
    _write_built_record(cache_dir, key, files, config.local_version, pre.source_digest)
    return BuildResult(
        staging_dir=cache_dir,
        bundle_key=key,
        files=files,
        dist_path=dist_path,
        dist_sha256=dist_sha256,
    )


def clean_build_cache(config: Config) -> int:
    """Remove cached bundles for this app. Returns the number of bundles removed."""
    cache_dir = config.local_config_dir / "cache" / CACHE_ROOT_DIR
    if not cache_dir.is_dir():
        return 0
    removed = 0
    for bundle in cache_dir.iterdir():
        if bundle.is_dir():
            shutil.rmtree(bundle)
            removed += 1
    return removed
