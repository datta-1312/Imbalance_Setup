"""Follow-up of screened setups over the next trading days: records come from
real engine event logs, outcomes from a candle store and the broker's history."""

from __future__ import annotations

import asyncio
import csv
import json
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from helpers import DAY, EQ_TOKEN, eq, processor, pullback, run, script, surge1
from imbalance.api import AppState, create_app
from imbalance.calendar import TradingCalendar
from imbalance.cli import main
from imbalance.config import AppConfig, ConfigManager
from imbalance.followup import (FollowupStore, day_summary, format_report, outcome, records_from_events,
                                summarize, update_followup, write_csv)
from imbalance.models import Candle
from imbalance.storage.candles import SQLiteCandleStore
from imbalance.storage.eventlog import EventLogWriter
from imbalance.timeutil import at, fmt_minute, parse_hhmm

CAL = TradingCalendar()                     # weekends only
D1, D2, D3 = date(2026, 11, 19), date(2026, 11, 20), date(2026, 11, 23)     # DAY is Wednesday 18 Nov


def entry_events():
    """Scenario 8: S1 10:21, pullback, S2 entry at 100.70 (stop 100.33, T1 101.26, T2 101.81)."""
    s = pullback(surge1(script()))
    s.candle("10:28", 100.42, 100.72, 100.40, 100.70, 3.5, buy_share=0.7)
    return run(processor([eq()], b_overrides={628: 0.875}), s, end="15:45", finish=True)


def floor_broken_events():
    """Scenario 7: S1 10:21 (close 100.60, low 99.95), pullback, floor broken at 10:24."""
    s = pullback(surge1(script()), candles=[(100.60, 100.62, 100.50, 100.52), (100.52, 100.55, 100.45, 100.47)])
    s.candle("10:24", 100.47, 100.48, 99.85, 99.90, 1.0, buy_share=0.4)
    return run(processor([eq()]), s, end="10:25:05")


def write_day(store, d: date, price: float, bars: dict[str, tuple] | None = None, until: str = "15:29",
              token: int = EQ_TOKEN) -> None:
    """Flat 1-minute candles at ``price`` from 09:15; ``bars`` overrides minutes with (O, H, L, C)."""
    cs = []
    for m in range(parse_hhmm("09:15"), parse_hhmm(until) + 1):
        hhmm = fmt_minute(m)
        o, h, lo, c = (bars or {}).get(hhmm, (price, price, price, price))
        cs.append(Candle(token=token, start=at(d, hhmm), open=o, high=h, low=lo, close=c))
    store.write(cs, {token: "ABC"})


@pytest.fixture
def env(tmp_path):
    cfg = AppConfig.from_dict({"followup": {"days": 3, "db_path": str(tmp_path / "followup.sqlite")},
                               "storage": {"event_log_dir": str(tmp_path / "events"),
                                           "data_dir": str(tmp_path / "data"),
                                           "sqlite_path": str(tmp_path / "candles.sqlite")}})
    store = SQLiteCandleStore(tmp_path / "candles.sqlite")
    fs = FollowupStore(cfg.followup.db_path)
    yield cfg, store, fs, tmp_path
    store.close()
    fs.close()


def log_events(cfg: AppConfig, events) -> None:
    w = EventLogWriter(cfg.storage.event_log_dir, DAY)
    w.write(events)
    w.close()


async def update(cfg, fs, store, when: datetime, rest=None):
    return await update_followup(cfg, fs, store, rest, now=at(when.date(), when.strftime("%H:%M")), calendar=CAL)


def entry_days(store, skip: date | None = None) -> None:
    """D0: T1 (101.26) touched at 11:00, close 101.00. D1: T2 (101.81) touched at 10:00, close 101.50.
    D2: dips to 100.50 (stop 100.33 not touched), close 101.20. D3: flat 101.00."""
    days = {DAY: (100.80, {"11:00": (100.80, 101.30, 100.78, 101.00), "15:29": (101.0, 101.0, 101.0, 101.0)}),
            D1: (101.50, {"10:00": (101.50, 101.90, 101.45, 101.60)}),
            D2: (101.20, {"12:00": (101.20, 101.20, 100.50, 101.10)}),
            D3: (101.00, None)}
    for d, (price, bars) in days.items():
        if d != skip:
            write_day(store, d, price, bars)


# --------------------------------------------------------------------------- records
def test_records_from_real_engine_events():
    [rec] = records_from_events([e.to_record() for e in entry_events()])
    assert (rec["stage"], rec["end_state"], rec["direction"], rec["kind"]) == ("ENTRY", "COMPLETED", 1, "EQ")
    assert rec["ref"] == {"price": 100.70, "ts": rec["entry_ts"], "basis": "entry", "stop": 100.33,
                          "t1": 101.26, "t2": 101.81, "R": pytest.approx(0.37)}
    assert rec["features"]["s1_rvol"] == pytest.approx(8.0, rel=0.01) and rec["features"]["pullback_candles"] == 6
    assert rec["trade"]["exit_reason"] and rec["time"] == "10:21" and rec["entry_time"] == "10:28"

    [pb] = records_from_events([e.to_record() for e in floor_broken_events()], t1_r=1.5, t2_r=3.0)
    assert (pb["stage"], pb["end_state"], pb["end_reason"]) == ("PULLBACK", "INVALIDATED", "floor_broken")
    # no entry: measured from the Surge 1 close, stop at the Surge 1 low, targets at the plan's R multiples
    assert pb["ref"]["basis"] == "s1_close" and pb["ref"]["price"] == 100.60 and pb["ref"]["stop"] == 99.95
    assert pb["ref"]["t1"] == pytest.approx(100.60 + 1.5 * 0.65) and pb["ref"]["t2"] == pytest.approx(100.60 + 3 * 0.65)


# --------------------------------------------------------------------------- outcomes
async def test_entry_setup_followed_over_the_next_days(env):
    cfg, store, fs, _ = env
    log_events(cfg, entry_events())
    entry_days(store)
    # during the signal day nothing is measured yet
    stats = await update(cfg, fs, store, datetime(2026, 11, 18, 14, 0))
    assert stats["added"] == 1 and stats["measured"] == 0
    stats = await update(cfg, fs, store, datetime(2026, 11, 23, 16, 0))
    assert stats["measured"] == 1 and stats["tracking"] == 0
    [rec] = fs.records()
    o = rec["outcome"]
    assert rec["status"] == "complete" and [x["source"] for x in rec["days"]] == ["recorded"] * 4
    assert o["close_pct"] == pytest.approx([0.298, 0.794, 0.497, 0.298], abs=0.001)
    assert o["close_r"][1] == pytest.approx(0.8 / 0.37, abs=0.001)
    assert (o["result"], o["result_day"]) == ("T2", 1)          # T1 on D0, T2 on D1, stop never touched
    assert o["mfe_pct"] == pytest.approx(1.2 / 100.7 * 100, abs=0.001)
    assert o["mae_pct"] == pytest.approx(-0.2 / 100.7 * 100, abs=0.001)
    # D0 starts at the entry: earlier candles of the day do not count
    assert rec["days"][0]["bars"] == parse_hhmm("15:29") - parse_hhmm("10:29") + 1


class FakeBroker:
    def __init__(self, store_like):
        self.calls = []
        self.src = store_like

    async def historical(self, token, start, end, interval="minute", oi=False):
        self.calls.append((token, start.date()))
        return [{"ts": c.start, "open": c.open, "high": c.high, "low": c.low, "close": c.close, "volume": 0}
                for c in self.src.read(token, at(start.date(), "09:15"), at(start.date(), "15:30"))]


async def test_missing_day_waits_then_comes_from_the_broker(env, tmp_path):
    cfg, store, fs, _ = env
    log_events(cfg, entry_events())
    entry_days(store, skip=D2)                  # the screener did not run on D2
    stats = await update(cfg, fs, store, datetime(2026, 11, 23, 16, 0))
    [rec] = fs.records()
    assert len(rec["days"]) == 2 and rec["status"] == "tracking" and stats["waiting"] == 1
    other = SQLiteCandleStore(tmp_path / "broker.sqlite")
    write_day(other, D2, 101.20, {"12:00": (101.20, 101.20, 100.50, 101.10)})
    broker = FakeBroker(other)
    stats = await update(cfg, fs, store, datetime(2026, 11, 23, 16, 0), rest=broker)
    [rec] = fs.records()
    assert broker.calls == [(EQ_TOKEN, D2)] and stats["fetched"] == 1
    assert [x["source"] for x in rec["days"]] == ["recorded", "recorded", "broker", "recorded"]
    assert rec["status"] == "complete" and rec["outcome"]["close_pct"][2] == pytest.approx(0.497, abs=0.001)
    other.close()


async def test_partial_day_is_completed_from_the_broker(env, tmp_path):
    cfg, store, fs, _ = env
    log_events(cfg, entry_events())
    entry_days(store, skip=D1)
    write_day(store, D1, 101.50, until="13:00")             # the screener was stopped at 13:00
    other = SQLiteCandleStore(tmp_path / "broker.sqlite")
    write_day(other, D1, 101.50, {"14:00": (101.5, 101.5, 100.30, 100.40)})   # stop hit at 14:00
    await update(cfg, fs, store, datetime(2026, 11, 23, 16, 0), rest=FakeBroker(other))
    [rec] = fs.records()
    assert rec["days"][1]["source"] == "broker"
    assert (rec["outcome"]["result"], rec["outcome"]["result_day"]) == ("T1", 0)   # T1 on D0 came first
    assert rec["outcome"]["touch_day"] == {"stop": 1, "t1": 0, "t2": None}
    other.close()


async def test_future_followed_until_expiry_and_reimport_keeps_days(env):
    cfg, store, fs, tmp = env
    ref = tmp / "data" / "raw" / DAY.isoformat()
    ref.mkdir(parents=True)
    ref.joinpath("universe.json").write_text(json.dumps({"date": DAY.isoformat(), "instruments": [
        {"token": EQ_TOKEN, "kind": "FUT", "underlying": "ABC", "expiry": D1.isoformat()}]}), encoding="utf-8")
    log_events(cfg, entry_events())
    entry_days(store)
    await update(cfg, fs, store, datetime(2026, 11, 23, 16, 0))
    [rec] = fs.records()
    assert rec["kind"] == "FUT" and len(rec["days"]) == 2 and rec["status"] == "complete"
    assert rec["note"] == "contract expired on 2026-11-19"
    # a changed event log is imported again without losing what was measured, even with a
    # half-written last line from a screener that is still running
    with open(cfg.storage.event_log_dir + f"/{DAY.isoformat()}.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "system", "ts": 0, "setup_id": None}) + "\n" + '{"kind": "transi')
    stats = await update(cfg, fs, store, datetime(2026, 11, 24, 16, 0))
    [again] = fs.records()
    assert stats["added"] == 0 and again["days"] == rec["days"] and again["outcome"] == rec["outcome"]


def test_short_setup_and_stop_in_the_same_candle_as_a_target():
    ref = {"price": 100.0, "ts": 0.0, "basis": "s1_close", "stop": 101.0, "t1": 98.5, "t2": 97.0, "R": 1.0}
    day = day_summary([(60.0, 100.0, 100.2, 99.5, 99.6), (120.0, 99.6, 101.2, 98.4, 99.0)], ref, -1)
    assert day["touch"] == {"stop": 120.0, "t1": 120.0, "t2": None} and day["ambiguous"]
    rec = {"direction": -1, "ref": ref, "days": [{"d": 0, **day}]}
    o = outcome(rec)
    assert o["result"] == "STOP" and o["ambiguous"]               # both in one candle: stop counts first
    assert o["close_pct"] == [1.0] and o["mfe_pct"] == pytest.approx(1.6) and o["mae_pct"] == pytest.approx(-1.2)


# --------------------------------------------------------------------------- reports
def test_report_export_cli_and_api(env, tmp_path, capsys):
    cfg, store, fs, _ = env
    log_events(cfg, entry_events())
    other = floor_broken_events()
    for e in other:                                     # same stock and minute: give it its own setup id
        e.setup_id = e.setup_id and e.setup_id + "-B"
    log_events_day2 = EventLogWriter(cfg.storage.event_log_dir, D1)
    log_events_day2.write(other)
    log_events_day2.close()
    entry_days(store)
    asyncio.run(update(cfg, fs, store, datetime(2026, 11, 23, 16, 0)))
    recs = fs.records()
    assert {r["stage"] for r in recs} == {"ENTRY", "PULLBACK"}

    rows = summarize(recs, "stage", 3)
    assert [r["group"] for r in rows] == ["All", "Pullback", "Entry"]
    entry = rows[2]
    assert entry["results"]["T2"] == 1 and entry["days"][1]["win_pct"] == 100.0 and entry["days"][1]["n"] == 1
    text = format_report(recs, "stage", 3)
    assert "Entry" in text and "Pullback" in text and "D3 win" in text

    out = tmp_path / "followup.csv"
    assert write_csv(recs, out, 3) == 2
    with out.open(encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert {r["stage"] for r in rows} == {"Entry", "Pullback"} and rows[0]["d0_close_pct"] != ""

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(f"followup:\n  days: 3\n  db_path: {cfg.followup.db_path}\n", encoding="utf-8")
    assert main(["--config", str(cfg_file), "followup", "report", "--by", "grade"]) == 0
    assert "By grade" in capsys.readouterr().out

    client = TestClient(create_app(AppState(ConfigManager(cfg_file))))
    body = client.get("/api/followup?days=36500").json()
    assert body["enabled"] and body["horizon"] == 3 and len(body["records"]) == 2
    rec = next(r for r in body["records"] if r["stage"] == "ENTRY")
    assert rec["outcome"]["result"] == "T2" and rec["days"][0]["source"] == "recorded"


def test_report_without_records():
    assert "No screened setups" in format_report([], "stage", 5)


def test_cli_update_from_recorded_candles(env, tmp_path, capsys):
    cfg, store, fs, _ = env
    log_events(cfg, entry_events())
    entry_days(store)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(f"followup:\n  days: 3\n  import_days: 36500\n  db_path: {cfg.followup.db_path}\n"
                        f"storage:\n  event_log_dir: {cfg.storage.event_log_dir}\n  data_dir: {cfg.storage.data_dir}\n"
                        f"  sqlite_path: {cfg.storage.sqlite_path}\n", encoding="utf-8")
    assert main(["--config", str(cfg_file), "followup", "update", "--no-fetch"]) == 0
    assert "1 new setup, 1 measured, 0 broker requests; 0 still being followed" in capsys.readouterr().out
    [rec] = fs.records()
    assert rec["status"] == "complete" and rec["outcome"]["result"] == "T2"
