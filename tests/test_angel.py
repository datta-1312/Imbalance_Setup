"""Angel One SmartAPI adapter: TOTP, binary ticks, instrument master, REST,
websocket reconnect/resubscribe, .env loading and the login page."""

from __future__ import annotations

import asyncio
import json
import struct
from datetime import date, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from helpers import DAY
from imbalance.adapters.angel import (AngelRest, AngelTicker, LoginRequired, decode_token, encode_token, pack_tick,
                                      parse_scrip_master, parse_tick, totp_now)
from imbalance.api import AppState, create_app
from imbalance.calendar import DayInfo, TradingCalendar
from imbalance.cli import load_dotenv
from imbalance.config import AngelConfig, AppConfig, ConfigManager, Params, SessionConfig, UniverseConfig
from imbalance.instruments import Universe, build_universe
from imbalance.models import Instrument, Kind, Tick
from imbalance.pipeline import Processor
from imbalance.timeutil import at

NFO, NSE = 2, 1
FUT_TOK = encode_token(NFO, "35012")
EQ_TOK = encode_token(NSE, "3045")


def test_totp_rfc6238_vectors():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"      # base32 of "12345678901234567890"
    for t, want in [(59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
                    (1234567890, "89005924"), (2000000000, "69279037"), (20000000000, "65353130")]:
        assert totp_now(secret, at=t, digits=8) == want
    assert totp_now("gezd gnbv gy3t qojq", at=59, digits=6) == totp_now("GEZDGNBVGY3TQOJQ", at=59)


def test_token_encoding():
    assert decode_token(encode_token(2, "35012")) == (2, "35012")
    assert encode_token(1, "3045") != encode_token(2, "3045")
    assert encode_token(13, "999999999") < 2 ** 53               # safe in the browser's JSON numbers


def snap_tick(token=FUT_TOK, oi=1_234_567) -> Tick:
    return Tick(token=token, ts=1794976140.25, ltp=162.35, volume=12_345_678, atp=161.98, last_qty=55, oi=oi,
                bid_px=(162.30, 162.25, 162.20, 162.15, 162.10), bid_qty=(100, 200, 300, 400, 500),
                ask_px=(162.35, 162.40, 162.45, 162.50, 162.55), ask_qty=(110, 220, 330, 440, 550),
                total_buy_qty=800_000, total_sell_qty=600_000, day_open=160.0, day_high=163.0, day_low=159.5,
                prev_close=160.2, last_trade_ts=1794976139.0)


def test_snap_quote_layout_and_parse():
    data = pack_tick(snap_tick())
    assert len(data) == 379
    # independent checks of the documented little-endian offsets
    assert data[0] == 3 and data[1] == NFO
    assert data[2:27].rstrip(b"\x00") == b"35012"
    assert struct.unpack_from("<q", data, 35)[0] == 1794976140250      # exchange time, epoch ms
    assert struct.unpack_from("<q", data, 43)[0] == 16235              # LTP in paise
    assert struct.unpack_from("<q", data, 67)[0] == 12_345_678         # day volume
    assert struct.unpack_from("<d", data, 75)[0] == 800_000.0          # total buy qty (double)
    assert struct.unpack_from("<q", data, 131)[0] == 1_234_567         # open interest
    assert struct.unpack_from("<HqqH", data, 147) == (1, 100, 16230, 1)  # first depth entry: buy flag
    t = parse_tick(data, recv_ts=1794976140.4)
    assert t.token == FUT_TOK and t.ts == pytest.approx(1794976140.25) and t.recv_ts == 1794976140.4
    assert t.ltp == pytest.approx(162.35) and t.atp == pytest.approx(161.98) and t.volume == 12_345_678
    assert t.oi == 1_234_567 and t.prev_close == pytest.approx(160.2)
    assert t.bid_px == pytest.approx((162.30, 162.25, 162.20, 162.15, 162.10))
    assert t.ask_px == pytest.approx((162.35, 162.40, 162.45, 162.50, 162.55)) and t.ask_qty[0] == 110
    # cash shares carry no OI; LTP and quote modes parse too
    assert parse_tick(pack_tick(snap_tick(EQ_TOK)), 0.0).oi is None
    ltp_only = parse_tick(pack_tick(snap_tick(), mode=1), 5.0)
    assert len(pack_tick(snap_tick(), mode=1)) == 51 and ltp_only.ltp == pytest.approx(162.35) and ltp_only.volume == 0
    quote = parse_tick(pack_tick(snap_tick(), mode=2), 5.0)
    assert len(pack_tick(snap_tick(), mode=2)) == 123 and quote.volume == 12_345_678 and quote.bid_px == ()
    assert parse_tick(b"\x01\x02", 0.0) is None


MASTER = [
    {"token": "3045", "symbol": "SBIN-EQ", "name": "SBIN", "expiry": "", "strike": "-1.000000", "lotsize": "1",
     "instrumenttype": "", "exch_seg": "NSE", "tick_size": "5.000000"},
    {"token": "3046", "symbol": "SBIN-BE", "name": "SBIN", "expiry": "", "strike": "-1.000000", "lotsize": "1",
     "instrumenttype": "", "exch_seg": "NSE", "tick_size": "5.000000"},
    {"token": "35012", "symbol": "SBIN24NOV26FUT", "name": "SBIN", "expiry": "24NOV2026", "strike": "-1.000000",
     "lotsize": "750", "instrumenttype": "FUTSTK", "exch_seg": "NFO", "tick_size": "5.000000"},
    {"token": "35099", "symbol": "SBIN29DEC26FUT", "name": "SBIN", "expiry": "29DEC2026", "strike": "-1.000000",
     "lotsize": "750", "instrumenttype": "FUTSTK", "exch_seg": "NFO", "tick_size": "5.000000"},
    {"token": "35003", "symbol": "NIFTY24NOV26FUT", "name": "NIFTY", "expiry": "24NOV2026", "strike": "-1.000000",
     "lotsize": "75", "instrumenttype": "FUTIDX", "exch_seg": "NFO", "tick_size": "10.000000"},
    {"token": "40001", "symbol": "SBIN24NOV26800CE", "name": "SBIN", "expiry": "24NOV2026", "strike": "80000.000000",
     "lotsize": "750", "instrumenttype": "OPTSTK", "exch_seg": "NFO", "tick_size": "5.000000"},
    {"token": "500112", "symbol": "SBIN", "name": "SBIN", "expiry": "", "strike": "-1.000000", "lotsize": "1",
     "instrumenttype": "", "exch_seg": "BSE", "tick_size": "5.000000"},
    {"token": "99926000", "symbol": "Nifty 50", "name": "NIFTY", "expiry": "", "strike": "0.000000",
     "lotsize": "1", "instrumenttype": "AMXIDX", "exch_seg": "NSE", "tick_size": "-1.000000"},
]


def test_scrip_master_to_universe():
    rows = parse_scrip_master(MASTER)
    assert [(r["exchange"], r["tradingsymbol"]) for r in rows] == [
        ("NSE", "SBIN"), ("NFO", "SBIN24NOV26FUT"), ("NFO", "SBIN29DEC26FUT"), ("NFO", "NIFTY24NOV26FUT")]
    assert rows[0]["tick_size"] == pytest.approx(0.05) and rows[3]["tick_size"] == pytest.approx(0.10)
    assert rows[1]["expiry"] == date(2026, 11, 24) and rows[1]["lot_size"] == 750
    u = build_universe(rows, DAY, TradingCalendar(), set(), Params(), UniverseConfig())
    eq, fut = u.instruments[EQ_TOK], u.instruments[encode_token(NFO, "35012")]
    assert eq.kind == Kind.EQ and fut.kind == Kind.FUT and eq.linked_token == fut.token
    assert fut.lot_size == 750 and fut.rollover                         # 18..24 Nov: inside the last 5 sessions
    assert u.instruments[encode_token(NFO, "35099")].series == "next"
    assert u.regime == {"NIFTY": encode_token(NFO, "35003")}


def rest_with(handler, tmp_path, **kw) -> AngelRest:
    cfg = AngelConfig(session_file=str(tmp_path / "angel.json"), historical_requests_per_second=1000,
                      scrip_master_url="https://files.example/master.json", **kw)
    return AngelRest(cfg, api_key="APIKEY", client_code="A1234567", pin="1111",
                     totp_secret="GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", transport=httpx.MockTransport(handler))


async def test_rest_login_session_quotes_history_and_master(tmp_path, monkeypatch):
    seen: list[httpx.Request] = []
    master_hits = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        path = req.url.path
        if req.url.host == "files.example":
            master_hits.append(1)
            return httpx.Response(200, text=json.dumps(MASTER))
        body = json.loads(req.content or b"{}")
        if path.endswith("/loginByPassword"):
            assert req.headers["X-PrivateKey"] == "APIKEY" and req.headers["X-UserType"] == "USER"
            assert req.headers["X-SourceID"] == "WEB" and "Authorization" not in req.headers
            assert body["clientcode"] == "A1234567" and body["password"] == "1111" and len(body["totp"]) == 6
            return httpx.Response(200, json={"status": True, "message": "SUCCESS", "data": {
                "jwtToken": "Bearer JWT123", "refreshToken": "R1", "feedToken": "F1"}})
        assert req.headers["Authorization"] == "Bearer JWT123"
        if path.endswith("/market/v1/quote"):
            assert body["mode"] == "FULL"
            fetched = [{"exchange": ex, "symbolToken": tok, "upperCircuit": 110.0, "lowerCircuit": 90.0}
                       for ex, toks in body["exchangeTokens"].items() for tok in toks]
            return httpx.Response(200, json={"status": True, "data": {"fetched": fetched, "unfetched": []}})
        if path.endswith("/getCandleData"):
            assert body["interval"] == "ONE_MINUTE" and len(body["fromdate"]) == 16
            return httpx.Response(200, json={"status": True, "data": [
                [body["fromdate"].replace(" ", "T") + ":00+05:30", 100, 101, 99.5, 100.5, 12000]]})
        return httpx.Response(404, json={"status": False, "message": "nope", "errorcode": "AB0000"})

    monkeypatch.setattr("imbalance.adapters.angel.asyncio.sleep", _no_sleep)
    rest = rest_with(handler, tmp_path)
    assert rest.missing_credentials() == []
    assert await rest.auto_login(DAY)                                   # TOTP generated from the secret
    assert rest.jwt == "JWT123" and rest.feed_token == "F1"            # "Bearer " prefix stripped
    other = rest_with(handler, tmp_path)
    assert other.load_session(DAY) == "JWT123" and other.feed_token == "F1"
    assert other.load_session(date(2026, 11, 19)) is None              # sessions last one day
    # instrument master: downloaded once per day, then served from the cache
    rows = await rest.instrument_rows(tmp_path / "ref", DAY)
    rows2 = await rest.instrument_rows(tmp_path / "ref", DAY)
    assert len(rows) == len(rows2) == 4 and len(master_hits) == 1
    # price bands in batches of 50 tokens
    insts = [Instrument(token=encode_token(NSE, str(1000 + i)), symbol=f"S{i}", underlying=f"S{i}", kind=Kind.EQ)
             for i in range(120)]
    bands = await rest.price_bands(insts)
    assert len(bands) == 120 and bands[insts[0].token] == (90.0, 110.0)
    assert sum(1 for r in seen if r.url.path.endswith("/quote")) == 3
    # 1-minute history in 30-day chunks
    hist = await rest.historical(FUT_TOK, datetime(2026, 9, 1, 9, 15), datetime(2026, 11, 10, 15, 30))
    assert len(hist) == 3 and hist[0]["ts"] == datetime.fromisoformat("2026-09-01T09:15:00+05:30").timestamp()
    # API errors surface with Angel's message
    bad = rest_with(lambda req: httpx.Response(200, json={"status": False, "message": "Invalid totp",
                                                          "errorcode": "AB1050"}), tmp_path)
    with pytest.raises(RuntimeError, match="Invalid totp"):
        await bad.login("123456")
    no_secret = AngelRest(AngelConfig(session_file=str(tmp_path / "x.json")), api_key="k", client_code="c",
                          pin="p", totp_secret="", transport=httpx.MockTransport(handler))
    with pytest.raises(LoginRequired):
        await no_secret.login()
    assert not await no_secret.auto_login(DAY)
    for r in (rest, other, bad, no_secret):
        await r.aclose()


async def _no_sleep(_s):
    return None


async def test_websocket_headers_subscribe_ping_and_reconnect():
    from websockets.asyncio.server import serve

    conns = {"n": 0}
    subs: list[list[dict]] = []
    headers: list[dict] = []
    pings = {"n": 0}

    async def handler(ws):
        conns["n"] += 1
        headers.append({k: ws.request.headers.get(k) for k in ("Authorization", "x-api-key", "x-client-code",
                                                               "x-feed-token")})
        got = [json.loads(await ws.recv()) for _ in range(2)]
        subs.append(got)
        await ws.send(pack_tick(snap_tick()))
        if conns["n"] == 1:
            await ws.close()
            return
        async for msg in ws:
            if msg == "ping":
                pings["n"] += 1
                await ws.send("pong")

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        cfg = AngelConfig(heartbeat_interval_seconds=0.05, heartbeat_timeout_seconds=1.0,
                          reconnect_initial_delay_seconds=0.05)
        kt = AngelTicker("JWT123", "APIKEY", "A1234567", "F1", cfg, ws_url=f"ws://127.0.0.1:{port}")
        statuses, ticks = [], []
        kt.on_status = lambda s, ts, info: statuses.append(s)
        kt.on_ticks = lambda ts: ticks.extend(ts)
        await kt.subscribe([EQ_TOK, FUT_TOK, encode_token(NSE, "2885")])
        task = asyncio.create_task(kt.run())
        for _ in range(100):
            await asyncio.sleep(0.05)
            if conns["n"] >= 2 and pings["n"] >= 2:
                break
        await kt.close()
        await asyncio.wait_for(task, 5)
    assert headers[0] == {"Authorization": "Bearer JWT123", "x-api-key": "APIKEY", "x-client-code": "A1234567",
                          "x-feed-token": "F1"}
    first = subs[0]
    assert all(len(m["correlationID"]) == 10 and m["action"] == 1 and m["params"]["mode"] == 3 for m in first)
    assert [m["params"]["tokenList"] for m in first] == [[{"exchangeType": 1, "tokens": ["2885", "3045"]}],
                                                          [{"exchangeType": 2, "tokens": ["35012"]}]]
    assert subs[1] == first                                            # resubscribed after reconnect
    assert statuses[:3] == ["connected", "disconnected", "reconnected"]
    assert ticks and ticks[0].token == FUT_TOK and ticks[0].ltp == pytest.approx(162.35)
    assert pings["n"] >= 2


async def test_websocket_relogin_after_repeated_auth_failures():
    from websockets.asyncio.server import serve
    from websockets.http11 import Response
    from websockets.datastructures import Headers

    def reject(connection, request):
        return Response(401, "Unauthorized", Headers(), b"")

    calls = {"n": 0}

    async def relogin():
        calls["n"] += 1
        return False

    async with serve(lambda ws: None, "127.0.0.1", 0, process_request=reject) as server:
        port = server.sockets[0].getsockname()[1]
        cfg = AngelConfig(reconnect_initial_delay_seconds=0.01, reconnect_max_delay_seconds=0.02)
        kt = AngelTicker("OLD", "APIKEY", "A1", "F", cfg, ws_url=f"ws://127.0.0.1:{port}", on_auth_failure=relogin)
        await kt.subscribe([EQ_TOK])
        task = asyncio.create_task(kt.run())
        for _ in range(100):
            await asyncio.sleep(0.02)
            if calls["n"] >= 1:
                break
        await kt.close()
        await asyncio.wait_for(task, 5)
    assert calls["n"] >= 1 and not kt.connected


def test_angel_ticks_build_candles():
    inst = Instrument(token=FUT_TOK, symbol="SBIN24NOV26FUT", underlying="SBIN", kind=Kind.FUT, lot_size=750)
    u = Universe(date=DAY, instruments={FUT_TOK: inst})
    from imbalance.baseline import Baseline
    proc = Processor(AppConfig.from_dict({}), u, {FUT_TOK: Baseline.flat(FUT_TOK, 0.5, range(555, 940))},
                     DayInfo.build(DAY, SessionConfig()))
    candles = []
    proc.on_candles = candles.extend
    base = at(DAY, "10:00")
    vol, ct = 1_000_000, 1_000_000 * 160.0
    for i, (dv, px) in enumerate([(0, 160.0), (10_000, 160.5), (20_000, 161.0)]):
        vol += dv
        ct += dv * px
        t = snap_tick()
        t.ts, t.volume, t.atp, t.ltp = base - 5 + i * 20, vol, round(ct / vol, 2), px
        proc.on_clock(t.ts + 0.2)
        proc.on_tick(parse_tick(pack_tick(t), t.ts + 0.2))
    proc.on_clock(base + 62)
    c = [x for x in candles if x.start == base][0]
    assert c.volume == 30_000 and c.turnover_cr == pytest.approx((10_000 * 160.5 + 20_000 * 161.0) / 1e7, rel=0.01)
    assert c.oi_close == 1_234_567


def test_load_dotenv(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('﻿# comment\nANGEL_API_KEY=abc\nexport ANGEL_CLIENT_CODE="A12"\nANGEL_PIN=\'1111\'\n'
                 'EMPTY=\nANGEL_TOTP_SECRET=XYZ # inline comment\nKEEP=fromfile\n', encoding="utf-8")
    for k in ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "EMPTY", "ANGEL_TOTP_SECRET"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("KEEP", "fromenv")
    loaded = load_dotenv(f)
    import os
    assert set(loaded) == {"ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET"}
    assert os.environ["ANGEL_API_KEY"] == "abc" and os.environ["ANGEL_CLIENT_CODE"] == "A12"
    assert os.environ["ANGEL_PIN"] == "1111" and os.environ["ANGEL_TOTP_SECRET"] == "XYZ"
    assert os.environ["KEEP"] == "fromenv" and "EMPTY" not in os.environ
    assert load_dotenv(tmp_path / "missing.env") == []


def test_angel_login_page(tmp_path):
    def handler(req):
        body = json.loads(req.content)
        if body["totp"] == "123456":
            return httpx.Response(200, json={"status": True, "data": {"jwtToken": "J", "refreshToken": "R",
                                                                      "feedToken": "F"}})
        return httpx.Response(200, json={"status": False, "message": "Invalid totp", "errorcode": "AB1050"})

    rest = AngelRest(AngelConfig(session_file=str(tmp_path / "s.json")), api_key="k", client_code="A1234567",
                     pin="p", totp_secret="", transport=httpx.MockTransport(handler))
    state = AppState(ConfigManager(data={}), broker=rest)
    state.status = "login_required"
    client = TestClient(create_app(state))
    assert client.get("/api/status").json()["login_path"] == "/angel/login"
    page = client.get("/angel/login")
    assert page.status_code == 200 and "A1****67" in page.text and "A1234567" not in page.text
    assert client.post("/angel/login", data={"totp": "12ab"}).status_code == 400
    assert client.post("/angel/login", data={"totp": "654321"}).status_code == 502
    ok = client.post("/angel/login", data={"totp": "123456"})
    assert ok.status_code == 200 and state.login_event.is_set()
    assert json.loads((tmp_path / "s.json").read_text())["jwt"] == "J"
    assert client.get("/kite/login").status_code == 404
