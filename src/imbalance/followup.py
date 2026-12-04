"""Follow-up of screened setups over the next trading days: how effective is
the screening?

Every setup the screener confirmed (Surge 1 onwards) becomes a follow-up
record, built from that day's event log. A record holds:

- the furthest stage the setup reached (Surge 1, pullback, armed, entry);
- its grade and direction;
- the values it was screened on (RVOL, turnover, OI reading, ...).

Its outcome is then followed over the signal day (D0) and the next
``followup.days`` trading days (D1..DN). The prices come from the 1-minute
candles the screener recorded, or, for days it did not record, from the
broker's historical candles.

Everything is measured in the setup's direction from a reference price:

- the reference is the entry price for setups that reached an entry, and the
  Surge 1 close otherwise;
- the stop is the trade plan's stop, or the far end of the Surge 1 candle (its
  low for a long);
- T1 and T2 sit at the plan's targets, or at ``t1_r``/``t2_r`` times that risk
  from the reference;
- when a stop and a target fall inside the same 1-minute candle, the stop is
  assumed to have been hit first.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import sqlite3
import statistics
import threading
import time
from collections import Counter
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any, Callable, Iterable

from .calendar import TradingCalendar
from .config import AppConfig
from .timeutil import at, ist_date, minute_of_day, minute_start, parse_hhmm

log = logging.getLogger(__name__)

STAGES = ("S1", "PULLBACK", "ARMED", "ENTRY")
STAGE_LABELS = {"S1": "Surge 1 only", "PULLBACK": "Pullback", "ARMED": "Armed", "ENTRY": "Entry"}
CAP_LABELS = {"LARGE": "Large cap", "MID": "Mid cap", "SMALL": "Small cap"}
_STAGE_OF_STATE = {"SURGE_1": "S1", "PULLBACK": "PULLBACK", "ARMED": "ARMED", "ENTRY": "ENTRY"}
END_STATES = ("INVALIDATED", "EXPIRED", "COMPLETED")
RESULTS = ("T2", "T1", "STOP", "OPEN")
OPEN_TIME, CLOSE_TIME = "09:15", "15:30"
FULL_DAY_FROM = parse_hhmm("15:25")     # recorded candles reaching this minute cover the whole session
SETTLE_MINUTES = 5                      # after the close, before a day's candles are taken as final

Bar = tuple[float, float, float, float, float]      # start, open, high, low, close


# --------------------------------------------------------------------------- records
def records_from_events(events: Iterable[dict], instruments: dict[int, dict] | None = None,
                        t1_r: float = 1.5, t2_r: float = 3.0) -> list[dict]:
    """One follow-up record per setup in a day's event log."""
    recs: dict[str, dict] = {}
    for e in events:
        sid = e.get("setup_id")
        if not sid or e.get("kind") != "transition":
            continue
        to, v = e.get("to"), e.get("values") or {}
        if sid not in recs:
            if to == "SURGE_1":
                recs[sid] = _new_record(e, v, (instruments or {}).get(e.get("token")))
            continue
        r = recs[sid]
        stage = _STAGE_OF_STATE.get(to)
        if stage and STAGES.index(stage) > STAGES.index(r["stage"]):
            r["stage"] = stage
        if e.get("grade"):
            r["grade"], r["score"] = e["grade"], e.get("score")
            if stage:
                r["grades"][stage] = e["grade"]
        f = r["features"]
        for k in ("retracement", "pullback_candles", "pullback_turnover_ratio", "pullback_sell_share"):
            if v.get(k) is not None:
                f[k] = v[k]
        if to == "ENTRY":
            plan, s2 = v.get("plan") or {}, v.get("s2") or {}
            r["plan"] = {k: plan.get(k) for k in ("entry", "stop", "R", "risk_pct", "t1", "t2")}
            r["entry_ts"], r["entry_time"] = e.get("ts"), s2.get("time")
            r["suppressed"] = v.get("suppressed")
            f.update({"s2_rvol": s2.get("rvol"), "s2_turnover_cr": s2.get("turnover_cr"),
                      "s2_oi_reading": (v.get("oi") or {}).get("reading"), "tags": list(v.get("tags") or f["tags"])})
        if to in END_STATES:
            r["end_state"], r["end_reason"] = to, e.get("reason")
            trade = v.get("trade")
            if trade:
                r["trade"] = {k: trade.get(k) for k in ("status", "exit_reason", "gross_r", "net_r", "mfe_r",
                                                         "mae_r", "shadow")}
    out = list(recs.values())
    for r in out:
        r["ref"] = reference(r, t1_r, t2_r)
    return out


def _new_record(e: dict, v: dict, inst: dict | None) -> dict:
    inst = inst or {}
    display = e.get("display") or e.get("symbol") or str(e.get("token"))
    s1, m, oi = v.get("s1") or {}, v.get("metrics") or {}, v.get("oi") or {}
    grade = e.get("grade")
    return {
        "id": e["setup_id"], "date": e.get("date") or ist_date(e["ts"]).isoformat(), "ts": e["ts"],
        "time": v.get("s1_time") or (e.get("time") or "")[:5],
        "token": e.get("token"), "symbol": e.get("symbol"), "display": display,
        "kind": inst.get("kind") or ("FUT" if " FUT" in display else "EQ"),
        "cap": e.get("cap") or inst.get("cap"),
        "underlying": inst.get("underlying"), "expiry": inst.get("expiry"),
        "direction": e.get("direction") or 1, "stage": "S1",
        "grade": grade, "score": e.get("score"), "grades": {"S1": grade} if grade else {},
        "end_state": None, "end_reason": None,
        "s1": {k: s1.get(k) for k in ("open", "high", "low", "close")},
        "features": {"s1_turnover_cr": s1.get("turnover_cr", v.get("s1_turnover_cr")),
                     "s1_rvol": m.get("rvol", v.get("s1_rvol")), "s1_move_pct": m.get("move_pct"),
                     "s1_buy_share": m.get("buy_share"), "oi_reading": oi.get("reading"),
                     "oi_change_pct": oi.get("change_pct"), "cash_fut": v.get("cash_fut"),
                     "tags": list(v.get("tags") or [])},
        "plan": None, "entry_ts": None, "entry_time": None, "suppressed": None, "trade": None,
    }


def reference(r: dict, t1_r: float, t2_r: float) -> dict:
    """The price, stop and targets a record's outcome is measured against."""
    d = r["direction"]
    plan = r.get("plan") or {}
    if plan.get("entry") and plan.get("stop") is not None:
        price, stop, ts, basis = plan["entry"], plan["stop"], r.get("entry_ts") or r["ts"], "entry"
        t1, t2 = plan.get("t1"), plan.get("t2")
    else:
        s1 = r["s1"]
        price, ts, basis = s1.get("close"), r["ts"], "s1_close"
        stop = s1.get("low") if d > 0 else s1.get("high")
        t1 = t2 = None
    R = abs(price - stop) if (price is not None and stop is not None) else 0.0
    if not R:
        return {"price": price, "ts": ts, "basis": basis, "stop": None, "t1": None, "t2": None, "R": None}
    if t1 is None or t2 is None:
        t1, t2 = round(price + d * t1_r * R, 4), round(price + d * t2_r * R, 4)
    return {"price": price, "ts": ts, "basis": basis, "stop": stop, "t1": t1, "t2": t2, "R": round(R, 6)}


# --------------------------------------------------------------------------- outcomes
def day_summary(bars: list[Bar], ref: dict, direction: int) -> dict:
    """OHLC of a day's bars plus the first time the stop, T1 and T2 were touched."""
    d = direction
    levels = {"stop": ref.get("stop"), "t1": ref.get("t1"), "t2": ref.get("t2")}
    touch: dict[str, float | None] = {"stop": None, "t1": None, "t2": None}
    ambiguous = False
    for ts, _o, hi, lo, _c in bars:
        fav, adv = (hi, lo) if d > 0 else (lo, hi)
        hit = {"stop": levels["stop"] is not None and d * (adv - levels["stop"]) <= 0,
               "t1": levels["t1"] is not None and d * (fav - levels["t1"]) >= 0,
               "t2": levels["t2"] is not None and d * (fav - levels["t2"]) >= 0}
        new = {k: hit[k] and touch[k] is None for k in touch}
        if new["stop"] and (new["t1"] or new["t2"]):
            ambiguous = True            # one candle reached both: the stop counts as first
        for k, n in new.items():
            if n:
                touch[k] = ts
    return {"open": bars[0][1], "high": max(b[2] for b in bars), "low": min(b[3] for b in bars),
            "close": bars[-1][4], "bars": len(bars), "touch": touch, "ambiguous": ambiguous}


def outcome(rec: dict) -> dict:
    """Direction-adjusted results over the days measured so far."""
    d, ref = rec["direction"], rec["ref"]
    p0, R = ref["price"], ref["R"]
    close_pct: list[float | None] = []
    close_r: list[float | None] = []
    best = worst = 0.0
    first: dict[str, tuple[float, int] | None] = {"stop": None, "t1": None, "t2": None}
    ambiguous = False
    for k, x in enumerate(rec.get("days") or []):
        if not x or x.get("missing") or not p0:
            close_pct.append(None)
            close_r.append(None)
            continue
        move = d * (x["close"] - p0)
        close_pct.append(round(move / p0 * 100.0, 3))
        close_r.append(round(move / R, 3) if R else None)
        fav, adv = (x["high"], x["low"]) if d > 0 else (x["low"], x["high"])
        best, worst = max(best, d * (fav - p0)), min(worst, d * (adv - p0))
        ambiguous = ambiguous or bool(x.get("ambiguous"))
        for lvl, ts in (x.get("touch") or {}).items():
            if ts is not None and first.get(lvl) is None:
                first[lvl] = (ts, k)
    s, a, b = first["stop"], first["t1"], first["t2"]
    if s and (not a or s[0] <= a[0]):
        result, result_day = "STOP", s[1]
    elif b and (not s or b[0] < s[0]):
        result, result_day = "T2", b[1]
    elif a:
        result, result_day = "T1", a[1]
    else:
        result, result_day = "OPEN", None
    return {"close_pct": close_pct, "close_r": close_r,
            "mfe_pct": round(best / p0 * 100.0, 3) if p0 else None,
            "mae_pct": round(worst / p0 * 100.0, 3) if p0 else None,
            "mfe_r": round(best / R, 3) if R else None, "mae_r": round(worst / R, 3) if R else None,
            "result": result, "result_day": result_day, "ambiguous": ambiguous,
            "touch_day": {k: (v[1] if v else None) for k, v in first.items()}}


# --------------------------------------------------------------------------- storage
class FollowupStore:
    """Follow-up records in SQLite, one JSON document per setup."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10.0)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS followup (id TEXT PRIMARY KEY, date TEXT NOT NULL, "
                         "status TEXT NOT NULL, record TEXT NOT NULL)")
        self._db.execute("CREATE INDEX IF NOT EXISTS followup_date ON followup (date)")
        self._db.execute("CREATE TABLE IF NOT EXISTS imported (day TEXT PRIMARY KEY, size INTEGER, mtime REAL)")
        self._db.commit()

    def get(self, rid: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT record FROM followup WHERE id=?", (rid,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, recs: Iterable[dict]) -> None:
        rows = [(r["id"], r["date"], r.get("status", "tracking"), json.dumps(r, separators=(",", ":")))
                for r in recs]
        if rows:
            with self._lock:
                self._db.executemany("INSERT OR REPLACE INTO followup (id, date, status, record) VALUES (?,?,?,?)",
                                     rows)
                self._db.commit()

    def records(self, since: date | None = None, status: str | None = None) -> list[dict]:
        sql, args = "SELECT record FROM followup WHERE 1=1", []
        if since is not None:
            sql += " AND date >= ?"
            args.append(since.isoformat())
        if status is not None:
            sql += " AND status = ?"
            args.append(status)
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return sorted((json.loads(r[0]) for r in rows), key=lambda r: (r["date"], r["ts"]), reverse=True)

    def imported(self, day: str) -> tuple[int, float] | None:
        with self._lock:
            row = self._db.execute("SELECT size, mtime FROM imported WHERE day=?", (day,)).fetchone()
        return (row[0], row[1]) if row else None

    def mark_imported(self, day: str, size: int, mtime: float) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO imported (day, size, mtime) VALUES (?,?,?)", (day, size, mtime))
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()


# --------------------------------------------------------------------------- update
async def update_followup(cfg: AppConfig, fstore: FollowupStore, candles=None, rest=None, *,
                          now: float | None = None, event_dir: str | Path | None = None,
                          data_dir: str | Path | None = None,
                          calendar: TradingCalendar | None = None) -> dict[str, int]:
    """Add records for setups in new or changed event logs, then measure every
    record still being followed on the days that have finished since.

    ``candles`` is the screener's candle store; ``rest`` is a logged-in broker
    client used for days the screener did not record (None: wait for them)."""
    fc = cfg.followup
    now = time.time() if now is None else now
    today = ist_date(now)
    calendar = calendar or TradingCalendar.from_config(cfg.calendar)
    params = cfg.base_params()
    stats = {"added": 0, "measured": 0, "fetched": 0, "tracking": 0, "waiting": 0}

    ev_dir = Path(event_dir or cfg.storage.event_log_dir)
    for path in sorted(ev_dir.glob("*.jsonl")) if ev_dir.is_dir() else []:
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if day > today or (today - day).days > fc.import_days:
            continue
        st = path.stat()
        if fstore.imported(day.isoformat()) == (st.st_size, st.st_mtime):
            continue
        events = await asyncio.to_thread(_read_events, path)
        insts = await asyncio.to_thread(_day_instruments, data_dir or cfg.storage.data_dir, day)
        fresh = []
        for rec in records_from_events(events, insts, params.t1_r, params.t2_r):
            old = fstore.get(rec["id"]) or {}
            if not old:
                stats["added"] += 1
            if old.get("days"):
                rec["ref"] = old["ref"]          # days were measured against it
            rec["days"] = old.get("days") or []
            rec["status"] = old.get("status") or "tracking"
            rec["horizon"] = old.get("horizon") or fc.days
            rec["outcome"] = outcome(rec)
            fresh.append(rec)
        fstore.put(fresh)
        fstore.mark_imported(day.isoformat(), st.st_size, st.st_mtime)

    session_over = minute_of_day(now) >= parse_hhmm(CLOSE_TIME) + SETTLE_MINUTES
    cache: dict[tuple[int, str], list[dict] | None] = {}
    fetch = rest if fc.fetch_missing else None
    for rec in fstore.records(status="tracking"):
        rec["horizon"] = fc.days
        changed, fetched, waiting = await _advance(rec, calendar, today, session_over, candles, fetch,
                                                   not fc.fetch_missing, cache)
        stats["fetched"] += fetched
        if changed:
            rec["outcome"] = outcome(rec)
            rec["updated"] = now
            fstore.put([rec])
            stats["measured"] += 1
        if rec["status"] == "tracking":
            stats["tracking"] += 1
            stats["waiting"] += int(waiting)
    return stats


def trading_days(calendar: TradingCalendar, d0: date, horizon: int) -> list[date]:
    out = [d0]
    while len(out) <= horizon:
        out.append(calendar.next_trading_day(out[-1]))
    return out


async def _advance(rec: dict, calendar: TradingCalendar, today: date, session_over: bool, candles, rest,
                   accept_partial: bool, cache: dict) -> tuple[bool, int, bool]:
    """Measure the record on each finished day not measured yet, in order.
    Returns (changed, broker requests made, waiting for data)."""
    days: list[dict | None] = rec.setdefault("days", [])
    dates = trading_days(calendar, date.fromisoformat(rec["date"]), rec["horizon"])
    expiry = date.fromisoformat(rec["expiry"]) if rec.get("expiry") else None
    changed, fetched, waiting = False, 0, False
    for k, dk in enumerate(dates):
        if k < len(days) and days[k] is not None:
            continue
        if dk > today or (dk == today and not session_over):
            break                                   # that session has not finished yet
        if expiry is not None and dk > expiry:
            rec["note"] = f"contract expired on {expiry.isoformat()}"
            del days[k:]
            changed = True
            break
        bars, source, n = await _day_bars(rec, k, dk, today, candles, rest, accept_partial, cache)
        fetched += n
        if bars is None:
            waiting = True
            break
        days.extend([None] * (k + 1 - len(days)))
        base = {"d": k, "date": dk.isoformat(), "source": source}
        days[k] = {**base, **day_summary(bars, rec["ref"], rec["direction"])} if bars else {**base, "missing": True}
        changed = True
    if rec.get("note") or (len(days) >= len(dates) and all(x is not None for x in days[:len(dates)])):
        if rec.get("status") != "complete":
            rec["status"] = "complete"
            changed = True
    return changed, fetched, waiting


async def _day_bars(rec: dict, k: int, dk: date, today: date, candles, rest, accept_partial: bool,
                    cache: dict) -> tuple[list[Bar] | None, str, int]:
    """The day's 1-minute bars from the reference time on (D0) or the open (later
    days). None means not available yet; an empty list means the day has no data."""
    start, end = at(dk, OPEN_TIME), at(dk, CLOSE_TIME)
    after = max(start, minute_start(rec["ref"]["ts"])) if k == 0 else start
    token = rec["token"]
    recorded: list[Bar] = []
    full = False
    if candles is not None:
        cs = await asyncio.to_thread(candles.read, token, start, end)
        recorded = [(c.start, c.open, c.high, c.low, c.close) for c in cs if c.start >= after]
        full = bool(cs) and minute_of_day(cs[-1].start) >= FULL_DAY_FROM
    if full:
        return recorded, "recorded", 0
    if rest is None:
        if accept_partial and dk < today:
            return recorded, "recorded" if recorded else "none", 0
        return None, "", 0
    key, n = (token, dk.isoformat()), 0
    if key not in cache:
        try:
            cache[key] = await rest.historical(token, datetime.combine(dk, dtime(9, 15)),
                                               datetime.combine(dk, dtime(15, 30)), "minute")
            n = 1
        except Exception as exc:
            log.warning("follow-up: history for %s on %s failed: %s", rec["display"], dk, exc)
            cache[key] = None
    rows = cache[key]
    if rows is None:
        return None, "", n
    bars = [(r["ts"], r["open"], r["high"], r["low"], r["close"]) for r in rows if after <= r["ts"] < end]
    if bars:
        return bars, "broker", n
    return recorded, "recorded" if recorded else "none", n


def _read_events(path: Path) -> list[dict]:
    """The event log's records, skipping a line still being written by a running screener."""
    out = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _day_instruments(data_dir: str | Path, day: date) -> dict[int, dict]:
    """Kind, cap size, underlying and expiry of the day's instruments (saved by `imbalance live`)."""
    p = Path(data_dir) / "raw" / day.isoformat() / "universe.json"
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {int(i["token"]): {"kind": i.get("kind"), "cap": i.get("cap"), "underlying": i.get("underlying"),
                              "expiry": i.get("expiry")} for i in raw.get("instruments", [])}


# --------------------------------------------------------------------------- summaries
def _time_bucket(hhmm: str | None) -> str:
    if not hhmm:
        return "–"
    m = parse_hhmm(hhmm)
    for limit, label in ((600, "09:15–10:00"), (660, "10:00–11:00"), (750, "11:00–12:30"), (840, "12:30–14:00")):
        if m < limit:
            return label
    return "14:00 onwards"


GROUPS: dict[str, Callable[[dict], str]] = {
    "stage": lambda r: STAGE_LABELS.get(r["stage"], r["stage"]),
    "grade": lambda r: r.get("grade") or "–",
    "direction": lambda r: "Long" if r["direction"] > 0 else "Short",
    "kind": lambda r: r.get("kind") or "EQ",
    "cap": lambda r: CAP_LABELS.get(r.get("cap"), "Not in NIFTY 500"),
    "oi": lambda r: r["features"].get("oi_reading") or "n/a",
    "time": lambda r: _time_bucket(r.get("time")),
}
_ORDER = {**{v: i for i, v in enumerate(STAGE_LABELS.values())}, **{v: i for i, v in enumerate(CAP_LABELS.values())},
          "A": 0, "B": 1, "C": 2, "Long": 0, "Short": 1}


def _mean(xs: list[float]) -> float | None:
    return round(statistics.fmean(xs), 3) if xs else None


def summarize(records: list[dict], by: str = "stage", horizon: int = 5) -> list[dict]:
    """Per group: the share of setups that closed beyond the reference in their
    direction on each day (win rate) and the average move, which level was hit
    first, and the average best and worst excursion."""
    groups: dict[str, list[dict]] = {}
    for r in records:
        groups.setdefault(GROUPS[by](r), []).append(r)
    names = sorted(groups, key=lambda g: (_ORDER.get(g, 99), g))
    return [_group_row("All", records, horizon)] + [_group_row(g, groups[g], horizon) for g in names]


def _group_row(name: str, recs: list[dict], horizon: int) -> dict:
    days = []
    for k in range(horizon + 1):
        vals = [x for r in recs if len(cp := r["outcome"]["close_pct"]) > k and (x := cp[k]) is not None]
        days.append({"n": len(vals), "win_pct": round(100.0 * sum(v > 0 for v in vals) / len(vals), 1) if vals else None,
                     "avg_pct": _mean(vals), "median_pct": round(statistics.median(vals), 3) if vals else None})
    measured = [r for r in recs if r["outcome"]["close_pct"] and r["outcome"]["close_pct"][0] is not None]
    results = Counter(r["outcome"]["result"] for r in measured)
    return {"group": name, "setups": len(recs), "measured": len(measured), "days": days,
            "results": {k: results.get(k, 0) for k in RESULTS},
            "mfe_pct": _mean([r["outcome"]["mfe_pct"] for r in measured if r["outcome"]["mfe_pct"] is not None]),
            "mae_pct": _mean([r["outcome"]["mae_pct"] for r in measured if r["outcome"]["mae_pct"] is not None])}


def format_report(records: list[dict], by: str = "stage", horizon: int = 5) -> str:
    if not records:
        return ("No screened setups to follow up yet. Records appear after a live session in which the "
                "screener confirmed a Surge 1.")
    first, last = min(r["date"] for r in records), max(r["date"] for r in records)
    cols = sorted({k for k in (0, 1, 3, horizon) if k <= horizon})
    rows = summarize(records, by, horizon)
    width = max(12, *(len(r["group"]) for r in rows))
    head = f"{'By ' + by:<{width}} {'Setups':>6}" + "".join(f"  {'D' + str(k) + ' win':>7} {'avg':>7} {'n':>3}"
                                                            for k in cols)
    head += f"   {'T2':>4} {'T1':>4} {'Stop':>4} {'Open':>4}  {'Best':>7} {'Worst':>7}"
    lines = [f"Follow-up of {len(records)} screened setups, signal days {first} to {last}, "
             f"followed for {horizon} trading days.",
             "Win = closed beyond the reference price in the setup's direction (reference: the entry price,",
             "or the Surge 1 close for setups that did not reach an entry). Best/worst = average excursion.",
             "", head]
    for r in rows:
        cells = ""
        for k in cols:
            d = r["days"][k]
            cells += (f"  {d['win_pct']:>6.0f}% {d['avg_pct']:>+6.2f}% {d['n']:>3}" if d["n"] else f"  {'–':>19}")
        res = r["results"]
        tot = max(1, r["measured"])
        mfe = f"{r['mfe_pct']:+.2f}%" if r["mfe_pct"] is not None else "–"
        mae = f"{r['mae_pct']:+.2f}%" if r["mae_pct"] is not None else "–"
        lines.append(f"{r['group']:<{width}} {r['setups']:>6}{cells}   "
                     + " ".join(f"{100 * res[k] / tot:>3.0f}%" for k in RESULTS) + f"  {mfe:>7} {mae:>7}")
    lines += ["", "T2/T1/Stop/Open: which level was reached first (share of measured setups); "
              "T1/T2 are the plan's targets, or the same R multiples from the Surge 1 close."]
    return "\n".join(lines)


def write_csv(records: list[dict], path: str | Path, horizon: int = 5) -> int:
    """One row per setup with its outcome and the values it was screened on (for a spreadsheet)."""
    feats = ("s1_turnover_cr", "s1_rvol", "s1_move_pct", "s1_buy_share", "oi_reading", "oi_change_pct", "cash_fut",
             "retracement", "pullback_candles", "pullback_turnover_ratio", "pullback_sell_share", "s2_rvol",
             "s2_turnover_cr", "s2_oi_reading")
    head = (["setup_id", "date", "time", "symbol", "kind", "cap", "direction", "stage", "grade", "score", "end_state",
             "end_reason", "reference", "ref_price", "stop", "t1", "t2", "R"]
            + [f"d{k}_close_pct" for k in range(horizon + 1)] + [f"d{k}_close_r" for k in range(horizon + 1)]
            + ["best_pct", "worst_pct", "best_r", "worst_r", "first_hit", "first_hit_day", "same_candle",
               "status", "days_measured"] + list(feats) + ["tags", "suppressed", "trade_exit", "trade_net_r"])
    p = Path(path)
    if p.parent != Path(""):
        p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", newline="", encoding="utf-8-sig") as fh:          # BOM: Excel opens it as UTF-8
        w = csv.writer(fh)
        w.writerow(head)
        for r in records:
            o, ref, f, tr = r["outcome"], r["ref"], r["features"], r.get("trade") or {}
            pad = lambda xs: (list(xs) + [None] * (horizon + 1))[:horizon + 1]  # noqa: E731
            w.writerow([r["id"], r["date"], r["time"], r["display"], r["kind"], r.get("cap"),
                        "long" if r["direction"] > 0 else "short", STAGE_LABELS.get(r["stage"], r["stage"]),
                        r.get("grade"), r.get("score"), r.get("end_state"), r.get("end_reason"), ref["basis"],
                        ref["price"], ref["stop"], ref["t1"], ref["t2"], ref["R"]]
                       + pad(o["close_pct"]) + pad(o["close_r"])
                       + [o["mfe_pct"], o["mae_pct"], o["mfe_r"], o["mae_r"], o["result"], o["result_day"],
                          o["ambiguous"], r.get("status"), sum(1 for x in r.get("days") or [] if x)]
                       + [f.get(k) for k in feats]
                       + [" | ".join(f.get("tags") or []), r.get("suppressed"), tr.get("exit_reason"),
                          tr.get("net_r")])
    return len(records)


def jsonable_record(r: dict) -> dict[str, Any]:
    """The record as sent to the dashboard."""
    return {k: r.get(k) for k in ("id", "date", "time", "token", "display", "kind", "cap", "direction", "stage",
                                  "grade",
                                  "score", "end_state", "end_reason", "ref", "outcome", "status", "horizon",
                                  "note", "features", "trade", "suppressed", "entry_time")} | {
        "days": [None if not x else {k: x.get(k) for k in ("d", "date", "close", "high", "low", "source", "missing")}
                 for x in r.get("days") or []]}
