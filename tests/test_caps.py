"""Large / mid / small caps: NSE cap lists, NIFTY 500 cash-only stocks, cap-size
parameters, and the cap tag on events, alerts, the follow-up and the config API."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from helpers import by, eq, processor, run, script, surge1
from imbalance.alerts.formatting import format_alert
from imbalance.api import AppState, create_app
from imbalance.baseline import BaselineStore, build_baseline
from imbalance.calendar import TradingCalendar
from imbalance.config import AppConfig, ConfigManager, UniverseConfig
from imbalance.daily import prepare_live_day
from imbalance.followup import outcome, records_from_events, summarize
from imbalance.instruments import (Universe, build_universe, cap_counts, load_cap_lists, parse_index_list,
                                   parse_instrument_master)
from imbalance.models import Kind

MASTER = """instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange
1001,11,TATASTEEL,TATA STEEL,160.5,,0,0.01,1,EQ,NSE,NSE
2001,21,TATASTEEL26NOVFUT,TATASTEEL,161,2026-11-24,0,0.01,5500,FUT,NFO-FUT,NFO
1002,12,SAIL,STEEL AUTHORITY,120,,0,0.01,1,EQ,NSE,NSE
2011,31,SAIL26NOVFUT,SAIL,121,2026-11-24,0,0.01,4700,FUT,NFO-FUT,NFO
3001,41,NIFTY26NOVFUT,NIFTY,26000,2026-11-24,0,0.1,75,FUT,NFO-FUT,NFO
1101,61,SMALLCO,SMALL CO,50,,0,0.05,1,EQ,NSE,NSE
1102,62,MIDCO,MID CO,900,,0,0.05,1,EQ,NSE,NSE
1103,63,OTHERCO,OTHER CO,10,,0,0.05,1,EQ,NSE,NSE
"""
CAPS = {"TATASTEEL": "LARGE", "SAIL": "MID", "SMALLCO": "SMALL", "MIDCO": "MID", "GHOST": "SMALL"}
DAY = date(2026, 11, 2)


def index_csv(symbols) -> str:
    """NSE's index-constituent layout, with the byte-order mark NSE files start with."""
    return "﻿Company Name,Industry,Symbol,Series,ISIN Code\n" + "".join(
        f"{s} Ltd.,Metals,{s},EQ,INE{n:07d}\n" for n, s in enumerate(symbols))


# --------------------------------------------------------------------------- cap lists
def test_parse_index_list():
    assert parse_index_list(index_csv(["ABC", "M&M", "BAJAJ-AUTO"])) == ["ABC", "M&M", "BAJAJ-AUTO"]
    assert parse_index_list("<html>Access denied</html>") == [] and parse_index_list("") == []


def test_cap_lists_download_fallbacks_and_saved_copy(tmp_path, monkeypatch):
    large = [f"L{i}" for i in range(30)] + ["BOTH"]
    small = [f"S{i}" for i in range(30)] + ["BOTH"]
    pages: dict[str, object] = {"https://a/large.csv": httpx.ConnectError("down"),        # first URL fails
                                "https://b/large.csv": index_csv(large),
                                "https://a/mid.csv": "<html>blocked</html>",              # error page: ignored
                                "https://a/small.csv": index_csv(small)}

    def fake_get(url, **kw):
        page = pages.get(url)
        if isinstance(page, Exception):
            raise page
        return httpx.Response(200, text=page or "", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    saved = tmp_path / "caps.json"
    cfg = UniverseConfig(cap_lists={"LARGE": ["https://a/large.csv", "https://b/large.csv"],
                                    "MID": ["https://a/mid.csv"], "SMALL": ["https://a/small.csv"]},
                         cap_lists_file=str(saved))
    tags, src = load_cap_lists(cfg)
    assert src == "url" and tags["L0"] == "LARGE" and tags["S0"] == "SMALL" and "MID" not in tags.values()
    assert tags["BOTH"] == "LARGE"                       # in two lists: keeps the larger size
    assert set(json.loads(saved.read_text())) == {"saved", "LARGE", "SMALL"}

    pages["https://a/mid.csv"] = index_csv([f"M{i}" for i in range(30)])
    pages["https://a/small.csv"] = httpx.ConnectError("down")
    tags, src = load_cap_lists(cfg)                      # small caps come from the saved copy
    assert src == "url+file" and tags["M0"] == "MID" and tags["S0"] == "SMALL"

    monkeypatch.setattr(httpx, "get", lambda url, **kw: (_ for _ in ()).throw(httpx.ConnectError("offline")))
    tags, src = load_cap_lists(cfg)
    assert src == "file" and {tags["L0"], tags["M0"], tags["S0"]} == {"LARGE", "MID", "SMALL"}
    assert load_cap_lists(UniverseConfig(cap_lists_file=str(tmp_path / "none.json")), fetch=False) == ({}, "unavailable")


# --------------------------------------------------------------------------- universe
def test_universe_adds_nifty500_cash_stocks_with_cap_floors():
    rows = parse_instrument_master(MASTER)
    cfg = AppConfig.from_dict({})
    adtv = {1001: 300.0, 2001: 900.0, 1002: 80.0, 2011: 60.0, 1101: 15.0, 1102: 15.0}
    u = build_universe(rows, DAY, TradingCalendar(), set(), cfg.base_params(), cfg.universe, adtv_cr=adtv, caps=CAPS,
                       params_of=lambda i: cfg.params_for(i.underlying, i.kind.value, i.cap))
    # F&O stocks: both legs tagged
    assert u.instruments[1001].cap == u.instruments[2001].cap == "LARGE" and u.instruments[2011].cap == "MID"
    # NIFTY 500 stocks outside F&O: cash share only; stocks in no cap list are not added
    small, mid = u.instruments[1101], u.instruments[1102]
    assert (small.kind, small.cap, small.linked_token, mid.cap) == (Kind.EQ, "SMALL", None, "MID")
    assert u.underlyings["SMALLCO"] == {"EQ": 1101} and 1103 not in u.instruments
    # ₹15 cr a day clears the small-cap floor (₹10 cr) but not everyone else's (₹25 cr)
    assert small.scannable and not mid.scannable and mid.scan_block_reason == "adtv_below_floor"
    assert any("2 cash-only stocks added" in n for n in u.notes) and any("GHOST" in n for n in u.notes)
    assert cap_counts(u) == "large 1, mid 2, small 1, untagged 0"
    assert Universe.from_dict(u.to_dict()).instruments[1101].cap == "SMALL"

    only_small = build_universe(rows, DAY, TradingCalendar(), set(), cfg.base_params(),
                                UniverseConfig(cash_caps=["SMALL"]), caps=CAPS)
    assert 1101 in only_small.instruments and 1102 not in only_small.instruments
    fno_only = build_universe(rows, DAY, TradingCalendar(), set(), cfg.base_params(), UniverseConfig(cash_caps=[]),
                              caps=CAPS)
    assert 1101 not in fno_only.instruments and fno_only.instruments[1001].cap == "LARGE"     # still tagged


class FakeBroker:
    def __init__(self, rows):
        self.rows, self.history = rows, []

    async def instrument_rows(self, ref_dir, today):
        return self.rows

    async def historical(self, token, start, end, interval="minute", oi=False):
        self.history.append(token)
        return []

    async def price_bands(self, instruments):
        return {}


async def test_daily_start_adds_cap_stocks_and_builds_only_missing_baselines(tmp_path, monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda url, **kw: (_ for _ in ()).throw(httpx.ConnectError("offline")))
    (tmp_path / "caps.json").write_text(json.dumps({"LARGE": ["TATASTEEL"], "MID": ["SAIL", "MIDCO"],
                                                    "SMALL": ["SMALLCO"]}), encoding="utf-8")
    cfg = AppConfig.from_dict({"universe": {"ban_list_url": None, "ban_list_file": None,
                                            "cap_lists_file": str(tmp_path / "caps.json")},
                               "storage": {"data_dir": str(tmp_path / "data"),
                                           "baseline_dir": str(tmp_path / "baselines")}})
    # today's baselines were built before the update, without the new cash-only stocks
    store = BaselineStore(cfg.storage.baseline_dir)
    store.save(DAY, {t: build_baseline(t, [], range(555, 930), 2, 0.01, 14, asof=DAY) for t in (1001, 2001, 1002, 2011, 3001)})
    broker = FakeBroker(parse_instrument_master(MASTER))
    universe, baselines, _, _ = await prepare_live_day(cfg, DAY, broker)
    assert sorted(broker.history) == [1101, 1102]        # only the new stocks' history was fetched
    assert universe.instruments[1101].cap == "SMALL" and {1101, 1102} <= set(baselines)
    assert any(n.startswith("cap lists source: file; large 1, mid 2, small 1") for n in universe.notes)
    assert set(store.load(DAY)) >= {1101, 1102}          # saved for the next restart


# --------------------------------------------------------------------------- parameters
def test_cap_parameters_precedence_and_validation(tmp_path):
    cfg = AppConfig.from_dict({})
    floors = lambda p: (p.surge_turnover_floor_cr, p.s2_floor_cr, p.adtv_floor_cr)  # noqa: E731
    assert floors(cfg.params_for("X", "EQ", "SMALL")) == (1.0, 0.75, 10.0)
    assert floors(cfg.params_for("X", "EQ", "MID")) == floors(cfg.params_for("X", "EQ")) == (4.0, 3.0, 25.0)
    # preset first, then cap size, then the symbol itself
    cfg = AppConfig.from_dict({"presets": {"busy": {"surge_turnover_floor_cr": 3.0}}, "active_preset": "busy",
                               "symbol_overrides": {"SMALLCO": {"adtv_floor_cr": 8.0}}})
    assert cfg.params_for("X", "EQ").surge_turnover_floor_cr == 3.0
    assert floors(cfg.params_for("SMALLCO", "EQ", "SMALL")) == (1.0, 0.75, 8.0)
    with pytest.raises(ValueError, match="unknown cap sizes"):
        AppConfig.from_dict({"cap_overrides": {"TINY": {"adtv_floor_cr": 1.0}}})
    with pytest.raises(ValueError, match="unknown parameters"):
        AppConfig.from_dict({"cap_overrides": {"MID": {"no_such_param": 1.0}}})
    # local.yaml adds mid-cap values on top of the small-cap ones from the main file
    (tmp_path / "config.yaml").write_text("cap_overrides:\n  SMALL:\n    adtv_floor_cr: 12.0\n", encoding="utf-8")
    (tmp_path / "local.yaml").write_text("cap_overrides:\n  MID:\n    surge_turnover_floor_cr: 2.5\n", encoding="utf-8")
    merged = ConfigManager(tmp_path / "config.yaml").config
    assert merged.params_for("X", "EQ", "SMALL").adtv_floor_cr == 12.0
    assert merged.params_for("X", "EQ", "MID").surge_turnover_floor_cr == 2.5


def small_cap_surge(cap):
    """S1 of ₹2 cr in one minute on a cash-only stock (RVOL 6.7, 10x the previous candles)."""
    s = surge1(script(turnover=0.2), turnover=2.0)
    proc = processor([eq(cap=cap)], b_overrides={621: 0.3})
    return run(proc, s, end="10:22:05"), proc


def test_small_cap_floors_events_alerts_and_grading():
    events, proc = small_cap_surge("SMALL")
    [s1] = by(events, to_state="SURGE_1")
    assert not by(small_cap_surge(None)[0], to_state="SURGE_1")     # ₹2 cr is below the ₹4 cr floor
    assert s1.cap == "SMALL" and s1.to_record()["cap"] == "SMALL"
    assert "cash_fut" not in s1.values["grade_detail"]["components"]  # no futures: not scored, not a zero
    assert "(small cap)" in format_alert(s1)
    row = proc.engine.setups[s1.setup_id].row()
    assert row["cap"] == "SMALL" and row["paired"] is False
    # the follow-up keeps the tag and groups by it
    [rec] = records_from_events([e.to_record() for e in events])
    rec["days"] = []
    rec["outcome"] = outcome(rec)
    assert rec["cap"] == "SMALL" and [r["group"] for r in summarize([rec], "cap", 3)] == ["All", "Small cap"]


# --------------------------------------------------------------------------- config API
def test_config_api_reads_and_writes_cap_values(tmp_path):
    (tmp_path / "config.yaml").write_text("followup:\n  enabled: false\n", encoding="utf-8")
    client = TestClient(create_app(AppState(ConfigManager(tmp_path / "config.yaml"))))
    body = client.get("/api/config").json()
    assert body["cap_params"]["SMALL"]["surge_turnover_floor_cr"] == 1.0
    assert body["cap_params"]["MID"]["surge_turnover_floor_cr"] == 4.0
    r = client.put("/api/config", json={"cap_overrides": {"MID": {"surge_turnover_floor_cr": 2.5}}})
    assert r.status_code == 200
    assert r.json()["cap_params"]["MID"]["surge_turnover_floor_cr"] == 2.5
    assert r.json()["cap_params"]["SMALL"]["surge_turnover_floor_cr"] == 1.0           # untouched
    assert "MID" in (tmp_path / "local.yaml").read_text(encoding="utf-8")
    assert client.put("/api/config", json={"cap_overrides": {"TINY": {}}}).status_code == 400
    assert client.put("/api/config", json={"cap_overrides": {"MID": {"nope": 1}}}).status_code == 400
