#!/usr/bin/env python3
"""
빗썸 계좌 관리 봇 — 개인 서버(고정 IP)에서 실행합니다.

하는 일
  · 2분마다   체결 확인 → 매수/매도 체결 알림 (매도는 실현 손익까지)
  · 10분마다  계좌 스냅샷(총자산·보유·현금) + 입출금 확인
  · 매일 22시 하루 결산 / 매월 1일 09시 지난달 성적표
  · 텔레그램 메뉴: /account /holdings /perf /trades /orders /goal

보안
  · 빗썸 키는 '조회' 권한만 사용합니다 (주문·출금 기능 없음).
  · 금액·수량은 텔레그램 1:1 대화로만 보내고, 로그에는 남기지 않습니다.
  · 공개 저장소에는 (선택) 종목·평단·비중만 올립니다.
"""
import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import struct
import sys
import threading
import time
import traceback
import uuid as uuidlib
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import requests

KST = timezone(timedelta(hours=9))
API = "https://api.bithumb.com"
AK = os.environ.get("BITHUMB_ACCESS_KEY", "").strip()
SK = os.environ.get("BITHUMB_SECRET_KEY", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GH_REPO = os.environ.get("GITHUB_REPO", "insight-doby/report_coin").strip()
DB_PATH = os.environ.get("COINBOT_DB", "/var/lib/coinbot/coinbot.db")
GOAL_PCT = float(os.environ.get("COINBOT_GOAL_PCT", "30"))     # 연 목표 수익률(%)
REPORT_HOUR = int(os.environ.get("COINBOT_REPORT_HOUR", "22"))  # 하루 결산 시각(KST)
MORNING_HOUR = int(os.environ.get("COINBOT_MORNING_HOUR", "9"))  # 아침 브리핑 시각(KST)
RISK_PCT = float(os.environ.get("COINBOT_RISK_PCT", "1.5"))     # 돌파 추천 한 번 틀릴 때 잃을 계좌 비율(%)
BRK_STOP_PCT = 7.0                                               # 돌파 추천 1차 손절폭(%)
FOLLOW_H = 48                                                    # 추천 후 이 시간 안에 사면 "추천 따라 산 매매"

TP1, TP2, SL = (float(os.environ.get(k, d)) for k, d in
                (("COINBOT_TP1", "3"), ("COINBOT_TP2", "5"), ("COINBOT_SL", "3")))   # 매수 후 안내할 매도·손절 %
LOSS_MIN_KRW = float(os.environ.get("COINBOT_LOSS_MIN_KRW", "300000"))   # 손실 경고 대상: 평가금액 30만원 이상
LOSS_WARN, LOSS_CUT = -5.0, -8.0                                           # 평단 대비 경고 / 정리 권고
BIG_BUY_KRW = float(os.environ.get("COINBOT_BIG_BUY_KRW", "3000000"))      # 큰 금액 매수 경고
MAJOR_KRW = float(os.environ.get("COINBOT_MAJOR_KRW", "1000000"))   # 이 금액 이상 보유만 자세히

FILL_EVERY = 120
SNAP_EVERY = 600
DUST_KRW = 5_000               # 평가금액 이보다 작으면 '보유'로 보지 않음
PUBLIC_MIN_KRW = 10_000        # 공개 보유 목록에 올릴 최소 금액
DONE_STATES = {"ACCEPTED", "DONE", "COMPLETE", "COMPLETED", "SUCCESS", "TRAVEL_RULE_ACCEPTED"}
FW = "　"                  # 전각 공백 (한글 라벨 줄맞춤용)


def log(msg: str):
    print(f"{datetime.now(KST):%m-%d %H:%M:%S} {msg}", flush=True)


def now_ts() -> float:
    return time.time()


def fnum(v, d=0.0) -> float:
    try:
        x = float(v)
        return x if x == x else d
    except (TypeError, ValueError):
        return d


def parse_ts(s) -> float:
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt.timestamp()
    except ValueError:
        return 0.0


def kst(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, KST)


# ───────────────────────── 숫자 표시 ─────────────────────────
def won(v) -> str:
    return f"{fnum(v):,.0f}원"


def man(v, sign=False) -> str:
    """금액을 짧게: 1,234,567 → 123.5만 / 123,456,789 → 1.23억 / 9,800 → 9,800"""
    v = fnum(v)
    s = "+" if sign and v > 0 else ("-" if v < 0 else "")
    a = abs(v)
    if a >= 1e8:
        body = f"{a / 1e8:.2f}".rstrip("0").rstrip(".") + "억"
    elif a >= 1e5:
        body = f"{a / 1e4:,.1f}".removesuffix(".0") + "만"
    else:
        body = f"{a:,.0f}"
    return s + body


def pct(v, digits=1) -> str:
    if v is None:
        return "-"
    return f"{v:+.{digits}f}%"


def price_txt(v) -> str:
    v = fnum(v)
    if v >= 100:
        return f"{v:,.0f}"
    if v >= 1:
        return f"{v:,.2f}"
    return f"{v:.4f}"


def qty(v) -> str:
    """수량: 22,260 / 1.5 / 0.0123 (지수 표기 없이)"""
    v = fnum(v)
    if v >= 1000:
        return f"{v:,.0f}"
    if v >= 1:
        return f"{v:,.4f}".rstrip("0").rstrip(".")
    return f"{v:.8f}".rstrip("0").rstrip(".") or "0"


def tick_round(v: float, up=True) -> float:
    """주문 가격을 넉넉한 호가 단위(실제 호가 단위의 배수)로 맞춤. 매도는 올림, 손절은 내림."""
    import math
    v = float(v)
    for lim, t in ((1e6, 1000), (1e5, 100), (1e4, 10), (1e3, 5), (100, 1), (10, 0.1), (1, 0.01), (0, 0.0001)):
        if v >= lim:
            n = (math.ceil if up else math.floor)(round(v / t, 6))
            return round(n * t, 6)
    return v


def rp(v: float) -> float:
    v = float(v)
    if v >= 1000:
        return float(int(round(v)))
    if v >= 100:
        return round(v, 1)
    if v >= 1:
        return round(v, 2)
    if v >= 0.01:
        return round(v, 4)
    return round(v, 8)


def esc(t: str) -> str:
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def label(t: str, width=3) -> str:
    """한글 라벨을 전각 공백으로 같은 폭으로 맞춤."""
    return t + FW * max(0, width - len(t))


def wrap(text: str, width=36, indent="   ") -> str:
    """폰 한 줄 폭(한글 2칸)에 맞춰 띄어쓰기 기준으로 줄바꿈. ' — ' 는 항상 줄바꿈."""
    out = []
    for part in text.split(" — "):
        line = ""
        for word in part.split(" "):
            cand = (line + " " + word).strip()
            if line and sum(2 if ord(ch) > 0x1100 else 1 for ch in cand) > width:
                out.append(line)
                line = word
            else:
                line = cand
        out.append(line)
    return ("\n" + indent).join(out)


def bar(frac, n=10) -> str:
    """진행 막대 ▓▓▓▓░░░░░░ (0~1)."""
    k = max(0, min(n, round((frac or 0) * n)))
    return "▓" * k + "░" * (n - k)


def boxq(lines) -> str:
    """텔레그램 인용 상자 (왼쪽 세로줄로 강조)."""
    return "<blockquote>" + "\n".join(l for l in lines if l is not None) + "</blockquote>"


def dot(v) -> str:
    if v is None:
        return "⚪"
    return "🟢" if v > 0 else ("🔴" if v < 0 else "⚪")


# ───────────────────────── 빗썸 API ─────────────────────────
class BithumbError(Exception):
    def __init__(self, status, name=""):
        super().__init__(f"HTTP {status} {name}".strip())
        self.status, self.name = status, name


def _pairs(params):
    out = []
    for k, v in (params or {}).items():
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            out += [(f"{k}[]", str(x)) for x in v]
        else:
            out.append((k, str(v)))
    return out


def _jwt(params=None) -> str:
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    payload = {"access_key": AK, "nonce": str(uuidlib.uuid4()), "timestamp": int(time.time() * 1000)}
    pairs = _pairs(params)
    if pairs:
        raw = "&".join(f"{k}={v}" for k, v in pairs)
        payload["query_hash"] = hashlib.sha512(raw.encode()).hexdigest()
        payload["query_hash_alg"] = "SHA512"
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = b64(hmac.new(SK.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def bget(path: str, params=None, private=True):
    pairs = _pairs(params)
    qs = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in pairs)
    url = API + path + (f"?{qs}" if qs else "")
    headers = {"Accept": "application/json"}
    if private:
        headers["Authorization"] = f"Bearer {_jwt(params)}"
    r = requests.get(url, headers=headers, timeout=15)
    if r.status_code != 200:
        name = ""
        try:
            name = str((r.json().get("error") or {}).get("name", ""))[:60]
        except Exception:
            pass
        raise BithumbError(r.status_code, name)        # 응답 본문(금액 포함 가능)은 남기지 않음
    return r.json()


def _tick(markets):
    """시세 조회. 빗썸이 오류를 dict로 돌려주는 경우까지 걸러서 항상 list[dict]로."""
    try:
        data = bget("/v1/ticker", {"markets": markets}, private=False)
    except (BithumbError, requests.RequestException, ValueError):
        return None
    if isinstance(data, dict):
        data = data.get("data") if isinstance(data.get("data"), list) else None
    if not isinstance(data, list):
        return None
    return [t for t in data if isinstance(t, dict)]


_MARKETS = {"t": 0.0, "v": set()}


def krw_markets() -> set:
    """원화마켓에 상장된 코인 목록 (6시간 캐시). 상장폐지·에어드롭 잔여 코인을 미리 걸러 조회를 빠르게."""
    if time.time() - _MARKETS["t"] > 6 * 3600 or not _MARKETS["v"]:
        try:
            data = bget("/v1/market/all", {"isDetails": "false"}, private=False)
            v = {str(m.get("market", "")).split("-")[-1] for m in data
                 if isinstance(m, dict) and str(m.get("market", "")).startswith("KRW-")}
            if v:
                _MARKETS.update(t=time.time(), v=v)
        except (BithumbError, requests.RequestException, ValueError):
            pass
    return _MARKETS["v"]


def fetch_prices(coins) -> dict:
    coins = {c for c in coins if c and c != "KRW"}
    listed = krw_markets()
    if listed:
        coins &= listed
    coins = sorted(coins)
    out = {}
    for i in range(0, len(coins), 40):
        chunk = coins[i:i + 40]
        data = _tick(",".join(f"KRW-{c}" for c in chunk))
        if data is None:                         # 상장폐지·원화마켓 없는 코인 하나 때문에 묶음 전체가 실패하는 경우
            data = []
            for c in chunk:
                data += _tick(f"KRW-{c}") or []
        for t in data:
            out[str(t.get("market", "")).split("-")[-1]] = fnum(t.get("trade_price"))
    return out


# ───────────────────────── 저장소 ─────────────────────────
class DB:
    def __init__(self, path=DB_PATH):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self.c = sqlite3.connect(path, timeout=30)
        self.c.row_factory = sqlite3.Row
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS snaps(ts INTEGER PRIMARY KEY, total REAL, cash REAL);
        CREATE TABLE IF NOT EXISTS flows(id TEXT PRIMARY KEY, ts INTEGER, kind TEXT, coin TEXT, qty REAL, krw REAL);
        CREATE TABLE IF NOT EXISTS orders(uuid TEXT PRIMARY KEY, ts INTEGER, coin TEXT, side TEXT,
                                          volume REAL, funds REAL, fee REAL);
        CREATE TABLE IF NOT EXISTS trades(uuid TEXT PRIMARY KEY, ts INTEGER, coin TEXT, qty REAL, avg REAL,
                                          px REAL, pnl REAL, pct REAL, fee REAL, hold_h REAL);
        CREATE TABLE IF NOT EXISTS pos(coin TEXT PRIMARY KEY, qty REAL, cost REAL, opened INTEGER);
        CREATE TABLE IF NOT EXISTS realized(uuid TEXT PRIMARY KEY, ts INTEGER, coin TEXT, qty REAL, avg REAL,
                                            px REAL, pnl REAL, pct REAL, fee REAL, hold_h REAL);
        """)
        self.c.commit()

    def get(self, k, d=None):
        r = self.c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else d

    def put(self, k, v):
        self.c.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v, ensure_ascii=False)))
        self.c.commit()

    def q(self, sql, args=()):
        return self.c.execute(sql, args).fetchall()

    def x(self, sql, args=()):
        self.c.execute(sql, args)
        self.c.commit()


# ───────────────────────── 텔레그램 ─────────────────────────
def tg(method, **params):
    if not TG_TOKEN:
        return None
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=params,
                          timeout=params.get("timeout", 10) + 10)
        return r.json()
    except Exception as e:
        log(f"텔레그램 오류: {type(e).__name__}")
        return None


def send(text: str):
    if not (TG_TOKEN and TG_CHAT):
        print(text)
        return
    chunks, cur = [], ""
    for para in text.split("\n\n"):                 # 문단 단위로 나눠 HTML 태그가 잘리지 않게
        if cur and len(cur) + len(para) + 2 > 3900:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        chunks.append(cur)
    for c in chunks:
        r = tg("sendMessage", chat_id=TG_CHAT, text=c[:4000], parse_mode="HTML", disable_web_page_preview=True)
        if r is not None and not r.get("ok"):          # 서식 오류면 태그 빼고 다시
            log(f"텔레그램 서식 오류: {str(r.get('description', ''))[:80]}")
            plain = re.sub(r"<[^>]+>", "", c).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
            tg("sendMessage", chat_id=TG_CHAT, text=plain[:4000], disable_web_page_preview=True)


COMMANDS = [
    ("brief", "아침 브리핑 (시장·내 코인·계획선)"),
    ("signals", "추천 성적 (추천대로 vs 내가 한 것)"),
    ("account", "계좌 한눈에 (총자산·손익·목표)"),
    ("check", "계좌 점검 (상태 점수·할 일)"),
    ("holdings", "보유 코인별 수익률"),
    ("perf", "매매 성적 (승률·손익비·낙폭)"),
    ("trades", "최근 매도 기록"),
    ("orders", "걸어둔 주문"),
    ("year", "올해 실질 수익 (금액·수익률)"),
    ("goal", "연 30% 목표 진행"),
    ("history", "불러올 수 있는 가장 오래된 기록"),
    ("lifetime", "평생 순수익"),
    ("years", "연도별 성적"),
    ("coins", "코인별 평생 성적"),
    ("realized", "실현손익 (판 것만 · 기간별)"),
    ("export", "매매 기록 파일 내보내기 (엑셀)"),
    ("trend", "추세 자동매매 (가상) 현황"),
    ("help", "사용법"),
]
WORDS = {
    "trend_stop": ["정지", "멈춰"], "trend_go": ["재개"],
    "trend": ["추세", "자동매매", "가상"],
    "brief": ["브리핑", "아침", "시장"],
    "signals": ["추천성적", "추천 성적", "추천"],
    "year": ["올해", "실질", "연간"],
    "history": ["언제까지", "오래된", "과거", "히스토리"],
    "coins": ["코인별", "종목별"],
    "realized": ["실현", "확정"],
    "export": ["내보내기", "엑셀", "파일", "기록파일"],
    "years": ["연도", "역대", "해마다"],
    "lifetime": ["평생", "전체기간", "총수익"],
    "account": ["계좌", "자산", "잔고", "전체"], "holdings": ["보유", "코인", "종목"],
    "perf": ["성적", "수익", "승률", "성과"], "trades": ["거래", "매도", "기록", "체결"],
    "orders": ["주문", "지정가", "대기"], "goal": ["목표"], "check": ["점검", "상태", "진단"], "help": ["도움", "help", "start", "메뉴"],
}


# ───────────────────────── 계좌 관리 ─────────────────────────
class Bot:
    def __init__(self, db: DB):
        self.db = db
        self.last_err_alert = 0.0
        self.err_count = 0

    # ── 계좌·시세 ──
    def accounts(self):
        acc = bget("/v1/accounts")
        cash, hold = 0.0, {}
        for a in acc:
            cur = str(a.get("currency", "")).upper()
            qty = fnum(a.get("balance")) + fnum(a.get("locked"))
            if cur == "KRW":
                cash = qty
            elif qty > 0:
                hold[cur] = {"qty": qty, "avg": fnum(a.get("avg_buy_price"))}
        return cash, hold

    def state(self):
        """현재 계좌 상태(시세 반영). 금액은 메모리/DB에만."""
        cash, hold = self.accounts()
        prices = fetch_prices(hold.keys())
        rows = {}
        for c, h in hold.items():
            p = prices.get(c)
            if not p:
                continue
            v = h["qty"] * p
            if v < DUST_KRW:
                continue
            cost = h["qty"] * h["avg"]
            rows[c] = {**h, "price": p, "value": v, "pnl": v - cost if h["avg"] else None,
                       "pct": (p / h["avg"] - 1) * 100 if h["avg"] else None}
        total = cash + sum(r["value"] for r in rows.values())
        for r in rows.values():
            r["weight"] = r["value"] / total * 100 if total else 0
        self.remember_avg(hold)
        return {"cash": cash, "hold": rows, "total": total, "ts": now_ts()}

    def remember_avg(self, hold):
        """빗썸이 계산한 평단을 기억 (전량 매도 후에도 직전 평단을 쓰도록 병합 저장)."""
        avg = self.db.get("acct_avg", {}) or {}
        avg.update({c: h["avg"] for c, h in hold.items() if h["avg"]})
        self.db.put("acct_avg", avg)

    # ── 체결 ──
    def _orders(self, params, pages=1):
        try:
            return self._orders_raw(params, pages)
        except BithumbError as e:
            if e.status != 400 or "market" in params:
                raise
        out = []                                  # 마켓 지정이 필요한 경우: 아는 코인별로 조회
        coins = set((self.db.get("acct_avg", {}) or {}).keys()) | {r[0] for r in self.db.q("SELECT coin FROM pos")}
        for c in sorted(coins):
            try:
                out += self._orders_raw({**params, "market": f"KRW-{c}"}, pages)
            except BithumbError:
                pass
        return out

    def _orders_raw(self, params, pages):
        out = []
        for page in range(1, pages + 1):
            data = bget("/v1/orders", {**params, "page": page, "limit": 100, "order_by": "desc"})
            out += data or []
            if not data or len(data) < 100:
                break
        return out

    def _detail(self, u):
        for i in range(3):
            try:
                time.sleep(0.15)
                o = bget("/v1/order", {"uuid": u})
                break
            except BithumbError as e:
                if e.status != 429 or i == 2:
                    raise
                time.sleep(2)
        trades = o.get("trades") or []
        vol = fnum(o.get("executed_volume")) or sum(fnum(t.get("volume")) for t in trades)
        funds = sum(fnum(t.get("funds")) or fnum(t.get("price")) * fnum(t.get("volume")) for t in trades)
        if not funds and vol:
            funds = vol * fnum(o.get("price"))
        ts = max([parse_ts(t.get("created_at")) for t in trades] or [0]) or parse_ts(o.get("created_at"))
        mk = str(o.get("market", ""))
        return {"uuid": o.get("uuid", u), "market": mk, "coin": mk.split("-")[-1], "side": o.get("side"),
                "state": o.get("state"), "volume": vol, "funds": funds, "fee": fnum(o.get("paid_fee")), "ts": ts}

    def sync_fills(self, notify=True, backfill=False):
        if not backfill:
            try:
                self.remember_avg(self.accounts()[1])
            except BithumbError:
                pass
        known = set(r[0] for r in self.db.q("SELECT uuid FROM orders"))
        prev_open = set(self.db.get("open_orders", []))
        open_now = self._orders({"state": "wait"}, pages=3)
        self.db.put("open_orders", [o.get("uuid") for o in open_now])
        self.db.put("open_orders_full", [
            {"coin": str(o.get("market", "")).split("-")[-1], "side": o.get("side"), "price": fnum(o.get("price")),
             "vol": fnum(o.get("remaining_volume") or o.get("volume")), "ts": parse_ts(o.get("created_at"))}
            for o in open_now])
        cand = prev_open - {o.get("uuid") for o in open_now}
        recent = self._orders({"states": ["done", "cancel"]}, pages=60 if backfill else 1)
        for o in recent:
            if fnum(o.get("executed_volume")) > 0:
                cand.add(o.get("uuid"))
        cand -= known
        fills = []
        for u in cand:
            if not u:
                continue
            try:
                d = self._detail(u)
            except BithumbError as e:
                log(f"주문 상세 실패: {e}")
                continue
            if d["volume"] > 0 and d["market"].startswith("KRW-") and d["state"] != "wait":
                fills.append(d)
        fills.sort(key=lambda d: d["ts"])
        fresh_after = now_ts() - 30 * 60                 # 30분 넘게 지난 체결은 조용히 기록만
        for d in fills:
            self.apply_fill(d, notify=notify and not backfill and d["ts"] >= fresh_after, prefer_replay=backfill)
        if fills:
            log(f"체결 {len(fills)}건 반영")
        return fills

    def _pos(self, coin):
        r = self.db.q("SELECT qty,cost,opened FROM pos WHERE coin=?", (coin,))
        return dict(r[0]) if r else {"qty": 0.0, "cost": 0.0, "opened": None}

    def _save_pos(self, coin, p):
        if p["qty"] <= 1e-12:
            self.db.x("DELETE FROM pos WHERE coin=?", (coin,))
        else:
            self.db.x("INSERT OR REPLACE INTO pos VALUES(?,?,?,?)", (coin, p["qty"], p["cost"], p["opened"]))

    def apply_fill(self, d, notify=True, prefer_replay=False):
        coin, vol, funds, fee, ts = d["coin"], d["volume"], d["funds"], d["fee"], d["ts"]
        px = funds / vol if vol else 0
        p = self._pos(coin)
        msg = None
        if d["side"] == "bid":
            if p["qty"] <= 1e-12:
                p["opened"] = int(ts)
            old_avg = p["cost"] / p["qty"] if p["qty"] > 0 else None
            old_cost = p["cost"]
            p["qty"] += vol
            p["cost"] += funds + fee
            new_avg = p["cost"] / p["qty"]
            avg_txt = (f"평단 {price_txt(old_avg)} → <b>{price_txt(new_avg)}</b>" if old_avg
                       else f"평단 <b>{price_txt(new_avg)}</b> (새로 매수)")
            warn = ""
            if funds >= BIG_BUY_KRW:
                ok_amt = 100000 / 0.05                               # 손절 -5%에 10만원만 잃는 금액
                warn += ("\n\n" + f"💰 <b>큰 금액 매수</b> ({man(funds)}원)\n"
                         + boxq([f"손절 -5%면 {man(-funds * 0.05, True)}원",
                                 f"10만원만 잃으려면 {man(ok_amt)}원까지가 적당해요"]))
            if old_avg and px < old_avg * 0.995:                  # 손실 중인 코인을 더 산 경우 (물타기)
                hist = self.db.get("avgdown", {}) or {}
                month0 = self.bounds(ts)["month"]
                times = [t for t in hist.get(coin, []) if t >= month0] + [int(ts)]
                hist[coin] = times
                self.db.put("avgdown", hist)
                loss_now = p["qty"] * px - p["cost"]
                warn += ("\n\n" + f"⚠️ <b>손실 중 추가 매수</b> (이번 달 {len(times)}번째)\n"
                        + boxq([f"사기 전 {pct((px / old_avg - 1) * 100)} 손실 중이었어요",
                                f"이 코인에 들어간 돈 {man(old_cost)} → {man(p['cost'])}원",
                                f"지금 손실 {man(loss_now, True)}원 · 평단 회복까지 {pct((new_avg / px - 1) * 100)} 필요",
                                f"손절 -5%면 {man(-p['cost'] * 0.05, True)}원 (평단 {price_txt(new_avg)} 기준)"]))
            msg = (f"🟢 <b>매수 체결 · {coin}</b>\n{price_txt(px)}원 × {qty(vol)}개 = {won(funds)}\n{avg_txt}{warn}\n\n"
                   f"<b>바로 걸어 두기</b> <i>(평단 기준)</i>\n"
                   + boxq([f"매도 +{TP1:g}% <b>{price_txt(tick_round(new_avg * (1 + TP1 / 100)))}원</b> · 절반",
                           f"매도 +{TP2:g}% <b>{price_txt(tick_round(new_avg * (1 + TP2 / 100)))}원</b> · 나머지",
                           f"손절 -{SL:g}% <b>{price_txt(tick_round(new_avg * (1 - SL / 100), up=False))}원</b> · 알림 오면 바로"])
                   )
        else:
            proceeds = funds - fee
            replay_avg = p["cost"] / p["qty"] if p["qty"] >= vol * 0.98 and p["qty"] > 0 else None
            acct_avg = (self.db.get("acct_avg", {}) or {}).get(coin)
            avg = (replay_avg or acct_avg) if prefer_replay else (acct_avg or replay_avg)
            pnl = proceeds - avg * vol if avg else None
            pc = pnl / (avg * vol) * 100 if avg else None
            hold_h = (ts - p["opened"]) / 3600 if p.get("opened") else None
            self.db.x("INSERT OR REPLACE INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (d["uuid"], int(ts), coin, vol, avg, px, pnl, pc, fee, hold_h))
            take = min(vol, p["qty"])
            if p["qty"] > 0:
                p["cost"] -= p["cost"] / p["qty"] * take
                p["qty"] -= take
            if p["qty"] * px < DUST_KRW:
                p = {"qty": 0.0, "cost": 0.0, "opened": None}
            left = "전량 매도" if p["qty"] <= 1e-12 else f"남은 {qty(p['qty'])}개"
            if pnl is not None:
                msg = (f"{'🔵' if pnl >= 0 else '🔴'} <b>매도 체결 · {coin}</b> ({left})\n"
                       f"{price_txt(px)}원 × {qty(vol)}개 = {won(funds)}\n"
                       f"수익 <b>{pct(pc, 2)}</b> · {man(pnl, True)}원 (수수료 포함)"
                       + (f" · {hold_h / 24:.1f}일 보유" if hold_h else ""))
            else:
                msg = f"🔵 <b>매도 체결 · {coin}</b> ({left})\n{price_txt(px)}원 × {qty(vol)}개 = {won(funds)}"
        self._save_pos(coin, p)
        self.db.x("INSERT OR REPLACE INTO orders VALUES(?,?,?,?,?,?,?)",
                  (d["uuid"], int(ts), coin, d["side"], vol, funds, fee))
        try:
            extra = self.follow_on_fill(coin, d["side"], ts, px, p["qty"])
        except Exception as e:
            log(f"추천 연결 실패: {type(e).__name__}")
            extra = ""
        if notify and msg:
            send(msg + extra)

    def reconcile(self, st):
        """체결 기록으로 만든 보유를 실제 계좌(빗썸 평단)에 맞춤 — 외부 입출금·기록 누락 보정."""
        held = st["hold"]
        for r in self.db.q("SELECT coin FROM pos"):
            if r[0] not in held:
                self.db.x("DELETE FROM pos WHERE coin=?", (r[0],))
        for c, h in held.items():
            p = self._pos(c)
            if p["qty"] <= 0 or abs(p["qty"] - h["qty"]) / h["qty"] > 0.01:
                p["qty"] = h["qty"]
                p["cost"] = h["qty"] * (h["avg"] or h["price"])
                p["opened"] = p.get("opened") or int(st["ts"])
                self._save_pos(c, p)

    # ── 입출금 ──
    def sync_flows(self, prices, notify=True):
        start = self.db.get("start_ts")
        missing = []
        new = []
        for path, kind, sign in (("/v1/deposits/krw", "입금", 1), ("/v1/withdraws/krw", "출금", -1),
                                 ("/v1/deposits", "코인 입금", 1), ("/v1/withdraws", "코인 출금", -1)):
            try:
                items = bget(path, {"limit": 100, "order_by": "desc"}) or []
            except BithumbError as e:
                if e.status in (401, 403):
                    missing.append(kind)
                continue
            for it in items:
                if str(it.get("state", "")).upper() not in DONE_STATES:
                    continue
                ts = parse_ts(it.get("done_at") or it.get("created_at"))
                fid = f"{path}:{it.get('uuid') or it.get('txid')}"
                if start is None or ts < start or self.db.q("SELECT 1 FROM flows WHERE id=?", (fid,)):
                    continue
                coin = str(it.get("currency", "KRW")).upper()
                amt = fnum(it.get("amount"))
                if coin == "KRW":
                    krw = amt
                else:
                    p = prices.get(coin) or fetch_prices([coin]).get(coin, 0)
                    krw = amt * p
                self.db.x("INSERT INTO flows VALUES(?,?,?,?,?,?)", (fid, int(ts), kind, coin, amt, sign * krw))
                new.append((kind, coin, amt, krw))
        self.db.put("flow_perm_missing", missing)
        for kind, coin, amt, krw in new:
            log(f"{kind} 확인 1건")
            if notify:
                what = won(krw) if coin == "KRW" else f"{coin} {qty(amt)}개 (약 {won(krw)})"
                send(f"<b>{kind} 확인</b> · {what}\n수익률 계산에서는 빼고 계산합니다.")

    # ── 스냅샷 ──
    def snapshot(self, notify=True):
        st = self.state()
        if self.db.get("start_ts") is None:
            self.db.put("start_ts", int(st["ts"]))
        self.sync_flows({c: h["price"] for c, h in st["hold"].items()}, notify=notify)
        self.db.x("INSERT OR REPLACE INTO snaps VALUES(?,?,?)", (int(st["ts"]), st["total"], st["cash"]))
        self.reconcile(st)
        self.db.put("last_state", st)
        log(f"스냅샷: 보유 {len(st['hold'])}종목")
        if notify:
            try:
                self.watch_losses(st)
            except Exception as e:
                log(f"손실 점검 실패: {type(e).__name__}")
            for fn in (self.announce_signals, self.watch_follow):
                try:
                    fn(st)
                except Exception as e:
                    log(f"추천 안내 실패({fn.__name__}): {type(e).__name__}")
        if GH_TOKEN:
            try:
                self.publish_public(st)
            except Exception as e:
                log(f"공개 보유목록 갱신 실패: {type(e).__name__}")
        return st

    # ── 수익률 계산 (입출금 제외, 시간가중) ──
    def curve(self):
        snaps = [(r["ts"], r["total"]) for r in self.db.q("SELECT ts,total FROM snaps ORDER BY ts")]
        flows = [(r["ts"], r["krw"]) for r in self.db.q("SELECT ts,krw FROM flows ORDER BY ts")]
        idx, out, fi, prev = 1.0, [], 0, None
        for ts, tot in snaps:
            f = 0.0
            while fi < len(flows) and flows[fi][0] <= ts:
                if prev is not None:
                    f += flows[fi][1]
                fi += 1
            if prev is not None and prev[1] > 0:
                idx *= (tot - f) / prev[1]
            out.append((ts, tot, idx))
            prev = (ts, tot)
        return out, flows

    def period(self, t_from, curve=None, flows=None):
        if curve is None:
            curve, flows = self.curve()
        if not curve:
            return None
        base = None
        for row in curve:
            if row[0] <= t_from:
                base = row
            else:
                break
        base = base or curve[0]
        end = curve[-1]
        fsum = sum(k for ts, k in flows if base[0] < ts <= end[0])
        return {"pnl": end[1] - base[1] - fsum, "ret": (end[2] / base[2] - 1) * 100 if base[2] else 0,
                "from": base[0]}

    def drawdown(self, curve):
        peak, mdd = 0.0, 0.0
        for _, _, i in curve:
            peak = max(peak, i)
            mdd = min(mdd, i / peak - 1)
        cur = curve[-1][2] / peak - 1 if curve and peak else 0
        return mdd * 100, cur * 100

    def realized_rows(self, t_from=0, t_to=None):
        """주식 앱처럼 매도 한 건씩의 확정 손익. 2017년부터 전체 기록 + 그 뒤 실시간 체결."""
        t_to = t_to or 2 ** 40
        life = self.db.get("lifetime") or {}
        cut = int(life.get("computed", 0)) if self.db.q("SELECT 1 FROM realized LIMIT 1") else 0
        rows = self.db.q("SELECT * FROM realized WHERE ts>=? AND ts<? AND ts<=? AND pct IS NOT NULL",
                         (t_from, t_to, cut))
        rows += self.db.q("SELECT * FROM trades WHERE ts>=? AND ts<? AND ts>? AND pct IS NOT NULL",
                          (t_from, t_to, cut))
        return sorted(rows, key=lambda r: r["ts"])

    def stats(self, t_from=0):
        rows = self.realized_rows(t_from)
        n = len(rows)
        wins = [r for r in rows if r["pnl"] > 0]
        losses = [r for r in rows if r["pnl"] <= 0]
        gw = sum(r["pnl"] for r in wins)
        gl = -sum(r["pnl"] for r in losses)
        holds = [r["hold_h"] for r in rows if r["hold_h"]]
        fee = sum(r[0] or 0 for r in self.db.q("SELECT fee FROM orders WHERE ts>=?", (t_from,)))
        return {
            "n": n, "w": len(wins), "l": len(losses), "wr": len(wins) / n * 100 if n else None,
            "pnl": gw - gl, "avg_w": sum(r["pct"] for r in wins) / len(wins) if wins else None,
            "avg_l": sum(r["pct"] for r in losses) / len(losses) if losses else None,
            "pf": gw / gl if gl else (None if not gw else float("inf")),
            "exp": sum(r["pct"] for r in rows) / n if n else None,
            "hold_d": sum(holds) / len(holds) / 24 if holds else None, "fee": fee,
            "best": max(rows, key=lambda r: r["pct"]) if rows else None,
            "worst": min(rows, key=lambda r: r["pct"]) if rows else None,
        }

    def bounds(self, now=None):
        d = kst(now or now_ts())
        day = d.replace(hour=0, minute=0, second=0, microsecond=0)
        return {"day": day.timestamp(), "week": (day - timedelta(days=d.weekday())).timestamp(),
                "month": day.replace(day=1).timestamp(), "year": day.replace(month=1, day=1).timestamp()}

    def goal(self, curve, flows):
        """연 목표: 올해 실질 수익(1/1부터)이 있으면 그걸로, 없으면 기록 시작 후 1년 기준."""
        if not curve:
            return None
        b = self.bounds()
        st = self.db.get("last_state")
        y = self.ytd(st) if st else None
        if y and y["ret"] is not None and not y["warn"]:
            end = kst(now_ts()).replace(month=12, day=31, hour=23, minute=59).timestamp()
            target = ((1 + GOAL_PCT / 100) ** (y["days"] / 365) - 1) * 100
            months_left = max((end - now_ts()) / 86400 / 30.44, 0.25)
            need_total = (1 + GOAL_PCT / 100) / (1 + y["ret"] / 100)
            m = self.period(b["month"], curve, flows)
            return {"ret": y["ret"], "pnl": y["pnl"], "target": target, "gap": y["ret"] - target, "days": y["days"],
                    "need_m": (need_total ** (1 / months_left) - 1) * 100 if need_total > 0 else None,
                    "month": m["ret"], "month_goal": ((1 + GOAL_PCT / 100) ** (1 / 12) - 1) * 100,
                    "since": b["year"], "end": end}
        first, now = curve[0][0], now_ts()
        if now - first < 365 * 86400:
            start, end = first, first + 365 * 86400
        else:
            start = max(first, b["year"])
            end = kst(now).replace(month=12, day=31, hour=23, minute=59).timestamp()
        y = self.period(start, curve, flows)
        days = max((curve[-1][0] - start) / 86400, 0.0)
        target = ((1 + GOAL_PCT / 100) ** (days / 365) - 1) * 100
        months_left = max((end - now) / 86400 / 30.44, 0.25)
        need_total = (1 + GOAL_PCT / 100) / (1 + y["ret"] / 100)
        need_m = (need_total ** (1 / months_left) - 1) * 100 if need_total > 0 else None
        month_goal = ((1 + GOAL_PCT / 100) ** (1 / 12) - 1) * 100
        m = self.period(b["month"], curve, flows)
        return {"ret": y["ret"], "pnl": y["pnl"], "target": target, "gap": y["ret"] - target, "days": days,
                "need_m": need_m, "month": m["ret"], "month_goal": month_goal, "since": start, "end": end}


    # ── 올해 실질 수익 (1월 1일 자산을 체결·입출금 기록으로 역산) ──
    def _paged(self, path, params, until_ts, ts_keys=("created_at",), max_pages=60):
        out = []
        for page in range(1, max_pages + 1):
            try:
                data = bget(path, {**params, "page": page, "limit": 100, "order_by": "desc"}) or []
            except BithumbError as e:
                if e.status in (401, 403):
                    raise
                break
            if not isinstance(data, list):
                break
            out += [x for x in data if isinstance(x, dict)]
            oldest = min([parse_ts(next((x.get(k) for k in ts_keys if x.get(k)), None)) for x in data] or [0])
            if len(data) < 100 or (oldest and oldest < until_ts):
                break
        return out

    @staticmethod
    def _close_on(coin, day_end_ts):
        """그날 종가 (KST 자정 직전). 없으면 None."""
        to = kst(day_end_ts).strftime("%Y-%m-%dT%H:%M:%S")
        try:
            data = bget("/v1/candles/days", {"market": f"KRW-{coin}", "to": to, "count": 1}, private=False)
            if isinstance(data, list) and data and isinstance(data[0], dict):
                return fnum(data[0].get("trade_price")) or None
        except (BithumbError, requests.RequestException, ValueError):
            pass
        return None

    def compute_ytd(self):
        b = self.bounds()
        y0 = b["year"]
        warn = []
        # 1) 올해 체결: 목록을 1월 1일 이전까지 넘겨보고, 표에 없는 체결은 상세 조회해서 기록만 (알림·손익 계산 없음)
        known = {r[0] for r in self.db.q("SELECT uuid FROM orders")}
        lst = self._paged("/v1/orders", {"states": ["done", "cancel"]}, y0)
        for o in lst:
            u = o.get("uuid")
            if not u or u in known or fnum(o.get("executed_volume")) <= 0:
                continue
            try:
                d = self._detail(u)
            except BithumbError:
                warn.append("일부 체결 상세를 못 불러옴")
                continue
            if d["volume"] > 0 and d["market"].startswith("KRW-"):
                self.db.x("INSERT OR IGNORE INTO orders VALUES(?,?,?,?,?,?,?)",
                          (d["uuid"], int(d["ts"]), d["coin"], d["side"], d["volume"], d["funds"], d["fee"]))
        if len(lst) >= 60 * 100:
            warn.append("체결 기록이 너무 많아 일부만 반영")
        orders = self.db.q("SELECT * FROM orders WHERE ts>=?", (y0,))
        # 2) 올해 입출금
        flows = []
        for path, sign in (("/v1/deposits/krw", 1), ("/v1/withdraws/krw", -1), ("/v1/deposits", 1), ("/v1/withdraws", -1)):
            try:
                items = self._paged(path, {}, y0, ts_keys=("done_at", "created_at"))
            except BithumbError:
                warn.append("입출금 조회 권한 없음 — 입금이 수익으로 잡힐 수 있음")
                continue
            for it in items:
                if str(it.get("state", "")).upper() not in DONE_STATES:
                    continue
                ts = parse_ts(it.get("done_at") or it.get("created_at"))
                if ts < y0:
                    continue
                flows.append({"ts": ts, "coin": str(it.get("currency", "KRW")).upper(), "amt": fnum(it.get("amount")),
                              "fee": fnum(it.get("fee")), "sign": sign})
        # 3) 지금 잔고에서 거꾸로 1월 1일 잔고 계산
        cash, hold = self.accounts()
        qty0 = {c: h["qty"] for c, h in hold.items()}
        fees = 0.0
        for o in orders:
            c, v, f, fee = o["coin"], o["volume"], o["funds"], o["fee"] or 0
            fees += fee
            if o["side"] == "bid":
                cash += f + fee
                qty0[c] = qty0.get(c, 0) - v
            else:
                cash -= f - fee
                qty0[c] = qty0.get(c, 0) + v
        dep = wd = 0.0
        fl_krw = []
        for fl in flows:
            if fl["coin"] == "KRW":
                val = fl["amt"]
                cash += -fl["amt"] if fl["sign"] > 0 else fl["amt"] + fl["fee"]
            else:
                qty0[fl["coin"]] = qty0.get(fl["coin"], 0) + (-fl["amt"] if fl["sign"] > 0 else fl["amt"] + fl["fee"])
                day_end = kst(fl["ts"]).replace(hour=0, minute=0, second=0).timestamp() + 86400
                val = fl["amt"] * (self._close_on(fl["coin"], day_end) or 0)
            fl_krw.append((fl["ts"], fl["sign"] * val))
            if fl["sign"] > 0:
                dep += val
            else:
                wd += val
        # 4) 1월 1일 시가로 평가
        listed = krw_markets()
        e0 = max(cash, 0.0)
        if cash < -1000:
            warn.append("1월 1일 현금 추정이 음수 — 기록 일부 누락 가능")
        for c, q in qty0.items():
            if q < 0:
                if q * (fetch_prices([c]).get(c) or 0) < -5000:
                    warn.append(f"{c} 수량 역산 불일치")
                continue
            if q <= 0 or (listed and c not in listed):
                continue
            p0 = self._close_on(c, y0)
            if p0:
                e0 += q * p0
        res = {"y0": y0, "e0": e0, "flows": fl_krw, "dep": dep, "wd": wd, "fees": fees,
               "computed": now_ts(), "warn": sorted(set(warn)), "n_orders": len(orders)}
        self.db.put("ytd", res)
        log(f"올해 실질 수익 기준 계산 완료 (체결 {len(orders)}건, 입출금 {len(flows)}건)")
        return res

    def ytd(self, st):
        """올해 수익 금액·수익률 (수정 디에츠: 입출금 시점 가중)."""
        y = self.db.get("ytd")
        if not y or y.get("y0") != self.bounds()["year"] or not st:
            return None
        flows = list(map(tuple, y["flows"]))
        flows += [(r["ts"], r["krw"]) for r in self.db.q("SELECT ts,krw FROM flows WHERE ts>?", (y["computed"],))]
        now = st["ts"]
        span = max(now - y["y0"], 1)
        net = sum(k for _, k in flows)
        pnl = st["total"] - y["e0"] - net
        base = y["e0"] + sum(k * (now - ts) / span for ts, k in flows)
        dep = sum(k for _, k in flows if k > 0)
        wd = -sum(k for _, k in flows if k < 0)
        return {"pnl": pnl, "ret": pnl / base * 100 if base > 0 else None, "e0": y["e0"], "now": st["total"],
                "net": net, "dep": dep, "wd": wd, "fees": y["fees"], "warn": y.get("warn", []),
                "days": span / 86400, "year": kst(y["y0"]).year}

    def block_ytd(self, st):
        y = self.ytd(st)
        if not y:
            return "<b>올해 실질 수익</b>\n계산 준비 중이에요 (처음 한 번 몇 분 걸려요)"
        lines = [f"<b>{y['year']}년 실질 수익</b>",
                 "<i>1/1~지금 · 입출금 제외</i>",
                 boxq([f"{dot(y['pnl'])} 수익 금액 <b>{man(y['pnl'], True)}원</b>",
                        f"수익률 <b>{pct(y['ret'])}</b>",
                        (f"{bar(max(y['ret'] or 0, 0) / GOAL_PCT)} 연 {GOAL_PCT:.0f}% 중 "
                         f"{max(y['ret'] or 0, 0) / GOAL_PCT * 100:.0f}%") if y["ret"] is not None else None]),
                 f"1/1 자산(추정) {man(y['e0'])}원",
                 f"지금 자산 {man(y['now'])}원",
                 f"올해 입금 {man(y['dep'])}원",
                 f"올해 출금 {man(y['wd'])}원",
                 f"올해 수수료 {won(y['fees'])}"]
        if y["warn"]:
            lines.append("<i>⚠️ " + esc(" · ".join(y["warn"])) + "</i>")
        return "\n".join(lines)


    # ── 평생 순수익 · 연도별 성적 (전체 체결·입출금으로 매년 1/1 자산 역산) ──
    def compute_lifetime(self, notify=False):
        t0 = now_ts()
        warn = set()
        # 1) 전체 체결 (표에 없는 것만 상세 조회, 기록만)
        known = {r[0] for r in self.db.q("SELECT uuid FROM orders")}
        lst = self._paged("/v1/orders", {"states": ["done", "cancel"]}, 0, max_pages=400)
        if len(lst) >= 400 * 100:
            warn.add("체결 기록이 4만 건을 넘어 일부만 반영")
        for o in lst:
            u = o.get("uuid")
            if not u or u in known or fnum(o.get("executed_volume")) <= 0:
                continue
            try:
                d = self._detail(u)
            except BithumbError:
                warn.add("일부 체결 상세를 못 불러옴")
                continue
            if d["volume"] > 0 and d["market"].startswith("KRW-"):
                self.db.x("INSERT OR IGNORE INTO orders VALUES(?,?,?,?,?,?,?)",
                          (d["uuid"], int(d["ts"]), d["coin"], d["side"], d["volume"], d["funds"], d["fee"]))
        orders = [dict(r) for r in self.db.q("SELECT * FROM orders ORDER BY ts")]
        # 2) 전체 입출금
        flows = []
        for path, sign in (("/v1/deposits/krw", 1), ("/v1/withdraws/krw", -1), ("/v1/deposits", 1), ("/v1/withdraws", -1)):
            try:
                items = self._paged(path, {}, 0, ts_keys=("done_at", "created_at"), max_pages=200)
            except BithumbError:
                warn.add("입출금 조회 권한 없음")
                continue
            for it in items:
                if str(it.get("state", "")).upper() not in DONE_STATES:
                    continue
                ts = parse_ts(it.get("done_at") or it.get("created_at"))
                if ts:
                    flows.append({"ts": ts, "coin": str(it.get("currency", "KRW")).upper(), "amt": fnum(it.get("amount")),
                                  "fee": fnum(it.get("fee")), "sign": sign})
        flows.sort(key=lambda f: f["ts"])
        closes = {}

        def close(coin, ts):
            day = kst(ts).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            key = (coin, day)
            if key not in closes:
                closes[key] = self._close_on(coin, day)
            return closes[key]

        for f in flows:
            if f["coin"] == "KRW":
                f["krw"] = f["amt"]
            else:
                p = close(f["coin"], f["ts"] + 86400)
                if not p:
                    warn.add("가격을 못 구한 코인 입출금 있음")
                f["krw"] = f["amt"] * (p or 0)
        self.db.put("life_flows", flows)
        # 3) 지금 잔고에서 시간을 거꾸로 돌리며 매년 1월 1일 잔고 기록
        cash, hold = self.accounts()
        qty = {c: h["qty"] for c, h in hold.items()}
        first_ts = min([o["ts"] for o in orders] + [f["ts"] for f in flows] or [now_ts()])
        y_now = kst(now_ts()).year
        years = list(range(kst(first_ts).year, y_now + 1))
        bounds = {y: datetime(y, 1, 1, tzinfo=KST).timestamp() for y in years}
        events = [("o", o["ts"], o) for o in orders] + [("f", f["ts"], f) for f in flows]
        events.sort(key=lambda e: -e[1])
        snaps, todo = {}, sorted(years, reverse=True)
        for kind, ts, e in events:
            while todo and ts < bounds[todo[0]]:
                snaps[todo.pop(0)] = (cash, dict(qty))
            if kind == "o":
                if e["side"] == "bid":
                    cash += e["funds"] + (e["fee"] or 0)
                    qty[e["coin"]] = qty.get(e["coin"], 0) - e["volume"]
                else:
                    cash -= e["funds"] - (e["fee"] or 0)
                    qty[e["coin"]] = qty.get(e["coin"], 0) + e["volume"]
            elif e["coin"] == "KRW":
                cash += -e["amt"] if e["sign"] > 0 else e["amt"] + e["fee"]
            else:
                qty[e["coin"]] = qty.get(e["coin"], 0) + (-e["amt"] if e["sign"] > 0 else e["amt"] + e["fee"])
        for y in todo:
            snaps[y] = (cash, dict(qty))
        listed = krw_markets()
        start_val, year_warn = {}, {y: set() for y in years}
        for y in years:
            c0, q0 = snaps[y]
            if c0 < -10000:
                year_warn[y].add("현금 역산 불일치")
            v = max(c0, 0.0)
            for coin, q in q0.items():
                if q <= 1e-12:
                    continue
                p = close(coin, bounds[y])
                if p:
                    v += q * p
                elif not listed or coin not in listed or q > 0:
                    year_warn[y].add("가격 없는 코인 있음")
            start_val[y] = v
        st = self.state()
        # 4) 연도별 매도 성적 (평균단가로 처음부터 다시 계산)
        pos, per = {}, {y: {"n": 0, "w": 0, "real": 0.0, "fee": 0.0, "nb": 0} for y in years}
        real_rows = []
        coins, opened = {}, {}

        def cs(cn):
            return coins.setdefault(cn, {"n": 0, "w": 0, "real": 0.0, "fee": 0.0, "buy": 0.0, "hold": [],
                                         "first": None, "last": None})
        evs = [("o", o["ts"], o) for o in orders] + [("f", f["ts"], f) for f in flows if f["coin"] != "KRW"]
        evs.sort(key=lambda e: e[1])
        for kind, ts, e in evs:
            y = kst(ts).year
            if y not in per:
                continue
            q, cost = pos.get(e["coin"], (0.0, 0.0))
            if kind == "f":
                if e["sign"] > 0:
                    pos[e["coin"]] = (q + e["amt"], cost + e["krw"])
                elif q > 0:
                    take = min(q, e["amt"] + e["fee"])
                    pos[e["coin"]] = (q - take, cost * (1 - take / q))
                continue
            per[y]["fee"] += e["fee"] or 0
            cc = cs(e["coin"])
            cc["fee"] += e["fee"] or 0
            cc["first"] = cc["first"] or ts
            cc["last"] = ts
            if e["side"] == "bid":
                per[y]["nb"] += 1
                cc["buy"] += e["funds"]
                if q <= 1e-12:
                    opened[e["coin"]] = ts
                pos[e["coin"]] = (q + e["volume"], cost + e["funds"] + (e["fee"] or 0))
            else:
                if q >= e["volume"] * 0.98 and q > 0:
                    basis = cost / q * e["volume"]
                    pnl = e["funds"] - (e["fee"] or 0) - basis
                    per[y]["n"] += 1
                    per[y]["w"] += pnl > 0
                    per[y]["real"] += pnl
                    cc["n"] += 1
                    cc["w"] += pnl > 0
                    cc["real"] += pnl
                    hold_h = (ts - opened[e["coin"]]) / 3600 if opened.get(e["coin"]) else None
                    if hold_h is not None:
                        cc["hold"].append(hold_h / 24)
                    real_rows.append((e["uuid"], int(ts), e["coin"], e["volume"], cost / q,
                                      e["funds"] / e["volume"] if e["volume"] else 0, pnl,
                                      pnl / basis * 100 if basis else None, e["fee"] or 0, hold_h))
                take = min(q, e["volume"])
                pos[e["coin"]] = (q - take, cost * (1 - take / q) if q > 0 else 0.0)
                if pos[e["coin"]][0] * (e["funds"] / e["volume"] if e["volume"] else 0) < DUST_KRW:
                    pos[e["coin"]] = (0.0, 0.0)
                    opened.pop(e["coin"], None)
        # 5) 연도별 수익
        rows = []
        for i, y in enumerate(years):
            a = bounds[y]
            end_ts = bounds[years[i + 1]] if i + 1 < len(years) else st["ts"]
            e0 = start_val[y]
            e1 = start_val[years[i + 1]] if i + 1 < len(years) else st["total"]
            fl = [(f["ts"], f["sign"] * f["krw"]) for f in flows if a <= f["ts"] < end_ts]
            net = sum(k for _, k in fl)
            span = max(end_ts - a, 1)
            base = e0 + sum(k * (end_ts - ts) / span for ts, k in fl)
            pnl = e1 - e0 - net
            rows.append({"year": y, "e0": e0, "e1": e1, "pnl": pnl, "ret": pnl / base * 100 if base > 1000 else None,
                         "dep": sum(k for _, k in fl if k > 0), "wd": -sum(k for _, k in fl if k < 0),
                         "n": per[y]["n"], "wr": per[y]["w"] / per[y]["n"] * 100 if per[y]["n"] else None,
                         "real": per[y]["real"], "fee": per[y]["fee"], "warn": sorted(year_warn[y])})
        dep = sum(f["krw"] for f in flows if f["sign"] > 0)
        wd = sum(f["krw"] for f in flows if f["sign"] < 0)
        first_dep = min([f["ts"] for f in flows if f["sign"] > 0 and f["coin"] == "KRW"] or [0])
        first_ord = orders[0]["ts"] if orders else 0
        if first_ord and (not first_dep or first_dep > first_ord + 86400 * 2):
            warn.add("입금 기록이 첫 체결보다 늦게 시작 — 초기 입금 일부가 빠졌을 수 있음")
        self.db.c.execute("DELETE FROM realized")
        self.db.c.executemany("INSERT OR REPLACE INTO realized VALUES(?,?,?,?,?,?,?,?,?,?)", real_rows)
        self.db.c.commit()
        coin_rows = []
        for cn, cc in coins.items():
            h = st["hold"].get(cn)
            unreal = (h["pnl"] or 0) if h else 0.0
            coin_rows.append({"coin": cn, "real": cc["real"], "unreal": unreal, "total": cc["real"] + unreal,
                              "n": cc["n"], "wr": cc["w"] / cc["n"] * 100 if cc["n"] else None, "fee": cc["fee"],
                              "buy": cc["buy"], "hold_d": sum(cc["hold"]) / len(cc["hold"]) if cc["hold"] else None,
                              "held": bool(h), "first": cc["first"], "last": cc["last"]})
        for cn, h in st["hold"].items():
            if cn not in coins:
                coin_rows.append({"coin": cn, "real": 0.0, "unreal": h["pnl"] or 0, "total": h["pnl"] or 0, "n": 0,
                                  "wr": None, "fee": 0.0, "buy": 0.0, "hold_d": None, "held": True,
                                  "first": None, "last": None})
        coin_rows.sort(key=lambda r: -r["total"])
        res = {"computed": now_ts(), "first": first_ts, "dep": dep, "wd": wd, "now": st["total"], "coins": coin_rows,
               "pnl": st["total"] - (dep - wd), "years": rows, "warn": sorted(warn), "n_orders": len(orders),
               "n_flows": len(flows)}
        self.db.put("lifetime", res)
        log(f"평생 성적 계산 완료: 체결 {len(orders)}건 · 입출금 {len(flows)}건 · {now_ts() - t0:.0f}초")
        if notify:
            send("✅ <b>평생 기록 계산이 끝났어요</b> — 평생 순수익 · 연도별 · 코인별 성적을 차례로 보내드려요.")
            self.send_life("lifetime")
            self.send_life("years")
            self.send_life("coins")
        return res

    def send_life(self, which):
        r = self.db.get("lifetime")
        if which == "lifetime":
            send_photo(chart_lifetime(r))
            send(self.block_lifetime())
        elif which == "years":
            send_photo(chart_years(r))
            send(self.block_years())
        else:
            send_photo(chart_coins(r))
            send(self.block_coins())

    def start_lifetime(self, notify=True):
        """오래 걸리므로 별도 스레드·별도 DB 연결에서 계산 (봇은 계속 응답)."""
        if getattr(self, "_life_thread", None) and self._life_thread.is_alive():
            return False

        def job():
            try:
                Bot(DB(self.db.path)).compute_lifetime(notify=notify)
            except Exception as e:
                log(f"평생 성적 계산 실패: {type(e).__name__} {e}")
                if notify:
                    send(f"⚠️ 평생 성적 계산 중 오류 ({esc(type(e).__name__)}). 내일 다시 시도할게요.")
        self._life_thread = threading.Thread(target=job, daemon=True)
        self._life_thread.start()
        return True

    LIFE_WAIT = "계산 중이에요. 처음 한 번은 기록이 많아 몇 분~십여 분 걸려요. 끝나면 바로 보내드릴게요."

    def block_lifetime(self):
        r = self.db.get("lifetime")
        if not r:
            return "<b>평생 순수익</b>\n" + self.LIFE_WAIT
        net_in = r["dep"] - r["wd"]
        lines = ["<b>평생 순수익</b>", f"<i>{kst(r['first']):%Y-%m} ~ 지금 · 입출금 기준</i>",
                 f"총 입금 {won(r['dep'])}",
                 f"총 출금 {won(r['wd'])}",
                 f"순투입 {won(net_in)}",
                 f"지금 자산 {won(r['now'])}",
                 "",
                 boxq([f"{dot(r['pnl'])} 평생 순수익 <b>{man(r['pnl'], True)}원</b>",
                        (f"순투입 대비 <b>{pct(r['pnl'] / net_in * 100)}</b>" if net_in > 0 else None)]),
                 f"매매 {r['n_orders']:,}건 · 입출금 {r['n_flows']:,}건 기준"]
        if r["warn"]:
            lines.append("<i>⚠️ " + esc(" · ".join(r["warn"])) + "</i>")
        lines.append(f"<i>{kst(r['computed']):%m/%d %H:%M} 계산 · 매주 일요일 새로 계산</i>")
        return "\n".join(lines)

    def block_years(self):
        r = self.db.get("lifetime")
        if not r:
            return "<b>연도별 성적</b>\n" + self.LIFE_WAIT
        rows = []
        for y in r["years"]:
            mark = "*" if y["warn"] else " "
            wr = f"{y['wr']:.0f}%" if y["wr"] is not None else "-"
            rows.append(f"{y['year']}{mark}{pct(y['ret']):>8} {y['n']:>4} {wr:>4} {man(y['pnl'], True):>9}")
        lines = ["<b>연도별 성적</b>", "<i>수익률 · 매도 수 · 승률 · 수익금액</i>",
                 "<pre>" + esc("\n".join(rows)) + "</pre>"]
        good = [y for y in r["years"] if y["ret"] is not None]
        if good:
            best = max(good, key=lambda y: y["ret"])
            worst = min(good, key=lambda y: y["ret"])
            hit = sum(1 for y in good if y["ret"] >= GOAL_PCT)
            lines.append(f"최고 {best['year']}년 {pct(best['ret'])}")
            lines.append(f"최저 {worst['year']}년 {pct(worst['ret'])}")
            lines.append(f"연 {GOAL_PCT:.0f}% 달성 {hit}/{len(good)}년")
        fees = sum(y["fee"] for y in r["years"])
        lines.append(f"수수료 합계 {won(fees)}")
        lines.append("<i>입출금 제외 · 1/1 자산은 기록으로 역산</i>")
        if any(y["warn"] for y in r["years"]):
            lines.append("<i>* 상장폐지 코인 가격 등을 못 구해 오차가 있을 수 있는 해</i>")
        return "\n".join(lines)

    def block_coins(self, top=5):
        r = self.db.get("lifetime")
        if not r:
            return "<b>코인별 평생 성적</b>\n" + self.LIFE_WAIT
        rows = [c for c in r.get("coins", []) if c["n"] or c["held"]]
        if not rows:
            return "<b>코인별 평생 성적</b>\n매도 기록이 없어요"

        def line(c):
            wr = f"{c['wr']:.0f}%" if c["wr"] is not None else "-"
            hd = f"{c['hold_d']:.0f}d" if c["hold_d"] is not None else "-"
            mark = "•" if c["held"] else " "
            return f"{mark}{c['coin']:<7}{c['n']:>4} {wr:>4} {hd:>4} {man(c['total'], True):>9}"

        win = [c for c in rows if c["total"] > 0][:top]
        lose = sorted([c for c in rows if c["total"] < 0], key=lambda c: c["total"])[:top]
        lines = ["<b>코인별 평생 성적</b>", "<i>매도 수 · 승률 · 평균 보유 · 총 손익</i>"]
        if win:
            lines += ["\n🟢 <b>가장 많이 번 코인</b>", "<pre>" + esc("\n".join(line(c) for c in win)) + "</pre>"]
        if lose:
            lines += ["🔴 <b>가장 많이 잃은 코인</b>", "<pre>" + esc("\n".join(line(c) for c in lose)) + "</pre>"]
        tot_real = sum(c["real"] for c in rows)
        n_coin = len([c for c in rows if c["n"]])
        lines.append(f"매매한 코인 {n_coin}개")
        lines.append(f"실현 손익 합계 {man(tot_real, True)}원")
        lines.append("<i>• 보유 중 · 총 손익 = 실현 + 평가</i>")
        return "\n".join(lines)


    # ── 매매 기록 내보내기 (압축 파일: 엑셀로 여는 CSV 여러 개) ──
    def _monthly_closes(self, coin):
        """월봉 종가 {'YYYY-MM': 종가}. 상장폐지 등으로 없으면 빈 dict."""
        out = {}
        try:
            data = bget("/v1/candles/months", {"market": f"KRW-{coin}", "count": 200}, private=False)
            for r in data if isinstance(data, list) else []:
                if isinstance(r, dict) and r.get("candle_date_time_kst"):
                    out[str(r["candle_date_time_kst"])[:7]] = fnum(r.get("trade_price"))
        except (BithumbError, requests.RequestException, ValueError):
            pass
        return out

    def build_export(self):
        import csv, io, zipfile
        if not self.db.get("lifetime") or self.db.get("life_flows") is None:
            self.compute_lifetime(notify=False)
        life = self.db.get("lifetime") or {}
        flows = self.db.get("life_flows") or []
        orders = [dict(r) for r in self.db.q("SELECT * FROM orders ORDER BY ts")]
        real = {r["uuid"]: dict(r) for r in self.realized_rows(0)}
        st = self.state()
        listed = krw_markets()
        files = {}

        def table(name, header, rows):
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(header)
            for r in rows:
                w.writerow(["" if v is None else (round(v, 8) if isinstance(v, float) else v) for v in r])
            files[name] = "﻿" + buf.getvalue()          # 엑셀에서 한글이 안 깨지게

        day = lambda ts: kst(ts).strftime("%Y-%m-%d %H:%M")
        # 1) 매매 기록 + 매도별 실현손익
        table("2_매매기록.csv", ["일시", "코인", "구분", "체결가", "수량", "금액", "수수료", "평단(매도 시)", "실현손익", "수익률%", "보유일"],
              [[day(o["ts"]), o["coin"], "매수" if o["side"] == "bid" else "매도",
                o["funds"] / o["volume"] if o["volume"] else None, o["volume"], o["funds"], o["fee"],
                (real.get(o["uuid"]) or {}).get("avg"), (real.get(o["uuid"]) or {}).get("pnl"),
                (real.get(o["uuid"]) or {}).get("pct"),
                ((real.get(o["uuid"]) or {}).get("hold_h") or 0) / 24 if (real.get(o["uuid"]) or {}).get("hold_h") else None]
               for o in orders])
        rr = sorted(real.values(), key=lambda r: r["ts"])
        table("3_매도별_실현손익.csv", ["일시", "코인", "수량", "평단", "매도가", "실현손익", "수익률%", "수수료", "보유일"],
              [[day(r["ts"]), r["coin"], r["qty"], r["avg"], r["px"], r["pnl"], r["pct"], r["fee"],
                r["hold_h"] / 24 if r["hold_h"] else None] for r in rr])
        # 2) 입출금
        kind = {(1, True): "원화 입금", (-1, True): "원화 출금", (1, False): "코인 입금", (-1, False): "코인 출금"}
        table("4_입출금.csv", ["일시", "구분", "코인", "수량", "원화 환산", "수수료"],
              [[day(f["ts"]), kind[(f["sign"], f["coin"] == "KRW")], f["coin"], f["amt"], f.get("krw"), f.get("fee")]
               for f in sorted(flows, key=lambda f: f["ts"])])
        # 3) 코인별 매수·매도 합계와 남은 원가 (평균단가로 처음부터 다시 쌓기)
        pos, agg = {}, {}
        evs = [("o", o["ts"], o) for o in orders] + [("f", f["ts"], f) for f in flows if f["coin"] != "KRW"]
        for k, ts, e in sorted(evs, key=lambda x: x[1]):
            q, cost = pos.get(e["coin"], (0.0, 0.0))
            a = agg.setdefault(e["coin"], {"buy": 0.0, "sell": 0.0, "fee": 0.0, "nb": 0, "ns": 0, "in": 0.0, "out": 0.0,
                                           "first": ts, "last": ts})
            a["last"] = ts
            if k == "f":
                if e["sign"] > 0:
                    a["in"] += e.get("krw") or 0
                    pos[e["coin"]] = (q + e["amt"], cost + (e.get("krw") or 0))
                else:
                    a["out"] += e.get("krw") or 0
                    take = min(q, e["amt"] + (e.get("fee") or 0))
                    pos[e["coin"]] = (q - take, cost * (1 - take / q) if q > 0 else 0.0)
                continue
            a["fee"] += e["fee"] or 0
            if e["side"] == "bid":
                a["buy"] += e["funds"]
                a["nb"] += 1
                pos[e["coin"]] = (q + e["volume"], cost + e["funds"] + (e["fee"] or 0))
            else:
                a["sell"] += e["funds"]
                a["ns"] += 1
                take = min(q, e["volume"])
                pos[e["coin"]] = (q - take, cost * (1 - take / q) if q > 0 else 0.0)
        coins_life = {c["coin"]: c for c in life.get("coins", [])}
        delisted = []
        rows = []
        for cn, a in sorted(agg.items(), key=lambda x: -(x[1]["sell"] - x[1]["buy"])):
            h = st["hold"].get(cn)
            q, cost = pos.get(cn, (0.0, 0.0))
            gone = bool(listed) and cn not in listed
            cl = coins_life.get(cn) or {}
            if gone and (q > 0 or a["buy"] > 0):
                delisted.append({"coin": cn, "buy": a["buy"], "sell": a["sell"], "fee": a["fee"], "left_qty": q,
                                 "left_cost": cost,
                                 "first": a["first"], "last": a["last"]})
            rows.append([cn, "상장폐지/원화마켓 없음" if gone else ("보유 중" if h else ""), a["nb"], a["buy"], a["ns"], a["sell"],
                         a["fee"], cl.get("real"), (h or {}).get("pnl"), cl.get("wr"), cl.get("hold_d"),
                         day(a["first"]), day(a["last"])])
        table("6_코인별_요약.csv", ["코인", "상태", "매수 횟수", "총 매수액", "매도 횟수", "총 매도액", "수수료",
                                "실현손익", "평가손익(보유 중)", "승률%", "평균 보유일", "처음 거래", "마지막 거래"], rows)
        table("8_상장폐지_코인.csv", ["코인", "총 매수액", "총 매도액", "수수료", "남은 수량(가치 0)", "남은 원가(사라진 돈)", "처음 거래", "마지막 거래"],
              [[d["coin"], d["buy"], d["sell"], d["fee"], d["left_qty"], d["left_cost"], day(d["first"]), day(d["last"])]
               for d in sorted(delisted, key=lambda d: -d["left_cost"])])
        # 4) 보유 현황
        table("5_보유현황.csv", ["코인", "수량", "평단(빗썸)", "현재가", "평가금액", "평가손익", "수익률%", "비중%"],
              [[c, h["qty"], h["avg"], h["price"], h["value"], h["pnl"], h["pct"], h["weight"]]
               for c, h in sorted(st["hold"].items(), key=lambda x: -x[1]["value"])]
              + [["현금(원화)", None, None, None, st["cash"], None, None, st["cash"] / st["total"] * 100 if st["total"] else None]])
        # 5) 연도별
        table("7_연도별_요약.csv", ["연도", "1/1 자산(추정)", "연말 자산(추정)", "입금", "출금", "순수익(입출금 제외)", "수익률%",
                                "매도 수", "승률%", "실현손익", "수수료", "주의"],
              [[y["year"], y["e0"], y["e1"], y["dep"], y["wd"], y["pnl"], y["ret"], y["n"], y["wr"], y["real"], y["fee"],
                " · ".join(y["warn"])] for y in life.get("years", [])])
        # 6) 월별 자산 흐름 + 비트코인 비교
        months = self.monthly_curve(orders, flows)
        table("9_월별_자산흐름.csv", ["월", "월초 자산(추정)", "월말 자산(추정)", "입금", "출금", "손익(입출금 제외)", "수익률%",
                                "누적 수익률%", "고점 대비%", "비트코인 수익률%", "비트 누적%", "주의"],
              [[m["month"], m["e0"], m["e1"], m["dep"], m["wd"], m["pnl"], m["ret"], m["cum"], m["dd"], m["btc"], m["btc_cum"],
                m["warn"]] for m in months])
        # 7) 손익 맞추기
        realized_sum = sum(r["pnl"] for r in rr)
        unreal = sum(h["pnl"] or 0 for h in st["hold"].values())
        gone_cost = sum(d["left_cost"] for d in delisted)
        unknown = [o for o in orders if o["side"] == "ask" and o["uuid"] not in real]
        net = life.get("pnl", st["total"] - (life.get("dep", 0) - life.get("wd", 0)))
        other = net - realized_sum - unreal + gone_cost
        rec = [["평생 순수익 (지금 자산 − 순투입)", net, "넣은 돈 대비 지금 계좌 전체"],
               ["① 실현손익 (판 것, 평단 아는 매도)", realized_sum, f"매도 {len(rr)}건"],
               ["② 평가손익 (지금 들고 있는 것)", unreal, f"{len(st['hold'])}종목"],
               ["③ 상장폐지 등으로 사라진 원가", -gone_cost, f"{len(delisted)}종목 · 팔지 못하고 가치가 0이 된 몫"],
               ["④ 기타 (나머지 차이)", other, "평단 모르는 매도·에어드롭·코인 출금 뒤 손익·기록 누락 등"],
               ["", None, ""],
               ["참고: 평단을 몰라 ①에서 빠진 매도", sum(o["funds"] for o in unknown), f"{len(unknown)}건 (매도 금액 합계)"],
               ["참고: 총 입금", life.get("dep"), ""], ["참고: 총 출금", life.get("wd"), ""],
               ["참고: 지금 자산", st["total"], ""],
               ["참고: 총 수수료", sum(o["fee"] or 0 for o in orders), f"체결 {len(orders)}건"]]
        table("1_손익_맞추기.csv", ["항목", "금액(원)", "설명"], rec)
        files["0_읽어보기.txt"] = (
            "계좌 비서 매매 기록 (빗썸)\n"
            f"만든 시각: {kst(now_ts()):%Y-%m-%d %H:%M}\n\n"
            "1_손익_맞추기 : 평생 순수익 = ① 실현 + ② 평가 + ③ 상장폐지 + ④ 기타\n"
            "2_매매기록 : 모든 체결 (매도에는 평단·실현손익 표시)\n"
            "3_매도별_실현손익 : 판 것마다 손익·수익률·보유일\n"
            "4_입출금 : 원화·코인 입출금 (코인은 그날 종가로 원화 환산)\n"
            "5_보유현황 : 지금 들고 있는 코인과 현금\n"
            "6_코인별_요약 : 코인마다 총 매수·매도, 실현·평가, 승률\n"
            "7_연도별_요약 : 해마다 순수익·실현손익·입출금·수수료\n"
            "8_상장폐지_코인 : 원화마켓에서 사라진 코인과 사라진 원가\n"
            "9_월별_자산흐름 : 매달 자산·수익률·고점 대비 낙폭, 같은 달 비트코인 수익률\n\n"
            "주의: 과거 자산은 체결·입출금 기록으로 거꾸로 계산한 추정치입니다. 상장폐지 코인 가격 등은 0으로 봅니다.\n"
            "금액이 들어 있는 파일이니 공유에 주의하세요.\n")
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, text in files.items():
                z.writestr(name, text.encode("utf-8"))
        summary = {"net": net, "realized": realized_sum, "unreal": unreal, "gone": gone_cost, "other": other,
                   "n_delisted": len(delisted), "top_gone": sorted(delisted, key=lambda d: -d["left_cost"])[:3],
                   "months": months}
        return zbuf.getvalue(), summary

    def monthly_curve(self, orders, flows):
        """매달 1일 자산을 지금 잔고에서 거꾸로 계산 + 월말 종가로 평가."""
        cash, hold = self.accounts()
        qty = {c: h["qty"] for c, h in hold.items()}
        if not orders and not flows:
            return []
        first = min([o["ts"] for o in orders] + [f["ts"] for f in flows])
        d0 = kst(first).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        bounds, d = [], d0
        while d.timestamp() <= now_ts():
            bounds.append(d)
            d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        events = [("o", o["ts"], o) for o in orders] + [("f", f["ts"], f) for f in flows]
        events.sort(key=lambda e: -e[1])
        snaps, todo = {}, list(reversed(bounds))
        for k, ts, e in events:
            while todo and ts < todo[0].timestamp():
                snaps[todo.pop(0).strftime("%Y-%m")] = (cash, dict(qty))
            if k == "o":
                if e["side"] == "bid":
                    cash += e["funds"] + (e["fee"] or 0)
                    qty[e["coin"]] = qty.get(e["coin"], 0) - e["volume"]
                else:
                    cash -= e["funds"] - (e["fee"] or 0)
                    qty[e["coin"]] = qty.get(e["coin"], 0) + e["volume"]
            elif e["coin"] == "KRW":
                cash += -e["amt"] if e["sign"] > 0 else e["amt"] + (e.get("fee") or 0)
            else:
                qty[e["coin"]] = qty.get(e["coin"], 0) + (-e["amt"] if e["sign"] > 0 else e["amt"] + (e.get("fee") or 0))
        for b in todo:
            snaps[b.strftime("%Y-%m")] = (cash, dict(qty))
        coins = {c for _, (_, q) in snaps.items() for c, v in q.items() if v > 1e-12} | {"BTC"}
        mc = {c: self._monthly_closes(c) for c in sorted(coins)}

        def prev_month(key):
            y, m = int(key[:4]), int(key[5:])
            return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"

        def value(key):
            c0, q0 = snaps[key]
            v, miss = max(c0, 0.0), False
            for c, q in q0.items():
                if q <= 1e-12:
                    continue
                px = mc.get(c, {}).get(prev_month(key))
                if px:
                    v += q * px
                else:
                    miss = True
            return v, miss

        st = self.db.get("last_state") or {}
        out, idx, peak, bidx = [], 1.0, 1.0, 1.0
        keys = [b.strftime("%Y-%m") for b in bounds]
        for i, key in enumerate(keys):
            e0, miss0 = value(key)
            if i + 1 < len(keys):
                e1, miss1 = value(keys[i + 1])
                end_ts = bounds[i + 1].timestamp()
            else:
                e1, miss1 = st.get("total", e0), False
                end_ts = now_ts()
            fl = [(f["ts"], f["sign"] * (f.get("krw") or 0)) for f in flows if bounds[i].timestamp() <= f["ts"] < end_ts]
            net = sum(k for _, k in fl)
            base = e0 + 0.5 * net
            pnl = e1 - e0 - net
            ret = pnl / base * 100 if base > 1000 else None
            if ret is not None:
                idx *= 1 + ret / 100
            peak = max(peak, idx)
            b0 = mc["BTC"].get(prev_month(key))
            b1 = mc["BTC"].get(key)
            bret = (b1 / b0 - 1) * 100 if b0 and b1 else None
            if bret is not None:
                bidx *= 1 + bret / 100
            out.append({"month": key, "e0": e0, "e1": e1, "dep": sum(k for _, k in fl if k > 0),
                        "wd": -sum(k for _, k in fl if k < 0), "pnl": pnl, "ret": ret, "cum": (idx - 1) * 100,
                        "dd": (idx / peak - 1) * 100, "btc": bret, "btc_cum": (bidx - 1) * 100,
                        "warn": "가격 없는 코인 포함" if (miss0 or miss1) else ""})
        return out

    def send_export(self):
        try:
            data, sm = self.build_export()
        except Exception as e:
            log(f"내보내기 실패: {type(e).__name__} {e}")
            send(f"⚠️ 매매 기록 파일을 만들다 오류가 났어요 ({esc(type(e).__name__)}).")
            return
        send_document(data, f"bithumb_records_{kst(now_ts()):%Y%m%d}.zip",
                      "매매 기록 (엑셀로 열 수 있는 파일 9개) · 금액이 들어 있으니 공유 주의")
        ms = [m for m in sm["months"] if m["ret"] is not None]
        lines = ["<b>손익 맞추기</b>",
                 boxq([f"평생 순수익 <b>{man(sm['net'], True)}원</b>",
                       f"① 실현손익 {man(sm['realized'], True)}원",
                       f"② 평가손익 {man(sm['unreal'], True)}원",
                       f"③ 상장폐지로 사라진 원가 {man(-sm['gone'], True)}원",
                       f"④ 기타 {man(sm['other'], True)}원"])]
        if sm["top_gone"]:
            lines.append("상장폐지 코인: " + ", ".join(f"{d['coin']} {man(-d['left_cost'], True)}" for d in sm["top_gone"]))
        if ms:
            worst = min(ms, key=lambda m: m["dd"])
            lines.append(f"가장 깊었던 낙폭: {worst['month']} 고점 대비 {worst['dd']:.0f}%")
        lines.append("<i>파일을 Claude 대화에 첨부하면 자세히 분석해 드려요</i>")
        send("\n".join(lines))

    # ── 불러올 수 있는 가장 오래된 기록 (날짜만) ──
    def oldest_record(self, path, params, ts_keys):
        def ts_of(x):
            return parse_ts(next((x.get(k) for k in ts_keys if x.get(k)), None))
        try:
            data = bget(path, {**params, "page": 1, "limit": 2, "order_by": "asc"})
            if isinstance(data, list) and not data:
                return None, "기록 없음"
            t = [ts_of(x) for x in data if isinstance(x, dict)] if isinstance(data, list) else []
            if len(t) == 1 and t[0]:
                return t[0], "ok"
            if len(t) == 2 and t[0] and t[1] and t[0] <= t[1]:      # 오래된 순 정렬이 실제로 적용된 경우만 믿음
                return t[0], "ok"
        except BithumbError as e:
            if e.status in (401, 403):
                return None, "권한 없음"
        oldest, page = None, 1                      # 오래된 순 정렬이 안 되면 최신순으로 끝까지 넘겨봄
        while page <= 300:
            try:
                data = bget(path, {**params, "page": page, "limit": 100, "order_by": "desc"})
            except BithumbError:
                break
            if not isinstance(data, list) or not data:
                break
            t = [ts_of(x) for x in data if isinstance(x, dict) and ts_of(x)]
            if t:
                oldest = min(t + ([oldest] if oldest else []))
            if len(data) < 100:
                break
            page += 1
        return oldest, ("ok" if oldest else "기록 없음") + (" (300쪽 이상 — 더 있을 수 있음)" if page > 300 else "")

    def block_history(self):
        rows = [("체결", "/v1/orders", {"states": ["done", "cancel"]}, ("created_at",)),
                ("원화 입금", "/v1/deposits/krw", {}, ("done_at", "created_at")),
                ("원화 출금", "/v1/withdraws/krw", {}, ("done_at", "created_at")),
                ("코인 입금", "/v1/deposits", {}, ("done_at", "created_at")),
                ("코인 출금", "/v1/withdraws", {}, ("done_at", "created_at"))]
        lines = ["<b>불러올 수 있는 가장 오래된 기록</b> <i>(날짜만)</i>"]
        first = None
        for name, path, params, keys in rows:
            ts, note = self.oldest_record(path, params, keys)
            if ts:
                first = min(first or ts, ts)
                lines.append(f"{name}: <b>{kst(ts):%Y-%m-%d}</b>" + ("" if note == "ok" else f" <i>{esc(note)}</i>"))
            else:
                lines.append(f"{name}: {esc(note)}")
        if first:
            yrs = (now_ts() - first) / 86400 / 365
            lines.append(f"\n약 {yrs:.1f}년치 기록을 불러올 수 있어요.")
        return "\n".join(lines)

    # ── 체크 포인트 (돈 버는 습관) ──
    def checks(self, st, s_all, g):
        tips = []
        total = st["total"] or 1
        cash_w = st["cash"] / total * 100
        if cash_w < 10:
            tips.append(f"현금이 {cash_w:.0f}%뿐이에요 — 급락 때 주울 돈(10~30%)을 남겨두세요")
        elif cash_w > 80 and st["hold"]:
            tips.append(f"현금 {cash_w:.0f}% — 기다리는 중이면 OK, 모으기 구간 알림을 활용하세요")
        for c, h in sorted(st["hold"].items(), key=lambda x: -x[1]["weight"]):
            if h["weight"] > 40:
                tips.append(f"{c} 비중 {h['weight']:.0f}% — 한 종목 40% 넘으면 그 코인이 곧 내 계좌예요")
            if h["pct"] is not None and h["pct"] <= -10:
                tips.append(f"{c} {h['pct']:.1f}% — 손절 기준 다시 확인 (물타기는 계획 안에서만)")
        for c, stop in (self.public_stops() or {}).items():
            h = st["hold"].get(c)
            if h and h["price"] < stop:
                tips.append(f"{c} 현재가가 손절가 {price_txt(stop)} 아래예요")
        if s_all["n"] >= 5 and s_all["avg_w"] is not None and s_all["avg_l"] is not None \
                and abs(s_all["avg_l"]) > s_all["avg_w"] and (s_all["wr"] or 0) < 65:
            tips.append(f"평균 손실({s_all['avg_l']:.1f}%)이 평균 이익({s_all['avg_w']:+.1f}%)보다 커요 — 손절은 빨리, 익절은 조금 길게")
        if s_all["n"] >= 5 and s_all["pnl"] > 0 and s_all["fee"] > s_all["pnl"] * 0.25:
            tips.append(f"수수료가 실현수익의 {s_all['fee'] / s_all['pnl'] * 100:.0f}% — 잦은 매매를 줄이면 그대로 수익")
        if g and g["days"] >= 14 and g["gap"] < -5:
            tips.append(f"목표보다 {abs(g['gap']):.1f}%p 뒤처짐 — 무리한 추격보다 승률 높은 자리만")
        return tips

    # ── 보유 코인 손실 점검 (같은 경고는 한 번만, 여러 개면 한 메시지로) ──
    def long_term_lines(self):
        """장기 모으기 코인과 포기선 (공개 accumulate_cfg.json)."""
        cache = self.db.get("lt_cache")
        if cache and now_ts() - cache.get("t", 0) < 6 * 3600:
            return cache["v"]
        v = (cache or {}).get("v", {})
        try:
            r = requests.get(f"https://raw.githubusercontent.com/{GH_REPO}/main/data/accumulate_cfg.json", timeout=10)
            cfg = r.json()
            v = {c: fnum((cfg.get("manual") or {}).get(c, {}).get("inval")) or None
                 for c in (cfg.get("longterm") or cfg.get("watch", []))}
            self.db.put("keep_forever", [str(x).upper() for x in cfg.get("keep_forever", [])])
        except Exception:
            pass
        self.db.put("lt_cache", {"t": now_ts(), "v": v})
        return v

    def _ma20(self, coin):
        c = self.db.get("ma20_cache", {}) or {}
        hit = c.get(coin)
        if hit and now_ts() - hit["t"] < 3600:
            return hit["v"]
        val = None
        try:
            data = bget("/v1/candles/days", {"market": f"KRW-{coin}", "count": 21}, private=False)
            closes = [fnum(r.get("trade_price")) for r in sorted(data, key=lambda r: r["candle_date_time_kst"])][:-1]
            if len(closes) >= 20:
                val = sum(closes[-20:]) / 20
        except (BithumbError, requests.RequestException, ValueError, KeyError, TypeError):
            pass
        c[coin] = {"t": now_ts(), "v": val}
        self.db.put("ma20_cache", c)
        return val

    def watch_losses(self, st):
        state = self.db.get("loss_state")
        first = state is None
        state = state or {}
        lt = self.long_term_lines()
        lines, deep_list = [], []
        keep = set(self.db.get("keep_forever", []) or [])
        for c, h in sorted(st["hold"].items(), key=lambda x: -x[1]["value"]):
            if c in keep or h["value"] < LOSS_MIN_KRW or not h["avg"] or h["pct"] is None:
                state.pop(c, None)                                    # 기념 코인(트론 등)은 알림 없이 그대로
                continue
            px, pc = h["price"], h["pct"]
            s0 = state.get(c) or {}
            if s0.get("avg") and abs(s0["avg"] / h["avg"] - 1) > 0.01:      # 추가 매수 등으로 평단이 바뀌면 처음부터
                s0 = {}
            s0["avg"] = h["avg"]
            name = f"<b>{c}</b>"
            if c in lt:                                                       # 장기 코인: 포기선 + 원금 회수 시점
                got = max([m for m in (100, 200, 500, 1000) if pc >= m] or [0])
                if got > (s0.get("milestone") or 0):
                    cost = h["qty"] * h["avg"]
                    sell_q = cost / px
                    lines.append(f"💎 {name} 장기 +{pc:.0f}% — 원금 회수 시점\n"
                                 f"   원금 {man(cost)}원만큼({qty(sell_q)}개) 팔면 나머지 {qty(h['qty'] - sell_q)}개는 공짜로 들고 가요")
                    s0["milestone"] = got
                inv = lt.get(c)
                if inv and px < inv and not s0.get("inval"):
                    lines.append(f"🔴 {name} 포기선 {price_txt(inv)} 아래 ({price_txt(px)}) — 장기 보유 이유가 깨졌는지 점검")
                    s0["inval"] = True
                elif inv and px > inv * 1.03:
                    s0["inval"] = False
                state[c] = s0
                continue
            if first and pc <= LOSS_CUT:                                      # 켜는 날 이미 깊이 물린 코인
                s0.update(level="deep", base=px)
                deep_list.append((c, h))
            elif s0.get("level") == "deep":
                base = s0.get("base") or px
                ma = self._ma20(c)
                if px >= base * 1.10:
                    lines.append(f"🟡 {name} 반등 +{(px / base - 1) * 100:.0f}% ({price_txt(base)} → {price_txt(px)}) · 평단 대비 {pct(pc)}\n"
                                 "   빠져나올 기회 — 정리하거나 줄일지 결정")
                    s0["base"] = px
                elif ma and px >= ma and not s0.get("ma_hit"):
                    lines.append(f"🟡 {name} 일봉 20일선 {price_txt(ma)} 도달 · 평단 대비 {pct(pc)}\n   빠져나올 기회 — 정리하거나 줄일지 결정")
                    s0["ma_hit"] = True
                elif px <= base * 0.90:
                    lines.append(f"🔴 {name} 물린 뒤 -{(1 - px / base) * 100:.0f}% 더 하락 ({price_txt(base)} → {price_txt(px)}) · 평단 대비 {pct(pc)}")
                    s0["base"] = px
                if pc > -3:
                    s0 = {"avg": h["avg"]}                                    # 거의 회복하면 일반으로
            else:
                lv = s0.get("level")
                if pc <= LOSS_CUT and lv != "cut":
                    lines.append(f"🔴 {name} {pct(pc)} · 정리 권고 (평단 {price_txt(h['avg'])} → {price_txt(px)})\n"
                                 f"   평가손실 {man(h['pnl'], True)}원 · 더 버티면 물리는 구간이에요")
                    s0.update(level="deep", base=px)
                elif pc <= LOSS_WARN and lv not in ("warn", "cut", "deep"):
                    cut_px = tick_round(h["avg"] * (1 + LOSS_CUT / 100), up=False)
                    lines.append(f"⚠️ {name} {pct(pc)} (평단 {price_txt(h['avg'])} → {price_txt(px)})\n"
                                 f"   평가손실 {man(h['pnl'], True)}원 · -8% {price_txt(cut_px)}원 아래면 정리 권고")
                    s0["level"] = "warn"
                elif pc > -3 and lv:
                    s0 = {"avg": h["avg"]}
            state[c] = s0
        for c in list(state):
            if c not in st["hold"] and not c.startswith("_"):
                state.pop(c)
        self.db.put("loss_state", state)
        if deep_list:
            tot_v = sum(h["value"] for _, h in deep_list)
            tot_l = sum(h["pnl"] or 0 for _, h in deep_list)
            rows = [f"{c:<7}{pct(h['pct'], 0):>6} {man(h['value']):>7} {man(h['pnl'], True):>8}" for c, h in deep_list]
            send("🔎 <b>물린 코인 점검</b> (한 번만 보내요)\n<i>코인 · 수익률 · 평가금액 · 평가손익</i>\n<pre>" + esc("\n".join(rows)) + "</pre>"
                 f"\n묶인 돈 {man(tot_v)}원 · 평가손실 {man(tot_l, True)}원\n\n"
                 "앞으로 이 코인들은 손실 경고 대신 <b>+10% 반등</b>이나 <b>20일선 도달</b> 때 '빠져나올 기회'로 알려 드려요.\n"
                 "<i>판단 기준: 지금 이 돈이 현금이라면 이 코인을 이 가격에 살까?</i>")
        if lines:
            send("<b>보유 코인 점검</b>\n" + "\n".join(lines))

    def public_levels(self):
        """공개 보유목록(positions.json)의 손절가·목표가."""
        cache = self.db.get("pub_levels_cache")
        if cache and now_ts() - cache.get("t", 0) < 1800:
            return cache["v"]
        try:
            r = requests.get(f"https://raw.githubusercontent.com/{GH_REPO}/main/data/positions.json", timeout=10)
            v = {p["ticker"]: {k: fnum(p[k]) for k in ("stop", "t1", "t2") if p.get(k)}
                 for p in r.json().get("positions", []) if p.get("ticker")}
        except Exception:
            v = (cache or {}).get("v", {})
        self.db.put("pub_levels_cache", {"t": now_ts(), "v": v})
        return v

    def public_stops(self):
        return {c: lv["stop"] for c, lv in (self.public_levels() or {}).items() if lv.get("stop")}

    @staticmethod
    def split_major(st):
        rows = sorted(st["hold"].items(), key=lambda x: -x[1]["value"])
        major = [(c, h) for c, h in rows if h["value"] >= MAJOR_KRW]
        minor = [(c, h) for c, h in rows if h["value"] < MAJOR_KRW]
        return major, minor

    @staticmethod
    def group_sum(items):
        val = sum(h["value"] for _, h in items)
        inv = sum(h["qty"] * h["avg"] for _, h in items if h["avg"])
        pnl = sum(h["pnl"] or 0 for _, h in items)
        return {"n": len(items), "value": val, "pnl": pnl, "pct": pnl / inv * 100 if inv else None}

    # ── 메시지 ──
    def head(self, st, title):
        t = kst(st["ts"])
        wd = "월화수목금토일"[t.weekday()]
        cash_w = st["cash"] / st["total"] * 100 if st["total"] else 0
        return (f"<b>{title}</b> · {t:%m/%d}({wd}) {t:%H:%M}\n"
                f"총자산 <b>{won(st['total'])}</b>\n"
                f"현금 {man(st['cash'])}원 ({cash_w:.0f}%)\n"
                f"코인 {len(st['hold'])}종목")

    def block_periods(self, curve, flows):
        b = self.bounds()
        rows = []
        for name, key in (("오늘", "day"), ("이번주", "week"), ("이번달", "month"), ("올해", "year")):
            p = self.period(b[key], curve, flows)
            if p:
                rows.append(f"{label(name)} {man(p['pnl'], True):>9} {pct(p['ret']):>7}")
        start = self.db.get("start_ts")
        note = f"\n<i>{kst(start):%m/%d} 기록 시작 · 입출금 제외</i>" if start else ""
        return "<b>기간별 손익</b>\n<pre>" + esc("\n".join(rows)) + "</pre>" + note

    def block_holdings(self, st):
        if not st["hold"]:
            return "<b>보유 코인</b>\n없음 (전부 현금)"
        major, minor = self.split_major(st)
        out = [f"<b>보유 코인</b> <i>{man(MAJOR_KRW)}원 이상</i>",
               "<i>비중 · 수익률 · 평가손익</i>"]
        if major:
            rows = [f"{dot(h['pct'])}{c:<6}{h['weight']:>4.0f}% {pct(h['pct']):>7} {man(h['pnl'], True):>8}"
                    for c, h in major]
            out.append("<pre>" + esc("\n".join(rows)) + "</pre>")
        else:
            out.append(f"{man(MAJOR_KRW)}원 이상 보유 코인 없음")
        if minor:
            m = self.group_sum(minor)
            out.append(f"기타 {m['n']}종목 {man(m['value'])}원 ({pct(m['pct'])})")
        allg = self.group_sum(list(st["hold"].items()))
        out.append(f"평가손익 합계 <b>{man(allg['pnl'], True)}원</b>")
        out.append(f"({pct(allg['pct'])})")
        return "\n".join(out)

    def block_holdings_detail(self, st):
        major, _ = self.split_major(st)
        levels = self.public_levels() or {}
        lines = []
        for c, h in major:
            ln = (f"{dot(h['pct'])} <b>{c}</b> {pct(h['pct'])} · 비중 {h['weight']:.0f}%\n"
                  f"   평단 {price_txt(h['avg'])} → 현재 {price_txt(h['price'])}\n"
                  f"   {qty(h['qty'])}개 · 평가 {won(h['value'])} ({man(h['pnl'], True)})")
            lv = levels.get(c) or {}
            marks = []
            for k, name in (("stop", "손절"), ("t1", "1차 목표"), ("t2", "2차 목표")):
                if lv.get(k):
                    marks.append(f"{name} {price_txt(lv[k])} ({pct((lv[k] / h['price'] - 1) * 100)})")
            if marks:
                ln += "".join(f"\n   {m}" for m in marks)
            lines.append(ln)
        return "\n".join(lines)

    # ── 계좌 점검 (상태 점수·할 일) ──
    def checkup(self, st, curve, flows):
        items, todos = [], []          # items: (상태 good/warn/bad/info, 문장)
        g = self.goal(curve, flows)
        total = st["total"] or 1
        if g and g["days"] >= 7:
            gap = g["gap"]
            s_ = "good" if gap >= 0 else ("warn" if gap >= -5 else "bad")
            items.append((s_, f"목표 페이스보다 {abs(gap):.1f}%p {'앞섬' if gap >= 0 else '뒤처짐'}"))
            if s_ == "bad":
                todos.append("목표보다 많이 뒤처짐 — 새 매수는 승률 높은 자리만 — 손실 종목부터 정리")
        elif g:
            items.append(("info", f"목표 페이스: 기록 {g['days']:.0f}일째 (7일부터 판정)"))
        cash_w = st["cash"] / total * 100
        if 10 <= cash_w <= 50:
            items.append(("good", f"현금 {cash_w:.0f}% (적정 10~50%)"))
        elif cash_w < 5:
            items.append(("bad", f"현금 {cash_w:.0f}% — 급락 때 살 돈이 없음"))
            todos.append("현금 10% 이상 확보 — 가장 약한 종목 일부 정리")
        elif cash_w < 10:
            items.append(("warn", f"현금 {cash_w:.0f}% — 조금 부족 (10% 이상 권장)"))
        else:
            items.append(("warn" if st["hold"] else "info", f"현금 {cash_w:.0f}% — 대기 중이면 OK"))
        if st["hold"]:
            c, h = max(st["hold"].items(), key=lambda x: x[1]["weight"])
            w = h["weight"]
            s_ = "good" if w <= 30 else ("warn" if w <= 40 else "bad")
            items.append((s_, f"최대 비중 {c} {w:.0f}%" + ("" if s_ == "good" else " — 한 종목 쏠림")))
            if s_ == "bad":
                todos.append(f"{c} 비중 {w:.0f}% → 40% 이하로 줄일지 검토")
        major, _ = self.split_major(st)
        levels = self.public_levels() or {}
        for c, h in major:
            stop = (levels.get(c) or {}).get("stop")
            if stop and h["price"] < stop:
                items.append(("bad", f"{c} 손절가 {price_txt(stop)} 아래 ({pct(h['pct'])})"))
                todos.append(f"{c} 손절가 이탈 — 정리할지 보유할지 결정")
            elif h["pct"] is not None and h["pct"] <= -10:
                items.append(("bad", f"{c} {pct(h['pct'])} — 큰 손실"))
                todos.append(f"{c} 손절 기준 다시 정하기 — 물타기는 계획 안에서만")
            elif h["pct"] is not None and h["pct"] <= -5:
                items.append(("warn", f"{c} {pct(h['pct'])} — 손절 기준 확인"))
            t1 = (levels.get(c) or {}).get("t1")
            if t1 and h["price"] >= t1:
                items.append(("good", f"{c} 1차 목표 {price_txt(t1)} 도달"))
                todos.append(f"{c} 1차 목표 도달 — 일부 익절 검토")
        sa = self.stats(0)
        if sa["n"] >= 5:
            pf = sa["pf"] if sa["pf"] != float("inf") else 9.9
            s_ = "good" if pf >= 1.5 else ("warn" if pf >= 1 else "bad")
            items.append((s_, f"매매 성적 승률 {sa['wr']:.0f}% · 손익비 {pf:.2f} ({sa['n']}건)"))
            if s_ == "bad":
                todos.append("잃는 매매가 더 큼 — 손절은 빨리, 익절은 조금 길게")
        else:
            items.append(("info", f"매매 성적: 매도 {sa['n']}건 (5건부터 판정)"))
        if curve:
            _, cdd = self.drawdown(curve)
            s_ = "good" if cdd > -5 else ("warn" if cdd > -10 else "bad")
            items.append((s_, f"고점 대비 {cdd:.1f}%"))
        bad = sum(1 for k, _ in items if k == "bad")
        warn = sum(1 for k, _ in items if k == "warn")
        score = max(0, 100 - 15 * bad - 6 * warn)
        grade = "양호" if score >= 80 else ("주의" if score >= 60 else "위험")
        return {"score": score, "grade": grade, "items": items, "todos": todos[:3]}

    def block_checkup(self, ck):
        icon = {"good": "🟢", "warn": "🟡", "bad": "🔴", "info": "⚪"}
        order = {"bad": 0, "warn": 1, "good": 2, "info": 3}
        lines = ["<b>계좌 점검</b>",
                 boxq([f"종합 <b>{ck['grade']}</b> · {ck['score']}/100", bar(ck["score"] / 100)])]
        lines += [f"{icon[k]} " + esc(wrap(t, 34, "     ")) for k, t in sorted(ck["items"], key=lambda x: order[x[0]])]
        if ck["todos"]:
            lines.append("\n<b>할 일</b>")
            lines += [f"{i}. " + esc(wrap(t, 34, "   ")) for i, t in enumerate(ck["todos"], 1)]
        else:
            lines.append("\n지금 급하게 손볼 것은 없어요.")
        return "\n".join(lines)

    def block_goal(self, g):
        if not g:
            return ""
        state = "🟢 앞서는 중" if g["gap"] >= 0 else "🔴 뒤처짐"
        prog = max(g["ret"], 0) / GOAL_PCT
        lines = [f"🎯 <b>연 {GOAL_PCT:.0f}% 목표</b> · {g['days']:.0f}일째",
                 boxq([f"지금까지 <b>{pct(g['ret'])}</b> ({man(g['pnl'], True)}원)",
                        f"{bar(prog)} {prog * 100:.0f}% 달성",
                        f"목표 페이스 {pct(g['target'])}",
                        f"{state} <b>{abs(g['gap']):.1f}%p</b>"]),
                 f"이번달 {pct(g['month'])}",
                 f"월 목표 {pct(g['month_goal'])}"]
        if g["need_m"] is not None:
            lines.append(f"{kst(g['end']):%m/%d}까지 매달 {pct(g['need_m'])} 필요")
        return "\n".join(lines)

    def block_perf(self, curve):
        b = self.bounds()
        sm, sa = self.stats(b["month"]), self.stats(0)
        mdd, cdd = self.drawdown(curve) if curve else (0, 0)

        def line(name, s):
            if not s["n"]:
                return f"{name}: 매도 기록 없음"
            return (f"{name} {s['n']}건 · 승률 {s['wr']:.0f}%\n"
                    f"   {s['w']}승 {s['l']}패 · {man(s['pnl'], True)}원")

        out = ["<b>매매 성적</b> (매도 체결 기준)", line("이번달", sm), line("누적", sa)]
        if sa["n"]:
            pf = "∞" if sa["pf"] == float("inf") else (f"{sa['pf']:.2f}" if sa["pf"] is not None else "-")
            out.append("")
            out.append(f"평균 이익 {pct(sa['avg_w'])}")
            out.append(f"평균 손실 {pct(sa['avg_l'])}")
            out.append(f"손익비(PF) {pf}")
            out.append(f"거래당 기대값 {pct(sa['exp'], 2)}")
            if sa["hold_d"]:
                out.append(f"평균 보유 {sa['hold_d']:.1f}일")
        out.append("")
        out.append(f"수수료 누적 {won(sa['fee'])}")
        out.append(f"최대 낙폭 {mdd:.1f}%")
        out.append(f"지금 고점 대비 {cdd:.1f}%")
        return "\n".join(out), sa

    # ── 실현손익 (판 것만 · 기간별) ──
    def block_realized(self, st=None):
        b = self.bounds()
        life = self.db.get("lifetime")
        periods = [("오늘", b["day"]), ("이번주", b["week"]), ("이번달", b["month"]), ("올해", b["year"]), ("전체", 0)]
        lines = ["<b>실현손익</b>", "<i>판 것만 · 매도금액 − 평단×수량 − 수수료</i>"]
        rows = []
        for name, t in periods:
            rr = self.realized_rows(t)
            n = len(rr)
            w = sum(1 for r in rr if r["pnl"] > 0)
            pnl = sum(r["pnl"] for r in rr)
            wr = f"{w / n * 100:.0f}%" if n else "-"
            rows.append(f"{label(name)} {man(pnl, True):>9} {n:>5}건 {wr:>4}")
        lines.append("<i>기간 · 실현손익 · 매도 수 · 승률</i>")
        lines.append("<pre>" + esc("\n".join(rows)) + "</pre>")
        month = self.realized_rows(b["month"])
        if month:
            best = max(month, key=lambda r: r["pnl"])
            worst = min(month, key=lambda r: r["pnl"])
            lines.append(f"이번달 최고 {best['coin']} {man(best['pnl'], True)}원 ({pct(best['pct'])})")
            lines.append(f"이번달 최저 {worst['coin']} {man(worst['pnl'], True)}원 ({pct(worst['pct'])})")
        st = st or self.db.get("last_state")
        if st and st.get("hold"):
            upnl = sum(h["pnl"] or 0 for h in st["hold"].values())
            lines.append("")
            lines.append(f"참고: 평가손익(들고 있는 것) {man(upnl, True)}원")
        if not life:
            lines.append("<i>전체 기록 계산 전이라 '전체'는 기록 시작 이후만이에요</i>")
        return "\n".join(lines)

    def line_realized(self):
        b = self.bounds()
        today = sum(r["pnl"] for r in self.realized_rows(b["day"]))
        month = sum(r["pnl"] for r in self.realized_rows(b["month"]))
        return f"<b>실현손익</b> 오늘 {man(today, True)}원 · 이번달 {man(month, True)}원"

    def block_trades(self, limit=10):
        rows = self.db.q("SELECT * FROM trades ORDER BY ts DESC LIMIT ?", (limit,))
        if not rows:
            return "<b>최근 매도</b>\n아직 기록이 없어요"
        lines = []
        for r in rows:
            hd = f"{r['hold_h'] / 24:.1f}d" if r["hold_h"] else "  - "
            lines.append(f"{kst(r['ts']):%m/%d} {r['coin']:<6}{hd:>5} {pct(r['pct']):>7} {man(r['pnl'], True) if r['pnl'] is not None else '-':>8}")
        return "<b>최근 매도</b>  <i>날짜 · 코인 · 보유일 · 수익률 · 손익</i>\n<pre>" + esc("\n".join(lines)) + "</pre>"

    def block_orders(self):
        rows = self.db.get("open_orders_full", []) or []
        if not rows:
            return "<b>걸어둔 주문</b>\n없음"
        prices = fetch_prices({r["coin"] for r in rows})
        lines = []
        for r in sorted(rows, key=lambda r: (r["coin"], r["side"])):
            cur = prices.get(r["coin"])
            dist = (r["price"] / cur - 1) * 100 if cur else None
            side = "매수" if r["side"] == "bid" else "매도"
            lines.append(f"{'🟢' if r['side'] == 'bid' else '🔵'} {r['coin']} {side} {price_txt(r['price'])}원 × {qty(r['vol'])}"
                         f" ({won(r['price'] * r['vol'])})" + (f" · 현재가 대비 {pct(dist)}" if dist is not None else ""))
        return "<b>걸어둔 주문</b>\n" + "\n".join(lines)

    def full_report(self, st=None, title="내 계좌"):
        st = st or self.db.get("last_state") or self.snapshot()
        curve, flows = self.curve()
        g = self.goal(curve, flows)
        perf, sa = self.block_perf(curve)
        parts = [self.head(st, title), self.block_checkup(self.checkup(st, curve, flows)), self.block_ytd(st),
                 self.block_periods(curve, flows), self.line_realized(), self.block_holdings(st),
                 self.block_goal(g), perf]
        missing = self.db.get("flow_perm_missing", [])
        if missing:
            parts.append(f"<i>⚠️ {', '.join(missing)} 조회 권한이 없어 입출금이 수익으로 잡힐 수 있어요 (빗썸 API 키에 입금조회·출금조회 추가)</i>")
        return "\n\n".join(p for p in parts if p)

    # ── 아침 브리핑 (매일 MORNING_HOUR) ──
    @staticmethod
    def _public(name):
        try:
            r = requests.get(f"https://raw.githubusercontent.com/{GH_REPO}/main/data/{name}", timeout=10)
            return r.json()
        except Exception:
            return {}

    @staticmethod
    def _open_hours_ago(coin, hours):
        """hours 시간 전 1시간봉 시가 (밤사이 변화 계산용)."""
        try:
            data = bget("/v1/candles/minutes/60", {"market": f"KRW-{coin}", "count": hours + 1}, private=False)
            rows = sorted([r for r in data if isinstance(r, dict)], key=lambda r: r["candle_date_time_kst"])
            return fnum(rows[0].get("opening_price")) or None
        except (BithumbError, requests.RequestException, ValueError, KeyError, TypeError, IndexError):
            return None

    @staticmethod
    def trend(coin):
        """일봉 20일선 기준 추세 + 4시간 중앙선. (글, 20일선, 거리%) / 실패 시 None."""
        try:
            d = bget("/v1/candles/days", {"market": f"KRW-{coin}", "count": 27}, private=False)
            d = sorted([r for r in d if isinstance(r, dict)], key=lambda r: r["candle_date_time_kst"])
            cl = [fnum(r.get("trade_price")) for r in d]
            px = cl[-1]
            done = cl[:-1]                                           # 진행 중인 오늘 봉 제외
            if len(done) < 25:
                return None
            ma, ma5 = sum(done[-20:]) / 20, sum(done[-25:-5]) / 20   # 지금 20일선 / 5일 전 20일선
            if px > ma and ma >= ma5:
                txt = "📈 상승 추세"
            elif px < ma and ma < ma5:
                txt = "📉 하락 추세"
            else:
                txt = "↔️ 방향 전환 중"
            h4 = ""
            h = bget("/v1/candles/minutes/240", {"market": f"KRW-{coin}", "count": 21}, private=False)
            h = sorted([r for r in h if isinstance(r, dict)], key=lambda r: r["candle_date_time_kst"])
            hc = [fnum(r.get("trade_price")) for r in h]
            if len(hc) >= 21:
                h4 = "4시간 반등 중" if px > sum(hc[-21:-1]) / 20 else "4시간 약세"
            return txt, ma, (px / ma - 1) * 100, h4
        except (BithumbError, requests.RequestException, ValueError, KeyError, TypeError, IndexError, ZeroDivisionError):
            return None

    @staticmethod
    def trend_line(t, money=False):
        if not t:
            return ""
        txt, ma, dist, h4 = t
        return f"{txt} · 20일선 {man(ma) if money else price_txt(ma)} ({pct(dist)})" + (f" · {h4}" if h4 else "")

    def morning_brief(self, st=None):
        st = st or self.snapshot(notify=False)
        d = kst(now_ts())
        since = (d.replace(hour=REPORT_HOUR, minute=0, second=0, microsecond=0) - timedelta(days=1)
                 if d.hour < REPORT_HOUR else d.replace(hour=REPORT_HOUR, minute=0, second=0, microsecond=0)).timestamp()
        hours = max(1, int((now_ts() - since) // 3600))
        out = [f"☀️ <b>아침 브리핑</b> · {d:%m/%d}({'월화수목금토일'[d.weekday()]}) {d:%H:%M}"]

        # 1) 시장
        m = (self._public("latest.json") or {}).get("market") or {}
        gate = {"GO": "🟢 매수 가능", "SELECTIVE": "🟡 골라서만 매수", "STOP": "🔴 매수 금지"}.get(m.get("gate"), "⚪ 확인 안 됨")
        px = fetch_prices(["BTC", "ETH"])
        mk = []
        for c, nm in (("BTC", "비트"), ("ETH", "이더")):
            if px.get(c):
                o = self._open_hours_ago(c, hours)
                mk.append(f"{nm} {man(px[c])}" + (f" (밤사이 {pct((px[c] / o - 1) * 100)})" if o else ""))
        met = m.get("metrics") or {}
        bt = self.trend("BTC")
        if bt:
            mk.insert(1, self.trend_line(bt, money=True))
        if met.get("breadth_pct") is not None:
            mk.append(f"알트 {met['breadth_pct']:.0f}%만 20일선 위" if met["breadth_pct"] < 50 else f"알트 {met['breadth_pct']:.0f}%가 20일선 위")
        out.append(f"<b>시장</b> {gate}\n" + "\n".join(mk))

        # 2) 총자산 밤사이 변화
        row = self.db.q("SELECT total FROM snaps WHERE ts<=? ORDER BY ts DESC LIMIT 1", (since,))
        line = f"총자산 <b>{won(st['total'])}</b>"
        if row and row[0]["total"]:
            ch = st["total"] - row[0]["total"]
            line += f"\n밤사이 {man(ch, True)}원 ({pct(ch / row[0]['total'] * 100)}) <i>입출금 포함</i>"
        out.append(line)

        # 3) 보유 코인 + 가장 가까운 계획선
        alerts = [a for a in (self._public("price_alerts.json") or {}).get("alerts", []) if a.get("status") == "active"]
        keep = set(self.db.get("keep_forever", []) or [])
        major, minor = self.split_major(st)
        rows, warn = [], []
        for c, h in major:
            cur = h["price"]
            head = f"<b>{c}</b> {price_txt(cur)} ({pct(h['pct'])})" if h["pct"] is not None else f"<b>{c}</b> {price_txt(cur)}"
            if c in keep:
                rows.append(head + " · 기념")
                continue
            mine = [a for a in alerts if a.get("ticker") == c]
            def near(conds, below):
                cand = [fnum(a["price"]) for a in mine if a.get("cond") in conds
                        and (fnum(a["price"]) < cur if below else fnum(a["price"]) > cur)]
                return (max(cand) if below else min(cand)) if cand else None
            parts = []
            for name, conds, below in (("추매", ("low_below",), True), ("매도", ("high_above",), False),
                                       ("정리", ("close_below",), True)):
                v = near(conds, below)
                if v:
                    dist = (v / cur - 1) * 100
                    parts.append(f"{name} {price_txt(v)} {pct(dist, 0)}")
                    if name == "정리" and dist > -5:
                        warn.append(c)
            mark = " ⚠️" if c in warn else ""
            tl = self.trend_line(self.trend(c))
            rows.append(head + mark + (f"\n   {tl}" if tl else "") + ("\n   " + " · ".join(parts) if parts else ""))
        if rows:
            out.append(f"<b>내 코인</b> <i>{man(MAJOR_KRW)}원 이상 · 평단 대비</i>\n" + "\n".join(rows))
        if minor:
            g = self.group_sum(minor)
            out.append(f"기타 {g['n']}종목 {man(g['value'])}원 ({pct(g['pct'])})")
        if warn:
            out.append("⚠️ " + ", ".join(warn) + " — 정리선까지 5% 안. 오늘 일봉 마감 확인")

        # 4) 밤사이 체결·알림
        fills = self.db.q("SELECT coin, side, SUM(funds) f, COUNT(*) n FROM orders WHERE ts>=? GROUP BY coin, side ORDER BY f DESC",
                          (since,))
        ft = [f"{'🔴 매수' if r['side'] == 'bid' else '🔵 매도'} {r['coin']} {man(r['f'])}원" + (f" ({r['n']}건)" if r["n"] > 1 else "")
              for r in fills]
        fired = []
        for a in (self._public("price_alerts.json") or {}).get("alerts", []):
            fa = a.get("fired_at")
            try:
                if fa and datetime.fromisoformat(fa).timestamp() >= since:
                    fired.append(f"{a['ticker']} {price_txt(a['price'])}")
            except ValueError:
                pass
        out.append("<b>밤사이</b>\n체결: " + (", ".join(ft) if ft else "없음")
                   + "\n울린 알림: " + (", ".join(fired[:8]) + (" 외" if len(fired) > 8 else "") if fired else "없음"))
        if m.get("gate") == "STOP":
            out.append("<i>오늘 할 일: 새 코인 매수 쉬기 · 계획한 추매만 · 정리선은 일봉 마감으로 판단</i>")
        tl = TrendPaper(self.db).brief_line()
        if tl:
            out.append(tl)
        return "\n\n".join(out)

    # ── 추천 따라 산 매매 (돌파 추천·기존 추천과 실제 체결 연결) ──
    _PUB = {}

    def pub(self, name, ttl=600):
        """공개 데이터(깃허브 data/) 캐시 읽기."""
        hit = Bot._PUB.get(name)
        if hit and now_ts() - hit[0] < ttl:
            return hit[1]
        try:
            r = requests.get(f"https://raw.githubusercontent.com/{GH_REPO}/main/data/{name}", timeout=10)
            v = r.json()
        except Exception:
            v = hit[1] if hit else None
        Bot._PUB[name] = (now_ts(), v)
        return v

    def signals(self):
        """추천 목록: 돌파 추천(brk) + 기존 추천(ledger). issued_ts는 초 단위로 맞춤."""
        out = []
        for e in self.pub("brk_ledger.json") or []:
            if isinstance(e, dict) and e.get("ticker"):
                out.append(dict(e, kind="brk", ts=e["issued_ts"] / 1000))
        for e in self.pub("ledger.json") or []:
            if isinstance(e, dict) and e.get("ticker"):
                out.append(dict(e, kind="old", ts=e["issued_ts"] / 1000))
        return out

    @staticmethod
    def plan_amount(total, tier="swing"):
        amt = total * RISK_PCT / 100 / (0.5 * BRK_STOP_PCT / 100)   # 1차(절반)가 -7%에 손절되면 계좌의 RISK_PCT%
        return amt * (0.25 if tier == "small" else 1.0)

    def announce_signals(self, st):
        """새 돌파 추천(매수 가능 때)에 계좌 크기에 맞춘 금액을 따로 알림."""
        done = set(self.db.get("brk_announced", []) or [])
        msgs = []
        for e in self.signals():
            if e["kind"] != "brk" or e.get("gate") == "STOP" or e["id"] in done or e.get("status") != "open":
                continue
            if now_ts() - e["ts"] > 6 * 3600:
                done.add(e["id"])
                continue
            plan = self.plan_amount(st["total"], e.get("tier"))
            loss = plan * 0.5 * BRK_STOP_PCT / 100
            lines = [f"계획 금액 {man(plan)}원 (계좌의 {plan / st['total'] * 100:.0f}%)",
                     f"1차 {man(plan / 2)}원 · {price_txt(e['entry'])}원 근처",
                     f"2차 {man(plan / 2)}원 · {price_txt(e['add_px'])}원 (+3%) 도달 시",
                     f"손절 {price_txt(e['stop0'])}원 → 틀리면 약 {man(-loss, True)}원",
                     f"현금 {man(st['cash'])}원"]
            note = "\n<i>거래대금 작은 코인이라 1/4만 · 지정가로만</i>" if e.get("tier") == "small" else ""
            if st["cash"] < plan / 2:
                note += "\n⚠️ 현금이 1차 금액보다 적어요"
            msgs.append(f"💰 <b>돌파 추천 금액 · {e['ticker']}</b>\n" + boxq(lines) + note)
            done.add(e["id"])
        self.db.put("brk_announced", sorted(done)[-300:])
        for m in msgs:
            send(m)

    def follow_on_fill(self, coin, side, ts, px, qty_left):
        """체결 때 호출. 추천을 따라 산 매매면 기록하고, 단계 안내 문구를 돌려줌."""
        fol = self.db.get("follow", {}) or {}
        f = fol.get(coin)
        note = ""
        if side == "bid":
            if not f:
                cand = [s for s in self.signals() if s["ticker"] == coin and 0 <= ts - s["ts"] <= FOLLOW_H * 3600]
                cand.sort(key=lambda s: (s["kind"] != "brk", -s["ts"]))
                if cand:
                    s = cand[0]
                    f = {"sig_id": s["id"], "kind": s["kind"], "setup": s.get("setup"), "start_ts": int(ts), "buys": 1,
                         "entry": s.get("entry"), "add_px": s.get("add_px"), "stop0": s.get("stop0") or s.get("stop"),
                         "tp_px": s.get("tp_px") or s.get("t1"), "added": False, "sent": {}}
                    fol[coin] = f
                    nm = "🆕 돌파 추천" if s["kind"] == "brk" else "📎 기존 추천"
                    note = f"\n\n🧾 <b>{nm}을 따라 산 매매</b>로 기록했어요 ({kst(s['ts']):%m/%d %H시} 추천)"
                    if s["kind"] == "brk":
                        note += (f"\n다음: +3% <b>{price_txt(s['add_px'])}원</b>에 2차 매수 · 손절 <b>{price_txt(f['stop0'])}원</b>")
            else:
                f["buys"] += 1
                if f["kind"] == "brk" and not f["added"] and f.get("add_px") and px >= f["add_px"] * 0.99:
                    f["added"] = True
                    note = "\n\n✅ 2차 매수 확인 — 이제 <b>손절을 평단으로</b> 올리세요 (위 평단 그대로)"
        elif f and qty_left <= 1e-12:
            rows = self.db.q("SELECT SUM(pnl) p FROM trades WHERE coin=? AND ts>=?", (coin, f["start_ts"]))
            cost = self.db.q("SELECT SUM(funds) c FROM orders WHERE coin=? AND side='bid' AND ts>=?", (coin, f["start_ts"]))
            pnl, c = (rows[0]["p"] or 0.0), (cost[0]["c"] or 0.0)
            done = self.db.get("follow_done", []) or []
            done.append({"coin": coin, "sig_id": f["sig_id"], "kind": f["kind"], "setup": f.get("setup"),
                         "start_ts": f["start_ts"], "end_ts": int(ts), "pnl": pnl, "cost": c,
                         "pct": pnl / c * 100 if c else None})
            self.db.put("follow_done", done[-500:])
            fol.pop(coin, None)
            note = (f"\n\n📒 <b>추천 따라 한 매매 끝</b> · {pct(pnl / c * 100 if c else None)} ({man(pnl, True)}원)")
        self.db.put("follow", fol)
        return note

    def watch_follow(self, st):
        """추천 따라 산 코인의 단계 안내 (+3% 추가 · 손절 · +20% 절반 · 10일선 이탈). 같은 안내는 한 번만."""
        fol = self.db.get("follow", {}) or {}
        if not fol:
            return
        msgs = []
        today = kst(now_ts()).strftime("%Y-%m-%d")
        for coin, f in list(fol.items()):
            h = st["hold"].get(coin)
            if not h:
                continue
            if f["kind"] != "brk":
                continue
            cur, avg, sent = h["price"], h["avg"], f.setdefault("sent", {})
            def once(key, text):
                if not sent.get(key):
                    sent[key] = int(now_ts())
                    msgs.append(text)
            exited = bool(f.get("exited"))
            if not exited and not f["added"] and f.get("add_px") and cur >= f["add_px"]:
                once("add", f"📈 <b>{coin} +3% 도달</b> → 2차 매수 자리\n지금 {price_txt(cur)}원 · 계획 금액의 나머지 절반"
                            "\n<i>사면 손절을 평단으로 올려요</i>")
            if not f["added"] and f.get("stop0") and cur <= f["stop0"]:
                once("stop", f"🛑 <b>{coin} 1차 손절가 {price_txt(f['stop0'])}원 도달</b> → 정리\n지금 {price_txt(cur)}원")
            if f["added"] and avg and cur <= avg:
                once("avgstop", f"🛑 <b>{coin} 평단 {price_txt(avg)}원 아래</b> → 본전 정리\n지금 {price_txt(cur)}원")
            if not exited and f.get("tp_px") and cur >= f["tp_px"]:
                once("tp", f"🎯 <b>{coin} +20% 도달</b> ({price_txt(f['tp_px'])}원) → 절반 매도\n나머지는 일봉 10일선 아래 마감 때")
            if f.get("ma_day") != today and kst(now_ts()).hour >= 0:
                f["ma_day"] = today
                try:
                    d = bget("/v1/candles/days", {"market": f"KRW-{coin}", "count": 13}, private=False)
                    d = sorted([r for r in d if isinstance(r, dict)], key=lambda r: r["candle_date_time_kst"])[:-1]
                    cl = [fnum(r.get("trade_price")) for r in d]
                    if len(cl) >= 11:
                        ma, ma_prev = sum(cl[-10:]) / 10, sum(cl[-11:-1]) / 10
                        f["ma10"] = ma
                        b1, b2 = cl[-1] < ma, cl[-2] < ma_prev
                        if b1 and b2:
                            f["exited"] = True
                            once("ma_" + today, f"📉 <b>{coin} 일봉이 이틀 연속 10일선({price_txt(ma)}원) 아래 마감</b> → 전량 매도\n"
                                                f"어제 종가 {price_txt(cl[-1])}원 · 지금 {price_txt(cur)}원")
                        elif b1:
                            once("mawarn_" + today, f"⚠️ <b>{coin} 일봉이 10일선({price_txt(ma)}원) 아래 마감</b> — 주의\n"
                                                    f"오늘도 10일선 아래로 마감하면 전량 매도예요 · 지금 {price_txt(cur)}원")
                except (BithumbError, requests.RequestException, ValueError, KeyError, TypeError):
                    f["ma_day"] = None
        self.db.put("follow", fol)
        if msgs:
            send("🧭 <b>추천 매매 단계 안내</b>\n\n" + "\n\n".join(msgs))

    def block_signals(self, t_from=None, title="이번 달"):
        """추천 성적: 장부(가정) vs 내가 실제로 한 것 vs 추천 밖 매매."""
        t_from = self.bounds()["month"] if t_from is None else t_from
        sig = self.signals()
        def paper(kind):
            vals = []
            for s in sig:
                if s["kind"] != kind or s.get("gate") == "STOP" or not s.get("exit_ts"):
                    continue
                if s["exit_ts"] / 1000 < t_from:
                    continue
                if kind == "brk" and s.get("ret_pct") is not None:
                    vals.append(s["ret_pct"])
                elif kind == "old" and s.get("r_net") is not None and s.get("fill_price") and s["entry"] > s["stop"]:
                    vals.append(s["r_net"] * (s["entry"] - s["stop"]) / s["fill_price"] * 100)
            return vals
        done = [d for d in (self.db.get("follow_done", []) or []) if d["end_ts"] >= t_from]
        def mine(kind):
            r = [d for d in done if d["kind"] == kind]
            return r
        windows = {}
        for d in (self.db.get("follow_done", []) or []):
            windows.setdefault(d["coin"], []).append((d["start_ts"], d["end_ts"]))
        for c, f in (self.db.get("follow", {}) or {}).items():
            windows.setdefault(c, []).append((f["start_ts"], now_ts() + 1))
        off = [r for r in self.db.q("SELECT coin, ts, pnl, pct FROM trades WHERE ts>=? AND pnl IS NOT NULL", (t_from,))
               if not any(a <= r["ts"] <= b for a, b in windows.get(r["coin"], []))]
        def p_txt(v):
            return f"{len(v)}건 {pct(sum(v) / len(v))}" if v else "-"
        def m_txt(r):
            if not r:
                return "-"
            tot = sum(x["pnl"] for x in r)
            return f"{len(r)}건 {pct(sum(x['pct'] or 0 for x in r) / len(r))} ({man(tot, True)})"
        rows = [f"{'':8s}{'장부(가정)':>12s}  내가 실제로",
                f"{'돌파 추천':<6s}{p_txt(paper('brk')):>12s}  {m_txt(mine('brk'))}",
                f"{'기존 추천':<6s}{p_txt(paper('old')):>12s}  {m_txt(mine('old'))}"]
        off_tot = sum(r["pnl"] for r in off)
        rows.append(f"{'추천 밖':<6s}{'-':>12s}  " + (f"{len(off)}건 {pct(sum(r['pct'] or 0 for r in off) / len(off))} ({man(off_tot, True)})" if off else "-"))
        open_n = len(self.db.get("follow", {}) or {})
        return (f"📊 <b>추천 성적</b> · {title}\n<pre>" + esc("\n".join(rows)) + "</pre>"
                + "\n<i>장부: 추천대로 했다면 (계획 금액 대비) · 실제: 추천 후 48시간 안에 산 매매 · 추천 밖: 그 외 매도</i>"
                + (f"\n진행 중 {open_n}건" if open_n else ""))


    def month_report(self):
        now = kst(now_ts())
        first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        prev = (first - timedelta(days=1)).replace(day=1)
        curve, flows = self.curve()
        pts = [r for r in curve if prev.timestamp() <= r[0] <= first.timestamp()]
        if len(pts) < 2:
            return None
        end_idx = pts[-1][2]
        start_row = next((r for r in reversed(curve) if r[0] <= prev.timestamp()), curve[0])
        ret = (end_idx / start_row[2] - 1) * 100
        fsum = sum(k for ts, k in flows if start_row[0] < ts <= pts[-1][0])
        pnl = pts[-1][1] - start_row[1] - fsum
        s_rows = [r for r in self.db.q("SELECT * FROM trades WHERE ts>=? AND ts<? AND pct IS NOT NULL",
                                       (prev.timestamp(), first.timestamp()))]
        mg = ((1 + GOAL_PCT / 100) ** (1 / 12) - 1) * 100
        lines = [f"<b>{prev:%Y년 %m월} 성적표</b>",
                 f"수익률 <b>{pct(ret)}</b> ({man(pnl, True)}원) · 월 목표 {pct(mg)} → {'✅ 달성' if ret >= mg else '❌ 미달'}",
                 f"매도 {len(s_rows)}건"]
        if s_rows:
            w = [r for r in s_rows if r["pnl"] > 0]
            best = max(s_rows, key=lambda r: r["pct"])
            worst = min(s_rows, key=lambda r: r["pct"])
            lines[-1] += f" · 승률 {len(w) / len(s_rows) * 100:.0f}%"
            lines.append(f"최고 {best['coin']} {pct(best['pct'])} / 최저 {worst['coin']} {pct(worst['pct'])}")
        try:
            lines.append("\n" + self.block_signals(prev.timestamp(), f"{prev:%m}월"))
        except Exception as e:
            log(f"추천 성적 실패: {type(e).__name__}")
        return "\n".join(lines)

    # ── 공개 보유 목록 (종목·평단·비중만) ──
    def publish_public(self, st):
        url = f"https://api.github.com/repos/{GH_REPO}/contents/data/positions.json"
        h = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}
        r = requests.get(url, headers=h, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"GET {r.status_code}")
        meta = r.json()
        cur = json.loads(base64.b64decode(meta["content"]).decode())
        old = {p["ticker"]: p for p in cur.get("positions", [])}
        new = []
        for c, hh in sorted(st["hold"].items(), key=lambda x: -x[1]["value"]):
            if hh["value"] < PUBLIC_MIN_KRW:
                continue
            p = dict(old.get(c) or {"ticker": c, "style": "swing", "since": f"{kst(st['ts']):%Y-%m-%d}"})
            p["avg"] = rp(hh["avg"] or hh["price"])
            p["weight_pct"] = round(hh["weight"], 1)
            new.append(p)
        key = lambda lst: json.dumps([{k: v for k, v in p.items() if k != "weight_pct"} for p in lst], sort_keys=True)
        weights_moved = any(abs((old.get(p["ticker"], {}).get("weight_pct") or 0) - p["weight_pct"]) >= 2 for p in new)
        if key(new) == key(cur.get("positions", [])) and not weights_moved:
            return False
        cur["positions"] = new
        cur["synced_at"] = kst(st["ts"]).isoformat(timespec="seconds")
        body = {"message": "positions sync (server)", "sha": meta["sha"],
                "content": base64.b64encode((json.dumps(cur, ensure_ascii=False, indent=1) + "\n").encode()).decode()}
        r = requests.put(url, headers=h, json=body, timeout=15)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"PUT {r.status_code}")
        log("공개 보유목록 갱신 (종목·평단·비중)")
        return True

    # ── 텔레그램 명령 ──
    def handle(self, text):
        t = (text or "").strip().lower().lstrip("/").split("@")[0]
        first = t.split()[0] if t.split() else ""
        cmd = next((c for c, _ in COMMANDS if first == c), None)
        if not cmd:
            cmd = next((c for c, ws in WORDS.items() if any(w in t for w in ws)), None)
        if cmd in (None, "help"):
            send("<b>계좌 비서</b> — 메뉴 버튼이나 한글로 물어보세요\n"
                 + "\n".join(f"/{c} {d}" for c, d in COMMANDS[:-1])
                 + "\n\n예) '계좌', '점검', '보유', '승률', '주문', '목표'\n체결·입금은 자동으로 알려드려요.")
            return
        if cmd in ("trend", "trend_stop", "trend_go"):
            tp = TrendPaper(self.db)
            if cmd == "trend_stop":
                tp.set_paused(True)
                send("⏸ 추세 자동매매(가상)를 멈췄어요. 들고 있는 가상 코인은 그대로 두고, 새 매매만 안 해요. '재개'라고 보내면 다시 시작해요.")
            elif cmd == "trend_go":
                tp.set_paused(False)
                send("▶️ 추세 자동매매(가상)를 다시 시작해요. 다음 자정부터 신호대로 움직여요.")
            else:
                send(tp.status_text())
            return
        if cmd == "orders":
            try:
                self.sync_fills()
            except BithumbError:
                pass
            send(self.block_orders())
            return
        st = self.snapshot(notify=True)
        curve, flows = self.curve()
        if cmd == "brief":
            send(self.morning_brief(st))
            return
        if cmd == "signals":
            send(self.block_signals() + "\n\n" + self.block_signals(0, "전체 기간"))
            return
        if cmd == "account":
            send_photo(chart_account(self, st, curve, flows))
            send(self.full_report(st))
        elif cmd == "check":
            send_photo(chart_account(self, st, curve, flows))
            send(self.head(st, "내 계좌") + "\n\n" + self.block_checkup(self.checkup(st, curve, flows)))
        elif cmd == "holdings":
            send_photo(chart_holdings(self, st))
            send(self.head(st, "보유 코인") + "\n\n" + self.block_holdings(st) + "\n\n" + self.block_holdings_detail(st))
        elif cmd == "perf":
            send(self.block_perf(curve)[0] + "\n\n" + self.block_trades(5))
        elif cmd == "trades":
            send(self.block_trades(15))
        elif cmd in ("lifetime", "years", "coins"):
            if not self.db.get("lifetime"):
                self.start_lifetime(notify=True)
                send(self.LIFE_WAIT)
            elif not self.db.get("lifetime").get("coins") and cmd == "coins":
                self.start_lifetime(notify=False)
                send("코인별 성적은 새로 계산해야 해요. 몇 분 뒤 다시 '코인별'이라고 보내 주세요.")
            else:
                self.send_life(cmd)
        elif cmd == "export":
            send("파일을 만드는 중이에요. 기록이 많으면 몇 분 걸려요.")
            threading.Thread(target=lambda: Bot(DB(self.db.path)).send_export(), daemon=True).start()
        elif cmd == "realized":
            send(self.block_realized(st))
        elif cmd == "history":
            send(self.block_history())
        elif cmd == "year":
            send(self.head(st, "올해 실질 수익") + "\n\n" + self.block_ytd(st) + "\n\n" + self.block_goal(self.goal(curve, flows)))
        elif cmd == "goal":
            send(self.block_goal(self.goal(curve, flows)) + "\n\n" + self.block_periods(curve, flows))

    def poll_telegram(self, timeout=25):
        off = self.db.get("tg_offset", 0)
        res = tg("getUpdates", offset=off, timeout=timeout, allowed_updates=["message"])
        if not res or not res.get("ok"):
            time.sleep(5)
            return
        for u in res.get("result", []):
            self.db.put("tg_offset", u["update_id"] + 1)
            m = u.get("message") or {}
            if str((m.get("chat") or {}).get("id")) != TG_CHAT:      # 내 대화방 말고는 무시
                continue
            try:
                self.handle(m.get("text", ""))
            except Exception as e:
                tb = traceback.extract_tb(e.__traceback__)
                where = f"{tb[-1].name}:{tb[-1].lineno}" if tb else "?"
                log(f"명령 처리 오류: {type(e).__name__} @ {where}")
                traceback.print_exc()
                send(f"⚠️ 처리 중 오류가 났어요\n<code>{esc(type(e).__name__)}: {esc(str(e)[:120])} @ {esc(where)}</code>\n"
                     "이 메시지를 캡처해서 보내 주시면 고칠게요.")

    # ── 오류 알림 ──
    def on_error(self, e):
        self.err_count += 1
        log(f"오류: {type(e).__name__} {e if isinstance(e, BithumbError) else ''}")
        if isinstance(e, BithumbError) and e.status in (401, 403) and now_ts() - self.last_err_alert > 6 * 3600:
            self.last_err_alert = now_ts()
            send(f"⚠️ 빗썸 계좌 연결 실패 ({esc(str(e))})\n"
                 "API 키가 만료됐거나, 허용 IP·권한이 바뀌었을 수 있어요. 빗썸 API 관리 화면을 확인해 주세요.")

    # ── 메인 루프 ──
    def run(self):
        tg("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
        first = self.db.get("start_ts") is None
        if first:
            log("첫 실행: 과거 체결 내역을 불러옵니다")
            try:
                self.snapshot(notify=False)
                self.db.x("DELETE FROM pos")          # 과거 체결을 처음부터 다시 쌓아 평단·보유기간 계산
                self.sync_fills(notify=False, backfill=True)
                self.snapshot(notify=False)
                self.db.put("last_daily", f"{kst(now_ts()):%Y-%m-%d}")
                send("✅ <b>계좌 비서 연결 완료</b>\n지금부터 체결·입금을 바로 알려드리고, 매일 "
                     f"{REPORT_HOUR}시에 결산을 보내드려요.\n아래 메뉴(/) 버튼이나 '계좌'라고 보내 보세요.")
                send(self.full_report(self.db.get("last_state")))
            except Exception as e:
                self.on_error(e)
        if not self.db.get("history_sent"):
            try:
                send(self.block_history())
                self.db.put("history_sent", True)
            except Exception as e:
                log(f"기록 범위 확인 실패: {type(e).__name__}")
        if MM_DAYS > 0:
            try:
                MMWS().start()
            except Exception as e:
                log(f"호가 기록 시작 실패: {type(e).__name__}")
        else:                                       # 기록기를 끈 경우: 서버에 남은 기록 파일 정리(디스크 확보)
            for pth in (MM_DIR, os.path.join(os.path.dirname(DB_PATH) or ".", "mm_rec.db")):
                try:
                    if os.path.isdir(pth):
                        shutil.rmtree(pth, ignore_errors=True)
                        log("호가 기록: 서버 기록 폴더 정리")
                    elif os.path.exists(pth):
                        os.remove(pth)
                except OSError:
                    pass
        next_fill = next_snap = 0.0
        while True:
            t = now_ts()
            try:
                if t >= next_fill:
                    next_fill = t + FILL_EVERY
                    self.sync_fills()
                if t >= next_snap:
                    next_snap = t + SNAP_EVERY
                    self.snapshot()
                self.scheduled()
                self.err_count = 0
            except Exception as e:
                self.on_error(e)
                if not isinstance(e, (BithumbError, requests.RequestException)):
                    traceback.print_exc()
            if TG_TOKEN and TG_CHAT:
                self.poll_telegram(timeout=25)
            else:
                time.sleep(30)

    def scheduled(self):
        d = kst(now_ts())
        today = f"{d:%Y-%m-%d}"
        try:
            tp = TrendPaper(self.db)
            if self.db.get(tp.KEY) is None:                 # 첫 시작: 상태 만들고 안내 + 같은 코드로 과거 재생
                st0 = tp.state(); st0["last_day"] = today if d.hour >= TREND_WINDOW_H else None
                tp.save(st0)
                send("🤖 <b>추세 자동매매 1단계: 가상 매매를 시작했어요</b>\n실제 주문은 하나도 안 나가요.\n\n"
                     f"• 가상 예산 {man(TREND_BUDGET)} (" + ", ".join(f"{c} {w*100:.0f}%" for c, w in TREND_SPLIT.items()) + ")\n"
                     "• 매일 자정 직후: 어제 일봉 종가가 20일 평균 위면 보유, 아래면 현금\n"
                     f"• 안전장치: 1회 주문 {man(TREND_MAX_ORDER)} 이하, 예산 대비 -{TREND_MAX_DD:.0f}% 넘으면 자동 정지, 하루 한 번만\n"
                     "• 매매할 때만 알려드리고, 아침 브리핑에 상태 한 줄이 붙어요\n"
                     "• '추세'라고 보내면 현황, '정지' / '재개'로 멈추고 다시 시작")
                try:
                    send(tp.replay_text())
                    send(tp.status_text())
                except (BithumbError, requests.RequestException) as e:
                    log(f"추세 재생 실패: {type(e).__name__}")
            elif d.hour < TREND_WINDOW_H or tp.state().get("last_day") != today:
                tp.run_daily()
        except (BithumbError, requests.RequestException) as e:
            log(f"추세 가상매매 실패: {type(e).__name__} {e}")
        y = self.db.get("ytd")
        if (not y or y.get("y0") != self.bounds()["year"]
                or (d.hour >= 5 and kst(y.get("computed", 0)).strftime("%Y-%m-%d") != today)):
            if now_ts() - (self.db.get("ytd_fail_at") or 0) > 3600:
                try:
                    self.compute_ytd()
                except (BithumbError, requests.RequestException) as e:
                    log(f"올해 수익 계산 실패: {type(e).__name__} {e}")
                    self.db.put("ytd_fail_at", now_ts())
        if MORNING_HOUR <= d.hour < MORNING_HOUR + 3 and self.db.get("last_morning") != today:
            self.db.put("last_morning", today)
            try:
                send(self.morning_brief())
            except Exception as e:
                log(f"아침 브리핑 실패: {type(e).__name__} {e}")
        if d.hour >= REPORT_HOUR and self.db.get("last_daily") != today:
            self.db.put("last_daily", today)
            st = self.db.get("last_state")
            if st:
                curve, flows = self.curve()
                send_photo(chart_account(self, st, curve, flows))
            send(self.full_report(st, title="오늘의 결산"))
        life = self.db.get("lifetime")
        started = self.db.get("lifetime_started") or 0
        stale_start = now_ts() - started > 3600              # 계산 중 재시작(업데이트)돼 끊긴 경우 다시
        need_real = bool(life) and not self.db.q("SELECT 1 FROM realized LIMIT 1")   # 실현손익 기록표 첫 생성
        if ((not life or "coins" not in life or need_real) and stale_start) or \
                (life and d.weekday() == 6 and d.hour >= 4 and now_ts() - life["computed"] > 86400 * 3):
            self.db.put("lifetime_started", now_ts())
            self.start_lifetime(notify=not life or "coins" not in life)
        if d.day == 1 and d.hour >= 9 and self.db.get("last_monthly") != f"{d:%Y-%m}":
            self.db.put("last_monthly", f"{d:%Y-%m}")
            txt = self.month_report()
            if txt:
                send_photo(chart_monthly(self))
                send(txt)


# ───────────────────────── 추세 추종 자동매매 — 1단계: 가상 매매 (2026-12-28) ─────────────────────────
# 규칙 (analysis/2026-12-핵심전략-재설계.md): 빗썸 일봉(자정 마감) 종가가 20일 평균 위면 보유, 아래면 현금.
# 자정 직후 한 번 판단해서 '지금 가격'으로 가상 체결한다. 실제 주문은 절대 내지 않는다 (주문 함수 자체가 없음).
# 안전장치는 실전 때와 똑같이 미리 돌려 본다: 1회 주문 상한, 예산 상한, 누적 손실 한도, 하루 한 번만, 비상 정지.
TREND_BUDGET = float(os.environ.get("COINBOT_TREND_BUDGET", "2000000"))          # 가상 예산 (원)
TREND_SPLIT = {k: float(v) for k, v in (p.split(":") for p in os.environ.get("COINBOT_TREND_SPLIT", "BTC:0.6,ETH:0.4").split(","))}
TREND_MA = int(os.environ.get("COINBOT_TREND_MA", "20"))
TREND_MAX_ORDER = float(os.environ.get("COINBOT_TREND_MAX_ORDER", "3000000"))   # 1회 주문 상한 (원)
TREND_MAX_DD = float(os.environ.get("COINBOT_TREND_MAX_DD_PCT", "15"))          # 예산 대비 누적 손실 한도(%) → 넘으면 정지
TREND_FEE = 0.04          # 빗썸 수수료 편도 %
TREND_SLIP = 0.05         # 가상 체결 미끄러짐 여유 편도 %
TREND_WINDOW_H = 3        # 자정 뒤 몇 시간 안에만 판단 (서버가 늦게 켜져도 엉뚱한 시각에 매매하지 않게)


def trend_decide(closes, ma=TREND_MA):
    """완성된 일봉 종가 목록(오래된→최근) → (보유할지, 종가, 평균, 평균 대비 %). 데이터 부족이면 None."""
    if len(closes) < ma:
        return None
    m = sum(closes[-ma:]) / ma
    c = closes[-1]
    return c > m, c, m, (c / m - 1) * 100


def trend_fill(side, px, krw=None, qty=None):
    """가상 체결: 사면 (받는 수량, 쓴 돈), 팔면 (판 수량, 받는 돈). 수수료·미끄러짐 반영."""
    if side == "buy":
        p = px * (1 + TREND_SLIP / 100)
        q = krw * (1 - TREND_FEE / 100) / p
        return q, krw
    p = px * (1 - TREND_SLIP / 100)
    return qty, qty * p * (1 - TREND_FEE / 100)


def trend_replay(rows, budget, ma=TREND_MA):
    """같은 판단·체결 함수로 과거 일봉 재생. rows: [(날짜, 시가, 종가)] 오래된→최근. 판단은 종가, 체결은 다음날 시가.
    반환: (최종 평가액, 매수 횟수, 최대 낙폭 %, 그냥 보유 수익률 %)"""
    cash, q, buys, peak, mdd = budget, 0.0, 0, budget, 0.0
    for i in range(ma, len(rows)):
        dec = trend_decide([r[2] for r in rows[:i]], ma)
        if dec is None:
            continue
        o = rows[i][1]
        if dec[0] and q == 0:
            q, _ = trend_fill("buy", o, krw=cash); cash = 0; buys += 1
        elif not dec[0] and q > 0:
            _, cash = trend_fill("sell", o, qty=q); q = 0
        eq = cash + q * rows[i][2]
        peak = max(peak, eq); mdd = min(mdd, eq / peak - 1)
    final = cash + q * rows[-1][2]
    bh = (rows[-1][2] / rows[ma][1] - 1) * 100 if len(rows) > ma else 0
    return final, buys, mdd * 100, bh


class TrendPaper:
    KEY = "trend_paper"

    def __init__(self, db):
        self.db = db

    def state(self):
        s = self.db.get(self.KEY)
        if not s:
            s = {"started": now_ts(), "budget": TREND_BUDGET, "paused": False, "last_day": None,
                 "sleeves": {c: {"cash": round(TREND_BUDGET * w), "qty": 0.0, "cost": 0.0, "since": None}
                             for c, w in TREND_SPLIT.items()},
                 "trades": [], "notes": []}
        return s

    def save(self, s):
        self.db.put(self.KEY, s)

    def daily_closes(self, coin, n=TREND_MA + 6):
        """완성된 일봉만 (오늘 진행 중인 봉 제외). [(날짜, 시가, 종가)] 오래된→최근."""
        data = bget("/v1/candles/days", {"market": f"KRW-{coin}", "count": n}, private=False)
        today = f"{kst(now_ts()):%Y-%m-%d}"
        rows = sorted(((r["candle_date_time_kst"][:10], fnum(r.get("opening_price")), fnum(r["trade_price"]))
                       for r in data), key=lambda x: x[0])
        return [r for r in rows if r[0] < today]

    def value(self, s, prices):
        return sum(v["cash"] + v["qty"] * prices.get(c, 0) for c, v in s["sleeves"].items())

    def run_daily(self, force=False):
        """자정 직후 하루 한 번. 신호대로 가상 매매하고, 바뀐 게 있으면 알린다."""
        d = kst(now_ts())
        today = f"{d:%Y-%m-%d}"
        s = self.state()
        if s.get("last_day") == today and not force:
            return None
        if not force and d.hour >= TREND_WINDOW_H:           # 시간이 지나 버렸으면 오늘은 건너뜀 (기록만)
            s["last_day"] = today
            s["notes"] = (s.get("notes", []) + [f"{today} 판단 시각 지남 → 건너뜀"])[-20:]
            self.save(s)
            return None
        prices = fetch_prices(list(s["sleeves"]))
        msgs, sig = [], {}
        for coin, sl in s["sleeves"].items():
            rows = self.daily_closes(coin)
            dec = trend_decide([r[2] for r in rows])
            px = prices.get(coin)
            if dec is None or not px:
                msgs.append(f"⚠️ {coin} 시세를 못 받아서 오늘은 판단 안 함")
                continue
            want, c, m, gap = dec
            sig[coin] = dec
            if s.get("paused"):
                continue
            if want and sl["qty"] == 0:
                krw = min(sl["cash"], TREND_MAX_ORDER)                     # 안전장치: 1회 상한
                if krw < 5000:
                    continue
                q, spent = trend_fill("buy", px, krw=krw)
                sl.update(cash=sl["cash"] - spent, qty=q, cost=spent, since=now_ts())
                s["trades"].append({"ts": now_ts(), "coin": coin, "side": "buy", "px": px, "qty": q, "krw": spent})
                msgs.append(f"🟢 <b>{coin} 가상 매수</b> {price_txt(px)} · {man(spent)}\n"
                            f"   어제 종가 {price_txt(c)} > 20일 평균 {price_txt(m)} ({pct(gap)})")
            elif not want and sl["qty"] > 0:
                q, got = trend_fill("sell", px, qty=sl["qty"])
                pnl = got - sl["cost"]
                s["trades"].append({"ts": now_ts(), "coin": coin, "side": "sell", "px": px, "qty": q, "krw": got,
                                    "pnl": pnl, "pct": pnl / sl["cost"] * 100 if sl["cost"] else 0})
                sl.update(cash=sl["cash"] + got, qty=0.0, cost=0.0, since=None)
                msgs.append(f"🔴 <b>{coin} 가상 매도</b> {price_txt(px)} · {man(got)} ({man(pnl, sign=True)}, "
                            f"{pct(s['trades'][-1]['pct'])})\n   어제 종가 {price_txt(c)} < 20일 평균 {price_txt(m)} ({pct(gap)})")
        eq = self.value(s, prices)
        if not s.get("paused") and eq < s["budget"] * (1 - TREND_MAX_DD / 100):   # 안전장치: 누적 손실 한도
            s["paused"] = True
            msgs.append(f"⛔ 가상 계좌가 예산 대비 -{TREND_MAX_DD:.0f}%를 넘어서 자동으로 멈췄어요. '재개'라고 보내면 다시 시작해요.")
        s["last_day"] = today
        s["last_sig"] = {k: {"hold": v[0], "close": v[1], "ma": v[2], "gap": v[3]} for k, v in sig.items()}
        self.save(s)
        if msgs:
            send("🤖 <b>추세 자동매매 (가상)</b> · 실제 주문 아님\n\n" + "\n\n".join(msgs)
                 + f"\n\n가상 계좌 {man(eq)} ({pct((eq / s['budget'] - 1) * 100)})")
        return msgs

    def status_text(self):
        s = self.state()
        prices = fetch_prices(list(s["sleeves"]))
        out = ["🤖 <b>추세 자동매매 — 가상 매매 중</b> (실제 주문 없음)",
               "규칙: 자정 일봉 종가가 20일 평균 위면 보유, 아래면 현금" + (" · ⏸ 정지됨" if s.get("paused") else "")]
        for coin, sl in s["sleeves"].items():
            try:
                dec = trend_decide([r[2] for r in self.daily_closes(coin)])
            except (BithumbError, requests.RequestException):
                dec = None
            px = prices.get(coin, 0)
            if sl["qty"] > 0:
                val = sl["qty"] * px
                line = f"🟢 <b>{coin}</b> 보유 · {man(val)} ({pct((val / sl['cost'] - 1) * 100) if sl['cost'] else '-'})"
            else:
                line = f"⚪ <b>{coin}</b> 현금 {man(sl['cash'])}"
            if dec:
                line += (f"\n   어제 종가 {price_txt(dec[1])} / 20일 평균 {price_txt(dec[2])} ({pct(dec[3])})"
                         f" → 오늘 밤 기준 {'보유' if dec[0] else '현금'}")
            out.append(line)
        eq = self.value(s, prices)
        sells = [t for t in s["trades"] if t["side"] == "sell"]
        out.append(f"가상 계좌 {man(eq)} / 시작 {man(s['budget'])} ({pct((eq / s['budget'] - 1) * 100)})"
                   f" · 매매 {len(s['trades'])}번, 끝난 매매 {len(sells)}번 (수익 {sum(1 for t in sells if t['pnl'] > 0)})")
        out.append(f"시작 {kst(s['started']):%m/%d} · 자정 직후 하루 한 번 판단 · '정지' / '재개'로 멈추고 다시 시작")
        return "\n\n".join(out)

    def replay_text(self, days=200):
        out = ["🧪 <b>같은 코드로 지난 일봉 다시 돌려 보기</b> (판단은 종가, 체결은 다음날 시가, 수수료·미끄러짐 포함)"]
        for coin, w in TREND_SPLIT.items():
            rows = self.daily_closes(coin, n=days)
            if len(rows) <= TREND_MA + 5:
                continue
            b = TREND_BUDGET * w
            final, buys, mdd, bh = trend_replay(rows, b)
            out.append(f"<b>{coin}</b> {rows[TREND_MA][0][5:]}~{rows[-1][0][5:]}: 규칙대로 {pct((final / b - 1) * 100)}"
                       f" (매수 {buys}번, 최대 낙폭 {pct(mdd)}) · 그냥 보유 {pct(bh)}")
        return "\n".join(out)

    def brief_line(self):
        s = self.db.get(self.KEY)
        if not s or not s.get("last_sig"):
            return ""
        parts = [f"{c} {'🟢보유' if v['hold'] else '⚪현금'}({pct(v['gap'])})" for c, v in s["last_sig"].items()]
        return "🤖 추세 가상매매: " + " · ".join(parts) + (" · ⏸정지" if s.get("paused") else "")

    def set_paused(self, on: bool):
        s = self.state()
        s["paused"] = on
        if not on and self.db.get(self.KEY) is None:
            pass
        self.save(s)


# ───────────────────────── 호가·체결 실시간 기록 (웹소켓, 공개 시세만) ─────────────────────────
# 연구용. 키·계좌·주문을 쓰지 않는다. 빗썸 공개 웹소켓에서 체결과 호가(위 5칸)를 받아 며칠 동안 저장한다.
#   · 종목: 기록 시작 시점의 24시간 거래대금 상위 N개를 한 번 정해 끝까지 고정 (결과를 보고 고르지 않기 위함)
#   · 체결은 웹소켓 번호(sequential_id, 체결마다 고유)와 거래소 시각·받은 시각을 함께 저장
#     (REST 의 sequential_id 는 '체결 시각×10000' 이라 고유하지 않음 — 2026-11-11 감사에서 확인)
#   · 6시간 단위 파일로 묶어 저장소의 릴리스 첨부(mmrec-data)에 올리고 서버에서는 지운다
#   · 상태(건수·지연·업로드)는 data/mmrec/status.json 에 1시간마다 올린다
MM_TOP_N = int(os.environ.get("COINBOT_MM_TOP_N", "10"))
MM_MARKETS = [m.strip() for m in os.environ.get("COINBOT_MM_MARKETS", "").split(",") if m.strip()]   # 비우면 규칙으로 선정
MM_DAYS = float(os.environ.get("COINBOT_MM_DAYS", "0"))     # 서버에서는 끔(2026-11-12). 기록은 GitHub 작업(mmrec.yml)에서 돈다
MM_DIR = os.environ.get("COINBOT_MM_DIR", os.path.join(os.path.dirname(DB_PATH) or ".", "mmws"))
MM_WS_URL = "wss://ws-api.bithumb.com/websocket/v1"
MM_RELEASE_TAG = "mmrec-data"
MM_RUN_ID = "ws1"                 # 기록을 새로 시작하려면 이 값을 바꾼다
MM_BLOCK_H = 6                    # 파일 하나에 담는 시간(UTC 기준 0·6·12·18시에 끊음)
MM_LEVELS = 5
MM_MIN_FREE = 1.5e9               # 디스크 여유가 이보다 적으면 기록 중단
MM_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def gh_put_file(path: str, raw: bytes, message: str) -> bool:
    """공개 저장소에 작은 파일 올리기(있으면 덮어쓰기). 시장 데이터·상태 전용."""
    if not GH_TOKEN:
        return False
    url = f"https://api.github.com/repos/{GH_REPO}/contents/{path}"
    h = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}
    body = {"message": message, "content": base64.b64encode(raw).decode()}
    r = requests.get(url, headers=h, timeout=20)
    if r.status_code == 200:
        body["sha"] = r.json().get("sha")
    r = requests.put(url, headers=h, json=body, timeout=60)
    return r.status_code in (200, 201)


def gh_release_upload(path: str, name: str, tag: str = MM_RELEASE_TAG) -> int:
    """릴리스 첨부로 파일 올리기. 돌려주는 값: 마지막 HTTP 상태(201 이면 성공). 같은 이름이 있으면 지우고 다시 올림."""
    if not GH_TOKEN:
        return 0
    h = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}
    api = f"https://api.github.com/repos/{GH_REPO}"
    r = requests.get(f"{api}/releases/tags/{tag}", headers=h, timeout=20)
    if r.status_code == 404:
        r = requests.post(f"{api}/releases", headers=h, timeout=20, json={
            "tag_name": tag, "name": "호가·체결 기록 (연구용 원자료)", "prerelease": True,
            "body": "빗썸 공개 웹소켓에서 받은 체결·호가 원자료. 계좌 정보 없음."})
    if r.status_code not in (200, 201):
        return r.status_code
    rid = r.json().get("id")
    up = f"https://uploads.github.com/repos/{GH_REPO}/releases/{rid}/assets"
    code = 0
    for attempt in (1, 2):
        with open(path, "rb") as f:
            r = requests.post(up, headers=dict(h, **{"Content-Type": "application/gzip"}), params={"name": name}, data=f, timeout=600)
        code = r.status_code
        if code != 422:
            break
        page = 1                                   # 같은 이름이 이미 있음 → 찾아서 지우고 한 번 더
        while page <= 10:
            lst = requests.get(f"{api}/releases/{rid}/assets", headers=h, params={"per_page": 100, "page": page}, timeout=20)
            items = lst.json() if lst.status_code == 200 else []
            hit = [a for a in items if isinstance(a, dict) and a.get("name") == name]
            if hit:
                requests.delete(f"{api}/releases/assets/{hit[0]['id']}", headers=h, timeout=20)
                break
            if len(items) < 100:
                break
            page += 1
    return code


class MiniWS:
    """표준 라이브러리만 쓰는 최소 웹소켓 클라이언트 (wss, 수신 위주, 핑/퐁, 조각난 메시지 처리)."""

    def __init__(self, url=MM_WS_URL, timeout=20):
        u = urlsplit(url)
        self.host, self.port, self.path = u.hostname, u.port or 443, (u.path or "/")
        self.timeout, self.sock, self.buf, self.frag = timeout, None, b"", []

    def connect(self):
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        self.sock.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {self.path} HTTP/1.1\r\nHost: {self.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: coinbot-mmrec\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("handshake closed")
            head += chunk
            if len(head) > 65536:
                raise ConnectionError("handshake too long")
        h, rest = head.split(b"\r\n\r\n", 1)
        lines = h.split(b"\r\n")
        if b" 101" not in lines[0]:
            raise ConnectionError("handshake " + lines[0][:40].decode("latin1"))
        want = base64.b64encode(hashlib.sha1((key + MM_WS_GUID).encode()).digest())
        got = [ln.split(b":", 1)[1].strip() for ln in lines[1:] if ln.lower().startswith(b"sec-websocket-accept:")]
        if not got or got[0] != want:
            raise ConnectionError("handshake accept mismatch")
        self.buf, self.frag = rest, []

    def _parse(self):
        """버퍼에 프레임 하나가 온전히 있으면 (fin, opcode, payload) 를 꺼내고, 모자라면 None (버퍼는 그대로)."""
        b = self.buf
        if len(b) < 2:
            return None
        fin, op, masked, ln, pos = b[0] & 0x80, b[0] & 0x0F, b[1] & 0x80, b[1] & 0x7F, 2
        if ln == 126:
            if len(b) < 4:
                return None
            ln, pos = struct.unpack(">H", b[2:4])[0], 4
        elif ln == 127:
            if len(b) < 10:
                return None
            ln, pos = struct.unpack(">Q", b[2:10])[0], 10
        mk = b""
        if masked:
            if len(b) < pos + 4:
                return None
            mk, pos = b[pos:pos + 4], pos + 4
        if len(b) < pos + ln:
            return None
        payload = b[pos:pos + ln]
        if masked:
            payload = bytes(c ^ mk[i % 4] for i, c in enumerate(payload))
        self.buf = b[pos + ln:]
        return bool(fin), op, payload

    def _send(self, op, payload=b""):
        mk, n = os.urandom(4), len(payload)
        head = bytes([0x80 | op])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(head + mk + bytes(c ^ mk[i % 4] for i, c in enumerate(payload)))

    def send_text(self, s: str):
        self._send(0x1, s.encode())

    def ping(self):
        self._send(0x9, b"")

    def recv(self) -> bytes:
        """메시지 하나를 돌려준다. 제어 프레임은 안에서 처리. 일정 시간 아무것도 안 오면 socket.timeout."""
        while True:
            fr = self._parse()
            if fr is None:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise ConnectionError("closed")
                self.buf += chunk
                continue
            fin, op, payload = fr
            if op == 0x9:
                self._send(0xA, payload)
            elif op == 0x8:
                raise ConnectionError("server close")
            elif op in (0x1, 0x2):
                if fin:
                    return payload
                self.frag = [payload]
            elif op == 0x0:
                self.frag.append(payload)
                if fin:
                    msg, self.frag = b"".join(self.frag), []
                    return msg

    def close(self):
        for fn in (lambda: self._send(0x8, b""), lambda: self.sock.close()):
            try:
                fn()
            except Exception:
                pass


class MMWS:
    """웹소켓 호가·체결 기록기. 파일 한 줄 형식:
         T,받은시각(µs),발송시각(ms),체결시각(ms),번호,방향,가격,수량,종류
         B,받은시각(µs),호가시각(µs),종류,매도총량,매수총량,[매수가,매수량,매도가,매도량]×5
         E,받은시각(µs),사건(connect 등)        ← 연결이 새로 맺어진 시점. 그 앞은 빠진 구간일 수 있음
    """

    def __init__(self, base=MM_DIR, days=MM_DAYS, top_n=MM_TOP_N, markets=None, ws_factory=None,
                 uploader=None, status_put=None, sender=None, ranker=None):
        self.base, self.days, self.top_n = base, days, top_n
        self.fixed = list(markets or MM_MARKETS)
        self.ws_factory = ws_factory or (lambda: MiniWS(MM_WS_URL))
        self.uploader = uploader or gh_release_upload
        self.status_put = status_put or gh_put_file
        self.send = sender or send
        self.ranker = ranker or self.rank_markets
        self.lock = threading.Lock()
        self.w = {}                       # 코인 → (파일 경로, 파일)
        self.st = {}
        self.lat = {"trade_pub_ms": [], "trade_net_ms": [], "book_ms": []}
        self.session = {"reconnects": 0, "errors": {}, "started": time.time()}
        self.next_flush = self.next_scan = self.next_status = 0.0
        self.upq, self.stop_up, self.inflight, self.up_fails = [], threading.Event(), set(), 0
        self.ws = None

    # ── 상태 ──
    def _state_path(self):
        return os.path.join(self.base, "state.json")

    def load_state(self):
        os.makedirs(self.base, exist_ok=True)
        try:
            st = json.load(open(self._state_path()))
        except (OSError, ValueError):
            st = {}
        if st.get("run") != MM_RUN_ID:
            st = {"run": MM_RUN_ID}
        st.setdefault("counts", {}); st.setdefault("uploaded", []); st.setdefault("upload_fail", 0); st.setdefault("last_upload_http", None)
        self.st = st
        return st

    def save_state(self):
        with self.lock:
            tmp = self._state_path() + ".tmp"
            for _ in range(3):
                try:
                    txt = json.dumps(self.st, ensure_ascii=False)
                    break
                except RuntimeError:                 # 다른 스레드가 건수를 고치는 순간과 겹친 경우
                    time.sleep(0.05)
            else:
                return
            with open(tmp, "w") as f:
                f.write(txt)
            os.replace(tmp, self._state_path())

    @staticmethod
    def rank_markets(n):
        """지금 시점 24시간 거래대금 상위 n개 KRW 마켓: [(마켓, 거래대금), ...]"""
        coins = sorted(krw_markets())
        rows = []
        for i in range(0, len(coins), 40):
            chunk = coins[i:i + 40]
            data = _tick(",".join(f"KRW-{c}" for c in chunk))
            if data is None:
                data = []
                for c in chunk:
                    data += _tick(f"KRW-{c}") or []
            rows += [(str(t.get("market")), fnum(t.get("acc_trade_price_24h"))) for t in data]
        rows.sort(key=lambda x: -x[1])
        return rows[:n]

    # ── 파일 ──
    @staticmethod
    def block_name(code, t):
        d = datetime.fromtimestamp(t, timezone.utc)
        return f"{code[4:]}_{d:%Y%m%d}T{d.hour // MM_BLOCK_H * MM_BLOCK_H:02d}"

    def writer(self, code, t):
        name = self.block_name(code, t)
        cur = self.w.get(code)
        if cur and cur[0] == name:
            return cur[1]
        if cur:
            cur[1].close()
        f = open(os.path.join(self.base, name + ".csv"), "a", buffering=1 << 16)
        self.w[code] = (name, f)
        return f

    def close_all(self):
        for name, f in self.w.values():
            try:
                f.close()
            except OSError:
                pass
        self.w = {}

    def event(self, t, what):
        for code in self.st.get("markets", []):
            self.writer(code, t).write(f"E,{int(t * 1e6)},{what}\n")

    # ── 메시지 ──
    def on_message(self, raw, t):
        try:
            d = json.loads(raw)
        except ValueError:
            self._err("parse")
            return
        ty, code = d.get("type"), d.get("code")
        if ty not in ("trade", "orderbook") or not code:
            return
        cnt = self.st["counts"].setdefault(code, [0, 0])
        if ty == "trade":
            ts, tts = d.get("timestamp"), d.get("trade_timestamp")
            self.writer(code, t).write(f"T,{int(t * 1e6)},{ts},{tts},{d.get('sequential_id')},{d.get('ask_bid')},"
                                       f"{d.get('trade_price')},{d.get('trade_volume')},{d.get('stream_type')}\n")
            cnt[0] += 1
            if d.get("stream_type") == "REALTIME" and ts and tts:
                self._lat("trade_pub_ms", ts - tts); self._lat("trade_net_ms", t * 1000 - ts)
        else:
            u = (d.get("orderbook_units") or [])[:MM_LEVELS]
            ts = d.get("timestamp")
            lv = ",".join(f"{x.get('bid_price')},{x.get('bid_size')},{x.get('ask_price')},{x.get('ask_size')}" for x in u)
            self.writer(code, t).write(f"B,{int(t * 1e6)},{ts},{d.get('stream_type')},{d.get('total_ask_size')},{d.get('total_bid_size')},{lv}\n")
            cnt[1] += 1
            if d.get("stream_type") == "REALTIME" and ts:
                self._lat("book_ms", t * 1000 - ts / 1000)

    def _lat(self, k, v):
        a = self.lat[k]
        a.append(v)
        if len(a) > 20000:
            del a[:10000]

    def _err(self, kind):
        self.session["errors"][kind] = self.session["errors"].get(kind, 0) + 1

    # ── 주기 작업 ──
    def housekeeping(self, t):
        if t >= self.next_flush:
            self.next_flush = t + 5
            for _, f in self.w.values():
                f.flush()
        if t >= self.next_scan:
            self.next_scan = t + 60
            self.scan_closed(t)
            free = shutil.disk_usage(self.base).free
            if free < MM_MIN_FREE:
                raise MMStop(f"디스크 여유 부족 ({free / 1e9:.1f}GB)")
        if t >= self.next_status:
            self.next_status = t + 3600
            self.push_status()

    def scan_closed(self, t, include_open=False):
        """지난 시간 구간의 파일을 업로드 대기열에 넣는다."""
        open_names = set() if include_open else {v[0] for v in self.w.values()}
        cur = {self.block_name(c, t) for c in self.st.get("markets", [])} if not include_open else set()
        for fn in sorted(os.listdir(self.base)):
            if not (fn.endswith(".csv") or fn.endswith(".csv.gz")):
                continue
            name = fn.replace(".csv.gz", "").replace(".csv", "")
            if name in open_names or name in cur:
                continue
            p = os.path.join(self.base, fn)
            with self.lock:
                if name not in self.inflight and name not in {os.path.basename(q).split(".csv")[0] for q in self.upq}:
                    self.upq.append(p)

    def upload_loop(self):
        while not self.stop_up.is_set() or self.upq:
            with self.lock:
                p = self.upq.pop(0) if self.upq else None
                name0 = os.path.basename(p).split(".csv")[0] if p else None
                if name0:
                    self.inflight.add(name0)
            if not p:
                time.sleep(2)
                continue
            try:
                if not os.path.exists(p):
                    continue
                if p.endswith(".csv"):                       # 압축
                    gz = p + ".gz"
                    with open(p, "rb") as fi, gzip.open(gz + ".part", "wb", compresslevel=6) as fo:
                        shutil.copyfileobj(fi, fo, 1 << 20)
                    os.replace(gz + ".part", gz)
                    os.remove(p)
                    p = gz
                name = os.path.basename(p)
                code = self.uploader(p, name)
                self.st["last_upload_http"] = code
                if code == 201:
                    size = os.path.getsize(p)
                    os.remove(p)
                    self.st["uploaded"].append([name, size])
                    self.up_fails = 0
                else:
                    self.st["upload_fail"] += 1
                    self.up_fails += 1
                    if not self.st.get("upload_warned"):
                        self.st["upload_warned"] = True
                        self.send(f"⚠️ 호가 기록 파일 업로드 실패 (HTTP {code}). 파일은 서버에 남겨 두고 다시 시도합니다.")
                    self.stop_up.wait(min(3600, 60 * 2 ** min(self.up_fails, 6)))     # 실패가 이어지면 점점 천천히
                self.save_state()
            except Exception as e:
                self._err("upload_" + type(e).__name__)
                self.stop_up.wait(60)
            finally:
                with self.lock:
                    self.inflight.discard(name0)

    def status(self):
        def q(a):
            if not a:
                return None
            s = sorted(a)
            pick = lambda p: round(s[min(len(s) - 1, int(p * len(s)))], 1)
            return {"p50": pick(0.5), "p90": pick(0.9), "p99": pick(0.99), "min": round(s[0], 1), "n": len(s)}
        pending = [fn for fn in os.listdir(self.base) if fn.endswith(".csv") or fn.endswith(".csv.gz")]
        st = self.st
        return {"run": MM_RUN_ID, "now": kst(now_ts()).isoformat(timespec="seconds"),
                "start": kst(st["start"]).isoformat(timespec="seconds") if st.get("start") else None, "days": self.days,
                "rule": f"시작 시점 24시간 거래대금 상위 {self.top_n}개" if not self.fixed else "지정", "markets": st.get("markets"), "rank_at_start": st.get("rank"),
                "counts_trade_book": st.get("counts"), "latency_ms": {k: q(v) for k, v in self.lat.items()},
                "session": {"since": kst(self.session["started"]).isoformat(timespec="seconds"), "reconnects": self.session["reconnects"], "errors": self.session["errors"]},
                "uploaded_files": len(st.get("uploaded", [])), "uploaded_bytes": sum(x[1] for x in st.get("uploaded", [])),
                "upload_fail": st.get("upload_fail"), "last_upload_http": st.get("last_upload_http"), "pending_files": len(pending),
                "disk_free_gb": round(shutil.disk_usage(self.base).free / 1e9, 1), "done": st.get("done", False), "stop_reason": st.get("stop_reason")}

    def push_status(self):
        try:
            self.save_state()
            self.status_put("data/mmrec/status.json", json.dumps(self.status(), ensure_ascii=False, indent=1).encode(), "호가 기록 상태")
        except Exception as e:
            self._err("status_" + type(e).__name__)

    # ── 연결 ──
    def session_loop(self, end):
        ws = self.ws = self.ws_factory()
        ws.connect()
        mk = self.st["markets"]
        ws.send_text(json.dumps([{"ticket": "mmrec-" + uuidlib.uuid4().hex[:8]}, {"type": "trade", "codes": mk},
                                 {"type": "orderbook", "codes": mk}, {"format": "DEFAULT"}]))
        t = time.time()
        self.event(t, "connect")
        last_msg = last_ping = t
        try:
            while time.time() < end:
                try:
                    raw = ws.recv()
                except (socket.timeout, TimeoutError):
                    if time.time() - last_msg > 90:
                        raise ConnectionError("no data 90s")
                    ws.ping()
                    self.housekeeping(time.time())
                    continue
                t = time.time()
                last_msg = t
                self.on_message(raw, t)
                if t - last_ping > 30:
                    ws.ping()
                    last_ping = t
                self.housekeeping(t)
        finally:
            ws.close()

    def run(self):
        st = self.load_state()
        if st.get("done"):
            return
        old = os.path.join(os.path.dirname(self.base), "mm_rec.db")      # 예전 REST 기록(결함 있음) 정리
        if os.path.exists(old):
            try:
                os.remove(old)
            except OSError:
                pass
        if not st.get("start"):
            if self.fixed:
                st["markets"], st["rank"] = self.fixed, None
            else:
                rank = self.ranker(self.top_n)
                if len(rank) < 3:
                    log("호가 기록: 종목 선정 실패, 다음 실행 때 다시 시도")
                    return
                st["markets"] = [m for m, _ in rank]
                st["rank"] = [[m, round(v / 1e8, 1)] for m, v in rank]
            st["start"] = now_ts()
            self.save_state()
            self.send(f"📒 <b>호가·체결 기록 시작</b> (웹소켓)\n{esc(', '.join(m[4:] for m in st['markets']))}\n"
                      f"{self.days:g}일 동안 · 공개 시세만 읽어요 (주문·계좌 접근 없음).")
        end = st["start"] + self.days * 86400
        self.next_status = time.time() + 300
        up = threading.Thread(target=self.upload_loop, daemon=True, name="mmws-up")
        up.start()
        fails, reason = 0, None
        while time.time() < end:
            t0 = time.time()
            try:
                self.session_loop(end)
            except MMStop as e:
                reason = str(e)
                break
            except Exception as e:
                self._err(type(e).__name__)
            self.session["reconnects"] += 1
            fails = 0 if time.time() - t0 > 60 else fails + 1
            time.sleep(min(60, 2 ** min(fails, 6)))
        self.close_all()
        self.scan_closed(time.time(), include_open=True)
        self.stop_up.set()
        up.join(timeout=1800)
        st["done"], st["stop_reason"] = True, reason
        self.push_status()
        n_t = sum(v[0] for v in st["counts"].values()); n_b = sum(v[1] for v in st["counts"].values())
        self.send(f"📒 <b>호가·체결 기록 끝</b>{' — ' + esc(reason) if reason else ''}\n체결 {n_t:,}건 · 호가 {n_b:,}건 · 올린 파일 {len(st['uploaded'])}개\n"
                  "Claude에게 '호가 기록 분석해줘'라고 말해 주세요.")

    def start(self):
        th = threading.Thread(target=self._guard, daemon=True, name="mmws")
        th.start()
        return th

    def _guard(self):
        try:
            self.run()
        except Exception as e:                       # 기록기가 죽어도 계좌 비서는 계속 돌아야 한다
            log(f"호가 기록 중단: {type(e).__name__}")


class MMStop(Exception):
    pass


# ───────────────────────── 이미지 카드 (텔레그램 사진) ─────────────────────────
# 색: 한국 시장 관례대로 상승=빨강, 하락=파랑. 글자는 잉크색, 색은 막대/선에만.
C_BG, C_INK, C_INK2, C_MUTED = "#fcfcfb", "#0b0b0b", "#52514e", "#898781"
C_GRID, C_AXIS = "#e1e0d9", "#c3c2b7"
C_UP, C_DOWN, C_LINE = "#e34948", "#2a78d6", "#0b0b0b"
_FONT = {"ok": None}


def _plt():
    """matplotlib 준비 (없으면 None → 글자만 보냄)."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib import font_manager
    except Exception:
        return None
    if _FONT["ok"] is None:
        _FONT["ok"] = False
        for path in ("/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
                     "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
            if os.path.exists(path):
                font_manager.fontManager.addfont(path)
                bold = path.replace("NanumGothic.ttf", "NanumGothicBold.ttf").replace("Regular", "Bold")
                if os.path.exists(bold):
                    font_manager.fontManager.addfont(bold)
                plt.rcParams["font.family"] = font_manager.FontProperties(fname=path).get_name()
                _FONT["ok"] = True
                break
        plt.rcParams.update({"axes.unicode_minus": False, "figure.facecolor": C_BG, "axes.facecolor": C_BG,
                             "savefig.facecolor": C_BG, "text.color": C_INK, "axes.edgecolor": C_AXIS,
                             "xtick.color": C_MUTED, "ytick.color": C_MUTED, "axes.labelcolor": C_INK2})
    return plt


def _png(fig, plt):
    import io
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150)
    plt.close(fig)
    return buf.getvalue()


def _clean_axes(ax):
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(C_AXIS)
    ax.tick_params(length=0, labelsize=8.5)
    ax.grid(axis="y", color=C_GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def chart_account(bot, st, curve, flows):
    """계좌 카드: 총자산 · 수익률 추이(목표선) · 큰 보유 코인 수익률."""
    plt = _plt()
    if plt is None or not st:
        return None
    try:
        from matplotlib.ticker import FuncFormatter
        g = bot.goal(curve, flows)
        major, minor = bot.split_major(st)
        nb = max(len(major), 1)
        fig = plt.figure(figsize=(7.2, 6.4 + 0.42 * nb))
        t = kst(st["ts"])
        fig.text(0.06, 0.965, f"내 계좌 · {t:%m/%d} {'월화수목금토일'[t.weekday()]} {t:%H:%M}",
                 fontsize=10, color=C_MUTED, va="top")
        fig.text(0.06, 0.93, won(st["total"]), fontsize=24, fontweight="bold", va="top")
        cash_w = st["cash"] / st["total"] * 100 if st["total"] else 0
        sub = f"현금 {cash_w:.0f}% · 코인 {len(st['hold'])}종목"
        if g:
            yl = "올해" if g["since"] == bot.bounds()["year"] else "기록 후"
            sub += f"   |   {yl} {pct(g['ret'])} · 목표 페이스 {pct(g['target'])}"
        fig.text(0.06, 0.865, sub, fontsize=10.5, color=C_INK2, va="top")

        h_line = 3.2 / (6.4 + 0.42 * nb)
        ax = fig.add_axes([0.08, 0.83 - h_line - 0.04, 0.86, h_line])
        start = curve[0][0] if curve else 0
        pts = [r for r in curve if r[0] >= start] if curve else []
        if len(pts) >= 2 and pts[-1][0] - pts[0][0] >= 3600 * 6:
            step = max(1, len(pts) // 400)
            pts = pts[::step] + ([pts[-1]] if pts[-1] is not pts[::step][-1] else [])
            base = pts[0][2]
            xs = [datetime.fromtimestamp(r[0], KST) for r in pts]
            ys = [(r[2] / base - 1) * 100 for r in pts]
            goal_y = [((1 + GOAL_PCT / 100) ** ((r[0] - pts[0][0]) / 86400 / 365) - 1) * 100 for r in pts]
            ax.plot(xs, goal_y, color=C_MUTED, linewidth=1.4, linestyle=(0, (4, 3)))
            ax.plot(xs, ys, color=C_LINE, linewidth=2)
            ax.axhline(0, color=C_AXIS, linewidth=0.8)
            ax.annotate(f"내 수익률 {pct(ys[-1])}", (xs[-1], ys[-1]), xytext=(-4, 8), textcoords="offset points",
                        ha="right", fontsize=9, color=C_INK, fontweight="bold")
            ax.annotate(f"연 {GOAL_PCT:.0f}% 목표선", (xs[-1], goal_y[-1]), xytext=(-4, -14),
                        textcoords="offset points", ha="right", fontsize=8.5, color=C_MUTED)
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:+.0f}%" if v else "0%"))
            import matplotlib.dates as mdates
            ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d", tz=KST))
            ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=3, maxticks=6, tz=KST))
            _clean_axes(ax)
        else:
            ax.axis("off")
            ax.text(0.5, 0.5, "수익률 그래프는 기록이 하루쯤 쌓이면 그려져요", ha="center", va="center",
                    fontsize=10.5, color=C_MUTED, transform=ax.transAxes)
        ax.set_title("수익률 추이 (기록 시작 후 · 입출금 제외)", loc="left", fontsize=11, fontweight="bold", pad=10)

        h_bar = 0.42 * nb / (6.4 + 0.42 * nb)
        bx = fig.add_axes([0.20, 0.07, 0.62, h_bar])
        bx.set_title(f"보유 코인 수익률 ({man(MAJOR_KRW)}원 이상)", loc="left", fontsize=11, fontweight="bold",
                     pad=10, x=-0.2)
        if major:
            names = [c for c, _ in major][::-1]
            vals = [h["pct"] or 0 for _, h in major][::-1]
            ws = [h["weight"] for _, h in major][::-1]
            lim = max(5, max(abs(v) for v in vals) * 1.15)
            bx.barh(names, vals, height=0.5, color=[C_UP if v >= 0 else C_DOWN for v in vals])
            bx.axvline(0, color=C_AXIS, linewidth=0.8)
            bx.set_xlim(-lim, lim)
            for y, (v, w) in enumerate(zip(vals, ws)):
                bx.text(lim * 1.02, y, f"{pct(v)}  ·  {w:.0f}%", va="center", fontsize=9, color=C_INK)
            for side in ("top", "right", "left", "bottom"):
                bx.spines[side].set_visible(False)
            bx.tick_params(length=0, labelsize=10.5, labelcolor=C_INK)
            bx.set_xticks([])
        else:
            bx.axis("off")
            bx.text(0, 0.5, f"{man(MAJOR_KRW)}원 이상 보유 코인 없음", fontsize=10, color=C_MUTED,
                    transform=bx.transAxes, va="center")
        if minor:
            m = bot.group_sum(minor)
            fig.text(0.06, 0.025, f"기타 {m['n']}종목 · 합계 {man(m['value'])}원 · {pct(m['pct'])}",
                     fontsize=9, color=C_MUTED)
        return _png(fig, plt)
    except Exception as e:
        log(f"계좌 카드 그리기 실패: {type(e).__name__}")
        return None


def chart_holdings(bot, st):
    """보유 카드: 큰 보유 코인 표 (평단·현재가·수익률·손익·손절/목표 거리)."""
    plt = _plt()
    if plt is None or not st or not st["hold"]:
        return None
    try:
        major, minor = bot.split_major(st)
        levels = bot.public_levels() or {}
        rows = len(major) + (1 if minor else 0)
        fig = plt.figure(figsize=(7.2, 1.25 + 0.62 * max(rows, 1)))
        H = fig.get_figheight()
        y = lambda inch: 1 - inch / H
        t = kst(st["ts"])
        fig.text(0.05, y(0.3), f"보유 코인 · {t:%m/%d %H:%M}", fontsize=13, fontweight="bold", va="center")
        fig.text(0.95, y(0.3), f"{man(MAJOR_KRW)}원 이상", fontsize=9, color=C_MUTED, va="center", ha="right")
        cols = [(0.05, "코인", "left"), (0.30, "비중", "right"), (0.47, "평단", "right"), (0.64, "현재가", "right"),
                (0.79, "수익률", "right"), (0.95, "평가손익", "right")]
        for x, name, ha in cols:
            fig.text(x, y(0.78), name, fontsize=9, color=C_MUTED, ha=ha, va="center")
        fig.add_artist(plt.Line2D([0.05, 0.95], [y(0.95), y(0.95)], color=C_AXIS, linewidth=0.8))
        yy = 1.3
        for c, h in major:
            col = C_UP if (h["pct"] or 0) >= 0 else C_DOWN
            fig.add_artist(plt.Rectangle((0.035, y(yy) - 0.18 / H), 0.006, 0.36 / H, color=col, transform=fig.transFigure))
            vals = [c, f"{h['weight']:.0f}%", price_txt(h["avg"]), price_txt(h["price"]), pct(h["pct"]),
                    man(h["pnl"], True)]
            for (x, _, ha), v in zip(cols, vals):
                bold = v == c or v == pct(h["pct"])
                fig.text(x, y(yy), v, fontsize=11 if bold else 10, fontweight="bold" if bold else "normal",
                         ha=ha, va="center", color=C_INK)
            lv = levels.get(c) or {}
            marks = [f"{name} {price_txt(lv[k])} ({pct((lv[k] / h['price'] - 1) * 100)})"
                     for k, name in (("stop", "손절"), ("t1", "1차"), ("t2", "2차")) if lv.get(k)]
            if marks:
                fig.text(0.30, y(yy + 0.26), "  ·  ".join(marks), fontsize=8, color=C_MUTED, va="center")
            yy += 0.62
        if not major:
            fig.text(0.05, y(yy), f"{man(MAJOR_KRW)}원 이상 보유 코인 없음", fontsize=10, color=C_MUTED, va="center")
            yy += 0.62
        if minor:
            m = bot.group_sum(minor)
            fig.text(0.05, y(yy), f"기타 {m['n']}종목", fontsize=10, color=C_INK2, va="center")
            fig.text(0.95, y(yy), f"합계 {man(m['value'])}원 · {pct(m['pct'])}", fontsize=10, color=C_INK2,
                     va="center", ha="right")
        return _png(fig, plt)
    except Exception as e:
        log(f"보유 카드 그리기 실패: {type(e).__name__}")
        return None


def chart_monthly(bot):
    """월별 수익률 막대 + 월 목표선."""
    plt = _plt()
    curve, _ = bot.curve()
    if plt is None or len(curve) < 2:
        return None
    try:
        months, last = [], None
        for ts, _, idx in curve:
            key = f"{kst(ts):%Y-%m}"
            if not months or months[-1][0] != key:
                months.append([key, last if last else idx, idx])
            months[-1][2] = idx
            last = idx
        months = months[-12:]
        labels = [f"{int(k[5:])}월" for k, _, _ in months]
        vals = [(e / b - 1) * 100 if b else 0 for _, b, e in months]
        mg = ((1 + GOAL_PCT / 100) ** (1 / 12) - 1) * 100
        fig, ax = plt.subplots(figsize=(7.2, 4.6))
        fig.subplots_adjust(top=0.78, left=0.09, right=0.97, bottom=0.1)
        fig.text(0.05, 0.94, "월별 수익률", fontsize=14, fontweight="bold", va="top")
        hit = sum(1 for v in vals if v >= mg)
        fig.text(0.05, 0.86, f"월 목표 {pct(mg)} 달성 {hit}/{len(vals)}개월 · 점선 = 월 목표", fontsize=9.5,
                 color=C_INK2, va="top")
        ax.bar(labels, vals, width=0.55, color=[C_UP if v >= 0 else C_DOWN for v in vals])
        ax.axhline(mg, color=C_MUTED, linewidth=1.2, linestyle=(0, (4, 3)))
        ax.axhline(0, color=C_AXIS, linewidth=0.8)
        for i, v in enumerate(vals):
            ax.text(i, v + (0.3 if v >= 0 else -0.3), pct(v), ha="center", va="bottom" if v >= 0 else "top",
                    fontsize=9, color=C_INK)
        _clean_axes(ax)
        ax.set_yticks([])
        lo, hi = min(vals + [0, mg]), max(vals + [0, mg])
        pad = max((hi - lo) * 0.18, 1)
        ax.set_ylim(lo - pad, hi + pad)
        ax.set_xlim(-0.6, max(len(vals), 6) - 0.4)
        return _png(fig, plt)
    except Exception as e:
        log(f"월간 카드 그리기 실패: {type(e).__name__}")
        return None


def chart_years(r):
    """연도별 수익률 막대 + 평생 순수익 헤더."""
    plt = _plt()
    if plt is None or not r or not r.get("years"):
        return None
    try:
        ys = r["years"]
        labels = [str(y["year"]) for y in ys]
        vals = [y["ret"] or 0 for y in ys]
        fig, ax = plt.subplots(figsize=(7.2, 4.9))
        fig.subplots_adjust(top=0.72, left=0.06, right=0.97, bottom=0.1)
        good = [y for y in ys if y["ret"] is not None]
        hit = sum(1 for y in good if y["ret"] >= GOAL_PCT)
        fig.text(0.05, 0.94, "연도별 수익률", fontsize=15, fontweight="bold", va="top")
        sub = f"{ys[0]['year']}~{ys[-1]['year']} · 연 {GOAL_PCT:.0f}% 달성 {hit}/{len(good)}년 · 입출금 제외"
        fig.text(0.05, 0.86, sub, fontsize=10, color=C_INK2, va="top")
        ax.bar(labels, vals, width=0.6, color=[C_UP if v >= 0 else C_DOWN for v in vals])
        ax.axhline(0, color=C_AXIS, linewidth=0.8)
        ax.axhline(GOAL_PCT, color=C_MUTED, linewidth=1.1, linestyle=(0, (4, 3)))
        ax.text(-0.45, GOAL_PCT, f"연 {GOAL_PCT:.0f}% 목표", ha="left", va="bottom", fontsize=8.5, color=C_MUTED)
        span = (max(vals + [0, GOAL_PCT]) - min(vals + [0])) or 1
        for i, (v, y) in enumerate(zip(vals, ys)):
            txt = pct(v, 0) + ("*" if y["warn"] else "")
            ax.text(i, v + (span * 0.02 if v >= 0 else -span * 0.02), txt, ha="center",
                    va="bottom" if v >= 0 else "top", fontsize=8.5, color=C_INK)
        _clean_axes(ax)
        ax.set_yticks([])
        lo, hi = min(vals + [0]), max(vals + [0, GOAL_PCT])
        ax.set_ylim(lo - span * 0.15, hi + span * 0.15)
        ax.set_xlim(-0.6, max(len(vals), 6) - 0.4)
        ax.spines["bottom"].set_visible(False)
        ax.tick_params(axis="x", labelsize=9)
        return _png(fig, plt)
    except Exception as e:
        log(f"연도별 카드 그리기 실패: {type(e).__name__}")
        return None


def chart_lifetime(r):
    """평생 순수익 카드: 큰 숫자 + 입금·출금·지금 자산 흐름."""
    plt = _plt()
    if plt is None or not r:
        return None
    try:
        net_in = r["dep"] - r["wd"]
        fig = plt.figure(figsize=(7.2, 4.0))
        fig.text(0.06, 0.90, f"평생 순수익 · {kst(r['first']):%Y.%m} ~ 지금", fontsize=11, color=C_MUTED, va="top")
        fig.text(0.06, 0.80, f"{man(r['pnl'], True)}원", fontsize=34, fontweight="bold", va="top",
                 color=C_UP if r["pnl"] >= 0 else C_DOWN)
        if net_in > 0:
            fig.text(0.06, 0.58, f"순투입 대비 {pct(r['pnl'] / net_in * 100)}", fontsize=13, color=C_INK, va="top")
        fig.add_artist(plt.Line2D([0.06, 0.94], [0.44, 0.44], color=C_GRID, linewidth=1))
        cols = [("총 입금", r["dep"]), ("총 출금", r["wd"]), ("순투입", net_in), ("지금 자산", r["now"])]
        for i, (name, v) in enumerate(cols):
            x = 0.06 + i * 0.225
            fig.text(x, 0.36, name, fontsize=9.5, color=C_MUTED, va="top")
            fig.text(x, 0.27, f"{man(v)}원", fontsize=13, fontweight="bold", va="top")
        fig.text(0.06, 0.08, f"매매 {r['n_orders']:,}건 · 입출금 {r['n_flows']:,}건 기준", fontsize=8.5, color=C_MUTED)
        return _png(fig, plt)
    except Exception as e:
        log(f"평생 카드 그리기 실패: {type(e).__name__}")
        return None


def chart_coins(r, top=8):
    """코인별 평생 손익: 번 코인 위, 잃은 코인 아래 (가로 막대)."""
    plt = _plt()
    if plt is None or not r or not r.get("coins"):
        return None
    try:
        rows = [c for c in r["coins"] if c["n"] or c["held"]]
        win = [c for c in rows if c["total"] > 0][:top]
        lose = sorted([c for c in rows if c["total"] < 0], key=lambda c: c["total"])[:top][::-1]
        sel = win + lose
        if not sel:
            return None
        n = len(sel)
        fig = plt.figure(figsize=(7.2, 1.5 + 0.38 * n))
        H = fig.get_figheight()
        fig.text(0.05, 1 - 0.35 / H, "코인별 평생 손익", fontsize=15, fontweight="bold", va="center")
        fig.text(0.05, 1 - 0.72 / H, f"번 코인 TOP {len(win)} · 잃은 코인 TOP {len(lose)} · 실현+평가 · • 보유 중",
                 fontsize=9.5, color=C_INK2, va="center")
        ax = fig.add_axes([0.17, 0.3 / H, 0.56, (H - 1.3) / H])
        names = [("• " if c["held"] else "") + c["coin"] for c in sel][::-1]
        vals = [c["total"] for c in sel][::-1]
        ax.barh(range(n), vals, height=0.55, color=[C_UP if v >= 0 else C_DOWN for v in vals])
        ax.axvline(0, color=C_AXIS, linewidth=0.8)
        ax.set_yticks(range(n))
        ax.set_yticklabels(names)
        lim = max(abs(v) for v in vals) * 1.05 or 1
        ax.set_xlim(-lim, lim)
        ax.set_ylim(-0.6, n - 0.4)
        for i, (v, c) in enumerate(zip(vals, sel[::-1])):
            wr = f" · 승률 {c['wr']:.0f}%" if c["wr"] is not None else ""
            ax.text(lim * 1.04, i, f"{man(v, True)}{wr}", va="center", fontsize=9, color=C_INK)
        for side in ("top", "right", "left", "bottom"):
            ax.spines[side].set_visible(False)
        ax.tick_params(length=0, labelsize=10, labelcolor=C_INK)
        ax.set_xticks([])
        return _png(fig, plt)
    except Exception as e:
        log(f"코인별 카드 그리기 실패: {type(e).__name__}")
        return None


def send_document(data: bytes, filename: str, caption=""):
    if not (TG_TOKEN and TG_CHAT):
        print(f"[document] {filename} {len(data)} bytes (텔레그램 설정 없음)")
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendDocument",
                      data={"chat_id": TG_CHAT, "caption": caption},
                      files={"document": (filename, data, "application/zip")}, timeout=60)
    except Exception as e:
        log(f"텔레그램 파일 전송 오류: {type(e).__name__}")


def send_photo(png, caption=""):
    if not png:
        return
    if not (TG_TOKEN and TG_CHAT):
        print(f"[photo] {len(png)} bytes (텔레그램 설정 없음)")
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                      data={"chat_id": TG_CHAT, "caption": caption}, files={"photo": ("card.png", png, "image/png")},
                      timeout=30)
    except Exception as e:
        log(f"텔레그램 사진 전송 오류: {type(e).__name__}")


def check():
    """설치 확인: 금액은 출력하지 않습니다."""
    ok = True
    if not (AK and SK):
        print("FAIL no Bithumb keys")
        return False
    tests = [("accounts", "/v1/accounts", None), ("orders", "/v1/orders", {"state": "wait", "limit": 1}),
             ("deposits", "/v1/deposits/krw", {"limit": 1}), ("withdraws", "/v1/withdraws/krw", {"limit": 1})]
    for name, path, params in tests:
        try:
            data = bget(path, params)
            extra = ""
            if path == "/v1/accounts":
                extra = f" ({sum(1 for a in data if a.get('currency') != 'KRW')} coins)"
            print(f"OK   {name}{extra}")
        except BithumbError as e:
            print(f"FAIL {name}: {e}")
            if name in ("accounts", "orders"):
                ok = False
    if TG_TOKEN and TG_CHAT:
        r = tg("sendMessage", chat_id=TG_CHAT, text="계좌 비서 설치 확인 메시지입니다.")
        print("OK   telegram" if r and r.get("ok") else "FAIL telegram (check token / chat id)")
    else:
        print("WARN no telegram settings")
    return ok


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode == "check":
        sys.exit(0 if check() else 1)
    bot = Bot(DB())
    if mode == "report":
        bot.snapshot(notify=False)
        send(bot.full_report(bot.db.get("last_state")))
    else:
        bot.run()
