"""Tests for the scoped sudoers rule (issue #93)."""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from fujin import sudoers

SRC = Path(__file__).resolve().parents[1] / "src" / "fujin"

DEPLOY_USER = "deploy"
APP_NAME = "testapp"
APP_USER = "testapp"


def _rule() -> str:
    return sudoers.render_rule(DEPLOY_USER, APP_USER, APP_NAME)


def _specs() -> list[str]:
    return sudoers.deploy_commands(APP_NAME, DEPLOY_USER, APP_USER)


def _binary(spec: str) -> str:
    return spec.rsplit("/", 1)[-1]


_WRAPPER_NS: dict[str, object] = {}


def _validate(command: str, *args: str) -> bool:
    if not _WRAPPER_NS:
        source = sudoers.wrapper_files(APP_NAME, DEPLOY_USER, APP_USER)["systemctl"]
        ns: dict[str, object] = {"__name__": "fujin_wrapper_test"}
        exec(compile(source, "fujin-wrapper", "exec"), ns)
        _WRAPPER_NS.update(ns)
    return bool(_WRAPPER_NS["validate"](command, list(args)))


# ============================================================================
# Rendering
# ============================================================================


def test_render_rule_never_grants_nopasswd_all():
    rule = _rule()
    assert not re.search(r"NOPASSWD:\s*ALL", rule)
    assert "ALL=(ALL)" not in rule
    assert "deploy ALL=(root) NOPASSWD: FUJIN_DEPLOY" in rule


def test_render_rule_has_no_interpreter_editor_or_decoder():
    rule = _rule()
    for banned in ("visudo", "python3", "base64"):
        assert banned not in rule, banned
        assert not any(banned in spec for spec in _specs()), banned


def test_render_rule_has_app_user_runas_entry():
    rule = _rule()
    assert "deploy ALL=(testapp) NOPASSWD: FUJIN_DEPLOY_APP" in rule
    alias = next(
        line
        for line in rule.splitlines()
        if line.startswith("Cmnd_Alias FUJIN_DEPLOY_APP = ")
    )
    assert "/usr/bin/bash" in alias
    assert "/usr/bin/systemctl" not in alias
    assert "*" not in alias

    root_union = next(
        line
        for line in rule.splitlines()
        if line.startswith("Cmnd_Alias FUJIN_DEPLOY =")
    )
    root_aliases = {name.strip() for name in root_union.split("=", 1)[1].split(",")}
    assert "FUJIN_DEPLOY_APP" not in root_aliases
    assert not any("bash" in spec for spec in _specs())


def test_render_rule_enables_noninteractive_apt():
    assert 'Defaults:deploy env_keep += "DEBIAN_FRONTEND"' in _rule()


def test_render_rule_puts_the_wrapper_directory_first_in_secure_path():
    directory = sudoers.wrapper_dir(APP_NAME, DEPLOY_USER)
    assert directory == f"/usr/local/libexec/fujin/{APP_NAME}/{DEPLOY_USER}"
    assert f'Defaults:deploy secure_path="{directory}:{sudoers.SAFE_PATH}"' in _rule()


def test_render_rule_is_deterministic():
    assert _rule() == _rule()


def test_render_rule_covers_every_deploy_command():
    rule = _rule()
    for spec in _specs():
        assert spec.startswith("/"), f"command spec must be absolute: {spec}"
        assert spec in rule, spec
        assert spec.startswith(sudoers.wrapper_dir(APP_NAME, DEPLOY_USER) + "/")


def test_render_rule_contains_no_wildcards_for_sudo_rs_compatibility():
    # sudo-rs rejects wildcards inside command arguments.  Argument policy is
    # enforced by the wrappers instead, so the rendered drop-in stays clean.
    assert "*" not in _rule()


def test_wrapper_files_cover_all_commands():
    files = sudoers.wrapper_files(APP_NAME, DEPLOY_USER, APP_USER)
    assert set(files) == set(sudoers.WRAPPER_COMMANDS)
    specs = {_binary(spec) for spec in _specs()}
    assert specs == set(files)
    for content in files.values():
        assert content.startswith("#!/usr/bin/python3 -I\n")
        assert "SAFE_PATH" in content
        ast.parse(content)


def test_systemctl_wrapper_limits_units_and_verbs():
    assert _validate("systemctl", "daemon-reload")
    assert _validate("systemctl", "reload", "caddy")
    assert _validate("systemctl", "start", f"{APP_NAME}-web.service")
    assert _validate("systemctl", "restart", "--quiet", f"{APP_NAME}-worker@*.service")
    assert _validate(
        "systemctl", "disable", "--now", "--quiet", f"{APP_NAME}-web.service"
    )
    assert not _validate("systemctl", "start", "other-web.service")
    assert not _validate("systemctl", "start", f"{APP_NAME}-web.service", "other")
    assert _validate("systemctl", "enable", "--now", f"{APP_NAME}-web.service")
    assert not _validate("systemctl", "status", "--now", f"{APP_NAME}-web.service")
    assert not _validate("systemctl", "kexec", f"{APP_NAME}-web.service")
    assert not _validate("systemctl", "--user", "start", f"{APP_NAME}-web.service")


def test_journalctl_wrapper_limits_options():
    unit = f"{APP_NAME}-web.service"
    assert _validate("journalctl", "-u", unit)
    assert _validate(
        "journalctl",
        "-u",
        unit,
        "-n",
        "50",
        "--no-pager",
        "-p",
        "info",
        "--since",
        "2 hours ago",
        "-g",
        "error",
        "-f",
    )
    assert not _validate("journalctl")
    assert not _validate("journalctl", "-u", "other.service")
    assert not _validate("journalctl", "--vacuum-time=1d")
    assert not _validate("journalctl", "-u", unit, "-o", "json")


def test_file_wrappers_restrict_paths_to_the_app():
    app_dir = f"/opt/fujin/{APP_NAME}"
    unit_dir = f"/etc/systemd/system/{APP_NAME}-web.service.d"
    caddy = f"/etc/caddy/conf.d/{APP_NAME}.caddy"

    assert _validate("mkdir", "-p", f"{app_dir}/releases", f"{app_dir}/store")
    assert _validate("mkdir", "-p", unit_dir)
    assert _validate("mkdir", "-p", "/opt/fujin/.audit")
    assert not _validate("mkdir", "-p", "/etc/evil")
    assert not _validate("mkdir", "-p", f"{app_dir}/../evil")

    assert _validate("touch", f"{app_dir}/store/lock")
    assert not _validate("touch", "/etc/shadow")

    assert _validate("tee", f"{app_dir}/releases/.staging-1/.env.fujin-new")
    assert _validate("tee", f"/etc/systemd/system/{APP_NAME}-web.service")
    assert _validate("tee", f"{unit_dir}/override.conf.fujin-new")
    assert _validate("tee", f"{caddy}.fujin-new")
    assert _validate("tee", "-a", f"/opt/fujin/.audit/{APP_NAME}.log")
    assert not _validate("tee", "-a", f"{app_dir}/x")
    assert not _validate("tee", "/etc/shadow")

    assert _validate(
        "mv",
        f"/etc/systemd/system/{APP_NAME}-web.service.fujin-new",
        f"/etc/systemd/system/{APP_NAME}-web.service",
    )
    assert not _validate(
        "mv",
        f"/opt/fujin/{APP_NAME}/x",
        f"/etc/systemd/system/{APP_NAME}-web.service",
    )
    assert _validate("rm", "-rf", f"/etc/systemd/system/{APP_NAME}-web.service.d")
    assert _validate(
        "rm",
        "-f",
        f"/etc/systemd/system/multi-user.target.wants/{APP_NAME}-web.service",
    )
    assert _validate("rm", "-f", f"{caddy}.fujin-bak")
    assert not _validate("rm", "-rf", "/etc/systemd/system/other.service")
    assert not _validate("rm", f"{app_dir}/x")
    assert not _validate("rm", "-rf", f"{app_dir}/../other")

    assert _validate("cp", f"{caddy}.fujin-bak", caddy)
    assert not _validate("cp", "/etc/passwd", caddy)

    assert _validate("chown", "-R", f"{DEPLOY_USER}:{APP_USER}", app_dir)
    assert _validate("chown", "caddy:caddy", f"{caddy}.fujin-new")
    assert not _validate("chown", "root:root", app_dir)
    assert not _validate("chown", f"{DEPLOY_USER}:{APP_USER}", caddy)

    assert _validate("chgrp", "-R", APP_USER, f"{app_dir}/releases/.staging-1")
    assert not _validate("chgrp", "-R", "root", app_dir)

    assert _validate("chmod", "2755", app_dir, f"{app_dir}/releases")
    assert _validate("chmod", "0664", f"{app_dir}/store/lock")
    assert _validate("chmod", "g+s", app_dir)
    assert _validate("chmod", "g+rx", f"/run/{APP_NAME}")
    assert not _validate("chmod", "777", app_dir)
    assert not _validate("chmod", "g+rx", app_dir)
    assert not _validate("chmod", "2755", "/etc")


def test_find_wrapper_only_allows_validated_mode_and_group_execs():
    staging = f"/opt/fujin/{APP_NAME}/releases/.staging-1"
    venv = f"{staging}/.venv"
    marker = f"{staging}/.clone-marker"
    assert _validate(
        "find", venv, "-type", "d", "-exec", "chmod", "u+rwX,go+rX", "{}", "+"
    )
    assert _validate(
        "find",
        staging,
        "-path",
        venv,
        "-prune",
        "-o",
        "(",
        "-type",
        "d",
        "-o",
        "-links",
        "1",
        ")",
        "-exec",
        "chgrp",
        APP_USER,
        "{}",
        "+",
    )
    assert _validate(
        "find",
        venv,
        "-newer",
        marker,
        "-type",
        "f",
        "-exec",
        "chmod",
        "u+x",
        "{}",
        "+",
    )
    assert not _validate("find", staging, "-delete")
    assert not _validate("find", staging, "-exec", "sh", "-c", "id", "{}", "+")
    assert not _validate("find", staging, "-exec", "chmod", "777", "{}", "+")
    assert not _validate(
        "find",
        staging,
        "-exec",
        "chgrp",
        "root",
        "{}",
        "+",
    )
    assert not _validate("find", "/etc", "-type", "d")


def test_other_wrappers_use_exact_argument_shapes():
    caddy = f"/etc/caddy/conf.d/{APP_NAME}.caddy"
    assert _validate("caddy", "validate", "--config", caddy, "--adapter", "caddyfile")
    assert _validate("caddy", "upgrade")
    assert not _validate(
        "caddy",
        "validate",
        "--config",
        "/etc/caddy/conf.d/other.caddy",
        "--adapter",
        "caddyfile",
    )

    assert _validate("groupadd", "-f", APP_USER)
    assert _validate(
        "useradd",
        "--system",
        "--no-create-home",
        "--shell",
        "/usr/sbin/nologin",
        "-g",
        APP_USER,
        APP_USER,
    )
    assert _validate("userdel", APP_USER)
    assert _validate("pkill", "-u", APP_USER)
    assert _validate("pkill", "-9", "-u", APP_USER)
    assert not _validate("pkill", "-9", "-u", "root")
    assert not _validate("userdel", "root")

    assert _validate("apt-get", "update", "-qq")
    opts = (
        "-y",
        "-qq",
        "-o",
        "Dpkg::Options::=--force-confdef",
        "-o",
        "Dpkg::Options::=--force-confold",
    )
    assert _validate("apt-get", *opts, "upgrade")
    assert _validate("apt-get", *opts, "install", "sqlite3", "curl", "rsync")
    assert not _validate("apt-get", *opts, "install", "evil")
    assert not _validate("apt-get", "remove", "sudo")


def test_rule_is_rendered_for_the_app_name():
    rule = sudoers.render_rule(DEPLOY_USER, APP_USER, "otherapp")
    assert "/opt/fujin/otherapp" in rule
    assert "/etc/systemd/system/otherapp" in rule
    assert "/etc/caddy/conf.d/otherapp.caddy" in rule
    assert f"/usr/local/libexec/fujin/otherapp/{DEPLOY_USER}" in rule
    assert f"/opt/fujin/{APP_NAME}" not in rule


def test_render_rule_rejects_unsafe_user_names():
    with pytest.raises(ValueError):
        sudoers.render_rule("deploy ALL=(ALL) NOPASSWD: ALL", APP_USER, APP_NAME)
    with pytest.raises(ValueError):
        sudoers.render_rule("bad user", APP_USER, APP_NAME)


def test_render_rule_rejects_dots_in_user_names():
    # sudo silently ignores includedir files whose name contains a dot, so a
    # `deploy.prod` drop-in would never be loaded.
    with pytest.raises(ValueError):
        sudoers.render_rule("deploy.prod", APP_USER, APP_NAME)
    with pytest.raises(ValueError):
        sudoers.render_rule(".deploy", APP_USER, APP_NAME)
    with pytest.raises(ValueError):
        sudoers.DROPIN_PATH("deploy.prod")


def test_render_rule_rejects_unsafe_app_names():
    for name in ("bad app", "app,name", "app*", "app:name", "app=name"):
        with pytest.raises(ValueError):
            sudoers.render_rule(DEPLOY_USER, APP_USER, name)


def test_dropin_path():
    assert sudoers.DROPIN_PATH("deploy") == "/etc/sudoers.d/fujin-deploy"


def test_rendered_rule_passes_visudo_syntax_check(tmp_path):
    """The rendered drop-in must be loadable, including escaped arguments."""
    visudo = shutil.which("visudo")
    if visudo is None:
        pytest.skip("visudo not installed")
    rule_path = tmp_path / "fujin-deploy"
    rule_path.write_text(_rule())
    result = subprocess.run(
        [visudo, "-c", "-f", str(rule_path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# ============================================================================
# Root scripts
# ============================================================================


def test_install_dropin_script_validates_before_installing():
    script = sudoers.install_dropin_script(DEPLOY_USER, _rule())
    assert "/tmp" not in script
    assert "mktemp /etc/sudoers.d/.fujin-new-" in script
    assert "install -m 0440 -o root -g root" in script
    assert 'install -m 0440 -o root -g root "$TMP" "$DROPIN"' in script
    assert "trap cleanup EXIT" in script
    assert "mktemp /etc/sudoers.d/.fujin-backup-" in script
    assert 'mv -f "$DROPIN_BAK" "$DROPIN"' in script
    assert "visudo -c >/dev/null" in script
    assert sudoers.DROPIN_OK in script
    assert sudoers.DROPIN_FAILED in script
    # Validation of the rule strictly precedes the install; the final
    # configuration validation follows it.
    assert script.index("visudo -c -f") < script.index("install -m 0440")
    assert script.index("install -m 0440") < script.rindex("visudo -c >/dev/null")


def test_install_dropin_script_stages_and_rolls_back_wrappers():
    script = sudoers.install_dropin_script(DEPLOY_USER, _rule())
    wrapper = sudoers.wrapper_dir(APP_NAME, DEPLOY_USER)
    parent = str(Path(wrapper).parent)
    assert f"WRAPPER_DIR={wrapper}" in script
    assert f"WRAPPER_PARENT={parent}" in script
    assert 'mktemp -d "$WRAPPER_PARENT/.fujin-new-XXXXXXXX"' in script
    assert (
        'install -d -m 0755 -o root -g root /usr/local/libexec /usr/local/libexec/fujin "$WRAPPER_PARENT"'
        in script
    )
    first = sudoers.WRAPPER_COMMANDS[0]
    assert f'"$WRAPPER_NEW/{first}"' in script
    for name in sudoers.WRAPPER_COMMANDS[1:]:
        assert name in script
    assert 'chmod 0755 "$WRAPPER_NEW/$name"' not in script
    assert 'cp -p "$WRAPPER_NEW/systemctl" "$WRAPPER_NEW/$name"' in script
    assert 'chmod 0755 "$WRAPPER_NEW"' in script
    assert 'mv "$WRAPPER_NEW" "$WRAPPER_DIR"' in script
    assert 'mv "$WRAPPER_BAK" "$WRAPPER_DIR"' in script
    assert 'rm -rf "$WRAPPER_DIR"' in script
    # Wrappers are staged before the drop-in becomes visible, so a failure
    # rolls both back together.
    assert script.index("WRAPPER_NEW=$(mktemp") < script.index(
        'install -m 0440 -o root -g root "$TMP" "$DROPIN"'
    )


def test_install_dropin_script_checks_the_include_server_side():
    script = sudoers.install_dropin_script(DEPLOY_USER, _rule())
    check = script.index("includedir")
    assert check < script.index("install -m 0440")


def test_harden_script_is_one_transaction_with_restore_trap():
    script = sudoers.harden_script(DEPLOY_USER, APP_USER, APP_NAME, _rule())
    assert "/tmp" not in script
    assert "trap cleanup EXIT" in script
    # Restores sudoers, wrappers and drop-in on failure and re-validates.
    assert 'cp -a "$BACKUP" "$SUDOERS"' in script
    assert 'mv -f "$DROPIN_BAK" "$DROPIN"' in script
    assert 'rm -f "$DROPIN"' in script
    assert 'rm -rf "$WRAPPER_DIR"' in script
    assert 'mv "$WRAPPER_BAK" "$WRAPPER_DIR"' in script
    assert script.count("visudo -c") >= 3
    assert sudoers.HARDEN_OK in script
    assert sudoers.HARDEN_FAILED in script


def test_harden_script_backs_up_only_around_a_rewrite():
    script = sudoers.harden_script(DEPLOY_USER, APP_USER, APP_NAME, _rule())
    install_at = script.index('install -m 0440 -o root -g root "$TMP" "$DROPIN"')
    guard_at = script.index("if grep -Eq")
    backup_at = script.index('BACKUP="$SUDOERS.fujin-backup-')
    assert guard_at < backup_at
    assert install_at < guard_at


def test_harden_script_removes_only_the_exact_legacy_line():
    script = sudoers.harden_script(DEPLOY_USER, APP_USER, APP_NAME, _rule())
    assert "sed -E" in script
    # The pattern is embedded once for the guard and once for sed; both are
    # anchored and only match the deploy user's whole-line rule.
    patterns = re.findall(r"\^deploy\[\[:space:\]\].*?\$", script)
    assert len(patterns) >= 1
    for pattern in patterns:
        assert pattern.startswith("^deploy")
        assert "NOPASSWD:" in pattern


def test_harden_script_verifies_sudo_listing_and_absence_of_nopasswd_all():
    script = sudoers.harden_script(DEPLOY_USER, APP_USER, APP_NAME, _rule())
    wrapper = sudoers.wrapper_dir(APP_NAME, DEPLOY_USER)
    assert "sudo -l -U deploy" in script
    assert f"grep -Fq {wrapper}" in script
    assert '[ ! -x "$WRAPPER_DIR/systemctl" ]' in script
    assert "grep -q 'NOPASSWD: ALL'" in script


# ============================================================================
# Coverage guard: every sudo call in the deploy path must be in the alias
# ============================================================================


class SudoScanError(RuntimeError):
    """A sudo call the rule cannot be reasoned about statically."""


#: Modules executed as the deploy user during deploy/rollback/app/doctor/
#: down/audit.  Administrative modules (commands/server.py bootstrap and
#: create-user, caddy.py installers, migrate) require full sudo and are not
#: covered by the scoped rule; see the module docstring.
DEPLOY_MODULES = (
    "serverops.py",
    "audit.py",
    "commands/app.py",
    "commands/deploy.py",
    "commands/rollback.py",
    "commands/down.py",
    "commands/doctor.py",
)

_BIN_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")


def _string_constants(tree: ast.AST) -> list[str]:
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstrings.add(id(body[0].value))

    strings: list[str] = []
    joined_parts: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            joined_parts.update(id(value) for value in node.values)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and id(node) not in joined_parts
        ):
            strings.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            for value in node.values:
                if isinstance(value, ast.Constant):
                    parts.append(str(value.value))
                else:
                    parts.append("{}")
            strings.append("".join(parts))
    return strings


def _sudo_invocations(source: str) -> set[tuple[str, str | None]]:
    """Extract ``(binary, runas_user)`` for every literal ``sudo`` call.

    Fails instead of skipping when the command cannot be identified: an
    environment assignment after ``sudo`` or an interpolated command would
    make the rule unauditable.
    """
    found: set[tuple[str, str | None]] = set()
    for text in _string_constants(ast.parse(source)):
        for match in re.finditer(r"(?<![\w.-])sudo\s+", text):
            tokens = text[match.end() :].split()
            index = 0
            runas: str | None = None
            while index < len(tokens):
                token = tokens[index].strip("'\"")
                if token in ("-u", "--user", "-g", "--group"):
                    if index + 1 >= len(tokens):
                        raise SudoScanError(f"sudo option without value: {text!r}")
                    runas = tokens[index + 1].strip("'\"")
                    index += 2
                    continue
                if token.startswith("-"):
                    index += 1
                    continue
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
                    raise SudoScanError(
                        "environment assignment after sudo is not allowed: "
                        f"{text[match.start() : match.start() + 100]!r}"
                    )
                binary = token.strip("'\"")
                if not binary or any(ch in binary for ch in "{}()$"):
                    raise SudoScanError(
                        f"non-literal sudo command: {binary!r} in {text!r}"
                    )
                if "/" in binary and not binary.startswith("/"):
                    raise SudoScanError(f"relative sudo command path: {binary!r}")
                if "/" not in binary and not re.match(r"^[A-Za-z0-9_+-]+$", binary):
                    raise SudoScanError(f"unexpected sudo command token: {binary!r}")
                found.add((binary, runas))
                break
            else:
                raise SudoScanError(f"sudo without a command: {text!r}")
    return found


def _candidate_paths(binary: str) -> set[str]:
    if binary.startswith("/"):
        return {binary}
    return {f"{directory}/{binary}" for directory in _BIN_DIRS}


def _spec_paths(specs: list[str]) -> set[str]:
    return {spec.split()[0] for spec in specs}


def _missing_sudo_commands(source: str, root_specs: set[str], app_specs: set[str]):
    missing: set[tuple[str, str | None]] = set()
    wrapper_dir = sudoers.wrapper_dir(APP_NAME, DEPLOY_USER)
    for binary, runas in _sudo_invocations(source):
        if runas is not None:
            covered = bool(_candidate_paths(binary) & app_specs)
        elif binary.startswith("/"):
            # Full real paths bypass secure_path and must be listed verbatim.
            covered = binary in root_specs
        else:
            # Bare root commands resolve through secure_path to the wrapper.
            covered = f"{wrapper_dir}/{binary}" in root_specs
        if not covered:
            missing.add((binary, runas))
    return missing


def test_every_sudo_command_is_covered_by_the_rule():
    root_specs = _spec_paths(_specs())
    app_specs = _spec_paths(sudoers.app_commands())

    missing: dict[str, set[tuple[str, str | None]]] = {}
    seen = 0
    for module in DEPLOY_MODULES:
        source = (SRC / module).read_text()
        invocations = _sudo_invocations(source)
        seen += len(invocations)
        absent = _missing_sudo_commands(source, root_specs, app_specs)
        if absent:
            missing[module] = absent

    assert seen >= 25, "sudo scanner found suspiciously few invocations"
    assert not missing, f"sudo commands missing from the scoped rule: {missing}"


def test_scanner_rejects_env_assignment_after_sudo():
    source = 'x = "sudo DEBIAN_FRONTEND=noninteractive apt-get update"\n'
    with pytest.raises(SudoScanError):
        _sudo_invocations(source)


def test_scanner_rejects_non_literal_command():
    source = 'x = f"sudo {command} --now"\n'
    with pytest.raises(SudoScanError):
        _sudo_invocations(source)


def test_scanner_resolves_full_command_paths():
    assert _candidate_paths("systemctl") == {
        "/usr/bin/systemctl",
        "/bin/systemctl",
        "/usr/sbin/systemctl",
        "/sbin/systemctl",
    }
    assert not (_candidate_paths("systemctl") & {"/usr/local/bin/systemctl"})


def test_app_user_impersonation_is_covered():
    invocations = _sudo_invocations((SRC / "commands" / "server.py").read_text())
    targets = {runas for _, runas in invocations if runas is not None}
    assert "{}" in targets  # f-string app user placeholder
    app_specs = _spec_paths(sudoers.app_commands())
    assert {binary for binary, runas in invocations if runas is not None} <= {"bash"}
    assert _candidate_paths("bash") & app_specs


# ============================================================================
# Pure helpers
# ============================================================================


def test_strip_nopasswd_all_removes_only_the_exact_line():
    content = (
        "root ALL=(ALL:ALL) ALL\n"
        "deploy ALL=(ALL) NOPASSWD:ALL\n"
        "%sudo ALL=(ALL:ALL) ALL\n"
    )
    new_content, removed = sudoers.strip_nopasswd_all(content, "deploy")
    assert removed is True
    assert "NOPASSWD:ALL" not in new_content
    assert "root ALL=(ALL:ALL) ALL" in new_content
    assert "%sudo ALL=(ALL:ALL) ALL" in new_content


def test_strip_nopasswd_all_ignores_other_users_and_forms():
    content = (
        "other ALL=(ALL) NOPASSWD:ALL\n"
        "deploy ALL=(ALL:ALL) NOPASSWD: ALL\n"
        "deploy ALL=(ALL) NOPASSWD:ALL,/bin/rm\n"
    )
    new_content, removed = sudoers.strip_nopasswd_all(content, "deploy")
    assert removed is True
    assert "other ALL=(ALL) NOPASSWD:ALL" in new_content
    assert "NOPASSWD:ALL,/bin/rm" in new_content


def test_strip_nopasswd_all_reports_absence():
    content = "root ALL=(ALL:ALL) ALL\n"
    new_content, removed = sudoers.strip_nopasswd_all(content, "deploy")
    assert new_content == content
    assert removed is False


def test_has_includedir_variants():
    assert sudoers.has_includedir("#includedir /etc/sudoers.d\n")
    assert sudoers.has_includedir("@includedir /etc/sudoers.d\n")
    assert sudoers.has_includedir("@includedir\t/etc/sudoers.d/\n")
    assert sudoers.has_includedir("#includedir /etc/sudoers.d # fujin\n")
    assert sudoers.has_includedir("#includedir /etc/sudoers.d/  # fujin\n")
    assert not sudoers.has_includedir("#includedir /etc/sudoers.d.bak\n")
    assert not sudoers.has_includedir("root ALL=(ALL:ALL) ALL\n")
