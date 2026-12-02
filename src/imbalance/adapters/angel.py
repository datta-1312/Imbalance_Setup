"""Angel One SmartAPI: WebSocket 2.0 market data and REST helpers.

Protocol details follow the official ``smartapi-python`` client (v1.5.5):

* Login: ``POST /rest/auth/angelbroking/user/v1/loginByPassword`` with
  ``{clientcode, password (the PIN), totp}`` → ``jwtToken``, ``refreshToken``,
  ``feedToken``. REST headers: JSON content type, ``X-PrivateKey`` (API key),
  ``X-UserType: USER``, ``X-SourceID: WEB``, client IP/MAC headers, and
  ``Authorization: Bearer <jwt>`` on secured routes.
* Quotes: ``POST /rest/secure/angelbroking/market/v1/quote`` with
  ``{"mode": "FULL", "exchangeTokens": {"NSE": [...], "NFO": [...]}}``.
* Candles: ``POST /rest/secure/angelbroking/historical/v1/getCandleData`` with
  ``{exchange, symboltoken, interval: "ONE_MINUTE", fromdate, todate}``.
* WebSocket: ``wss://smartapisocket.angelone.in/smart-stream`` with headers
  ``Authorization``, ``x-api-key``, ``x-client-code``, ``x-feed-token``;
  subscribe ``{"correlationID", "action": 1, "params": {"mode": 3, "tokenList":
  [{"exchangeType": 1, "tokens": [...]}]}}``; heartbeat text ``ping``/``pong``.
* Binary tick, little-endian, one per message: mode u8, exchange type u8, token
  (25 bytes, NUL-terminated), sequence i64, exchange time i64 (epoch ms), LTP
  i64 (paise) = 51 bytes; quote mode adds last qty, ATP, day volume (i64),
  total buy/sell qty (f64), open/high/low/close (i64) = 123 bytes; snap quote
  adds last-trade time, OI, OI change (i64), ten depth entries of 20 bytes
  (flag u16: non-zero = buy, quantity i64, price i64, orders u16), upper/lower
  circuit and 52-week high/low (i64) = 379 bytes.

Angel One tokens are numeric strings that are unique only within an exchange
segment, so internally a token is ``exchange_type * 10**12 + int(token)``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import struct
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from ..config import AngelConfig
from ..credentials import get_credential, totp_secret_problem
from ..models import Instrument, Tick
from ..timeutil import IST
from .base import MarketDataAdapter

log = logging.getLogger(__name__)

EXCHANGE_TYPES = {"NSE": 1, "NFO": 2, "BSE": 3, "BFO": 4, "MCX": 5, "NCDEX": 7, "CDS": 13}
EXCHANGE_NAMES = {v: k for k, v in EXCHANGE_TYPES.items()}
TOKEN_BASE = 10 ** 12
DERIVATIVE_TYPES = {2, 4, 5, 7, 13}

LOGIN_PATH = "/rest/auth/angelbroking/user/v1/loginByPassword"
QUOTE_PATH = "/rest/secure/angelbroking/market/v1/quote"
CANDLE_PATH = "/rest/secure/angelbroking/historical/v1/getCandleData"
INTERVALS = {"minute": "ONE_MINUTE", "day": "ONE_DAY"}

_HEAD = struct.Struct("<BB25sqqq")      # 51 bytes
_QUOTE = struct.Struct("<qqqddqqqq")    # bytes 51..123
_SNAP = struct.Struct("<qqq")           # bytes 123..147
_DEPTH = struct.Struct("<HqqH")         # 20 bytes x 10, bytes 147..347
_TAIL = struct.Struct("<qqqq")          # bytes 347..379
LTP_LEN, QUOTE_LEN, SNAP_LEN = 51, 123, 379


class LoginRequired(RuntimeError):
    """A TOTP code is needed to log in (no TOTP secret configured)."""


# --------------------------------------------------------------------------- tokens
def encode_token(exchange_type: int, token: str | int) -> int:
    return int(exchange_type) * TOKEN_BASE + int(token)


def decode_token(token: int) -> tuple[int, str]:
    return token // TOKEN_BASE, str(token % TOKEN_BASE)


# --------------------------------------------------------------------------- TOTP (RFC 6238)
def totp_now(secret: str, at: float | None = None, digits: int = 6, step: int = 30) -> str:
    """Time-based one-time password from a base32 secret (what authenticator apps show)."""
    s = re.sub(r"[\s=]+", "", secret).upper()
    key = base64.b32decode(s + "=" * (-len(s) % 8))
    counter = int((time.time() if at is None else at) // step)
    mac = hmac.new(key, counter.to_bytes(8, "big"), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    code = (int.from_bytes(mac[o:o + 4], "big") & 0x7FFFFFFF) % (10 ** digits)
    return f"{code:0{digits}d}"


# --------------------------------------------------------------------------- binary ticks
def _divisor(exchange_type: int) -> float:
    return 1e7 if exchange_type == 13 else 100.0


def _epoch(v: int, fallback: float) -> float:
    if v <= 0:
        return fallback
    return v / 1000.0 if v > 10 ** 11 else float(v)


def parse_tick(data: bytes, recv_ts: float) -> Tick | None:
    """One SmartAPI binary message → Tick (None for anything unrecognised)."""
    if len(data) < LTP_LEN:
        return None
    mode, et, raw, _seq, ets, ltp = _HEAD.unpack_from(data, 0)
    tok = raw.split(b"\x00", 1)[0].decode("ascii", "ignore")
    if not tok.isdigit():
        return None
    d = _divisor(et)
    t = Tick(token=encode_token(et, tok), ts=_epoch(ets, recv_ts), ltp=ltp / d, volume=0, atp=0.0, recv_ts=recv_ts)
    if mode in (2, 3) and len(data) >= QUOTE_LEN:
        ltq, atp, vol, tbq, tsq, o, h, l, c = _QUOTE.unpack_from(data, LTP_LEN)
        t.last_qty, t.atp, t.volume = int(ltq), atp / d, int(vol)
        t.total_buy_qty, t.total_sell_qty = int(tbq), int(tsq)
        t.day_open, t.day_high, t.day_low, t.prev_close = o / d, h / d, l / d, c / d
    if mode == 3 and len(data) >= SNAP_LEN:
        ltt, oi, _oi_chg = _SNAP.unpack_from(data, QUOTE_LEN)
        t.last_trade_ts = _epoch(ltt, 0.0)
        t.oi = int(oi) if et in DERIVATIVE_TYPES else None
        bids: list[tuple[float, int]] = []
        asks: list[tuple[float, int]] = []
        for i in range(10):
            flag, qty, price, _orders = _DEPTH.unpack_from(data, 147 + 20 * i)
            (bids if flag else asks).append((price / d, int(qty)))
        bids.sort(key=lambda x: (x[0] <= 0, -x[0]))
        asks.sort(key=lambda x: (x[0] <= 0, x[0]))
        t.bid_px, t.bid_qty = tuple(p for p, _ in bids[:5]), tuple(q for _, q in bids[:5])
        t.ask_px, t.ask_qty = tuple(p for p, _ in asks[:5]), tuple(q for _, q in asks[:5])
    return t


def pack_tick(t: Tick, mode: int = 3, seq: int = 1, upper: float = 0.0, lower: float = 0.0) -> bytes:
    """Inverse of :func:`parse_tick` (tests and tools)."""
    et, tok = decode_token(t.token)
    d = _divisor(et)
    r = lambda x: int(round(x * d))  # noqa: E731
    out = _HEAD.pack(mode, et, tok.encode("ascii").ljust(25, b"\x00"), seq, int(t.ts * 1000), r(t.ltp))
    if mode == 1:
        return out
    out += _QUOTE.pack(t.last_qty, r(t.atp), t.volume, float(t.total_buy_qty), float(t.total_sell_qty),
                       r(t.day_open), r(t.day_high), r(t.day_low), r(t.prev_close))
    if mode == 2:
        return out
    out += _SNAP.pack(int(t.last_trade_ts * 1000), int(t.oi or 0), 0)
    levels = [(1, q, p) for p, q in zip(t.bid_px, t.bid_qty)] + [(0, q, p) for p, q in zip(t.ask_px, t.ask_qty)]
    levels += [(0, 0, 0.0)] * (10 - len(levels))
    for flag, q, p in levels[:10]:
        out += _DEPTH.pack(flag, int(q), r(p), 1)
    return out + _TAIL.pack(r(upper), r(lower), 0, 0)


# --------------------------------------------------------------------------- instrument master
def _tick_size(v: Any) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.05
    if f <= 0:
        return 0.05
    return round(f / 100.0, 6) if f >= 1 else f      # the master lists tick size in paise


def _expiry(v: Any) -> date | None:
    s = str(v or "").strip()
    for fmt in ("%d%b%Y", "%Y-%m-%d", "%d-%b-%Y", "%d%b%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_scrip_master(rows: Iterable[dict]) -> list[dict]:
    """Angel One's OpenAPIScripMaster.json → rows in the shape the universe
    builder expects (cash EQ shares on NSE, stock and index futures on NFO)."""
    out: list[dict] = []
    for r in rows:
        tok = str(r.get("token") or "").strip()
        if not tok.isdigit():
            continue
        seg = str(r.get("exch_seg") or "").upper()
        itype = str(r.get("instrumenttype") or "").upper()
        sym = str(r.get("symbol") or "").strip()
        tick = _tick_size(r.get("tick_size"))
        if seg == "NSE" and sym.upper().endswith("-EQ") and itype in ("", "EQ"):
            und = sym[:-3].upper()
            out.append({"instrument_token": encode_token(1, tok), "exchange_token": tok, "tradingsymbol": und,
                        "name": str(r.get("name") or und).upper(), "last_price": 0.0, "expiry": None, "strike": 0.0,
                        "tick_size": tick, "lot_size": 1, "instrument_type": "EQ", "segment": "NSE",
                        "exchange": "NSE"})
        elif seg == "NFO" and itype in ("FUTSTK", "FUTIDX"):
            exp = _expiry(r.get("expiry"))
            name = str(r.get("name") or "").upper()
            if exp is None or not name:
                continue
            try:
                lot = int(float(r.get("lotsize") or 1))
            except (TypeError, ValueError):
                lot = 1
            out.append({"instrument_token": encode_token(2, tok), "exchange_token": tok, "tradingsymbol": sym,
                        "name": name, "last_price": 0.0, "expiry": exp, "strike": 0.0, "tick_size": tick,
                        "lot_size": max(1, lot), "instrument_type": "FUT", "segment": "NFO-FUT", "exchange": "NFO"})
    return out


# --------------------------------------------------------------------------- REST
def _mac() -> str:
    return ":".join(re.findall("..", "%012x" % uuid.getnode()))


class AngelRest:
    """Login (PIN + TOTP), session file, instrument master, quotes (price
    bands) and 1-minute history. Credentials come from the environment, .env
    or the OS credential store (see ``imbalance credentials``)."""

    name = "angel"
    label = "Angel One"
    login_path = "/angel/login"

    def __init__(self, cfg: AngelConfig, api_key: str | None = None, client_code: str | None = None,
                 pin: str | None = None, totp_secret: str | None = None, transport=None):
        import httpx

        self.cfg = cfg
        self.api_key = api_key if api_key is not None else get_credential(cfg.api_key_env)
        self.client_code = client_code if client_code is not None else get_credential(cfg.client_code_env)
        self.pin = pin if pin is not None else get_credential(cfg.pin_env)
        self.totp_secret = totp_secret if totp_secret is not None else get_credential(cfg.totp_secret_env)
        problem = totp_secret_problem(self.totp_secret) if self.totp_secret else None
        if problem:
            # e.g. the 6-digit code saved by mistake: ignore it so login asks for the code
            log.warning("ignoring %s: %s. Type the 6-digit code at login instead, or fix it with "
                        "`imbalance credentials set --name %s`", cfg.totp_secret_env, problem, cfg.totp_secret_env)
            self.totp_secret = ""
        self.jwt: str | None = None
        self.refresh_token: str | None = None
        self.feed_token: str | None = None
        self._transport = transport
        self._client = httpx.AsyncClient(base_url=cfg.api_root, timeout=30.0, transport=transport)
        self._last_hist = 0.0
        self._mac = _mac()

    # -- credentials and session ---------------------------------------------
    def missing_credentials(self) -> list[str]:
        need = {self.cfg.api_key_env: self.api_key, self.cfg.client_code_env: self.client_code,
                self.cfg.pin_env: self.pin}
        return [k for k, v in need.items() if not v]

    @property
    def access_token(self) -> str | None:
        return self.jwt

    def _headers(self, auth: bool = True) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json", "X-UserType": "USER",
             "X-SourceID": "WEB", "X-ClientLocalIP": self.cfg.local_ip, "X-ClientPublicIP": self.cfg.public_ip,
             "X-MACAddress": self._mac, "X-PrivateKey": self.api_key}
        if auth and self.jwt:
            h["Authorization"] = f"Bearer {self.jwt}"
        return h

    @staticmethod
    def _data(r) -> Any:
        try:
            payload = r.json()
        except ValueError:
            raise RuntimeError(f"angel one: HTTP {r.status_code}, non-JSON response")
        if r.status_code >= 400 or not payload.get("status", False):
            raise RuntimeError(f"angel one error {r.status_code}: {payload.get('errorcode') or ''} "
                               f"{payload.get('message') or ''}".strip())
        return payload.get("data")

    async def login(self, totp: str | None = None) -> dict:
        code = (totp or "").strip()
        if not code:
            if not self.totp_secret:
                raise LoginRequired("a 6-digit TOTP is needed (or set the TOTP secret for automatic login)")
            code = totp_now(self.totp_secret)
        r = await self._client.post(LOGIN_PATH, headers=self._headers(auth=False),
                                    content=json.dumps({"clientcode": self.client_code, "password": self.pin,
                                                        "totp": code}))
        data = self._data(r) or {}
        jwt = str(data.get("jwtToken") or "")
        self.jwt = jwt[7:] if jwt.lower().startswith("bearer ") else jwt
        self.refresh_token = data.get("refreshToken")
        self.feed_token = data.get("feedToken")
        if not self.jwt or not self.feed_token:
            raise RuntimeError("angel one login returned no jwt/feed token")
        return data

    async def auto_login(self, today: date | None = None) -> bool:
        """Log in without a person when a TOTP secret is configured."""
        if not self.totp_secret or self.missing_credentials():
            return False
        try:
            await self.login()
        except Exception as exc:
            log.error("angel one automatic login failed: %s", exc)
            return False
        self.save_session(today)
        return True

    def save_session(self, today: date | None = None) -> Path:
        p = Path(self.cfg.session_file)
        p.parent.mkdir(parents=True, exist_ok=True)
        today = today or datetime.now(IST).date()
        p.write_text(json.dumps({"date": today.isoformat(), "jwt": self.jwt, "refresh": self.refresh_token,
                                 "feed": self.feed_token, "client_code": self.client_code}), encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:  # pragma: no cover - e.g. some Windows filesystems
            pass
        return p

    def load_session(self, today: date | None = None) -> str | None:
        """Sessions are used only on the day they were created."""
        p = Path(self.cfg.session_file)
        if not p.exists():
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            return None
        today = today or datetime.now(IST).date()
        if d.get("date") != today.isoformat() or not d.get("jwt") or not d.get("feed"):
            return None
        self.jwt, self.refresh_token, self.feed_token = d["jwt"], d.get("refresh"), d["feed"]
        return self.jwt

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- data -------------------------------------------------------------------
    async def instrument_rows(self, ref_dir: str | Path, today: date) -> list[dict]:
        """Today's instrument master (downloaded once per day and cached)."""
        import httpx

        ref = Path(ref_dir)
        ref.mkdir(parents=True, exist_ok=True)
        cache = ref / f"angel-scrip-master-{today.isoformat()}.json"
        if cache.exists():
            raw = cache.read_text(encoding="utf-8")
        else:
            async with httpx.AsyncClient(timeout=120.0, transport=self._transport, follow_redirects=True) as c:
                r = await c.get(self.cfg.scrip_master_url)
                r.raise_for_status()
                raw = r.text
            cache.write_text(raw, encoding="utf-8")
        rows = parse_scrip_master(json.loads(raw))
        if not any(x["instrument_type"] == "FUT" for x in rows):
            raise RuntimeError("angel one instrument master contained no NFO futures; check scrip_master_url")
        return rows

    async def quote(self, exchange_tokens: dict[str, list[str]]) -> list[dict]:
        r = await self._client.post(QUOTE_PATH, headers=self._headers(),
                                    content=json.dumps({"mode": "FULL", "exchangeTokens": exchange_tokens}))
        data = self._data(r) or {}
        return list(data.get("fetched") or [])

    async def price_bands(self, instruments: Iterable[Instrument]) -> dict[int, tuple[float, float]]:
        pairs = []
        for inst in instruments:
            et, tok = decode_token(inst.token)
            if et in EXCHANGE_NAMES:
                pairs.append((EXCHANGE_NAMES[et], tok, inst.token))
        index = {(ex, tok): internal for ex, tok, internal in pairs}
        bands: dict[int, tuple[float, float]] = {}
        n = max(1, self.cfg.quote_batch_size)
        for i in range(0, len(pairs), n):
            batch: dict[str, list[str]] = {}
            for ex, tok, _ in pairs[i:i + n]:
                batch.setdefault(ex, []).append(tok)
            try:
                rows = await self.quote(batch)
            except Exception as exc:
                log.warning("angel one quote batch failed: %s", exc)
                continue
            for q in rows:
                key = (str(q.get("exchange") or "").upper(), str(q.get("symbolToken") or ""))
                lo, hi = q.get("lowerCircuit"), q.get("upperCircuit")
                if key in index and lo and hi:
                    bands[index[key]] = (float(lo), float(hi))
            await asyncio.sleep(0.4)
        return bands

    async def historical(self, token: int, start: datetime, end: datetime, interval: str = "minute",
                         oi: bool = False) -> list[dict]:
        """Candles in chunks of ``historical_days_per_request`` at the configured rate."""
        et, tok = decode_token(token)
        exchange = EXCHANGE_NAMES.get(et)
        if exchange is None:
            raise ValueError(f"unknown exchange type for token {token}")
        out: list[dict] = []
        step = timedelta(days=max(1, self.cfg.historical_days_per_request))
        cur = start
        while cur < end:
            nxt = min(end, cur + step)
            wait = 1.0 / self.cfg.historical_requests_per_second - (time.monotonic() - self._last_hist)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_hist = time.monotonic()
            body = {"exchange": exchange, "symboltoken": tok, "interval": INTERVALS.get(interval, interval),
                    "fromdate": cur.strftime("%Y-%m-%d %H:%M"), "todate": nxt.strftime("%Y-%m-%d %H:%M")}
            r = await self._client.post(CANDLE_PATH, headers=self._headers(), content=json.dumps(body))
            for row in self._data(r) or []:
                out.append({"ts": datetime.fromisoformat(str(row[0])).timestamp(), "open": float(row[1]),
                            "high": float(row[2]), "low": float(row[3]), "close": float(row[4]),
                            "volume": int(row[5] or 0)})
            cur = nxt
        return out

    def make_ticker(self, clock=time.time) -> "AngelTicker":
        return AngelTicker(self.jwt or "", self.api_key, self.client_code, self.feed_token or "", self.cfg,
                           clock=clock, on_auth_failure=self.auto_login if self.totp_secret else None, rest=self)


# --------------------------------------------------------------------------- websocket
class AngelTicker(MarketDataAdapter):
    """SmartAPI WebSocket 2.0 in snap-quote mode with heartbeat, watchdog and
    automatic reconnect + resubscribe; splits large universes across connections."""

    name = "angel"

    def __init__(self, jwt: str, api_key: str, client_code: str, feed_token: str, cfg: AngelConfig,
                 ws_url: str | None = None, clock=time.time,
                 on_auth_failure: Callable[[], Awaitable[bool]] | None = None, rest: AngelRest | None = None):
        super().__init__()
        self.jwt = jwt
        self.api_key = api_key
        self.client_code = client_code
        self.feed_token = feed_token
        self.cfg = cfg
        self.url = ws_url or cfg.ws_url
        self.clock = clock
        self.on_auth_failure = on_auth_failure
        self.rest = rest
        self._stop = asyncio.Event()
        self._conns: list[asyncio.Task] = []
        self.text_messages: list[str] = []

    def headers(self) -> dict[str, str]:
        auth = f"Bearer {self.jwt}" if self.cfg.ws_auth_bearer else self.jwt
        return {"Authorization": auth, "x-api-key": self.api_key, "x-client-code": self.client_code,
                "x-feed-token": self.feed_token}

    def chunks(self) -> list[list[int]]:
        n = self.cfg.max_tokens_per_connection
        groups = [self.tokens[i:i + n] for i in range(0, len(self.tokens), n)]
        if len(groups) > self.cfg.max_connections:
            log.error("universe of %d tokens exceeds %d connections x %d tokens; extra tokens dropped",
                      len(self.tokens), self.cfg.max_connections, n)
            groups = groups[: self.cfg.max_connections]
        return groups or [[]]

    def subscribe_messages(self, tokens: list[int], idx: int = 0) -> list[str]:
        by_type: dict[int, list[str]] = {}
        for t in tokens:
            et, tok = decode_token(t)
            by_type.setdefault(et, []).append(tok)
        msgs = []
        for et in sorted(by_type):
            toks = by_type[et]
            for i in range(0, len(toks), 500):
                msgs.append(json.dumps({"correlationID": f"imb{idx:03d}{len(msgs):04d}"[:10], "action": 1,
                                        "params": {"mode": self.cfg.subscription_mode,
                                                   "tokenList": [{"exchangeType": et, "tokens": toks[i:i + 500]}]}}))
        return msgs

    async def run(self) -> None:
        self._conns = [asyncio.create_task(self._connection(i, g)) for i, g in enumerate(self.chunks())]
        try:
            await self._stop.wait()
        finally:
            for t in self._conns:
                t.cancel()
            await asyncio.gather(*self._conns, return_exceptions=True)

    async def close(self) -> None:
        self._stop.set()

    async def _heartbeat(self, ws) -> None:
        while True:
            await asyncio.sleep(self.cfg.heartbeat_interval_seconds)
            await ws.send("ping")

    async def _connection(self, idx: int, tokens: list[int]) -> None:
        from websockets.asyncio.client import connect

        delay = self.cfg.reconnect_initial_delay_seconds
        first = True
        failures = 0
        while not self._stop.is_set():
            hb: asyncio.Task | None = None
            try:
                async with connect(self.url, additional_headers=self.headers(), max_size=None, ping_interval=None,
                                   open_timeout=30) as ws:
                    self.connected = True
                    failures = 0
                    for m in self.subscribe_messages(tokens, idx):
                        await ws.send(m)
                    self.emit_status("connected" if first else "reconnected", self.clock(), connection=idx)
                    first = False
                    delay = self.cfg.reconnect_initial_delay_seconds
                    hb = asyncio.create_task(self._heartbeat(ws))
                    while not self._stop.is_set():
                        msg = await asyncio.wait_for(ws.recv(), timeout=self.cfg.heartbeat_timeout_seconds)
                        now = self.clock()
                        self.last_message_ts = now
                        if isinstance(msg, (bytes, bytearray)):
                            t = parse_tick(bytes(msg), now)
                            if t is not None:
                                self.emit_ticks([t])
                        elif msg != "pong":
                            self.text_messages = (self.text_messages + [msg])[-50:]
                            log.warning("angel one websocket message: %s", msg[:300])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # refused, closed, heartbeat timeout, auth failure ...
                if self._stop.is_set():
                    break
                was = self.connected
                self.connected = False
                failures += 1
                if was or first:
                    self.emit_status("disconnected", self.clock(), connection=idx, error=type(exc).__name__)
                self.reconnects += 1
                if failures >= 3 and self.on_auth_failure is not None:
                    # an expired session looks like repeated handshake failures: log in again
                    if await self.on_auth_failure() and self.rest is not None:
                        self.jwt, self.feed_token = self.rest.jwt or self.jwt, self.rest.feed_token or self.feed_token
                        failures = 0
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.cfg.reconnect_max_delay_seconds)
            finally:
                if hb is not None:
                    hb.cancel()
