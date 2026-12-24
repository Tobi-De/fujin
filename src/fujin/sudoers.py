"""Scoped passwordless sudo rules for fujin deployment users.

Fujin used to grant deploying users ``NOPASSWD:ALL``.  Instead, a deployment
user gets a drop-in at :file:`/etc/sudoers.d/fujin-<user>` naming root-owned
guard wrappers installed under :file:`/usr/local/libexec/fujin/<app>/<user>`,
plus a second Runas entry that lets the deploy user impersonate the
(unprivileged) app user::

    Defaults:<user> env_keep += "DEBIAN_FRONTEND"
    Defaults:<user> secure_path="<wrapper-dir>:/usr/local/sbin:..."
    Cmnd_Alias FUJIN_DEPLOY = ...
    <user> ALL=(root) NOPASSWD: FUJIN_DEPLOY
    <user> ALL=(<app_user>) NOPASSWD: FUJIN_DEPLOY_APP

The wrappers exist because ``sudo-rs`` (Ubuntu 26.04's default sudo) rejects
wildcards inside command arguments.  Keeping the original glob-based rule
would require classic sudo only; instead every root command is executed
through a root-owned wrapper that validates the whole argv (app-scoped unit
names, app-owned paths, exact account/package commands) and then execs the
real binary.  Classic sudo resolves bare commands through
``Defaults:<user> secure_path`` too, so both implementations share one rule.

Honesty note: this is *not* a security boundary against a malicious deploy
credential.  Writing ``/etc/systemd/system/<app>-*.service`` is equivalent to
executing code as root, so a stolen deploy credential remains effectively
privileged.  The rule removes the trivial ``sudo anything`` capability and
makes the normal deploy path least-privilege; it cannot make a credential
that installs units unprivileged.

Administrative actions are deliberately **not** covered by this rule and
must be run by an operator with full sudo: ``server bootstrap``,
``server create-user``, ``server harden``, ``server upgrade``'s package
installation is the exception (it is scoped, see ``packages`` below).

Every drop-in, wrapper tree and any rewrite of ``/etc/sudoers`` is produced
inside a single root shell script: unpredictable root-owned ``mktemp`` files
inside ``/etc/sudoers.d`` and the wrapper parent (never ``/tmp``),
``visudo -c -f`` before installing, ``install -m 0440 -o root -g root``, a
final ``visudo -c``, and a ``trap`` that restores the previous files on any
failure.
"""

from __future__ import annotations

import base64
import posixpath
import re
import shlex
from typing import Final

DROPIN_DIR: Final = "/etc/sudoers.d"
SUDOERS_PATH: Final = "/etc/sudoers"
SALT: Final = "fujin"

#: Root-owned directory containing the per-app/per-user guard wrappers.
WRAPPER_ROOT: Final = "/usr/local/libexec/fujin"
#: Applied to child processes launched by a wrapper; deliberately excludes the
#: wrapper directory so tools such as ``find -exec chmod`` reach the real
#: binary instead of recursing into a guard wrapper.
SAFE_PATH: Final = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

DROPIN_OK: Final = "FUJIN_DROPIN_OK"
DROPIN_FAILED: Final = "FUJIN_DROPIN_FAILED"
HARDEN_OK: Final = "FUJIN_HARDEN_OK"
HARDEN_FAILED: Final = "FUJIN_HARDEN_FAILED"

#: Commands that must run through a guard wrapper (they need argument-level
#: validation that is expressible in classic sudo and sudo-rs).
WRAPPER_COMMANDS: Final[tuple[str, ...]] = (
    "systemctl",
    "journalctl",
    "mkdir",
    "touch",
    "tee",
    "mv",
    "rm",
    "chown",
    "chgrp",
    "chmod",
    "find",
    "cp",
    "caddy",
    "groupadd",
    "useradd",
    "userdel",
    "pkill",
    "apt-get",
)

#: Logical command groups used to render readable ``Cmnd_Alias`` entries.
#: All entries point at the guard wrappers, not at the real binaries.
_GROUP_COMMANDS: Final[dict[str, tuple[str, ...]]] = {
    "systemd": ("systemctl", "journalctl"),
    "app-files": (
        "mkdir",
        "touch",
        "tee",
        "mv",
        "rm",
        "chown",
        "chgrp",
        "chmod",
        "find",
    ),
    "unit-files": ("mkdir", "tee", "mv", "rm"),
    "caddy": ("tee", "mv", "cp", "rm", "chown", "caddy"),
    "audit": ("mkdir", "tee"),
    "runtime": ("chmod",),
    "accounts": ("groupadd", "useradd", "userdel", "pkill"),
    "packages": ("apt-get",),
}

#: Commands that may run as the *app* user via ``sudo -u``.  The app user is
#: unprivileged; this entry does not grant root.  Omitting argument patterns
#: means "any arguments" in both classic sudo and sudo-rs.
APP_COMMANDS: Final[tuple[str, ...]] = (
    "/usr/bin/bash",
    "/bin/bash",
)

#: User names appear in the drop-in *file name*; sudo skips includedir files
#: whose name contains ``.`` or ends in ``~``.  Dots are rejected outright.
_USERNAME_RE: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
#: App names appear inside sudoers command specs (paths and unit globs), so
#: reject whitespace, commas, colons, equals signs and wildcards.
_APPNAME_RE: Final = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_INCLUDEDIR_RE: Final = re.compile(
    r"^[ \t]*(?:#|@)includedir[ \t]+/etc/sudoers\.d/?[ \t]*(?:#.*)?$",
    re.MULTILINE,
)

#: Shell check that the main sudoers file actually loads the includedir.
#: A drop-in installed into an unread directory would simply be ignored.
_INCLUDEDIR_CHECK: Final = (
    "grep -Eq '^[[:space:]]*(#|@)includedir[[:space:]]+/etc/sudoers\\.d/?"
    '([[:space:]]|$)\' "$SUDOERS"'
)

_REAL_BINARIES: Final[dict[str, tuple[str, ...]]] = {
    "systemctl": ("/usr/bin/systemctl", "/bin/systemctl"),
    "journalctl": ("/usr/bin/journalctl", "/bin/journalctl"),
    "mkdir": ("/usr/bin/mkdir", "/bin/mkdir"),
    "touch": ("/usr/bin/touch", "/bin/touch"),
    "tee": ("/usr/bin/tee", "/bin/tee"),
    "mv": ("/usr/bin/mv", "/bin/mv"),
    "rm": ("/usr/bin/rm", "/bin/rm"),
    "chown": ("/usr/bin/chown", "/bin/chown"),
    "chgrp": ("/usr/bin/chgrp", "/bin/chgrp"),
    "chmod": ("/usr/bin/chmod", "/bin/chmod"),
    "find": ("/usr/bin/find", "/bin/find"),
    "cp": ("/usr/bin/cp", "/bin/cp"),
    "caddy": ("/usr/bin/caddy", "/bin/caddy"),
    "groupadd": (
        "/usr/sbin/groupadd",
        "/sbin/groupadd",
        "/usr/bin/groupadd",
        "/bin/groupadd",
    ),
    "useradd": (
        "/usr/sbin/useradd",
        "/sbin/useradd",
        "/usr/bin/useradd",
        "/bin/useradd",
    ),
    "userdel": (
        "/usr/sbin/userdel",
        "/sbin/userdel",
        "/usr/bin/userdel",
        "/bin/userdel",
    ),
    "pkill": ("/usr/bin/pkill", "/bin/pkill"),
    "apt-get": ("/usr/bin/apt-get", "/bin/apt-get"),
}

_WRAPPER_TEMPLATE: Final = """#!/usr/bin/python3 -I
# Generated by fujin. Root-owned sudo guard wrapper; do not edit.
import os
import re
import sys

APP = @APP@
USER = @USER@
APP_USER = @APP_USER@
APP_DIR = "/opt/fujin/" + APP
SYSTEMD_DIR = "/etc/systemd/system"
CADDY_CONFIG = "/etc/caddy/conf.d/" + APP + ".caddy"
AUDIT_DIR = "/opt/fujin/.audit"
AUDIT_LOG = AUDIT_DIR + "/" + APP + ".log"
RUN_DIR = "/run/" + APP
UNIT_RE = re.compile(r"^" + re.escape(APP) + r"-[A-Za-z0-9_@.*-]+$")
DIGITS_RE = re.compile(r"^[0-9]+$")
SAFE_PATH = @SAFE_PATH@
REAL = @REAL@

SYSTEMCTL_VERBS = frozenset(
    {
        "start",
        "stop",
        "restart",
        "reload-or-restart",
        "enable",
        "disable",
        "reset-failed",
        "is-active",
        "is-failed",
        "status",
    }
)
LOG_LEVELS = frozenset(
    {"emerg", "alert", "crit", "err", "warning", "notice", "info", "debug"}
)
FIND_CHMOD_MODES = frozenset({"u+rwX,go+rX", "u+x", "g+rxs", "g+rX"})
APT_GET_ALLOWED = (
    ("update", "-qq"),
    (
        "-y",
        "-qq",
        "-o",
        "Dpkg::Options::=--force-confdef",
        "-o",
        "Dpkg::Options::=--force-confold",
        "upgrade",
    ),
    (
        "-y",
        "-qq",
        "-o",
        "Dpkg::Options::=--force-confdef",
        "-o",
        "Dpkg::Options::=--force-confold",
        "install",
        "sqlite3",
        "curl",
        "rsync",
    ),
)


def _path(value):
    if not value.startswith("/"):
        return False
    parts = value.split("/")[1:]
    if not parts or any(part in ("", ".", "..") for part in parts):
        return False
    return True


def _under_app(value):
    return _path(value) and (value == APP_DIR or value.startswith(APP_DIR + "/"))


def _under_systemd(value):
    if not _path(value) or not value.startswith(SYSTEMD_DIR + "/"):
        return False
    first = value[len(SYSTEMD_DIR) + 1 :].split("/", 1)[0]
    return first.startswith(APP)


def _under_wants(value):
    if not _path(value) or not value.startswith(SYSTEMD_DIR + "/"):
        return False
    rel = value[len(SYSTEMD_DIR) + 1 :].split("/")
    return len(rel) == 2 and rel[0].endswith(".wants") and rel[1].startswith(APP)


def _under_caddy(value):
    if not _path(value):
        return False
    prefix = "/etc/caddy/conf.d/"
    if not value.startswith(prefix):
        return False
    rest = value[len(prefix) :]
    return "/" not in rest and rest.startswith(APP + ".caddy")


def _under_run(value):
    return _path(value) and (value == RUN_DIR or value.startswith(RUN_DIR + "/"))


def _unit(value):
    return bool(UNIT_RE.fullmatch(value))


def _val_systemctl(args):
    if args == ["daemon-reload"] or args == ["reload", "caddy"]:
        return True
    if not args or args[0] not in SYSTEMCTL_VERBS:
        return False
    verb = args[0]
    rest = list(args[1:])
    flags = set()
    while rest and rest[0] in ("--quiet", "--now"):
        flags.add(rest.pop(0))
    if not rest:
        return False
    if "--now" in flags and verb not in ("enable", "disable"):
        return False
    return all(_unit(unit) for unit in rest)


def _val_journalctl(args):
    if not args:
        return False
    units = 0
    index = 0
    while index < len(args):
        token = args[index]
        if token == "-u":
            if index + 1 >= len(args) or not _unit(args[index + 1]):
                return False
            units += 1
            index += 2
        elif token == "-n":
            if index + 1 >= len(args) or not DIGITS_RE.fullmatch(args[index + 1]):
                return False
            index += 2
        elif token in ("--no-pager", "-f"):
            index += 1
        elif token == "-p":
            if index + 1 >= len(args) or args[index + 1] not in LOG_LEVELS:
                return False
            index += 2
        elif token in ("--since", "-g"):
            if index + 1 >= len(args):
                return False
            index += 2
        else:
            return False
    return units > 0


def _val_mkdir(args):
    if len(args) < 2 or args[0] != "-p":
        return False
    return all(
        _under_app(path) or _under_systemd(path) or path == AUDIT_DIR
        for path in args[1:]
    )


def _val_touch(args):
    return bool(args) and all(_under_app(path) for path in args)


def _val_tee(args):
    index = 0
    append = False
    if args and args[0] == "-a":
        append = True
        index = 1
    paths = args[index:]
    if len(paths) != 1:
        return False
    path = paths[0]
    if append:
        return path == AUDIT_LOG
    return _under_app(path) or _under_systemd(path) or _under_caddy(path)


def _same_category(left, right, checks):
    return any(check(left) and check(right) for check in checks)


def _val_mv(args):
    if len(args) != 2:
        return False
    return _same_category(
        args[0], args[1], (_under_app, _under_systemd, _under_caddy)
    )


def _val_rm(args):
    index = 0
    saw_flag = False
    while index < len(args) and args[index] in ("-f", "-rf"):
        saw_flag = True
        index += 1
    if not saw_flag or index >= len(args):
        return False
    return all(
        _under_app(path)
        or _under_systemd(path)
        or _under_wants(path)
        or _under_caddy(path)
        for path in args[index:]
    )


def _val_cp(args):
    if len(args) != 2:
        return False
    return all(_under_caddy(path) for path in args)


def _val_chown(args):
    index = 0
    if args and args[0] == "-R":
        index = 1
    if len(args) < index + 2:
        return False
    owner = args[index]
    paths = args[index + 1 :]
    if owner == USER + ":" + APP_USER:
        return all(_under_app(path) for path in paths)
    if owner == "caddy:caddy":
        return all(_under_caddy(path) for path in paths)
    return False


def _val_chgrp(args):
    if len(args) < 3 or args[0] != "-R" or args[1] != APP_USER:
        return False
    return all(_under_app(path) for path in args[2:])


def _val_chmod(args):
    if len(args) < 2:
        return False
    mode = args[0]
    paths = args[1:]
    if mode in ("2755", "2775", "0664", "0640", "g+s"):
        return all(_under_app(path) for path in paths)
    if mode == "g+rx":
        return all(_under_run(path) for path in paths)
    return False


def _val_find(args):
    if len(args) < 2 or not _under_app(args[0]):
        return False
    index = 1
    while index < len(args):
        token = args[index]
        if token == "-exec":
            if index + 5 != len(args):
                return False
            prog, arg, placeholder, terminator = args[index + 1 : index + 5]
            if placeholder != "{}" or terminator != "+":
                return False
            if prog == "chmod":
                return arg in FIND_CHMOD_MODES
            if prog == "chgrp":
                return arg == APP_USER
            return False
        if token == "-type":
            if index + 1 >= len(args) or args[index + 1] not in ("d", "f"):
                return False
            index += 2
        elif token in ("-path", "-newer"):
            if index + 1 >= len(args) or not _under_app(args[index + 1]):
                return False
            index += 2
        elif token == "-links":
            if index + 1 >= len(args) or not DIGITS_RE.fullmatch(args[index + 1]):
                return False
            index += 2
        elif token in ("-prune", "-o", "(", ")"):
            index += 1
        else:
            return False
    return True


def _val_caddy(args):
    return args == ["upgrade"] or args == [
        "validate",
        "--config",
        CADDY_CONFIG,
        "--adapter",
        "caddyfile",
    ]


def _val_groupadd(args):
    return args == ["-f", APP_USER]


def _val_useradd(args):
    return args == [
        "--system",
        "--no-create-home",
        "--shell",
        "/usr/sbin/nologin",
        "-g",
        APP_USER,
        APP_USER,
    ]


def _val_userdel(args):
    return args == [APP_USER]


def _val_pkill(args):
    return args == ["-u", APP_USER] or args == ["-9", "-u", APP_USER]


def _val_apt_get(args):
    return tuple(args) in APT_GET_ALLOWED


VALIDATORS = {
    "systemctl": _val_systemctl,
    "journalctl": _val_journalctl,
    "mkdir": _val_mkdir,
    "touch": _val_touch,
    "tee": _val_tee,
    "mv": _val_mv,
    "rm": _val_rm,
    "chown": _val_chown,
    "chgrp": _val_chgrp,
    "chmod": _val_chmod,
    "find": _val_find,
    "cp": _val_cp,
    "caddy": _val_caddy,
    "groupadd": _val_groupadd,
    "useradd": _val_useradd,
    "userdel": _val_userdel,
    "pkill": _val_pkill,
    "apt-get": _val_apt_get,
}


def validate(command, arguments):
    validator = VALIDATORS.get(command)
    if validator is None:
        return False
    try:
        return bool(validator(list(arguments)))
    except Exception:
        return False


def main():
    command = os.path.basename(sys.argv[0])
    args = sys.argv[1:]
    if command not in REAL or not validate(command, args):
        sys.stderr.write("fujin: denied: " + command + "\\n")
        return 126
    real = next(
        (
            path
            for path in REAL[command]
            if os.path.isfile(path) and os.access(path, os.X_OK)
        ),
        None,
    )
    if real is None:
        sys.stderr.write("fujin: missing real command: " + command + "\\n")
        return 127
    env = dict(os.environ)
    env["PATH"] = SAFE_PATH
    os.execve(real, [real] + args, env)
    return 127


if __name__ == "__main__":
    sys.exit(main())
"""


def _rule_metadata(rule: str, key: str) -> str:
    match = re.search(rf"^# fujin-{re.escape(key)}: (.+)$", rule, re.MULTILINE)
    if not match:
        raise ValueError(f"rule is missing `# fujin-{key}: ...` metadata")
    return match.group(1).strip()


def wrapper_dir(app_name: str, user: str) -> str:
    """Root-owned directory holding the guard wrappers for one app user."""
    _validate_app_name(app_name)
    _validate_user(user)
    return f"{WRAPPER_ROOT}/{app_name}/{user}"


def _render_wrapper(app_name: str, user: str, app_user: str) -> str:
    return (
        _WRAPPER_TEMPLATE.replace("@APP@", repr(app_name))
        .replace("@USER@", repr(user))
        .replace("@APP_USER@", repr(app_user))
        .replace("@SAFE_PATH@", repr(SAFE_PATH))
        .replace("@REAL@", repr(_REAL_BINARIES))
    )


def wrapper_files(app_name: str, user: str, app_user: str) -> dict[str, str]:
    """Return ``{name: content}`` for every guard wrapper to install."""
    _validate_app_name(app_name)
    _validate_user(user)
    _validate_app_name(app_user)
    content = _render_wrapper(app_name, user, app_user)
    return {name: content for name in WRAPPER_COMMANDS}


def command_groups(
    app_name: str, user: str, app_user: str
) -> dict[str, tuple[str, ...]]:
    """Command groups rendered for one app/user pair.

    Every command spec points at a guard wrapper in the user's root-owned
    wrapper directory.  The wrappers enforce the app-scoped argument policy
    at execution time (see :func:`wrapper_files`).
    """
    _validate_app_name(app_name)
    _validate_user(user)
    _validate_app_name(app_user)
    directory = wrapper_dir(app_name, user)
    return {
        group: tuple(f"{directory}/{name}" for name in names)
        for group, names in _GROUP_COMMANDS.items()
    }


def deploy_commands(app_name: str, user: str, app_user: str) -> list[str]:
    """Every command spec the deploy user may run as root."""
    return list(
        dict.fromkeys(
            spec
            for group in command_groups(app_name, user, app_user).values()
            for spec in group
        )
    )


def app_commands() -> list[str]:
    """Every command spec the deploy user may run as the app user."""
    return list(APP_COMMANDS)


def DROPIN_PATH(user: str) -> str:
    """Path of the scoped sudoers drop-in for ``user``."""
    _validate_user(user)
    return f"{DROPIN_DIR}/{SALT}-{user}"


def render_rule(user: str, app_user: str, app_name: str) -> str:
    """Render the complete sudoers drop-in for ``user``.

    Deterministic: the same inputs always produce byte-identical output, so
    existing drop-ins can be diffed before being replaced.  The rule contains
    no wildcard command arguments, so classic sudo and sudo-rs both parse it.
    """
    _validate_user(user)
    _validate_app_name(app_user)
    _validate_app_name(app_name)
    directory = wrapper_dir(app_name, user)

    lines = [
        f"# Managed by fujin. Scoped passwordless root commands for {user}.",
        "# Regenerate with `fujin server create-user` / `fujin server harden`.",
        f"# Inspect with `sudo -l -U {user}`.",
        f"# fujin-app: {app_name}",
        f"# fujin-app-user: {app_user}",
        "#",
        "# App scope: "
        f"/opt/fujin/{app_name}, /etc/systemd/system/{app_name}-<unit>, "
        f"/etc/caddy/conf.d/{app_name}.caddy, /run/{app_name}.",
        f"# Root commands go through root-owned guard wrappers in {directory}.",
        "#",
        "# This credential can install systemd units, so it is effectively",
        "# privileged; it is scoped to make the normal path least-privilege,",
        "# not to contain a malicious deploy user.",
        "#",
        f'Defaults:{user} env_keep += "DEBIAN_FRONTEND"',
        f'Defaults:{user} secure_path="{directory}:{SAFE_PATH}"',
    ]
    alias_names: list[str] = []
    for group, specs in command_groups(app_name, user, app_user).items():
        alias = f"FUJIN_DEPLOY_{group.replace('-', '_').upper()}"
        alias_names.append(alias)
        lines.extend(
            (
                f"# {group}",
                f"Cmnd_Alias {alias} = {', '.join(specs)}",
            )
        )
    lines.append(f"Cmnd_Alias FUJIN_DEPLOY = {', '.join(alias_names)}")
    lines.append(f"Cmnd_Alias FUJIN_DEPLOY_APP = {', '.join(APP_COMMANDS)}")
    lines.append("")
    lines.append(f"{user} ALL=(root) NOPASSWD: FUJIN_DEPLOY")
    lines.append(f"{user} ALL=({app_user}) NOPASSWD: FUJIN_DEPLOY_APP")
    return "\n".join(lines) + "\n"


def _write_payload(var: str, content: str) -> str:
    """Shell snippet decoding ``content`` into the shell variable ``$var``.

    ``base64`` here runs inside the root shell script (not as a scoped sudo
    command), so arbitrary content cannot break out of quoting.
    """
    encoded = base64.b64encode(content.encode()).decode("ascii")
    return f"printf '%s' '{encoded}' | base64 -d > \"${var}\""


def _write_payload_to(destination_expr: str, content: str) -> str:
    encoded = base64.b64encode(content.encode()).decode("ascii")
    return f"printf '%s' '{encoded}' | base64 -d > {destination_expr}"


def _wrapper_stage_lines(app_name: str, user: str, app_user: str) -> str:
    """Shell snippet staging the guard wrapper tree in ``$WRAPPER_NEW``.

    Every wrapper is byte-identical (it dispatches on ``argv[0]``), so the
    script embeds the content once and copies it to each command name.
    """
    files = wrapper_files(app_name, user, app_user)
    first = WRAPPER_COMMANDS[0]
    others = " ".join(WRAPPER_COMMANDS[1:])
    return "\n".join(
        (
            _write_payload_to(f'"$WRAPPER_NEW/{first}"', files[first]),
            f'chmod 0755 "$WRAPPER_NEW/{first}"',
            f"for name in {others}; do",
            f'    cp -p "$WRAPPER_NEW/{first}" "$WRAPPER_NEW/$name"',
            "done",
        )
    )


def _wrapper_paths(app_name: str, user: str) -> tuple[str, str]:
    directory = wrapper_dir(app_name, user)
    return posixpath.dirname(directory), directory


def install_dropin_script(
    user: str,
    rule: str,
    *,
    app_name: str | None = None,
    app_user: str | None = None,
) -> str:
    """Root shell script installing wrappers and the drop-in for ``user``.

    Transactional: the rule is written to an unpredictable root-owned
    ``mktemp`` file inside ``/etc/sudoers.d`` (not ``/tmp``), validated with
    ``visudo -c -f``, the wrapper tree is staged beside the live one and
    swapped in, and the drop-in is installed with
    ``install -m 0440 -o root -g root``.  The complete configuration is
    validated again.  On any failure a trap restores the previous wrappers and
    drop-in (or removes the new ones) and re-validates.
    """
    _validate_user(user)
    if app_name is None:
        app_name = _rule_metadata(rule, "app")
    if app_user is None:
        app_user = _rule_metadata(rule, "app-user")
    _validate_app_name(app_name)
    _validate_app_name(app_user)
    dropin = DROPIN_PATH(user)
    parent, wrapper = _wrapper_paths(app_name, user)
    parent_q = shlex.quote(parent)
    wrapper_q = shlex.quote(wrapper)
    return f"""set -euo pipefail
umask 077
SUDOERS={shlex.quote(SUDOERS_PATH)}
DROPIN={shlex.quote(dropin)}
WRAPPER_PARENT={parent_q}
WRAPPER_DIR={wrapper_q}
TMP=''
WRAPPER_NEW=''
WRAPPER_BAK=''
WRAPPER_INSTALLED=0
DROPIN_BAK=''
FAIL_REASON=error
cleanup() {{
    rc=$?
    rm -f "$TMP"
    if [ "$rc" -ne 0 ]; then
        if [ "$WRAPPER_INSTALLED" = 1 ]; then
            rm -rf "$WRAPPER_DIR" || true
            WRAPPER_INSTALLED=0
        fi
        if [ -n "$WRAPPER_BAK" ] && [ -d "$WRAPPER_BAK" ]; then
            mv "$WRAPPER_BAK" "$WRAPPER_DIR" || true
        fi
        rm -rf "$WRAPPER_NEW" || true
        if [ -n "$DROPIN_BAK" ] && [ -f "$DROPIN_BAK" ]; then
            mv -f "$DROPIN_BAK" "$DROPIN" || true
        else
            rm -f "$DROPIN" || true
        fi
        visudo -c >/dev/null 2>&1 || true
        echo "{DROPIN_FAILED} reason=$FAIL_REASON"
    else
        rm -f "$DROPIN_BAK"
        rm -rf "$WRAPPER_BAK" "$WRAPPER_NEW" || true
        echo "{DROPIN_OK}"
    fi
    exit "$rc"
}}
trap cleanup EXIT
if ! {_INCLUDEDIR_CHECK}; then
    FAIL_REASON=includedir-missing
    exit 1
fi
if [ -f "$DROPIN" ]; then
    DROPIN_BAK=$(mktemp /etc/sudoers.d/.fujin-backup-XXXXXXXX)
    cp -a "$DROPIN" "$DROPIN_BAK"
fi
TMP=$(mktemp /etc/sudoers.d/.fujin-new-XXXXXXXX)
{_write_payload("TMP", rule)}
chmod 0440 "$TMP"
visudo -c -f "$TMP" >/dev/null
install -d -m 0755 -o root -g root /usr/local/libexec /usr/local/libexec/fujin "$WRAPPER_PARENT"
WRAPPER_NEW=$(mktemp -d "$WRAPPER_PARENT/.fujin-new-XXXXXXXX")
{_wrapper_stage_lines(app_name, user, app_user)}
chmod 0755 "$WRAPPER_NEW"
WRAPPER_BAK_NEW=$(mktemp -d "$WRAPPER_PARENT/.fujin-backup-XXXXXXXX")
rmdir "$WRAPPER_BAK_NEW"
if [ -e "$WRAPPER_DIR" ]; then
    mv "$WRAPPER_DIR" "$WRAPPER_BAK_NEW"
    WRAPPER_BAK="$WRAPPER_BAK_NEW"
else
    WRAPPER_BAK=''
fi
mv "$WRAPPER_NEW" "$WRAPPER_DIR"
WRAPPER_NEW=''
WRAPPER_INSTALLED=1
install -m 0440 -o root -g root "$TMP" "$DROPIN"
visudo -c >/dev/null
"""


def harden_script(
    user: str,
    app_user: str,
    app_name: str,
    rule: str,
) -> str:
    """Root shell script migrating a box from ``NOPASSWD:ALL`` to ``rule``.

    This is one transaction in one root shell:

    1. verify ``/etc/sudoers`` includes ``/etc/sudoers.d``;
    2. install the validated guard wrappers and drop-in (previous ones
       backed up);
    3. if the user's exact legacy line exists, back up ``/etc/sudoers`` and
       replace it with a copy filtered by an exact-line ``sed`` that passed
       ``visudo -c -f``;
    4. ``visudo -c`` the result and verify with ``sudo -l -U <user>`` that
       the wrapper rule is visible and no ``NOPASSWD: ALL`` rule remains;
    5. print ``FUJIN_HARDEN_OK`` or ``FUJIN_HARDEN_FAILED reason=...`` and,
       on any failure, restore the wrappers, drop-in and sudoers from the
       in-script backups.

    The legacy line is matched inside the script against the *current*
    ``/etc/sudoers``, so a change between the client's dry-run read and this
    script cannot be half-rewritten.
    """
    _validate_user(user)
    _validate_app_name(app_user)
    _validate_app_name(app_name)
    dropin = DROPIN_PATH(user)
    parent, wrapper = _wrapper_paths(app_name, user)
    parent_q = shlex.quote(parent)
    wrapper_q = shlex.quote(wrapper)
    # Exact whole-line legacy rule: `<user> ALL=(ALL) NOPASSWD:ALL` and the
    # `(ALL:ALL)` spelling.  User names are validated above, so embedding is
    # safe; the expression is quoted for both grep and sed.
    pattern = (
        rf"^{re.escape(user)}[[:space:]]+ALL=\(ALL(:ALL)?\)[[:space:]]+"
        r"NOPASSWD:[[:space:]]*ALL[[:space:]]*(#.*)?$"
    )
    # grep takes a bare regex; sed needs an address delimited by slashes.
    sed_address = f"/{pattern}/d"
    return f"""set -euo pipefail
umask 077
SUDOERS={shlex.quote(SUDOERS_PATH)}
DROPIN={shlex.quote(dropin)}
WRAPPER_PARENT={parent_q}
WRAPPER_DIR={wrapper_q}
BACKUP=''
TMP=''
TMP_SUDOERS=''
WRAPPER_NEW=''
WRAPPER_BAK=''
WRAPPER_INSTALLED=0
DROPIN_BAK=''
FAIL_REASON=error
cleanup() {{
    rc=$?
    rm -f "$TMP" "$TMP_SUDOERS"
    if [ "$rc" -ne 0 ]; then
        if [ "$WRAPPER_INSTALLED" = 1 ]; then
            rm -rf "$WRAPPER_DIR" || true
            WRAPPER_INSTALLED=0
        fi
        if [ -n "$WRAPPER_BAK" ] && [ -d "$WRAPPER_BAK" ]; then
            mv "$WRAPPER_BAK" "$WRAPPER_DIR" || true
        fi
        rm -rf "$WRAPPER_NEW" || true
        if [ -n "$BACKUP" ] && [ -f "$BACKUP" ]; then
            cp -a "$BACKUP" "$SUDOERS" || true
        fi
        if [ -n "$DROPIN_BAK" ] && [ -f "$DROPIN_BAK" ]; then
            mv -f "$DROPIN_BAK" "$DROPIN" || true
        else
            rm -f "$DROPIN" || true
        fi
        visudo -c >/dev/null 2>&1 || true
        echo "{HARDEN_FAILED} reason=$FAIL_REASON"
    else
        rm -f "$DROPIN_BAK"
        rm -rf "$WRAPPER_BAK" "$WRAPPER_NEW" || true
        echo "{HARDEN_OK} backup=${{BACKUP:-none}}"
    fi
    exit "$rc"
}}
trap cleanup EXIT
if ! {_INCLUDEDIR_CHECK}; then
    FAIL_REASON=includedir-missing
    exit 1
fi
if [ -f "$DROPIN" ]; then
    DROPIN_BAK=$(mktemp /etc/sudoers.d/.fujin-backup-XXXXXXXX)
    cp -a "$DROPIN" "$DROPIN_BAK"
fi
TMP=$(mktemp /etc/sudoers.d/.fujin-new-XXXXXXXX)
{_write_payload("TMP", rule)}
chmod 0440 "$TMP"
visudo -c -f "$TMP" >/dev/null
install -d -m 0755 -o root -g root /usr/local/libexec /usr/local/libexec/fujin "$WRAPPER_PARENT"
WRAPPER_NEW=$(mktemp -d "$WRAPPER_PARENT/.fujin-new-XXXXXXXX")
{_wrapper_stage_lines(app_name, user, app_user)}
chmod 0755 "$WRAPPER_NEW"
WRAPPER_BAK_NEW=$(mktemp -d "$WRAPPER_PARENT/.fujin-backup-XXXXXXXX")
rmdir "$WRAPPER_BAK_NEW"
if [ -e "$WRAPPER_DIR" ]; then
    mv "$WRAPPER_DIR" "$WRAPPER_BAK_NEW"
    WRAPPER_BAK="$WRAPPER_BAK_NEW"
else
    WRAPPER_BAK=''
fi
mv "$WRAPPER_NEW" "$WRAPPER_DIR"
WRAPPER_NEW=''
WRAPPER_INSTALLED=1
install -m 0440 -o root -g root "$TMP" "$DROPIN"
if grep -Eq {shlex.quote(pattern)} "$SUDOERS"; then
    BACKUP="$SUDOERS.{SALT}-backup-$(date -u +%Y%m%dT%H%M%SZ)"
    cp -a "$SUDOERS" "$BACKUP"
    TMP_SUDOERS=$(mktemp "$SUDOERS.{SALT}-XXXXXXXX")
    sed -E {shlex.quote(sed_address)} "$SUDOERS" > "$TMP_SUDOERS"
    chmod 0440 "$TMP_SUDOERS"
    visudo -c -f "$TMP_SUDOERS" >/dev/null
    mv -f "$TMP_SUDOERS" "$SUDOERS"
    TMP_SUDOERS=''
fi
visudo -c >/dev/null
if [ ! -x "$WRAPPER_DIR/systemctl" ]; then
    FAIL_REASON=wrapper-missing
    exit 1
fi
LISTING=$(sudo -l -U {shlex.quote(user)} 2>&1 || true)
# ``sudo -l`` expands aliases: the rule is visible through the installed
# wrapper path, not through the alias name.
if ! printf '%s\\n' "$LISTING" | grep -Fq {shlex.quote(wrapper)}; then
    FAIL_REASON=rule-missing
    exit 1
fi
if printf '%s\\n' "$LISTING" | grep -q 'NOPASSWD: ALL'; then
    FAIL_REASON=nopasswd-all
    exit 1
fi
"""


def nopasswd_all_regex(user: str) -> re.Pattern[str]:
    """Match the legacy ``<user> ALL=(ALL) NOPASSWD:ALL`` line exactly."""
    _validate_user(user)
    return re.compile(
        rf"^{re.escape(user)}[ \t]+ALL=\(ALL(?::ALL)?\)[ \t]+"
        r"NOPASSWD:[ \t]*ALL[ \t]*(?:#.*)?(?:\r?\n|$)",
        re.MULTILINE,
    )


def strip_nopasswd_all(content: str, user: str) -> tuple[str, bool]:
    """Remove the legacy rule from ``content``.

    Returns ``(new_content, removed)``.  Only the exact, whole-line rule for
    ``user`` is touched; anything else in ``/etc/sudoers`` is preserved.
    """
    new_content, count = nopasswd_all_regex(user).subn("", content)
    return new_content, count > 0


def has_includedir(content: str) -> bool:
    """True if the sudoers file pulls in ``/etc/sudoers.d``.

    Accepts ``#includedir``/``@includedir``, a trailing slash and a trailing
    comment.
    """
    return bool(_INCLUDEDIR_RE.search(content))


def _validate_user(name: str) -> None:
    if not _USERNAME_RE.match(name):
        raise ValueError(
            f"invalid user name for sudoers rule: {name!r} "
            "(letters, digits, '_' and '-' only; dots are rejected because "
            "sudo ignores includedir files containing '.')"
        )


def _validate_app_name(name: str) -> None:
    if not _APPNAME_RE.match(name):
        raise ValueError(f"invalid app name for sudoers rule: {name!r}")
