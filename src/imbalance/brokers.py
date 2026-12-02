"""Broker selection: every broker REST client offers the same small interface
(``missing_credentials``, ``load_session``, ``auto_login``, ``instrument_rows``,
``price_bands``, ``historical``, ``make_ticker``, ``login_path``)."""

from __future__ import annotations

from .config import AppConfig

BROKERS = ("kite", "angel")


def make_rest(cfg: AppConfig, name: str | None = None):
    name = (name or cfg.broker.adapter).lower()
    if name == "angel":
        from .adapters.angel import AngelRest

        return AngelRest(cfg.broker.angel)
    if name == "kite":
        from .adapters.kite import KiteRest

        return KiteRest(cfg.broker.kite)
    raise ValueError(f"live trading data needs broker kite or angel, not {name!r}")
