from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import keyring  # noqa: E402
import keyring.errors  # noqa: E402
from keyring.backend import KeyringBackend  # noqa: E402

from imbalance.calendar import SessionRules  # noqa: E402
from imbalance.config import AppConfig, SessionConfig  # noqa: E402

DAY = date(2026, 11, 18)  # a Wednesday


class MemoryKeyring(KeyringBackend):
    """An in-memory credential store standing in for Windows Credential Manager."""

    priority = 1

    def __init__(self):
        super().__init__()
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.data.get((service, username))

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def delete_password(self, service, username):
        if (service, username) not in self.data:
            raise keyring.errors.PasswordDeleteError("not found")
        del self.data[(service, username)]


@pytest.fixture(autouse=True)
def credential_store():
    """Every test gets an empty in-memory credential store, so the suite never
    reads or writes the real one on the machine running it."""
    previous = keyring.get_keyring()
    store = MemoryKeyring()
    keyring.set_keyring(store)
    yield store
    keyring.set_keyring(previous)


@pytest.fixture
def day() -> date:
    return DAY


@pytest.fixture
def cfg() -> AppConfig:
    return AppConfig.from_dict({})


@pytest.fixture
def session() -> SessionRules:
    return SessionRules(SessionConfig())
