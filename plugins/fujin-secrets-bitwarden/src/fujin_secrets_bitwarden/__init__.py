"""Bitwarden secret adapter for Fujin."""

from __future__ import annotations

import getpass
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed

from fujin.config import SecretConfig
from fujin.errors import SecretResolutionError
from fujin.secrets import (
    credential_prompt,
    progress,
    prompts_allowed,
    render_env,
    split_env_template,
)

from . import cache as session_cache

#: Session returned by an interactive ``bw unlock`` in this process. The
#: master password is asked at most once per run and never stored. The
#: resulting session may additionally be cached for the user when
#: ``options.cache_session`` is enabled.
_interactive_session: str | None = None


def bitwarden(env_content: str, secret_config: SecretConfig) -> str:
    """Bitwarden secret adapter.

    Retrieves secrets from Bitwarden vault using the `bw` CLI.

    Configuration:
        - Set BW_SESSION environment variable, OR
        - Set password_env to unlock the vault from an environment variable, OR
        - With neither, prompt for the master password once and unlock the
          vault (disabled by ``fujin deploy --no-input``)
        - Optional folders: lookup order for folder-scoped resolution
        - Optional ``cache_session = true``: after an interactive unlock, keep
          the session in the user's runtime dir so later deploys (in any tab)
          reuse it until Bitwarden invalidates it or the user logs out

    Example fujin.toml:
        [secrets]
        adapter = "bitwarden"

        [secrets.options]
        password_env = "BW_PASSWORD"  # Optional
        folders = ["fujin/myapp/prod", "fujin/shared"]  # Optional
        cache_session = true  # Optional

    Without ``folders`` every ``$REF`` is resolved by name across the whole
    vault (one ``bw get password`` per ref, as before). With ``folders``, each
    folder is listed once per deploy and refs are matched by exact item name
    in configured order (first folder wins). Only login items with a password
    are considered.

    Args:
        env_content: Raw environment file content
        secret_config: Secret configuration with adapter settings

    Returns:
        Resolved environment content with secrets replaced

    Raises:
        SecretResolutionError: If authentication fails or secret not found
    """
    # Parse the template: `$$` escapes are literals, `$REF` are secrets.
    # Ref placeholders keep their template position while being resolved.
    values, refs = split_env_template(env_content)

    # A literal-only template never contacts Bitwarden: no unlock, no sync.
    if not refs:
        return render_env(values)

    session, from_cache = _session(secret_config)

    # ``bw list``/``bw get`` read the local cache, so refresh it once before
    # any lookup; a folder or item created server-side is otherwise invisible.
    try:
        resolved = _resolve_with_session(refs, secret_config, session)
    except _SyncError as exc:
        if not from_cache:
            raise
        # A cached token is allowed to expire. Forget it so the next run does
        # not retry a dead token, and only ask for the password again when
        # Bitwarden actually rejected it. A network failure is re-raised as-is.
        session_cache.clear()
        if not exc.session_rejected:
            raise
        resolved = _resolve_after_reauthentication(refs, secret_config)
    except _SessionRejectedError:
        # ``bw sync`` can succeed while a later lookup still reports a locked
        # or rejected vault (e.g. ``bw list folders`` returning "Vault is
        # locked."). Recover from the cached-session path the same way, but
        # never replace an explicit ``BW_SESSION``.
        if not from_cache:
            raise
        session_cache.clear()
        resolved = _resolve_after_reauthentication(refs, secret_config)

    values.update(resolved)

    return render_env(values)


def _resolve_with_session(
    refs: dict[str, str], secret_config: SecretConfig, session: str
) -> dict[str, str]:
    """Sync once, then resolve all refs with *session*."""
    _sync(session)
    folders = _folders_option(secret_config)
    if folders is None:
        return _resolve_global(refs, session)
    return _resolve_folders(refs, folders, session)


def _resolve_after_reauthentication(
    refs: dict[str, str], secret_config: SecretConfig
) -> dict[str, str]:
    """Authenticate again after a rejected cached session and retry once."""
    session = _reauthenticate_after_rejected_cache(secret_config)
    try:
        return _resolve_with_session(refs, secret_config, session)
    except _SyncError as exc:
        if exc.session_rejected:
            session_cache.clear()
        raise
    except _SessionRejectedError:
        # The freshly unlocked session was rejected too: do not leave it in
        # the cache for the next deploy to trip over.
        session_cache.clear()
        raise


def _reauthenticate_after_rejected_cache(secret_config: SecretConfig) -> str:
    """Obtain a new session after a cached one was rejected/locked."""
    password_env = secret_config.options.get("password_env")
    if not prompts_allowed() and not (password_env and os.environ.get(password_env)):
        if password_env:
            raise SecretResolutionError(
                "The cached Bitwarden session is no longer valid and prompting "
                f"is disabled (--no-input): set the '{password_env}' environment "
                "variable (options.password_env) or the BW_SESSION environment "
                "variable",
                adapter="bitwarden",
            )
        raise SecretResolutionError(
            "The cached Bitwarden session is no longer valid and prompting "
            "is disabled (--no-input): set the BW_SESSION environment "
            "variable or options.password_env",
            adapter="bitwarden",
        )
    return _authenticate(secret_config)


def _session(secret_config: SecretConfig) -> tuple[str, bool]:
    """Return a Bitwarden session token and whether it came from the cache.

    ``BW_SESSION`` wins, then a session from an earlier interactive unlock in
    this process, then the cached session (when ``options.cache_session`` is
    enabled), then ``options.password_env``. Without any of those (or when the
    configured ``password_env`` variable is unset) the master password is
    asked for once, unless prompting is disabled (e.g. ``fujin deploy
    --no-input``).
    """
    session = os.getenv("BW_SESSION") or _interactive_session
    if session:
        return session, False

    if session_cache.enabled(secret_config):
        cached = session_cache.load()
        if cached:
            return cached, True

    return _authenticate(secret_config), False


def _authenticate(secret_config: SecretConfig) -> str:
    """Unlock with ``password_env`` when available, otherwise prompt."""
    password_env = secret_config.options.get("password_env")
    if password_env and os.environ.get(password_env):
        return _signin(password_env)

    if not prompts_allowed():
        if password_env:
            raise SecretResolutionError(
                f"Environment variable '{password_env}' (options.password_env) "
                "is not set and prompting is disabled (--no-input): set it or "
                "the BW_SESSION environment variable",
                adapter="bitwarden",
            )
        raise SecretResolutionError(
            "Bitwarden credentials are required but prompting is disabled "
            "(--no-input): set the BW_SESSION environment variable or "
            "options.password_env",
            adapter="bitwarden",
        )
    return _unlock_and_remember(secret_config)


def _unlock_and_remember(secret_config: SecretConfig) -> str:
    """Prompt for the master password, unlock, and cache the session if opted in."""
    session = _unlock_interactively()
    if session_cache.enabled(secret_config):
        session_cache.save(session)
    return session


def _unlock_interactively() -> str:
    """Prompt once for the master password and unlock the vault."""
    global _interactive_session
    # The deploy prints progress around this prompt, so say what is being
    # asked and why. The terminating newline matters too: `getpass` echoes
    # nothing, and without it the next output (the build) runs into the
    # prompt on the same line, making the prompt easy to miss.
    with credential_prompt():
        print(
            "\nBitwarden is locked. Enter the master password to unlock the "
            "vault for this deploy (input is hidden):",
            file=sys.stderr,
        )
        try:
            password = getpass.getpass("Bitwarden master password: ")
        except (EOFError, KeyboardInterrupt) as e:
            raise SecretResolutionError(
                "Bitwarden master password prompt was cancelled", adapter="bitwarden"
            ) from e
        print(file=sys.stderr)
    if not password:
        raise SecretResolutionError(
            "Bitwarden master password cannot be empty", adapter="bitwarden"
        )
    _interactive_session = _signin("BW_PASSWORD", extra_env={"BW_PASSWORD": password})
    return _interactive_session


def _folders_option(secret_config: SecretConfig) -> list[str] | None:
    """Return the configured folder lookup order, or ``None`` when unset.

    A single string is accepted as a one-element order. An empty list is
    rejected at config load; this guard keeps the adapter fail-closed for
    unvalidated configs too.
    """
    raw = secret_config.options.get("folders")
    if raw is None:
        return None
    folders = [raw] if isinstance(raw, str) else list(raw)
    if not folders:
        raise SecretResolutionError(
            "options.folders is empty; list at least one Bitwarden folder "
            "or remove the option for global name lookup",
            adapter="bitwarden",
        )
    return folders


def _resolve_global(refs: dict[str, str], session: str) -> dict[str, str]:
    """Resolve every ref by item name across the whole vault.

    One ``bw get password`` per ref, run concurrently. This is the legacy
    path, unchanged for configurations without ``folders``.
    """
    progress("Reading secrets from the vault...")
    resolved_secrets = {}
    with ThreadPoolExecutor() as executor:
        future_to_key = {
            executor.submit(_read_secret, ref, session): key
            for key, ref in refs.items()
        }

        for future in as_completed(future_to_key):
            key = future_to_key[future]
            try:
                resolved_secrets[key] = future.result()
            except _SessionRejectedError as e:
                raise _SessionRejectedError(
                    f"Failed to retrieve secret for {key}", key=key
                ) from e
            except Exception as e:
                raise SecretResolutionError(
                    f"Failed to retrieve secret for {key}: {e}",
                    adapter="bitwarden",
                    key=key,
                ) from e

    return resolved_secrets


def _resolve_folders(
    refs: dict[str, str], folders: list[str], session: str
) -> dict[str, str]:
    """Resolve refs from folder item maps.

    Every configured folder is listed exactly once per invocation. Refs are
    matched by exact item name against the folders in configured order, so
    the first folder that contains the name wins. A ref containing a slash
    (``fujin/shared/postgres``) names its folder explicitly instead.
    """
    loader = _FolderLoader(session)
    # Eager: one API call per configured folder, regardless of ref count.
    progress("Reading secrets from the vault...")
    for configured in folders:
        loader.items(configured)

    resolved: dict[str, str] = {}
    for key, ref in refs.items():
        folder, name = _split_ref(ref)
        if folder is not None:
            if not loader.has_folder(folder):
                raise _missing_secret(key, ref, [folder])
            items = loader.items(folder)
            if name not in items:
                raise _missing_secret(key, ref, [folder])
            resolved[key] = items[name]
            continue

        for candidate in folders:
            items = loader.items(candidate)
            if name in items:
                resolved[key] = items[name]
                break
        else:
            raise _missing_secret(key, ref, folders)

    return resolved


def _split_ref(ref: str) -> tuple[str | None, str]:
    """Split a folder-prefixed ref into ``(folder, item_name)``.

    ``fujin/shared/postgres`` -> ``("fujin/shared", "postgres")``. A ref
    without a usable folder prefix is returned as ``(None, ref)``.
    """
    folder, separator, name = ref.rpartition("/")
    if not separator or not folder or not name:
        return None, ref
    return folder, name


def _missing_secret(key: str, ref: str, folders: list[str]) -> SecretResolutionError:
    """Value-free failure naming the ref/key and the folders that were tried."""
    tried = ", ".join(f"'{folder}'" for folder in folders)
    return SecretResolutionError(
        f"Secret for {key} (ref '{ref}') was not found in Bitwarden folder(s): {tried}",
        adapter="bitwarden",
        key=key,
    )


class _FolderLoader:
    """Caches folder ids and item maps for the duration of one resolution.

    The vault folder index is fetched at most once; each folder's items are
    fetched at most once. Item maps hold only login passwords, keyed by exact
    item name (the first item with a given name in a folder wins).
    """

    def __init__(self, session: str):
        self._session = session
        self._folder_ids: dict[str, str] | None = None
        self._items: dict[str, dict[str, str]] = {}

    def _load_folder_ids(self) -> dict[str, str]:
        if self._folder_ids is None:
            raw = _run_bw(
                ["list", "folders", "--raw"], self._session, "list Bitwarden folders"
            )
            listing = _parse_json(raw, "Bitwarden folder list")
            folder_ids: dict[str, str] = {}
            for entry in listing:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name")
                folder_id = entry.get("id")
                if isinstance(name, str) and isinstance(folder_id, str):
                    if name in folder_ids:
                        # Name-based lookup would silently pick one of the
                        # two folders; fail closed instead. Folder names are
                        # not secret values, ids/items stay out of the error.
                        raise SecretResolutionError(
                            f"Bitwarden folder name '{name}' is duplicated; "
                            "folder-scoped resolution by name is ambiguous",
                            adapter="bitwarden",
                        )
                    folder_ids[name] = folder_id
            self._folder_ids = folder_ids
        return self._folder_ids

    def has_folder(self, folder: str) -> bool:
        return folder in self._load_folder_ids()

    def _id_for(self, folder: str) -> str:
        folder_id = self._load_folder_ids().get(folder)
        if folder_id is None:
            raise SecretResolutionError(
                f"Bitwarden folder '{folder}' was not found",
                adapter="bitwarden",
            )
        return folder_id

    def items(self, folder: str) -> dict[str, str]:
        cached = self._items.get(folder)
        if cached is not None:
            return cached

        folder_id = self._id_for(folder)
        raw = _run_bw(
            ["list", "items", "--folderid", folder_id, "--raw"],
            self._session,
            f"list items in Bitwarden folder '{folder}'",
        )
        data = _parse_json(raw, f"Bitwarden items in folder '{folder}'")

        items: dict[str, str] = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            # Only login-password items resolve; notes/cards/identities are
            # skipped rather than failing the deploy.
            login = item.get("login")
            if not isinstance(login, dict):
                continue
            name = item.get("name")
            password = login.get("password")
            if isinstance(name, str) and isinstance(password, str):
                items.setdefault(name, password)

        self._items[folder] = items
        return items


#: ``bw`` diagnostics that mean the session token itself was rejected or the
#: vault is locked, as opposed to a network/server failure or a missing item.
#: The CLI output is never echoed in errors.
_SESSION_REJECTION_MARKERS = (
    "session",
    "unauthorized",
    "not logged in",
    "login required",
    "vault is locked",
    "401",
)


class _SessionRejectedError(SecretResolutionError):
    """A ``bw`` lookup rejected the session or reported a locked vault."""

    def __init__(self, message: str, *, key: str | None = None):
        super().__init__(message, adapter="bitwarden", key=key)


class _SyncError(SecretResolutionError):
    """``bw sync`` failed; ``session_rejected`` records whether the token died."""

    def __init__(self, session_rejected: bool):
        super().__init__("Bitwarden vault sync failed", adapter="bitwarden")
        self.session_rejected = session_rejected


def _session_rejected(stderr: str) -> bool:
    lowered = stderr.lower()
    return any(marker in lowered for marker in _SESSION_REJECTION_MARKERS)


def _sync(session: str) -> None:
    """Refresh the local vault cache before the first lookup.

    Called once per adapter invocation: ``bw list``/``bw get`` read the local
    cache, so a folder or item created server-side stays invisible until a
    sync. Failures are reported without echoing CLI output and never fall
    back to the possibly stale cache.
    """
    progress("Syncing the Bitwarden vault...")
    result = subprocess.run(
        ["bw", "sync", "--session", session, "--nointeraction"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise _SyncError(_session_rejected(result.stderr))


def _run_bw(args: list[str], session: str, action: str) -> str:
    """Run one ``bw`` command and return stdout.

    Failures are reported without echoing CLI output: it can contain vault
    data, and the adapter must keep errors value-free.
    """
    result = subprocess.run(
        ["bw", *args, "--session", session, "--nointeraction"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        if _session_rejected(result.stderr):
            raise _SessionRejectedError(f"Failed to {action}")
        raise SecretResolutionError(f"Failed to {action}", adapter="bitwarden")
    return result.stdout


def _parse_json(raw: str, what: str) -> list:
    """Parse a ``bw --raw`` JSON array, value-free on malformed output."""
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise SecretResolutionError(
            f"Unexpected response while reading {what}",
            adapter="bitwarden",
        ) from e
    if not isinstance(data, list):
        raise SecretResolutionError(
            f"Unexpected response while reading {what}",
            adapter="bitwarden",
        )
    return data


def _read_secret(name: str, session: str) -> str:
    """Read a single secret from Bitwarden.

    Args:
        name: Secret name/identifier
        session: Bitwarden session token

    Returns:
        Secret value

    Raises:
        SecretResolutionError: If secret not found
    """
    result = subprocess.run(
        [
            "bw",
            "get",
            "password",
            name,
            "--raw",
            "--session",
            session,
            "--nointeraction",
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        if _session_rejected(result.stderr):
            raise _SessionRejectedError(
                f"Failed to retrieve secret for {name}", key=name
            )
        raise SecretResolutionError(
            f"Password not found for {name}", adapter="bitwarden", key=name
        )

    return result.stdout.strip()


def _signin(password_env: str, extra_env: Mapping[str, str] | None = None) -> str:
    """Unlock Bitwarden vault and return session token.

    Args:
        password_env: Name of environment variable containing vault password
        extra_env: Additional child-process environment variables (used to
            hand an interactively prompted password to ``bw`` without
            touching the parent process environment)

    Returns:
        Bitwarden session token

    Raises:
        SecretResolutionError: If authentication fails
    """
    progress("Unlocking the Bitwarden vault...")
    unlock_result = subprocess.run(
        [
            "bw",
            "unlock",
            "--nointeraction",
            "--passwordenv",
            password_env,
            "--raw",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, **extra_env} if extra_env is not None else None,
    )

    if unlock_result.returncode != 0:
        raise SecretResolutionError("Bitwarden unlock failed", adapter="bitwarden")

    return unlock_result.stdout.strip()
