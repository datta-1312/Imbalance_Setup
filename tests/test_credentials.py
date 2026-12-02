"""Credentials in the OS credential store (Windows Credential Manager via keyring)."""

from __future__ import annotations

import json
import logging
import os

import httpx
import keyring
import keyring.errors
import pytest
from keyring.backend import KeyringBackend
from keyring.backends import fail

from imbalance import credentials as cr
from imbalance.adapters.angel import AngelRest, LoginRequired
from imbalance.cli import load_dotenv, main
from imbalance.config import AngelConfig

ANGEL = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Run from an empty folder (so the CLI never reads a real .env) and undo
    whatever the CLI loads into the environment or does to logging."""
    monkeypatch.chdir(tmp_path)
    for k in ANGEL:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cr, "DOTENV_KEYS", set())
    saved = dict(os.environ)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    for k in set(os.environ) - set(saved):
        del os.environ[k]
    os.environ.update(saved)
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.fixture
def store(credential_store):
    return credential_store


def test_lookup_order_env_then_store(store, monkeypatch):
    assert cr.get_credential("ANGEL_PIN") == ""
    cr.store_credential("ANGEL_PIN", "4321")
    assert store.data[("imbalance-screener:ANGEL_PIN", "ANGEL_PIN")] == "4321"   # one entry per credential
    assert cr.get_credential("ANGEL_PIN") == "4321"
    assert cr.credential_source("ANGEL_PIN") != "missing"
    monkeypatch.setenv("ANGEL_PIN", "9999")                     # the environment / .env wins
    assert cr.get_credential("ANGEL_PIN") == "9999"
    assert cr.credential_source("ANGEL_PIN") == "environment variable"
    monkeypatch.delenv("ANGEL_PIN")
    assert cr.delete_credential("ANGEL_PIN") and not cr.delete_credential("ANGEL_PIN")
    assert cr.get_credential("ANGEL_PIN") == ""


def test_angel_adapter_reads_the_store(store):
    for k, v in zip(ANGEL[:3], ("KEY", "A1234567", "1111")):
        cr.store_credential(k, v)
    rest = AngelRest(AngelConfig())
    assert (rest.api_key, rest.client_code, rest.pin, rest.totp_secret) == ("KEY", "A1234567", "1111", "")
    assert rest.missing_credentials() == []


def test_set_flow_moves_values_out_of_dotenv(store, tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("# Angel One\nANGEL_API_KEY=key-from-env\nANGEL_CLIENT_CODE=A1234567\nANGEL_PIN=1111\n"
                   "ANGEL_TOTP_SECRET=\nTELEGRAM_CHAT_ID=42\n", encoding="utf-8")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    hidden = iter(["", "2222", ""])     # API key: keep .env value; PIN: new value; TOTP secret: skip
    visible = iter(["", "y"])           # client ID: keep .env value; then confirm clearing .env
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(hidden))
    monkeypatch.setattr("builtins.input", lambda prompt="": next(visible))
    assert main(["credentials", "set", "--broker", "angel"]) == 0
    assert cr.stored_credential("ANGEL_API_KEY") == "key-from-env"
    assert cr.stored_credential("ANGEL_CLIENT_CODE") == "A1234567"
    assert cr.stored_credential("ANGEL_PIN") == "2222"
    assert cr.stored_credential("ANGEL_TOTP_SECRET") is None
    text = env.read_text(encoding="utf-8")
    assert "ANGEL_API_KEY=\n" in text and "ANGEL_CLIENT_CODE=\n" in text and "ANGEL_PIN=\n" in text
    assert "# Angel One" in text and "TELEGRAM_CHAT_ID=42" in text      # everything else untouched
    out = capsys.readouterr().out
    assert "key-from-env" not in out and "2222" not in out and "1111" not in out
    # a fresh start reads the credentials from the store, not from .env
    for k in ANGEL + ("TELEGRAM_CHAT_ID",):
        os.environ.pop(k, None)
    assert load_dotenv(env) == ["TELEGRAM_CHAT_ID"]
    rest = AngelRest(AngelConfig())
    assert (rest.api_key, rest.client_code, rest.pin) == ("key-from-env", "A1234567", "2222")


def test_status_and_delete_never_print_values(store, monkeypatch, capsys):
    cr.store_credential("ANGEL_PIN", "5555")
    assert main(["credentials", "status", "--broker", "angel"]) == 0
    out = capsys.readouterr().out
    assert "5555" not in out and "ANGEL_PIN" in out and "not set" in out
    assert main(["credentials", "delete", "--name", "ANGEL_PIN"]) == 0
    assert cr.stored_credential("ANGEL_PIN") is None


def test_without_a_store(capsys):
    keyring.set_keyring(fail.Keyring())         # the conftest fixture restores the store afterwards
    assert not cr.store_available() and cr.get_credential("ANGEL_PIN") == ""
    assert cr.credential_source("ANGEL_PIN") == "missing"
    assert main(["credentials", "set", "--broker", "angel"]) == 2
    assert "No secure credential store" in capsys.readouterr().err


def test_clear_from_dotenv_keeps_other_lines(tmp_path):
    env = tmp_path / ".env"
    env.write_text("﻿export ANGEL_PIN=1\n# ANGEL_PIN=commented\nOTHER=x\n", encoding="utf-8")
    assert cr.clear_from_dotenv(env, ["ANGEL_PIN"]) == ["ANGEL_PIN"]
    assert env.read_text(encoding="utf-8") == "ANGEL_PIN=\n# ANGEL_PIN=commented\nOTHER=x\n"
    assert cr.clear_from_dotenv(tmp_path / "missing", ["ANGEL_PIN"]) == []


def test_declining_keeps_dotenv_and_says_it_wins(store, tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("ANGEL_PIN=1111\n", encoding="utf-8")
    answers = iter(["", "n"])                       # PIN: keep the .env value; then keep .env as it is
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert main(["credentials", "set", "--name", "ANGEL_PIN"]) == 0
    assert cr.stored_credential("ANGEL_PIN") == "1111"
    assert env.read_text(encoding="utf-8") == "ANGEL_PIN=1111\n"
    assert "take precedence" in capsys.readouterr().out


def test_failed_save_leaves_dotenv_alone(store, tmp_path, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text("ANGEL_PIN=1111\n", encoding="utf-8")

    def refuse(service, username, password):
        raise keyring.errors.PasswordSetError("store locked")

    monkeypatch.setattr(store, "set_password", refuse)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "")
    assert main(["credentials", "set", "--name", "ANGEL_PIN"]) == 1
    assert env.read_text(encoding="utf-8") == "ANGEL_PIN=1111\n"
    err = capsys.readouterr().err
    assert "store locked" in err and "1111" not in err


def test_ctrl_c_and_targetless_delete(store, monkeypatch, capsys):
    def interrupt(prompt=""):
        raise KeyboardInterrupt

    monkeypatch.setattr("getpass.getpass", interrupt)
    assert main(["credentials", "set", "--broker", "angel"]) == 130
    cr.store_credential("ANGEL_PIN", "5555")
    assert main(["credentials", "delete"]) == 2                 # never wipes everything by default
    assert cr.stored_credential("ANGEL_PIN") == "5555"


def test_status_groups_and_optional(store, capsys):
    cr.store_credential("ANGEL_API_KEY", "k")
    assert main(["credentials", "status"]) == 0
    out = capsys.readouterr().out
    assert "Angel One:" in out and "Zerodha Kite:" in out and "Telegram alerts:" in out
    assert "not set (optional)" in out                          # the TOTP secret


def test_dotenv_names_with_values(tmp_path):
    env = tmp_path / ".env"
    env.write_text('A=1\nB=\nC=""\n# D=4\nexport E=5\nF\n', encoding="utf-8")
    assert cr.dotenv_names_with_values(env, "ABCDEF") == ["A", "E"]


def test_keyring_not_installed(monkeypatch, capsys):
    monkeypatch.setattr(cr, "_keyring", lambda: None)
    assert cr.get_credential("ANGEL_PIN") == "" and cr.store_name() == "none available"
    assert main(["credentials", "set", "--broker", "angel"]) == 2
    assert "pip install" in capsys.readouterr().err


class WindowsLikeKeyring(KeyringBackend):
    """Behaves like keyring's WinVaultKeyring: overwriting an entry first copies
    the old value to a second entry named "user@service"."""

    priority = 1

    def __init__(self):
        super().__init__()
        self.data: dict[str, tuple[str, str]] = {}       # target -> (user, value)

    def get_password(self, service, username):
        for target in (service, f"{username}@{service}"):
            if target in self.data and self.data[target][0] == username:
                return self.data[target][1]
        return None

    def set_password(self, service, username, password):
        if service in self.data:
            user, old = self.data[service]
            self.data[f"{user}@{service}"] = (user, old)
        self.data[service] = (username, password)

    def delete_password(self, service, username):
        targets = [t for t in (service, f"{username}@{service}") if self.data.get(t, ("",))[0] == username]
        if not targets:
            raise keyring.errors.PasswordDeleteError(service)
        for t in targets:
            del self.data[t]


def test_changing_a_value_leaves_no_old_copy():
    win = WindowsLikeKeyring()
    keyring.set_keyring(win)                    # the conftest fixture restores the store afterwards
    cr.store_credential("ANGEL_PIN", "1111")
    cr.store_credential("ANGEL_PIN", "2222")    # a new PIN
    cr.store_credential("ANGEL_PIN", "2222")    # unchanged: nothing written
    assert win.data == {"imbalance-screener:ANGEL_PIN": ("ANGEL_PIN", "2222")}
    assert cr.get_credential("ANGEL_PIN") == "2222"
    assert cr.delete_credential("ANGEL_PIN") and win.data == {}


# ------------------------------------------------- a wrong TOTP secret (e.g. the 6-digit code)
def test_totp_secret_problem():
    for wrong in ("123456", "654 321", "1234", "A1234567", "JBSWY3DP", "otpauth://totp/x?secret=JBSW"):
        assert cr.totp_secret_problem(wrong), wrong
    for right in ("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "gezd gnbv gy3t qojq", "JBSWY3DPEHPK3PXP===="):
        assert cr.totp_secret_problem(right) is None, right


def test_set_rejects_the_6_digit_code_as_the_secret(store, monkeypatch, capsys):
    answers = iter(["123456", "jbsw y3dp ehpk 3pxp"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert main(["credentials", "set", "--name", "ANGEL_TOTP_SECRET"]) == 0
    assert cr.stored_credential("ANGEL_TOTP_SECRET") == "jbsw y3dp ehpk 3pxp"
    out = capsys.readouterr().out
    assert "Not saved: that looks like a code from your authenticator app" in out and "123456" not in out


def test_set_removes_an_unusable_stored_secret(store, monkeypatch, capsys):
    cr.store_credential("ANGEL_TOTP_SECRET", "123456")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "")
    assert main(["credentials", "set", "--name", "ANGEL_TOTP_SECRET"]) == 0
    assert cr.stored_credential("ANGEL_TOTP_SECRET") is None
    out = capsys.readouterr().out
    assert "is not usable" in out and "Removed the unusable ANGEL_TOTP_SECRET" in out


def test_unusable_secret_in_dotenv_is_offered_for_clearing(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("ANGEL_TOTP_SECRET=123456\nANGEL_PIN=1111\n", encoding="utf-8")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "")
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert main(["credentials", "set", "--name", "ANGEL_TOTP_SECRET"]) == 0
    assert env.read_text(encoding="utf-8") == "ANGEL_TOTP_SECRET=\nANGEL_PIN=1111\n"


def test_status_flags_an_unusable_secret(store, capsys):
    cr.store_credential("ANGEL_TOTP_SECRET", "123456")
    assert main(["credentials", "status", "--broker", "angel"]) == 0
    out = capsys.readouterr().out
    assert "ignored" in out and "credentials set --name ANGEL_TOTP_SECRET" in out and "123456" not in out


async def test_adapter_ignores_an_unusable_secret(store, tmp_path, caplog):
    cr.store_credential("ANGEL_TOTP_SECRET", "123456")
    with caplog.at_level(logging.WARNING, logger="imbalance.adapters.angel"):
        rest = AngelRest(AngelConfig(session_file=str(tmp_path / "s.json")), api_key="k", client_code="c",
                         pin="p", transport=httpx.MockTransport(lambda req: httpx.Response(500)))
    assert rest.totp_secret == "" and "ignoring ANGEL_TOTP_SECRET" in caplog.text and "123456" not in caplog.text
    with pytest.raises(LoginRequired):              # asks for the code instead of "Non-base32 digit found"
        await rest.login()
    assert not await rest.auto_login()
    await rest.aclose()


def test_login_asks_for_the_code_when_the_saved_secret_is_unusable(store, tmp_path, monkeypatch, capsys):
    for k, v in (("ANGEL_API_KEY", "KEY"), ("ANGEL_CLIENT_CODE", "A1234567"), ("ANGEL_PIN", "1111"),
                 ("ANGEL_TOTP_SECRET", "123456")):          # the 6-digit code saved by mistake
        cr.store_credential(k, v)
    sent = []

    def handler(req):
        sent.append(json.loads(req.content)["totp"])
        return httpx.Response(200, json={"status": True, "data": {"jwtToken": "J", "refreshToken": "R",
                                                                  "feedToken": "F"}})

    monkeypatch.setattr("imbalance.brokers.make_rest", lambda cfg, name=None: AngelRest(
        AngelConfig(session_file=str(tmp_path / "s.json")), transport=httpx.MockTransport(handler)))
    monkeypatch.setattr("builtins.input", lambda prompt="": "654321")
    assert main(["login", "--broker", "angel"]) == 0
    assert sent == ["654321"]
    assert "ignoring ANGEL_TOTP_SECRET" in capsys.readouterr().err
