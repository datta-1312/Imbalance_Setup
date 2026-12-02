"""Credentials: environment variables (including ``.env``) or the operating
system's credential store — Windows Credential Manager, macOS Keychain, or
Secret Service on Linux — through the ``keyring`` library.

Each credential is stored as its own entry named ``imbalance-screener:<NAME>``
(for example ``imbalance-screener:ANGEL_PIN``). A value set in the environment
or ``.env`` wins over the stored one. Values are never printed or logged.
"""

from __future__ import annotations

import base64
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from .config import AppConfig

log = logging.getLogger(__name__)

SERVICE = "imbalance-screener"
DOTENV_KEYS: set[str] = set()       # names the CLI loaded from .env (for `credentials status`)


@dataclass(frozen=True)
class CredentialSpec:
    name: str          # environment-variable name, also the store entry name
    label: str
    hidden: bool       # never echoed while typing
    required: bool
    note: str = ""
    check: Callable[[str], str | None] | None = None    # returns why a value is unusable, or None


def _keyring():
    try:
        import keyring

        return keyring
    except Exception:  # pragma: no cover - keyring is a declared dependency
        return None


def totp_secret_problem(value: str) -> str | None:
    """Why ``value`` can't be a TOTP secret key, or None if it looks like one.
    The secret key is the base32 code shown next to the QR code when TOTP is
    enabled (letters A-Z and digits 2-7), not a 6-digit code from the app."""
    s = re.sub(r"[\s=]+", "", value).upper()
    if s.isdigit():
        return "that looks like a code from your authenticator app, not the secret key"
    try:
        base64.b32decode(s + "=" * (-len(s) % 8))
    except ValueError:          # binascii.Error
        return "that is not a TOTP secret key, which has only letters A-Z and digits 2-7"
    if len(s) < 16:
        return "that is too short for a TOTP secret key"
    return None


def keyring_installed() -> bool:
    return _keyring() is not None


def service_for(name: str) -> str:
    return f"{SERVICE}:{name}"


def store_available() -> bool:
    kr = _keyring()
    if kr is None:
        return False
    try:
        backend = kr.get_keyring()
    except Exception:
        return False
    # keyring falls back to a "fail" (or "null") backend when the system has no store
    return not type(backend).__module__.endswith((".fail", ".null"))


def store_name() -> str:
    """A human name for the credential store in use."""
    kr = _keyring()
    if kr is None or not store_available():
        return "none available"
    backend = kr.get_keyring()
    cls = type(backend).__name__
    if cls == "WinVaultKeyring":
        return "Windows Credential Manager"
    if type(backend).__module__.endswith(".macOS"):
        return "macOS Keychain"
    return str(getattr(backend, "name", cls))


def stored_credential(name: str) -> str | None:
    kr = _keyring()
    if kr is None or not store_available():
        return None
    try:
        return kr.get_password(service_for(name), name)
    except Exception as exc:
        log.debug("credential store lookup for %s failed: %s", name, type(exc).__name__)
        return None


def get_credential(name: str | None) -> str:
    """Environment (or .env) first, then the credential store; "" if neither."""
    if not name:
        return ""
    value = os.environ.get(name)
    if value:
        return value
    return stored_credential(name) or ""


def store_credential(name: str, value: str) -> None:
    kr = _keyring()
    if kr is None or not store_available():
        raise RuntimeError("no secure credential store is available on this system")
    if stored_credential(name) == value:
        return
    # Overwriting in place makes keyring's Windows backend keep the old value as a
    # second entry ("NAME@service"); removing the entry first leaves only the new one.
    delete_credential(name)
    kr.set_password(service_for(name), name, value)


def delete_credential(name: str) -> bool:
    kr = _keyring()
    if kr is None or not store_available():
        return False
    try:
        kr.delete_password(service_for(name), name)
        return True
    except Exception:
        return False


def credential_source(name: str) -> str:
    if os.environ.get(name):
        return ".env file" if name in DOTENV_KEYS else "environment variable"
    if stored_credential(name):
        return store_name()
    return "missing"


GROUP_TITLES = {"angel": "Angel One", "kite": "Zerodha Kite", "telegram": "Telegram alerts",
                "api": "Dashboard API"}


def credential_groups(cfg: AppConfig) -> dict[str, list[CredentialSpec]]:
    a, k, t = cfg.broker.angel, cfg.broker.kite, cfg.alerts.telegram
    groups = {
        "angel": [
            CredentialSpec(a.api_key_env, "Angel One API key", hidden=True, required=True),
            CredentialSpec(a.client_code_env, "Angel One client ID", hidden=False, required=True),
            CredentialSpec(a.pin_env, "Angel One PIN", hidden=True, required=True),
            CredentialSpec(a.totp_secret_env, "TOTP secret key (optional)", hidden=True, required=False,
                           note="The TOTP secret key is the long code of letters and digits shown next to the "
                                "QR code when you enabled TOTP, not the 6-digit code. Storing it lets this PC "
                                "log in without your phone; press Enter to skip it and keep typing the 6-digit "
                                "code each morning.",
                           check=totp_secret_problem),
        ],
        "kite": [
            CredentialSpec(k.api_key_env, "Kite API key", hidden=True, required=True),
            CredentialSpec(k.api_secret_env, "Kite API secret", hidden=True, required=True),
        ],
        "telegram": [
            CredentialSpec(t.bot_token_env, "Telegram bot token", hidden=True, required=True),
            CredentialSpec(t.chat_id_env, "Telegram chat ID", hidden=False, required=True),
        ],
    }
    if cfg.api.auth_token_env:
        groups["api"] = [CredentialSpec(cfg.api.auth_token_env, "Dashboard API token", hidden=True,
                                        required=True)]
    return groups


def _dotenv_entry(line: str) -> tuple[str, str] | None:
    """(name, raw value) of a KEY=VALUE line in a .env file; None for anything else."""
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    if s.startswith("export "):
        s = s[7:].strip()
    key, sep, val = s.partition("=")
    if not sep or not key.strip():
        return None
    val = val.strip()
    return key.strip(), "" if val in ('""', "''") else val


def dotenv_names_with_values(path: str | Path, names: Iterable[str]) -> list[str]:
    """Which of ``names`` have a non-empty value in the .env file."""
    p = Path(path)
    if not p.is_file():
        return []
    wanted = set(names)
    found: list[str] = []
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        entry = _dotenv_entry(line)
        if entry and entry[1] and entry[0] in wanted and entry[0] not in found:
            found.append(entry[0])
    return found


def clear_from_dotenv(path: str | Path, names: Iterable[str]) -> list[str]:
    """Blank the values of ``names`` in a .env file, keeping every line (and the
    file itself, so its permissions stay as they are). Returns the names cleared."""
    p = Path(path)
    if not p.is_file():
        return []
    wanted = set(names)
    cleared: list[str] = []
    out: list[str] = []
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        entry = _dotenv_entry(line)
        if entry and entry[1] and entry[0] in wanted:
            out.append(f"{entry[0]}=")
            if entry[0] not in cleared:
                cleared.append(entry[0])
        else:
            out.append(line)
    if cleared:
        with p.open("w", encoding="utf-8") as fh:      # in place: keeps the file's ACL/permissions
            fh.write("\n".join(out) + "\n")
    return cleared
