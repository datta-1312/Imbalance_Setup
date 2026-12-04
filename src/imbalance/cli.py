"""Command line: ``imbalance <command>``.

  live        daily live screener (Zerodha Kite or Angel One), dashboard on :8000
  login       today's broker login (Kite request token or Angel One TOTP)
  demo        synthetic market through the real engine + dashboard (no broker needed)
  replay      replay a recorded day (fast, or time-scaled with the dashboard)
  backtest    candle or recorded-tick backtest with metrics and comparisons
  universe    build and print today's universe from an instrument dump
  history     download 1-minute history from the broker for backtests
  credentials keep broker/Telegram credentials in Windows Credential Manager
  followup    how screened setups did over the following trading days
  paper-report paper-trading gate from the live event logs
  check-config validate the YAML configuration
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import ConfigManager
from .credentials import get_credential
from .timeutil import IST, at, ist_date, parse_hhmm

log = logging.getLogger("imbalance")


class JsonFormatter(logging.Formatter):
    """One JSON object per log line (spec §8: structured logs)."""

    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": round(record.created, 3), "level": record.levelname, "logger": record.name,
               "msg": record.getMessage()}
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out)


def _setup_logging(level: str, as_json: bool = False) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter() if as_json else
                         logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), handlers=[handler], force=True)


def _today() -> date:
    return datetime.now(IST).date()


def load_dotenv(path: str | Path = ".env") -> list[str]:
    """Read KEY=VALUE lines from a .env file into the environment. Variables
    already set win; empty values are ignored. Returns the names loaded."""
    p = Path(path)
    if not p.is_file():
        return []
    loaded = []
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        if key and val and key not in os.environ:
            os.environ[key] = val
            loaded.append(key)
    return loaded


async def _serve(app, host: str, port: int):
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="off"))
    return asyncio.create_task(server.serve()), server


# --------------------------------------------------------------------------- demo
async def cmd_demo(args) -> int:
    from .adapters.synthetic import SimulatedFeed, SyntheticMarket, synthetic_universe
    from .api import AppState, create_app
    from .calendar import DayInfo
    from .runtime import Runtime

    demo_overrides = {} if args.keep_guardrails else {
        "params": {"max_daily_losses": 1000, "max_daily_loss_pct": 100.0, "max_open_positions": 50}}
    cfgm = ConfigManager(args.config, overlay=None, data=demo_overrides)
    day = _today()
    u = synthetic_universe(day, args.stocks, seed=args.seed, caps=True)
    market = SyntheticMarket(u, day, seed=args.seed, rate=args.rate, pattern_every_minutes=args.pattern_every)
    start = at(day, args.start)
    feed = SimulatedFeed(market.stream(at(day, "09:14", 50), at(day, "15:41")), speed=args.speed,
                         fast_until=start)
    data_dir = Path(cfgm.config.storage.data_dir) / "demo"
    rt = Runtime(cfgm, u, market.baselines(), DayInfo.build(day, cfgm.config.session), feed, live=False,
                 data_dir=data_dir, record_raw=False, event_log=True)
    state = AppState(cfgm, runtime=rt)
    task, server = await _serve(create_app(state), args.host, args.port)
    print(f"Demo running on http://{args.host if args.host != '0.0.0.0' else 'localhost'}:{args.port} "
          f"({args.stocks} fictional stocks + futures, {args.speed}x speed from {args.start}). Ctrl-C to stop.")
    if not args.keep_guardrails:
        print("Daily guardrails are relaxed in the demo so entries keep flowing (--keep-guardrails to keep them).")
    await rt.run()
    print("Simulated session finished; dashboard stays up for review. Ctrl-C to exit.")
    await task
    return 0


# --------------------------------------------------------------------------- replay
async def cmd_replay(args) -> int:
    from .adapters.synthetic import SimulatedFeed, group_by_second
    from .calendar import DayInfo, EventCalendar, TradingCalendar
    from .daily import load_day_reference
    from .pipeline import Processor, replay
    from .storage.eventlog import event_line
    from .storage.raw import raw_dir, read_raw

    cfgm = ConfigManager(args.config)
    cfg = cfgm.config
    d = date.fromisoformat(args.date)
    data_dir = Path(args.data_dir or cfg.storage.data_dir)
    universe, baselines = load_day_reference(data_dir, d)
    records = read_raw(raw_dir(data_dir, d))
    if not records:
        print(f"no recorded data for {d}", file=sys.stderr)
        return 1
    cal = TradingCalendar.from_config(cfg.calendar)
    day = DayInfo.build(d, cfg.session, cal, EventCalendar.load(cfg.calendar.events_file))
    if not args.serve:
        t0 = time.perf_counter()
        proc = Processor(cfgm, universe, baselines, day)
        events = replay(proc, records, end_ts=records[-1].recv_ts + 120, finish=True)
        out = Path(args.out or f"replay-{d.isoformat()}.jsonl")
        with out.open("w", encoding="utf-8") as fh:
            for e in events:
                fh.write(event_line(e, cfgm.version) + "\n")
        n_ticks = sum(1 for r in records if hasattr(r, "ltp"))
        print(f"replayed {n_ticks} snapshots in {time.perf_counter() - t0:.1f}s -> {len(events)} events in {out}")
        return 0
    from .api import AppState, create_app
    from .runtime import Runtime

    has_clock = any(getattr(r, "kind", None) == "clock" for r in records)
    feed = SimulatedFeed(group_by_second(records), speed=args.speed, recorded_clock=has_clock)
    rt = Runtime(cfgm, universe, baselines, day, feed, live=False, data_dir=data_dir / "replays",
                 record_raw=False, event_log=True, event_log_name=f"replay-{d.isoformat()}.jsonl")
    state = AppState(cfgm, runtime=rt)
    task, _ = await _serve(create_app(state), args.host, args.port)
    print(f"Replaying {d} at {args.speed}x on http://localhost:{args.port}. Ctrl-C to stop.")
    await rt.run()
    await task
    return 0


# --------------------------------------------------------------------------- live
async def cmd_live(args) -> int:
    from .alerts import TelegramSender
    from .api import AppState, create_app
    from .brokers import make_rest
    from .bus import InMemoryBus, RedisBus
    from .calendar import DayInfo, TradingCalendar
    from .daily import prepare_live_day, save_day_reference
    from .runtime import Runtime
    from .storage.candles import open_store

    cfgm = ConfigManager(args.config)
    cfg = cfgm.config
    try:
        rest = make_rest(cfg, args.broker)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    missing = rest.missing_credentials()
    if missing:
        print(f"{rest.label}: set {', '.join(missing)} in .env, or run "
              f"`imbalance credentials set --broker {rest.name}`", file=sys.stderr)
        return 2
    state = AppState(cfgm, broker=rest)
    followup = state.followup_store()
    host, port = args.host or cfg.api.host, args.port or cfg.api.port
    server_task, _ = await _serve(create_app(state), host, port)
    print(f"Screener ({rest.label}) on http://{'localhost' if host in ('0.0.0.0', '127.0.0.1') else host}:{port}")
    redis_url = get_credential(cfg.bus.redis_url_env)
    bus = RedisBus(redis_url, cfg.bus.channel_prefix) if (cfg.bus.backend == "redis" and redis_url) else InMemoryBus()
    store = open_store(cfg.storage.candle_backend, cfg.storage.sqlite_path,
                       get_credential(cfg.storage.postgres_dsn_env) or None)
    telegram = TelegramSender.from_config(cfg.alerts.telegram)
    tg_task = asyncio.create_task(telegram.run()) if telegram else None
    calendar = TradingCalendar.from_config(cfg.calendar)
    while True:
        today = _today()
        now = time.time()
        startup = at(today, cfg.session.startup_time)
        shutdown = at(today, cfg.session.shutdown_time)
        if (not calendar.is_trading_day(today) and calendar.special_session(today) is None) or now >= shutdown:
            state.status, state.message = "closed", "market closed; waiting for the next session"
            if not args.daemon:
                print("market closed today; use --daemon to wait for the next session")
                break
            nxt = calendar.next_trading_day(today)
            await asyncio.sleep(max(60.0, at(nxt, cfg.session.startup_time) - time.time()))
            continue
        if now < startup and not args.now:
            state.status, state.message = "waiting", f"start-up routine at {cfg.session.startup_time} IST"
            await asyncio.sleep(min(600.0, startup - now))
            continue
        # daily login: broker sessions expire every day
        notified = False
        while rest.load_session(today) is None:
            if await rest.auto_login(today):
                break
            state.status = "login_required"
            state.message = f"{rest.label} login required: open {rest.login_path} (or run `imbalance login`)"
            if not notified:
                print(f"{rest.label} login required: open http://localhost:{port}{rest.login_path} "
                      f"or run `imbalance login` in another terminal")
                if telegram:
                    telegram.enqueue(f"SYSTEM: {rest.label} login required for {today}. "
                                     f"Open the screener's {rest.login_path}.")
                notified = True
            try:
                await asyncio.wait_for(state.login_event.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                pass
            state.login_event.clear()
        state.status, state.message = "preparing", "building universe and baselines"
        try:
            universe, baselines, events, calendar = await prepare_live_day(cfg, today, rest, store)
        except Exception as exc:
            log.exception("start-up routine failed")
            state.status, state.message = "error", f"start-up routine failed: {exc}"
            await asyncio.sleep(60)
            continue
        save_day_reference(cfg.storage.data_dir, universe, baselines)
        day = DayInfo.build(today, cfg.session, calendar, events)
        ticker = rest.make_ticker()
        await ticker.subscribe(universe.tokens())
        rt = Runtime(cfgm, universe, baselines, day, ticker, live=True, candle_store=store, bus=bus,
                     telegram=None)
        rt.dispatcher.telegram = telegram
        state.runtime, state.status, state.message = rt, "running", None
        log.info("live: %d instruments (%d scannable)", len(universe.instruments), len(universe.scannable()))
        # follow-up of earlier days' setups (fills days the screener did not record from the broker)
        fu_task = asyncio.create_task(_run_followup(cfg, followup, store, rest)) if followup else None
        await rt.run(until_done=False)
        state.status, state.message = "closed", "session finished"
        if followup is not None:
            if fu_task is not None:
                await fu_task
            await _run_followup(cfg, followup, store, rest)      # today's setups and today's candles
        if not args.daemon:
            break
    if tg_task:
        tg_task.cancel()
    if not args.daemon:
        print("session finished; dashboard stays up for review. Ctrl-C to exit.")
        await server_task
    return 0


async def _run_followup(cfg, fstore, store, rest) -> None:
    from .followup import update_followup

    try:
        stats = await update_followup(cfg, fstore, store, rest)
        log.info("follow-up: %d new setups, %d measured, %d broker requests, %d still followed",
                 stats["added"], stats["measured"], stats["fetched"], stats["tracking"])
    except Exception:
        log.exception("follow-up update failed")


async def cmd_followup(args) -> int:
    """How the screened setups did over the following trading days."""
    from .followup import FollowupStore, format_report, update_followup, write_csv
    from .storage.candles import open_store

    cfg = ConfigManager(args.config).config
    since = date.fromisoformat(args.since) if args.since else None
    fs = FollowupStore(cfg.followup.db_path)
    try:
        if args.action == "report":
            print(format_report(fs.records(since), args.by, cfg.followup.days))
            return 0
        if args.action == "export":
            n = write_csv(fs.records(since), args.out, cfg.followup.days)
            print(f"wrote {n} setups to {args.out}")
            return 0
        rest = None if args.no_fetch else await _followup_broker(cfg, args.broker)
        store = open_store(cfg.storage.candle_backend, cfg.storage.sqlite_path,
                           get_credential(cfg.storage.postgres_dsn_env) or None)
        try:
            stats = await update_followup(cfg, fs, store, rest)
        finally:
            if store is not None:
                store.close()
            if rest is not None:
                await rest.aclose()
        def n(k: str, word: str) -> str:
            return f"{stats[k]} {word}{'' if stats[k] == 1 else 's'}"

        print(f"follow-up: {n('added', 'new setup')}, {stats['measured']} measured, {n('fetched', 'broker request')}; "
              f"{stats['tracking']} still being followed"
              + (f" ({stats['waiting']} waiting for a day's candles)" if stats["waiting"] else ""))
        return 0
    finally:
        fs.close()


async def _followup_broker(cfg, name: str | None):
    """A logged-in broker client for days the screener did not record, or None."""
    from .brokers import make_rest

    try:
        rest = make_rest(cfg, name)
    except ValueError:
        return None
    today = _today()
    if not rest.missing_credentials() and (rest.load_session(today) is not None or await rest.auto_login(today)):
        return rest
    print(f"No {rest.label} session today, so days the screener did not record are left for later "
          f"(run `imbalance login --broker {rest.name}` first to fill them now).")
    await rest.aclose()
    return None


async def cmd_login(args) -> int:
    from .brokers import make_rest

    cfg = ConfigManager(args.config).config
    rest = make_rest(cfg, args.broker)
    missing = rest.missing_credentials()
    if missing:
        print(f"{rest.label}: set {', '.join(missing)} in .env, or run "
              f"`imbalance credentials set --broker {rest.name}`", file=sys.stderr)
        return 2
    if rest.name == "angel":
        code = args.totp
        if not code and not rest.totp_secret:
            code = input("6-digit TOTP from your authenticator app: ").strip()
        try:
            await rest.login(code)
        except Exception as exc:
            print(f"Angel One login failed: {exc}", file=sys.stderr)
            return 1
        finally:
            await rest.aclose()
        print(f"saved today's Angel One session to {rest.save_session()}")
        return 0
    if not args.request_token:
        print("1. Open this URL and log in:\n   " + rest.login_url())
        print("2. Copy request_token from the redirect URL and run:\n   imbalance login --request-token <token>")
        return 0
    token = args.request_token
    if "request_token=" in token:
        from urllib.parse import parse_qs, urlparse
        token = parse_qs(urlparse(token).query)["request_token"][0]
    data = await rest.generate_session(token)
    p = rest.save_session(data)
    await rest.aclose()
    print(f"saved today's session to {p}")
    return 0


async def _ensure_session(rest) -> bool:
    today = _today()
    if rest.load_session(today) is not None or await rest.auto_login(today):
        return True
    print(f"no {rest.label} session today; run `imbalance login` first", file=sys.stderr)
    return False


async def cmd_universe(args) -> int:
    from .calendar import TradingCalendar
    from .instruments import build_universe, cap_counts, load_ban_list, load_cap_lists, parse_instrument_master

    cfg = ConfigManager(args.config).config
    if args.instruments:
        path = Path(args.instruments)
        if path.suffix.lower() == ".json":
            from .adapters.angel import parse_scrip_master
            rows = parse_scrip_master(json.loads(path.read_text(encoding="utf-8")))
        else:
            rows = parse_instrument_master(path.read_text(encoding="utf-8"))
    else:
        from .brokers import make_rest
        rest = make_rest(cfg, args.broker)
        if rest.name == "kite" and not await _ensure_session(rest):
            return 2
        rows = await rest.instrument_rows(Path(cfg.storage.data_dir) / "reference", _today())
        await rest.aclose()
    d = date.fromisoformat(args.date) if args.date else _today()
    ban, src = load_ban_list(cfg.universe, fetch=not args.offline)
    caps, cap_src = load_cap_lists(cfg.universe, fetch=not args.offline)
    u = build_universe(rows, d, TradingCalendar.from_config(cfg.calendar), ban, cfg.base_params(), cfg.universe,
                       caps=caps)
    kinds: dict[str, int] = {}
    for i in u.instruments.values():
        kinds[i.kind.value] = kinds.get(i.kind.value, 0) + 1
    fno = sum(1 for legs in u.underlyings.values() if "FUT" in legs)
    print(f"{d}: {len(u.underlyings)} stocks ({fno} F&O, {len(u.underlyings) - fno} cash-only), "
          f"instruments by kind {kinds}, banned ({src}): {sorted(u.banned)}")
    print(f"cap sizes ({cap_src}): {cap_counts(u)}")
    if args.out:
        Path(args.out).write_text(json.dumps(u.to_dict(), indent=1), encoding="utf-8")
        print(f"wrote {args.out}")
    return 0


async def cmd_history(args) -> int:
    from .backtest.data import save_history
    from .brokers import make_rest

    cfg = ConfigManager(args.config).config
    rest = make_rest(cfg, args.broker)
    if not await _ensure_session(rest):
        return 2
    universe = json.loads(Path(args.universe).read_text(encoding="utf-8"))
    end = datetime.now(IST).replace(tzinfo=None)
    start = end - timedelta(days=args.days)
    out = Path(args.out or Path(cfg.storage.data_dir) / "history")
    for raw in universe["instruments"]:
        try:
            rows = await rest.historical(raw["token"], start, end, "minute", oi=raw["kind"] != "EQ")
        except Exception as exc:
            print(f"{raw['symbol']}: failed ({exc})")
            continue
        save_history(out, raw, rows)
        print(f"{raw['symbol']}: {len(rows)} candles")
    await rest.aclose()
    return 0


async def cmd_backtest(args) -> int:
    from .backtest.cli import run_backtest_cli

    return await asyncio.to_thread(run_backtest_cli, args)


def cmd_paper_report(args) -> int:
    """Paper-trading gate (§11): live alerts with simulated fills over >= 4 weeks
    and >= 50 entry signals, expectancy positive after costs."""
    from .backtest.metrics import TradeRecord, summarize
    from .storage.eventlog import read_event_log

    cfg = ConfigManager(args.config).config
    d0 = date.fromisoformat(args.start) if args.start else None
    d1 = date.fromisoformat(args.end) if args.end else None
    trades, days = [], set()
    for path in sorted(Path(args.events or cfg.storage.event_log_dir).glob("*.jsonl")):
        try:
            d = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if (d0 and d < d0) or (d1 and d > d1):
            continue
        days.add(d)
        for r in read_event_log(path):
            v = r.get("values") or {}
            if r["kind"] == "trade" and r["reason"] == "closed" and not v.get("shadow"):
                trades.append(TradeRecord(id=v.get("trade_id", ""), token=r["token"], display=r["display"],
                                          kind="FUT" if "FUT" in r["display"] else "EQ", direction=r["direction"],
                                          entry_ts=r["ts"], closed_ts=r["ts"], gross_r=v.get("gross_r") or 0.0,
                                          net_r=v.get("net_r") or 0.0, net_pnl=v.get("net_pnl") or 0.0,
                                          mae_r=v.get("mae_r") or 0.0, mfe_r=v.get("mfe_r") or 0.0,
                                          exit_reason=v.get("exit_reason") or "", grade=r.get("grade")))
    s = summarize(trades)
    weeks = (max(days) - min(days)).days / 7 if days else 0
    gate = bool(days) and weeks >= 4 and s.get("trades", 0) >= 50 and (s.get("expectancy_r") or 0) > 0
    print(json.dumps({"sessions": len(days), "weeks": round(weeks, 1), "summary": s,
                      "gate_passed": gate,
                      "gate": "needs >= 4 weeks, >= 50 entries and positive net expectancy; then compare with the "
                              "backtest range before using real money"}, indent=1, default=str))
    return 0


def cmd_credentials(args) -> int:
    """Keep broker/Telegram credentials in the OS credential store (Windows
    Credential Manager on Windows) instead of plain text in .env."""
    import getpass

    from . import credentials as cr

    cfg = ConfigManager(args.config).config
    groups = cr.credential_groups(cfg)
    if args.name:
        known = next((s for g in groups.values() for s in g if s.name == args.name), None)
        selected = {"": [known or cr.CredentialSpec(args.name, args.name, hidden=True, required=True)]}
    elif args.group:
        if args.group not in groups:
            print("api.auth_token_env is empty in the config, so there is no dashboard API token to store",
                  file=sys.stderr)
            return 2
        selected = {args.group: groups[args.group]}
    else:
        selected = groups
    specs = [s for g in selected.values() for s in g]

    if args.action == "status":
        print(f"Credential store: {cr.store_name()}")
        width = max(len(s.name) for s in specs)
        for group, items in selected.items():
            if group:
                print(f"{cr.GROUP_TITLES.get(group, group)}:")
            for s in items:
                source = cr.credential_source(s.name)
                if source == "missing":
                    source = "not set" if s.required else "not set (optional)"
                print(f"  {s.name:<{width}}  {source:<26}  {s.label}")
                value = cr.get_credential(s.name) if s.check else ""
                if value and s.check(value):
                    pad = " " * (width + 4)
                    print(f"{pad}^ ignored: {s.check(value)}")
                    print(f"{pad}  fix it with: imbalance credentials set --name {s.name}")
        print("A value in the environment or .env takes precedence over the credential store.")
        return 0

    if not (args.name or args.group):
        print(f"say which credentials to {args.action}: --broker angel|kite, --telegram, --api-token "
              "or --name NAME", file=sys.stderr)
        return 2
    if not cr.keyring_installed():
        print('The "keyring" package is not installed; run: pip install -e ".[dev]"', file=sys.stderr)
        return 2
    if not cr.store_available():
        print("No secure credential store is available on this system, so credentials have to stay in .env "
              "(on Windows this uses Credential Manager and works out of the box).", file=sys.stderr)
        return 2

    if args.action == "delete":
        for s in specs:
            print(f"  {s.name}: {'removed' if cr.delete_credential(s.name) else 'not stored'}")
        return 0

    print(f"Saving to {cr.store_name()}. Typing is hidden for secret values; press Enter to keep the "
          "current value.")
    saved: list[str] = []
    unusable_in_dotenv: list[str] = []
    try:
        for s in specs:
            from_env = os.environ.get(s.name, "")
            stored = cr.stored_credential(s.name) or ""
            current = from_env or stored
            in_dotenv_file = bool(from_env) and s.name in cr.DOTENV_KEYS
            if s.note:
                print(f"  {s.note}")
            bad = s.check(current) if (s.check and current) else None
            if bad:
                where = args.env_file if in_dotenv_file else ("an environment variable" if from_env
                                                              else cr.store_name())
                print(f"  The current {s.name} (in {where}) is not usable: {bad}.")
                current = ""
            if current and from_env:
                hint = "Enter = keep the value in .env" if in_dotenv_file else "Enter = keep the environment value"
            elif current:
                hint = "Enter = keep the saved value"
            else:
                hint = "required" if s.required else "Enter = skip"
            prompt = f"{s.label} [{hint}]: "
            while True:
                value = (getpass.getpass(prompt) if s.hidden else input(prompt)).strip() or current
                problem = s.check(value) if (s.check and value) else None
                if not problem:
                    break
                print(f"  Not saved: {problem}. Try again, or press Enter to "
                      f"{'skip' if not s.required else 'leave it'}.")
            if not value:
                if bad and stored and not from_env:
                    cr.delete_credential(s.name)
                    print(f"  Removed the unusable {s.name} from {cr.store_name()}.")
                elif bad and in_dotenv_file:
                    unusable_in_dotenv.append(s.name)
                if s.required:
                    print(f"  {s.name} is required; nothing saved for it.")
                continue
            try:
                cr.store_credential(s.name, value)
                ok = cr.stored_credential(s.name) == value
            except Exception as exc:
                print(f"  could not save {s.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
                ok = False
            if not ok:
                print(f"{s.name} was not saved; nothing was removed from {args.env_file}.", file=sys.stderr)
                return 1
            saved.append(s.name)
    except (KeyboardInterrupt, EOFError):
        print(f"\ncancelled; saved so far: {', '.join(saved) or 'none'}")
        return 130
    print(f"Saved {len(saved)} credential(s): {', '.join(saved) or 'none'}.")
    in_dotenv = cr.dotenv_names_with_values(args.env_file, saved + unusable_in_dotenv)
    if in_dotenv:
        answer = input(f"Remove these values from {args.env_file} now ({', '.join(in_dotenv)})? [Y/n] ")
        if answer.strip().lower() in ("", "y", "yes"):
            cleared = cr.clear_from_dotenv(args.env_file, in_dotenv)
            moved = any(n in saved for n in cleared)
            print(f"Cleared from {args.env_file}: {', '.join(cleared) or 'nothing'}."
                  + (" The screener now reads them from the credential store." if moved else ""))
        else:
            print(f"Left in {args.env_file}; values there take precedence over the credential store.")
    overridden = [n for n in saved if os.environ.get(n) and n not in cr.DOTENV_KEYS]
    if overridden:
        print(f"Note: {', '.join(overridden)} also set as environment variable(s), which take precedence; "
              "remove them to use the stored values.")
    return 0


def cmd_check_config(args) -> int:
    mgr = ConfigManager(args.config)
    cfg = mgr.config
    print(f"config OK (version {mgr.version}); active preset: {cfg.active_preset or 'none'}; "
          f"{len(cfg.symbol_overrides)} symbol overrides")
    return 0


# --------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="imbalance", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=None, help="YAML config (default config/default.yaml)")
    ap.add_argument("--log-level", default="info")
    ap.add_argument("--log-json", action="store_true", help="structured JSON log lines")
    ap.add_argument("--env-file", default=".env", help="file with KEY=VALUE credentials (default .env)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("live", help="run the live screener (Zerodha Kite or Angel One)")
    p.add_argument("--broker", choices=["kite", "angel"], default=None, help="default: broker.adapter in the config")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--daemon", action="store_true", help="keep running across trading days")
    p.add_argument("--now", action="store_true", help="skip waiting for the start-up time")

    p = sub.add_parser("login", help="today's broker login (Kite request token or Angel One TOTP)")
    p.add_argument("--broker", choices=["kite", "angel"], default=None)
    p.add_argument("--request-token", default=None, help="Kite: request_token or the full redirect URL")
    p.add_argument("--totp", default=None, help="Angel One: 6-digit code from your authenticator app")

    p = sub.add_parser("demo", help="synthetic market + dashboard (no broker needed)")
    p.add_argument("--stocks", type=int, default=40)
    p.add_argument("--speed", type=float, default=10.0, help="simulated seconds per real second")
    p.add_argument("--start", default="09:45", help="fast-forward to this IST time first")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--rate", type=float, default=1.0, help="snapshots per instrument per second")
    p.add_argument("--pattern-every", type=float, default=3.0, help="minutes between injected setups")
    p.add_argument("--keep-guardrails", action="store_true", help="keep the configured daily guardrails")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)

    p = sub.add_parser("replay", help="replay a recorded day")
    p.add_argument("--date", required=True)
    p.add_argument("--data-dir", default=None)
    p.add_argument("--out", default=None, help="event log output (fast mode)")
    p.add_argument("--serve", action="store_true", help="replay through the dashboard")
    p.add_argument("--speed", type=float, default=10.0)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)

    p = sub.add_parser("backtest", help="backtest (candles or recorded ticks)")
    from .backtest.cli import add_backtest_args
    add_backtest_args(p)

    p = sub.add_parser("universe", help="build today's universe")
    p.add_argument("--broker", choices=["kite", "angel"], default=None)
    p.add_argument("--instruments", default=None,
                   help="instrument dump: Kite CSV or Angel One JSON (else downloaded from the broker)")
    p.add_argument("--date", default=None)
    p.add_argument("--offline", action="store_true", help="do not fetch the ban list")
    p.add_argument("--out", default=None)

    p = sub.add_parser("history", help="download 1-minute history from the broker")
    p.add_argument("--broker", choices=["kite", "angel"], default=None)
    p.add_argument("--universe", required=True, help="universe JSON (from `imbalance universe --out`)")
    p.add_argument("--days", type=int, default=365)
    p.add_argument("--out", default=None)

    p = sub.add_parser("credentials", help="keep credentials in Windows Credential Manager instead of .env")
    p.add_argument("action", choices=["status", "set", "delete"])
    g = p.add_mutually_exclusive_group()
    g.add_argument("--broker", dest="group", choices=["angel", "kite"])
    g.add_argument("--telegram", dest="group", action="store_const", const="telegram")
    g.add_argument("--api-token", dest="group", action="store_const", const="api")
    g.add_argument("--name", default=None, help="one credential by its variable name, e.g. ANGEL_PIN")

    p = sub.add_parser("paper-report", help="paper-trading gate from live event logs")
    p.add_argument("--events", default=None, help="event log directory (default storage.event_log_dir)")
    p.add_argument("--from", dest="start", default=None)
    p.add_argument("--to", dest="end", default=None)

    p = sub.add_parser("followup", help="how screened setups did over the following trading days")
    p.add_argument("action", choices=["update", "report", "export"])
    p.add_argument("--broker", choices=["kite", "angel"], default=None,
                   help="update: broker for days the screener did not record (needs today's login)")
    p.add_argument("--no-fetch", action="store_true", help="update: use recorded candles only")
    p.add_argument("--since", default=None, help="report/export: first signal day, YYYY-MM-DD")
    p.add_argument("--by", default="stage", choices=["stage", "grade", "direction", "kind", "cap", "oi", "time"],
                   help="report: how to group the setups")
    p.add_argument("--out", default="followup.csv", help="export: CSV file to write")

    sub.add_parser("check-config", help="validate the configuration")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.log_level, args.log_json)
    loaded = load_dotenv(args.env_file)
    from . import credentials

    credentials.DOTENV_KEYS = set(loaded)
    if loaded:
        log.info("loaded %s from %s", ", ".join(loaded), args.env_file)
    if args.cmd == "check-config":
        return cmd_check_config(args)
    if args.cmd == "credentials":
        return cmd_credentials(args)
    if args.cmd == "paper-report":
        return cmd_paper_report(args)
    fn = {"live": cmd_live, "login": cmd_login, "demo": cmd_demo, "replay": cmd_replay, "backtest": cmd_backtest,
          "universe": cmd_universe, "history": cmd_history, "followup": cmd_followup}[args.cmd]
    try:
        return asyncio.run(fn(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
