#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
코주부 시그널 엔진 v5 — 2~5일 스윙 / 빗썸 원화마켓

설계 원칙
  1) 진입가·손절·목표는 AI가 아니라 '코드가 캔들에서 계산'한다.
  2) AI(Gemini)는 악재 검증(상폐·언락·해킹·규제)만 한다. 가격은 만들지 않는다.
  3) 모든 추천은 장부(ledger)에 '고정된 계획'으로 기록되고 1시간봉 고가·저가로 채점된다.
     같은 캔들에서 손절과 목표가 동시에 닿으면 손절 우선(보수적), 수수료 반영.
  4) 시장 신호등(GO / SELECTIVE / STOP)이 STOP이면 매수 추천을 내지 않는다.

사용법
  python bot.py scan                 스캔 + 추천 + 장부 갱신 + 슬랙 (기본)
  python bot.py track                장부만 갱신 (1시간마다, AI 호출 없음)
  python bot.py backtest [티커 ...]  일봉 기반 과거 검증 (생존 편향 주의)
  python bot.py pumpdip [일수]       급등(+30%↑) 후 눌림 매수 연구 (기본 730일)

저장 위치
  LOCAL_DATA_DIR 가 있으면 그 폴더(워크플로가 커밋), 없으면 GitHub API(data/ 폴더).
"""
import os
import sys
import re
import json
import math
import time
import base64
import statistics
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

import numpy as np
import requests

# ==========================================================
# 1. 설정
# ==========================================================
KST = timezone(timedelta(hours=9))
ENV = os.environ.get

SLACK_BOT_TOKEN = ENV("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL_ID = ENV("SLACK_CHANNEL_ID", "")
TELEGRAM_BOT_TOKEN = ENV("TELEGRAM_BOT_TOKEN", "")
BITHUMB_ACCESS_KEY = ENV("BITHUMB_ACCESS_KEY", "")   # 자산조회 전용 키만 쓸 것
BITHUMB_SECRET_KEY = ENV("BITHUMB_SECRET_KEY", "")
TELEGRAM_CHAT_ID = ENV("TELEGRAM_CHAT_ID", "")
GEMINI_API_KEY = ENV("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = ENV("GEMINI_MODEL", "gemini-2.5-flash")
GITHUB_TOKEN = ENV("GITHUB_TOKEN_BOT", "").strip()
GITHUB_REPO = ENV("GITHUB_REPO", "insight-doby/report_coin")
LOCAL_DATA_DIR = ENV("LOCAL_DATA_DIR", "")
DASHBOARD_URL = ENV("DASHBOARD_URL", "https://insight-doby.github.io/report_coin/")
WATCHLIST = [t.strip().upper() for t in ENV("WATCHLIST", "").split(",") if t.strip()]

BITHUMB = "https://api.bithumb.com/public"

UNIVERSE_N = int(ENV("UNIVERSE_N", "0"))              # 0이면 제한 없음(거래대금 하한만 적용)
ALERT_MIN_VALUE = float(ENV("ALERT_MIN_VALUE", "5e8"))  # 매수 알림은 알림 시점 24시간 거래대금 5억 이상만 (손으로 사고팔 수 있게)
MIN_VALUE_KRW = float(ENV("MIN_VALUE_KRW", "3e8"))     # 24h 거래대금 최소 3억원 (너무 얇으면 원하는 가격에 못 산다)
FEE_PCT_PER_SIDE = float(ENV("FEE_PCT_PER_SIDE", "0.04"))  # 빗썸 수수료 편도 0.04%

MIN_STOP_PCT = 2.5     # 손절폭 하한 (너무 타이트하면 노이즈에 털림)
MAX_STOP_PCT = 8.0     # 손절폭 상한 (2~5일 스윙에 비해 넓으면 제외)
T1_R, T2_R = 1.5, 2.5  # 목표 = 진입 + R배수 × 위험폭
T1_SELL_FRACTION = 0.5
MAX_HOLD_HOURS = 120   # 체결 후 5일 지나면 종가 청산(타임스톱)
WAIT_VALID_HOURS = 36  # 지정가 대기 추천 유효시간
COOLDOWN_HOURS = 48    # 손절 난 종목 재추천 금지

PICK_CAP = {"GO": 8, "SELECTIVE": 6, "STOP": 0, "UNKNOWN": 0}
MIN_SCORE = {"GO": 50, "SELECTIVE": 55}
SIZE_MULT = {"GO": 1.0, "SELECTIVE": 0.5, "STOP": 0.0, "UNKNOWN": 0.0}
GATE_LABEL = {"GO": "매수 가능", "SELECTIVE": "선별 매수", "STOP": "매수 금지", "UNKNOWN": "판단 보류"}

HOUR_MS = 3_600_000
DAY_MS = 86_400_000

STABLES = {"USDT", "USDC", "BUSD", "DAI", "TUSD", "USDP", "GUSD", "FRAX", "UST", "LUSD",
           "SUSD", "USDD", "PYUSD", "FDUSD", "USDS", "EURT", "EURC", "USDE", "WBTC", "WETH"}

SETUP_LABEL = {"pullback": "눌림목", "breakout_retest": "돌파 후 안착", "squeeze": "수렴 돌파 대기", "div4h": "4시간 다이버전스", "sector_lead": "섹터 대장"}


def log(*a):
    print(*a, flush=True)


def now_ms() -> int:
    return int(time.time() * 1000)


def iso_kst(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, KST).isoformat(timespec="seconds")


def fnum(x, default=None):
    try:
        v = float(x)
        if math.isnan(v) or math.isinf(v):
            return default
        return v
    except Exception:
        return default


def rp(v: float) -> float:
    """원화 가격을 가격대에 맞는 정밀도로 반올림."""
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


def fmt_krw(v) -> str:
    v = fnum(v, 0.0)
    if v >= 1000:
        return f"{int(round(v)):,}원"
    if v >= 1:
        dec = 1 if v >= 100 else 2
        return f"{v:.{dec}f}".rstrip("0").rstrip(".") + "원"
    if v <= 0:
        return "0원"
    dec = min(10, max(2, 3 - int(math.floor(math.log10(v)))))   # 유효숫자 4자리
    return f"{v:.{dec}f}".rstrip("0").rstrip(".") + "원"


def sanitize(o):
    """NaN/inf/numpy 타입을 JSON 안전한 값으로."""
    if isinstance(o, dict):
        return {str(k): sanitize(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [sanitize(v) for v in o]
    if isinstance(o, np.ndarray):
        return sanitize(o.tolist())
    if isinstance(o, (np.bool_, bool)):
        return bool(o)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        v = float(o)
        return None if (math.isnan(v) or math.isinf(v)) else v
    return o


# ==========================================================
# 2. 저장소 (로컬 폴더 또는 GitHub API)
# ==========================================================
class Store:
    def __init__(self):
        self._sha = {}

    def _gh_headers(self):
        return {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}

    def read(self, name: str, default):
        if LOCAL_DATA_DIR:
            p = os.path.join(LOCAL_DATA_DIR, name)
            if not os.path.exists(p):
                return default
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                log(f"  ⚠️ {name} 읽기 실패: {e}")
                return default
        url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/data/{name}"
        try:
            r = requests.get(url, headers=self._gh_headers(), timeout=15)
            if r.status_code == 200:
                info = r.json()
                self._sha[name] = info["sha"]
                return json.loads(base64.b64decode(info["content"]).decode("utf-8"))
            if r.status_code != 404:
                log(f"  ⚠️ GitHub 읽기 {name}: HTTP {r.status_code}")
        except Exception as e:
            log(f"  ⚠️ GitHub 읽기 {name} 실패: {e}")
        return default

    def write(self, name: str, obj, msg: str = "update") -> bool:
        body = json.dumps(sanitize(obj), ensure_ascii=False, indent=1, allow_nan=False)
        if LOCAL_DATA_DIR:
            os.makedirs(LOCAL_DATA_DIR, exist_ok=True)
            with open(os.path.join(LOCAL_DATA_DIR, name), "w", encoding="utf-8") as f:
                f.write(body)
            return True
        url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/data/{name}"
        payload = {"message": msg, "content": base64.b64encode(body.encode("utf-8")).decode()}
        sha = self._sha.get(name)
        if sha is None:
            try:
                r = requests.get(url, headers=self._gh_headers(), timeout=15)
                if r.status_code == 200:
                    sha = r.json().get("sha")
            except Exception:
                pass
        if sha:
            payload["sha"] = sha
        try:
            r = requests.put(url, headers=self._gh_headers(), json=payload, timeout=30)
            if r.status_code in (200, 201):
                self._sha[name] = r.json().get("content", {}).get("sha")
                return True
            log(f"  ❌ GitHub 쓰기 {name}: HTTP {r.status_code} {r.text[:120]}")
        except Exception as e:
            log(f"  ❌ GitHub 쓰기 {name} 실패: {e}")
        return False


# ==========================================================
# 3. 네트워크 / 빗썸 데이터
# ==========================================================
_session = requests.Session()


def http_json(url: str, params=None, timeout: int = 10, retries: int = 3):
    last = None
    for i in range(retries):
        try:
            r = _session.get(url, params=params, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
            if r.status_code in (429, 500, 502, 503):
                time.sleep(1.5 * (i + 1))
                continue
            return None
        except Exception as e:
            last = str(e)[:100]
            time.sleep(1.5 * (i + 1))
    log(f"  ⚠️ GET 실패 {url.split('?')[0]}: {last}")
    return None


def fetch_tickers_all() -> Optional[dict]:
    j = http_json(f"{BITHUMB}/ticker/ALL_KRW")
    if not j or j.get("status") != "0000":
        return None
    out = {}
    for tk, info in (j.get("data") or {}).items():
        if tk == "date" or not isinstance(info, dict):
            continue
        price = fnum(info.get("closing_price"))
        if not price or price <= 0:
            continue
        out[tk.upper()] = {
            "price": price,
            "chg": fnum(info.get("fluctate_rate_24H"), 0.0),
            "value": fnum(info.get("acc_trade_value_24H"), 0.0),
        }
    return out


def fetch_candles(ticker: str, interval: str, limit: Optional[int] = 300) -> Optional[dict]:
    """빗썸 캔들 → dict(t,o,h,l,c,v). 응답 행: [시각ms, 시가, 종가, 고가, 저가, 거래량]."""
    j = http_json(f"{BITHUMB}/candlestick/{ticker}_KRW/{interval}")
    if not j or j.get("status") != "0000":
        return None
    rows = []
    for r in j.get("data") or []:
        if not isinstance(r, list) or len(r) < 6:
            continue
        try:
            t, o, c, h, l, v = (float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
        except (TypeError, ValueError):
            continue
        if h < l or c <= 0 or not (l * 0.999 <= c <= h * 1.001):   # 컬럼 순서/이상값 방어
            continue
        rows.append((t, o, h, l, c, v))
    if len(rows) < 20:
        return None
    rows.sort(key=lambda x: x[0])
    if limit:
        rows = rows[-limit:]
    a = np.array(rows, dtype=float)
    return {"t": a[:, 0], "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "v": a[:, 5]}


def slice_completed(cd: dict, interval_ms: int, at_ms: float) -> dict:
    """진행 중인 마지막 봉을 제외한 완성봉만."""
    n = len(cd["t"])
    if n and cd["t"][-1] + interval_ms > at_ms:
        n -= 1
    return {k: v[:n] for k, v in cd.items()}


KR_NAMES = {}


def fetch_korean_names(store=None) -> dict:
    """티커→한글명. 빗썸 종목목록 → 실패 시 업비트 → 그래도 실패면 지난번 저장본."""
    names = {}
    for url in ("https://api.bithumb.com/v1/market/all?isDetails=false", "https://api.upbit.com/v1/market/all"):
        j = http_json(url, retries=2)
        if isinstance(j, list):
            for m in j:
                mk = str(m.get("market", ""))
                if mk.startswith("KRW-") and m.get("korean_name"):
                    names.setdefault(mk[4:].upper(), str(m["korean_name"]).strip())
        if len(names) > 50:
            break
    if store is not None:
        if names:
            store.write("names.json", names, "한글명")
        else:
            names = store.read("names.json", {}) or {}
    KR_NAMES.clear()
    KR_NAMES.update(names)
    return names


def kname(tk: str) -> str:
    return KR_NAMES.get(str(tk).upper(), "")


def label(tk: str) -> str:
    """'비트코인(BTC)' — 한글명이 없으면 티커만."""
    n = kname(tk)
    return f"{n}({tk})" if n else str(tk)


def fetch_taker_ratio() -> Optional[float]:
    """바이낸스 BTC 선물 최근 4시간 테이커 매수비율 (실패해도 무방)."""
    j = http_json("https://fapi.binance.com/futures/data/takerlongshortRatio",
                  params={"symbol": "BTCUSDT", "period": "1h", "limit": 4}, retries=1, timeout=8)
    try:
        vals = [float(r["buyRatio"]) for r in j]
        return round(sum(vals) / len(vals), 3) if vals else None
    except Exception:
        return None


# ==========================================================
# 4. 지표
# ==========================================================
def ema(arr, period: int) -> np.ndarray:
    a = np.asarray(arr, dtype=float)
    out = np.full(len(a), np.nan)
    if len(a) < period:
        return out
    k = 2.0 / (period + 1)
    out[period - 1] = a[:period].mean()
    for i in range(period, len(a)):
        out[i] = a[i] * k + out[i - 1] * (1 - k)
    return out


def rsi(closes, period: int = 14) -> Optional[float]:
    c = np.asarray(closes, dtype=float)
    if len(c) < period + 1:
        return None
    d = np.diff(c)
    g = np.where(d > 0, d, 0.0)
    ls = np.where(d < 0, -d, 0.0)
    ag, al = g[:period].mean(), ls[:period].mean()
    for i in range(period, len(d)):
        ag = (ag * (period - 1) + g[i]) / period
        al = (al * (period - 1) + ls[i]) / period
    if al == 0:
        return 100.0 if ag > 0 else 50.0
    return float(100 - 100 / (1 + ag / al))


def atr(h, l, c, period: int = 14) -> Optional[float]:
    h, l, c = (np.asarray(x, dtype=float) for x in (h, l, c))
    if len(c) < period + 1:
        return None
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    a = tr[:period].mean()
    for x in tr[period:]:
        a = (a * (period - 1) + x) / period
    return float(a)


def pivot_lows(l, k: int = 3) -> list:
    out = []
    for i in range(k, len(l) - k):
        if l[i] == min(l[i - k:i + k + 1]):
            out.append(i)
    return out


def h1_stabilized(h1: Optional[dict]) -> Optional[bool]:
    """1시간봉 반등 확인: 직전 마감봉이 양봉이거나, RSI 상승 + 5EMA 위. 데이터 없으면 None(미확인)."""
    if not h1 or len(h1["c"]) < 20:
        return None
    c, o = h1["c"], h1["o"]
    bullish = bool(c[-1] > o[-1])
    r_now, r_prev = rsi(c), rsi(c[:-2])
    rising = r_now is not None and r_prev is not None and r_now > r_prev
    above5 = bool(c[-1] > ema(c, 5)[-1])
    return bool(bullish or (rising and above5))


# ==========================================================
# 5. 시장 신호등
# ==========================================================
def compute_market(ctxs: dict, taker_ratio: Optional[float]) -> dict:
    out = {"gate": "UNKNOWN", "label": GATE_LABEL["UNKNOWN"], "size_mult": 0.0, "checks": [], "metrics": {}, "headline": ""}
    btc = ctxs.get("BTC")
    if not btc or len(btc["d"]["c"]) < 70:
        out["checks"].append({"text": "BTC 일봉 데이터 부족 — 안전을 위해 매수 보류", "ok": False})
        out["headline"] = "BTC 데이터를 못 가져와 판단을 보류합니다."
        return out

    c = btc["d"]["c"]
    cur = btc["cur"]
    e20, e60 = ema(c, 20), ema(c, 60)
    chg = btc["chg24"]
    above20 = cur > e20[-1]
    rising = e20[-1] > e20[-6]
    vs20 = (cur / e20[-1] - 1) * 100
    ret7 = (cur / c[-7] - 1) * 100 if len(c) >= 7 else 0.0

    above, total, adv = 0, 0, 0
    for tk, cx in ctxs.items():
        if tk == "BTC" or len(cx["d"]["c"]) < 25:
            continue
        e = ema(cx["d"]["c"], 20)[-1]
        if np.isnan(e):
            continue
        total += 1
        above += int(cx["cur"] > e)
        adv += int(cx["chg24"] > 0)
    breadth = round(above / total * 100, 1) if total else None
    adv_share = round(adv / total * 100, 1) if total else None

    vol_vs_avg = None
    v_all = btc["d"]["v"] * btc["d"]["c"]
    if len(v_all) >= 30 and btc.get("value24"):
        base = float(np.mean(v_all[-30:]))
        vol_vs_avg = round(btc["value24"] / base * 100, 1) if base > 0 else None

    overheat = chg >= 6 or vs20 >= 12
    checks = [
        {"text": f"BTC가 일봉 20일선 {'위' if above20 else '아래'} ({vs20:+.1f}%)", "ok": bool(above20)},
        {"text": f"20일선 {'우상향' if rising else '하락 중'}", "ok": bool(rising)},
    ]
    if breadth is not None:
        checks.append({"text": f"알트 {breadth:.0f}%가 20일선 위 (기준 50%)", "ok": breadth >= 50})
    checks.append({"text": f"BTC 24시간 {chg:+.1f}%", "ok": chg > -2.5})
    if taker_ratio is not None:
        checks.append({"text": f"BTC 선물 매수체결 {taker_ratio:.0%} ({'매수 우세' if taker_ratio >= 0.5 else '매도 우세'})",
                       "ok": taker_ratio >= 0.47})
    checks.append({"text": "과열 아님" if not overheat else f"과열 구간 (24h {chg:+.1f}%, 20일선 이격 {vs20:+.1f}%)",
                   "ok": not overheat})

    hard = chg <= -4 or (taker_ratio is not None and taker_ratio < 0.42 and chg <= -2)
    weak = (not above20) and (not rising) and (breadth is not None and breadth < 35)
    if hard:
        gate, head = "STOP", "BTC가 급락하거나 매도가 우세합니다. 오늘은 신규 매수를 쉬세요."
    elif weak:
        gate, head = "STOP", "BTC 하락 추세에 알트 대부분이 약세입니다. 신규 매수를 쉬세요."
    elif above20 and breadth is not None and breadth >= 50 and chg > -2.5 and not overheat:
        gate, head = "GO", "추세가 살아 있고 시장 폭도 넓습니다. 추천 구간에서 계획대로 매수 가능."
    elif overheat:
        gate, head = "SELECTIVE", "과열 구간입니다. 추격은 금지하고 눌림 구간만 소액으로."
    else:
        gate, head = "SELECTIVE", "조건이 일부만 맞습니다. 확실한 자리만 평소의 절반 비중으로."

    out.update({
        "gate": gate, "label": GATE_LABEL[gate], "size_mult": SIZE_MULT[gate], "checks": checks, "headline": head,
        "metrics": {"btc_price": cur, "btc_chg_24h": chg, "btc_vs_ema20_pct": round(vs20, 2), "btc_7d_pct": round(ret7, 2),
                    "breadth_pct": breadth, "advancers_pct": adv_share, "taker_buy_ratio": taker_ratio,
                    "btc_volume_vs_30d_pct": vol_vs_avg},
    })
    return out


# ==========================================================
# 6. 셋업 탐지 (코드가 가격을 계산한다)
# ==========================================================
MIN_BARS = 130


def make_plan(entry: float, stop_raw: float, state: str, zone_lo: float, zone_hi: float, max_stop: float = None) -> Optional[dict]:
    """진입·손절·목표 확정. 손절폭이 범위를 벗어나면 None."""
    if entry <= 0 or stop_raw <= 0 or stop_raw >= entry:
        return None
    stop = stop_raw
    min_dist = entry * MIN_STOP_PCT / 100
    if entry - stop < min_dist:
        stop = entry - min_dist
    risk = entry - stop
    stop_pct = risk / entry * 100
    if stop_pct > (max_stop or MAX_STOP_PCT):
        return None
    t1, t2 = entry + T1_R * risk, entry + T2_R * risk
    return {
        "state": state, "entry": rp(entry), "zone_lo": rp(zone_lo), "zone_hi": rp(zone_hi),
        "stop": rp(stop), "t1": rp(t1), "t2": rp(t2),
        "stop_pct": round(stop_pct, 2), "t1_pct": round((t1 / entry - 1) * 100, 2), "t2_pct": round((t2 / entry - 1) * 100, 2),
        "rr1": T1_R, "rr2": T2_R,
    }


def _liq_pts(value24: float) -> int:
    return 8 if value24 >= 2e10 else 4 if value24 >= 5e9 else 0


def _rs_pts(rs: Optional[float]) -> int:
    if rs is None:
        return 0
    return 18 if rs > 5 else 10 if rs > 0 else -4


def _state_for_zone(cur: float, zone_lo: float, zone_hi: float, max_gap: float = 0.05):
    """현재가와 매수구간 비교 → ('now'|'wait'|'watch', 진입가)"""
    if cur <= zone_hi:
        return "now", cur
    if (cur - zone_hi) / cur <= max_gap:
        return "wait", zone_hi
    return "watch", zone_hi


def detect_pullback(ctx: dict, rs7: Optional[float]) -> Optional[dict]:
    d = ctx["d"]
    c, h, l, v = d["c"], d["h"], d["l"], d["v"]
    n = len(c)
    if n < MIN_BARS:
        return None
    cur = ctx["cur"]
    e20, e60 = ema(c, 20), ema(c, 60)
    a = atr(h, l, c)
    if a is None or np.isnan(e20[-1]) or np.isnan(e60[-1]) or np.isnan(e60[-8]):
        return None
    if not (e20[-1] > e60[-1] and e60[-1] > e60[-8] and c[-1] > e60[-1]):
        return None                                   # 상승 추세가 아니면 눌림목이 아님
    if c[-1] / c[-2] - 1 < -0.08:
        return None                                   # 전일 투매봉 — 하루 지켜본다
    hh = float(np.max(h[-12:]))
    depth = (hh - cur) / hh * 100
    if not (4 <= depth <= 18):
        return None
    r_d = rsi(c)
    if r_d is None or not (33 <= r_d <= 62):
        return None
    if cur >= e20[-1] * 0.985:
        sup, sname = float(e20[-1]), "일봉 20일선"
    elif cur >= e60[-1] * 0.985:
        sup, sname = float(e60[-1]), "일봉 60일선"
    else:
        return None

    zone_lo, zone_hi = sup - 0.25 * a, sup + 0.35 * a
    state, entry = _state_for_zone(cur, zone_lo, zone_hi)
    stab = h1_stabilized(ctx.get("h1"))
    note = ""
    if state == "now" and stab is False:
        state, note = "watch", "1시간봉 반등(양봉) 마감 확인 후 진입"

    stop_c1 = zone_lo - 0.6 * a
    piv = [i for i in pivot_lows(l) if i >= n - 25 and l[i] < entry * 0.985]
    stop_raw = stop_c1
    if piv:
        c2 = float(l[piv[-1]]) - 0.3 * a
        if (entry - c2) / entry * 100 <= MAX_STOP_PCT * 0.9:
            stop_raw = min(stop_c1, c2)
    plan = make_plan(entry, stop_raw, state if state != "watch" else "wait", zone_lo, zone_hi)
    if not plan:
        return None
    if hh < plan["t1"]:                                # 직전 고점 아래에 1차 목표가 있어야 여유가 있다
        return None

    dry = float(np.mean(v[-3:])) < float(np.mean(v[-13:-3])) * 0.9
    score = 40 + 8 + _rs_pts(rs7) + _liq_pts(ctx["value24"]) + (6 if state == "now" else 0) + (6 if dry else 0)
    score += 4 if 40 <= r_d <= 55 else 0
    reasons = [
        "상승 추세 유지 (20일선 > 60일선, 60일선 우상향)",
        f"최근 고점 대비 -{depth:.1f}% 눌림, {sname} 지지 구간",
        f"일봉 RSI {r_d:.0f} — 과열 해소",
    ]
    if dry:
        reasons.append("눌리는 동안 거래량 감소 — 매도 압력 약화")
    risks = []
    if rs7 is not None and rs7 < 0:
        risks.append(f"최근 7일 BTC보다 약함 ({rs7:+.1f}%p)")
    if stab is None:
        risks.append("1시간봉 반등 확인 데이터 없음")
    trigger = f"{rp(zone_hi):,}원 이하로 내려오면 매수 구간" if state == "watch" and not note else note
    return {"setup": "pullback", "state": state, "plan": plan, "score": int(score), "reasons": reasons, "risks": risks,
            "trigger_text": trigger, "trigger_price": rp(zone_hi),
            "metrics": {"rsi_d": round(r_d, 1), "atr_pct": round(a / cur * 100, 2), "depth_pct": round(depth, 1)}}


def detect_breakout_retest(ctx: dict, rs7: Optional[float]) -> Optional[dict]:
    d = ctx["d"]
    c, h, l, v = d["c"], d["h"], d["l"], d["v"]
    n = len(c)
    if n < MIN_BARS:
        return None
    cur = ctx["cur"]
    a = atr(h, l, c)
    e60 = ema(c, 60)
    if a is None or np.isnan(e60[-1]) or np.isnan(e60[-6]) or e60[-1] < e60[-6] * 0.99:
        return None
    found = None
    for k in range(5, 0, -1):                          # 최근 5일 안의 가장 이른 돌파일
        idx = n - k
        prior_high = float(np.max(h[idx - 20:idx]))
        vol_avg = float(np.mean(v[idx - 20:idx]))
        if vol_avg > 0 and c[idx] > prior_high * 1.005 and v[idx] >= 1.5 * vol_avg:
            found = (idx, prior_high, float(v[idx] / vol_avg))
            break
    if not found:
        return None
    idx, level, vol_ratio = found
    if float(np.min(c[idx:])) < level * 0.985:         # 돌파 후 종가가 선 아래로 밀리면 실패한 돌파
        return None
    if cur < level * 0.985:
        return None
    zone_lo, zone_hi = level - 0.2 * a, level + 0.5 * a
    ext = (cur - level) / level * 100
    state, entry = _state_for_zone(cur, zone_lo, zone_hi)
    if state != "now" and ext > 8:
        state = "watch"
    stab = h1_stabilized(ctx.get("h1"))
    note = ""
    if state == "now" and stab is False:
        state, note = "watch", "1시간봉 반등(양봉) 마감 확인 후 진입"
    plan = make_plan(entry, level - 1.0 * a, state if state != "watch" else "wait", zone_lo, zone_hi)
    if not plan:
        return None
    r_d = rsi(c)
    score = 40 + (8 if np.nanmax([e60[-1]]) < cur else 0) + _rs_pts(rs7) + _liq_pts(ctx["value24"])
    score += 6 if state == "now" else 0
    score += 8 if vol_ratio >= 2 else 4
    reasons = [
        f"{n - idx}일 전 20일 고점({rp(level):,}원)을 거래량 {vol_ratio:.1f}배로 돌파",
        "돌파 후 종가가 돌파선 위에서 유지됨 (안착)",
        f"돌파선 부근 눌림 구간 — 현재 돌파선 대비 {ext:+.1f}%",
    ]
    risks = []
    if r_d is not None and r_d > 70:
        risks.append(f"일봉 RSI {r_d:.0f} — 과열권")
        score -= 6
    if rs7 is not None and rs7 < 0:
        risks.append(f"최근 7일 BTC보다 약함 ({rs7:+.1f}%p)")
    if stab is None:
        risks.append("1시간봉 반등 확인 데이터 없음")
    trigger = note or (f"{rp(zone_hi):,}원 부근 눌림 대기 (현재 돌파선 대비 {ext:+.1f}%)" if state == "watch" else "")
    return {"setup": "breakout_retest", "state": state, "plan": plan, "score": int(score), "reasons": reasons,
            "risks": risks, "trigger_text": trigger, "trigger_price": rp(zone_hi),
            "metrics": {"rsi_d": round(r_d, 1) if r_d is not None else None, "atr_pct": round(a / cur * 100, 2),
                        "vol_ratio": round(vol_ratio, 2), "breakout_level": rp(level)}}


def detect_squeeze(ctx: dict, rs7: Optional[float]) -> Optional[dict]:
    """저항선을 여러 번 두드리며 저점↑ + 볼밴 수렴. 돌파 전이라 '감시'로만 낸다."""
    d = ctx["d"]
    h, l, c, v = d["h"], d["l"], d["c"], d["v"]
    n = len(c)
    if n < 140:
        return None
    cur = ctx["cur"]
    widths = []
    for i in range(n - 120, n + 1):
        w = c[i - 20:i]
        m = float(np.mean(w))
        widths.append(4 * float(np.std(w, ddof=1)) / m * 100 if m > 0 else 0.0)
    w_now, w_10 = widths[-1], widths[-11]
    pct = round(sum(1 for x in widths if x < w_now) / len(widths) * 100, 1)
    if pct > 30 or w_now >= w_10:
        return None
    R = float(np.max(h[-60:-3]))
    near = [i for i in range(n - 60, n) if h[i] >= R * 0.97]
    touches, last = 0, -99
    for i in near:
        if i - last >= 3:
            touches += 1
        last = i
    if touches < 2 or (n - 1 - near[-1]) > 30:
        return None
    if float(np.min(l[-10:])) <= float(np.min(l[-30:-10])):
        return None
    dist = (R - cur) / R * 100
    if dist < -8 or dist > 12:
        return None
    if cur > R:
        status = "장중 돌파 시도 — 일봉 종가 확인"
    elif dist <= 3:
        status = "돌파 임박"
    else:
        status = "수렴 중"
    score = 30 + (15 if pct <= 10 else 8 if pct <= 20 else 4) + (10 if touches >= 3 else 5) + _rs_pts(rs7) // 2
    score += 10 if dist <= 3 else 4
    return {"setup": "squeeze", "state": "watch", "plan": None, "score": int(score),
            "reasons": [f"저항선 {rp(R):,}원을 {touches}번 두드림, 저점은 높아지는 중",
                        f"볼린저 밴드폭이 최근 120일 중 하위 {pct:.0f}% — 에너지 응축"],
            "risks": [], "trigger_price": rp(R),
            "trigger_text": f"일봉 종가가 {rp(R):,}원 위 + 거래량 1.5배↑이면 돌파 확정 → 이후 눌림 구간에서 매수 추천이 열립니다 ({status})",
            "metrics": {"band_pctile": pct, "touches": touches, "dist_pct": round(dist, 2)}}


def analyze_for_watchlist(ctx: dict, rs7: Optional[float]) -> dict:
    """내 관심종목 현황 한 줄 (매수 신호 유무와 무관하게)."""
    d = ctx["d"]
    c, h, l = d["c"], d["h"], d["l"]
    cur = ctx["cur"]
    row = {"ticker": ctx["ticker"], "price": cur, "chg24": ctx["chg24"], "trend": "데이터 부족", "note": ""}
    if len(c) < 65:
        return row
    e20, e60 = float(ema(c, 20)[-1]), float(ema(c, 60)[-1])
    r = rsi(c)
    if e20 > e60 and cur > e60:
        trend = "상승"
    elif cur < e60 and e20 < e60:
        trend = "하락"
    else:
        trend = "횡보"
    below = [x for x in (e20, e60) if x < cur]
    support = max(below) if below else None
    hi20 = float(np.max(h[-20:]))
    row.update({"trend": trend, "rsi_d": round(r, 1) if r is not None else None, "ema20": rp(e20), "ema60": rp(e60),
                "support": rp(support) if support else None, "resistance": rp(hi20) if hi20 > cur else None,
                "rs7": round(rs7, 1) if rs7 is not None else None})
    if trend == "하락":
        row["note"] = "60일선 아래 하락 추세 — 신규 매수 보류"
    elif support and (cur - support) / cur < 0.03:
        row["note"] = f"지지선({rp(support):,}원) 근접"
    elif r is not None and r > 70:
        row["note"] = "RSI 과열 — 추격 금지"
    return row


# ==========================================================
# 7. AI 악재 검증 (가격은 만들지 않는다)
# ==========================================================
def ai_veto(picks: list) -> tuple:
    """반환: (ticker→{verdict,note,positive}, 상태 'ok'|'unavailable')"""
    if not GEMINI_API_KEY or not picks:
        return {}, "unavailable"
    today = datetime.now(KST).strftime("%Y년 %m월 %d일")
    lines = "\n".join(f"- {p['ticker']} ({SETUP_LABEL.get(p['setup'], p['setup'])})" for p in picks)
    prompt = f"""오늘({today}) 기준, 아래 코인을 지금 매수해도 되는지 '악재 여부만' 구글 검색으로 확인해라.
확인 항목: ①거래소 상장폐지·투자유의·거래정지 ②5일 안의 대규모 토큰 언락 ③해킹·익스플로잇·팀 이탈 ④SEC 등 규제·소송의 새 진행 ⑤급락을 설명하는 구체적 사건
최근 7일 이내 뉴스만 사용해라. 학습 기억 속 오래된 이슈(이미 종결된 소송 등)를 현재 진행 중인 것처럼 쓰지 마라.
검색으로 확인되지 않으면 verdict는 "ok", note는 빈 문자열로 둬라. 가격·목표가·전망은 쓰지 마라.
호재는 근거가 확인될 때만 positive에 한 줄로 써라(없으면 null).
verdict: "block"(지금 매수 비권장: 상폐·해킹·대규모 언락 임박 등) / "caution"(주의 필요) / "ok"
순수 JSON만 반환:
{{"results": {{"티커": {{"verdict": "ok", "note": "", "positive": null}}}}}}
대상:
{lines}"""
    payload = {"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}],
               "generationConfig": {"temperature": 0.1}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    for attempt in range(3):
        try:
            r = requests.post(url, json=payload, timeout=120)
            if r.status_code == 200:
                parts = ((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                text = " ".join(p["text"] for p in parts if "text" in p).strip()
                cleaned = re.sub(r"```json|```", "", text).strip()
                a, b = cleaned.find("{"), cleaned.rfind("}")
                if a != -1 and b != -1:
                    res = json.loads(cleaned[a:b + 1]).get("results", {})
                    out = {}
                    for tk, v in res.items():
                        if not isinstance(v, dict):
                            continue
                        verdict = v.get("verdict") if v.get("verdict") in ("ok", "caution", "block") else "ok"
                        out[str(tk).upper()] = {"verdict": verdict, "note": str(v.get("note") or "").strip(),
                                                "positive": (str(v["positive"]).strip() if v.get("positive") else None)}
                    return out, "ok"
            else:
                log(f"  ⚠️ Gemini HTTP {r.status_code}")
                time.sleep(30 if r.status_code in (429, 503) else 5)
        except Exception as e:
            log(f"  ⚠️ Gemini 오류({attempt + 1}/3): {str(e)[:100]}")
            time.sleep(5)
    return {}, "unavailable"


AI_CACHE_HOURS = float(ENV("AI_CACHE_HOURS", "24"))   # 같은 종목은 이 시간 동안 AI 재검증 안 함
AI_STICKY_HOURS = float(ENV("AI_STICKY_HOURS", "72"))  # 악재·주의 경고는 이 시간 동안 유지


def ai_veto_cached(cand: list, store, at_ms: int) -> tuple:
    """종목별 AI 판정을 AI_CACHE_HOURS 동안 재사용. 새로 확인할 종목이 있을 때만 Gemini 1회 호출.
    반환: (ticker→판정, 상태, 이번 호출 수, 오늘 누적 호출 수)"""
    cache = store.read("ai_cache.json", {})
    if not isinstance(cache, dict):
        cache = {}
    fresh = {tk: v for tk, v in cache.items() if not v.get("stale") and at_ms - v.get("checked_ts", 0) < AI_CACHE_HOURS * HOUR_MS}
    need = [p for p in cand if p["ticker"] not in fresh]
    calls, state = 0, "ok"
    if need:
        got, state = ai_veto(need)
        calls = 1 if GEMINI_API_KEY else 0
        if state == "ok":
            for p in need:
                v = got.get(p["ticker"], {"verdict": "ok", "note": "", "positive": None})
                v = {k: x for k, x in v.items() if k != "stale"}
                v.update(checked_ts=at_ms, checked_at=iso_kst(at_ms))
                # AI 판정은 검색할 때마다 흔들릴 수 있다 → 72시간 안에 나온 더 심각한 경고는 유지
                prev = cache.get(p["ticker"])
                sev = {"ok": 0, "caution": 1, "block": 2}
                if prev and at_ms - prev.get("warn_ts", prev.get("checked_ts", 0)) < AI_STICKY_HOURS * HOUR_MS \
                        and sev.get(prev.get("verdict"), 0) > sev.get(v["verdict"], 0):
                    v.update(verdict=prev["verdict"], note=prev.get("note", ""),
                             warn_ts=prev.get("warn_ts", prev.get("checked_ts")), warn_at=prev.get("warn_at", prev.get("checked_at")),
                             recheck="최근 재검색에서는 악재가 확인되지 않았지만 이전 경고를 유지합니다")
                elif v["verdict"] != "ok":
                    v.update(warn_ts=at_ms, warn_at=iso_kst(at_ms))
                fresh[p["ticker"]] = v
    # 만료됐어도 72시간 안의 경고는 다음 재검증 때 쓰도록 보관
    for tk, v in cache.items():
        if tk not in fresh and v.get("verdict") != "ok" and at_ms - v.get("warn_ts", v.get("checked_ts", 0)) < AI_STICKY_HOURS * HOUR_MS:
            fresh[tk] = {**v, "stale": True}
    out = {tk: v for tk, v in fresh.items() if not v.get("stale") and any(p["ticker"] == tk for p in cand)}
    if state != "ok" and any(p["ticker"] not in out for p in cand):
        state = "partial" if out else "unavailable"
    store.write("ai_cache.json", fresh, "AI 검증 캐시")
    usage = store.read("ai_usage.json", {})
    if not isinstance(usage, dict):
        usage = {}
    day = datetime.fromtimestamp(at_ms / 1000, KST).strftime("%Y-%m-%d")
    usage[day] = usage.get(day, 0) + calls
    usage = dict(sorted(usage.items())[-60:])
    store.write("ai_usage.json", usage, "AI 호출 기록")
    return out, state, calls, usage[day]


# ==========================================================
# 8. 장부(ledger): 고정된 계획을 캔들로 채점
# ==========================================================
def new_entry(p: dict, at_ms: int, gate: str) -> dict:
    now = p["state"] == "now"
    return {
        "id": f"{p['ticker']}-{p['setup']}-{datetime.fromtimestamp(at_ms / 1000, KST).strftime('%Y%m%d%H%M')}",
        "issued_ts": at_ms, "issued_at": iso_kst(at_ms), "ticker": p["ticker"], "setup": p["setup"],
        "state": p["state"], "ref_price": p["price"], "entry": p["entry"], "zone_lo": p["zone_lo"], "zone_hi": p["zone_hi"],
        "stop": p["stop"], "t1": p["t1"], "t2": p["t2"], "gate": gate, "score": p["score"],
        "valid_until_ts": at_ms + (0 if now else WAIT_VALID_HOURS * HOUR_MS),
        "cursor_ts": (at_ms // HOUR_MS + 1) * HOUR_MS,
        "status": "open" if now else "pending",
        "fill_ts": at_ms if now else None, "fill_price": p["price"] if now else None,
        "t1_hit": False, "t1_ts": None, "exit_ts": None, "exit_price": None, "exit_reason": None,
        "r_gross": None, "r_net": None, "mfe_r": 0.0, "mae_r": 0.0, "last_price": p["price"],
    }


REF_MARK = "REF::"


def is_ref(e: dict) -> bool:
    """매수 안 함(참고용)으로 알렸던 기록인지."""
    return bool(e.get("ref_only")) or e.get("gate") in ("STOP", "UNKNOWN")


def _evt(e: dict, icon: str, what: str, price=None) -> str:
    """추천 결과 문구 — 추천일·추천가 → 끝난 가격·수익률 (쉬운 말). 참고용 기록은 REF_MARK로 시작."""
    ref = is_ref(e)
    day = (e.get("issued_at") or "")[5:10].replace("-", "/")
    head = (REF_MARK if ref else "") + f"{icon} {label(e['ticker'])} {SETUP_LABEL.get(e['setup'], e['setup'])}"
    base = f"{day} {fmt_krw(e['entry'])} {'기록' if ref else '추천'}"
    if price is None:
        return f"{head}\n   {base} → {what}"
    fill = e.get("fill_price") or e["entry"]
    pct = (price / fill - 1) * 100
    if e.get("r_net") is not None and e["entry"] > e["stop"]:
        pct = e["r_net"] * (e["entry"] - e["stop"]) / fill * 100      # 절반 익절·수수료 반영
    return f"{head}\n   {base} → {fmt_krw(price)} {what}\n   {'샀다면' if ref else '결과'} <b>{pct:+.1f}%</b>"


def _close(e: dict, ts: float, price: float, reason: str, events: list):
    e["status"] = "closed"
    e["exit_ts"], e["exit_price"], e["exit_reason"] = int(ts), price, reason
    risk = e["entry"] - e["stop"]
    fill = e["fill_price"]
    if risk > 0 and fill:
        if e["t1_hit"]:
            gross = T1_SELL_FRACTION * (e["t1"] - fill) / risk + (1 - T1_SELL_FRACTION) * (price - fill) / risk
        else:
            gross = (price - fill) / risk
        cost = 2 * FEE_PCT_PER_SIDE / 100 * fill / risk
        e["r_gross"], e["r_net"] = round(gross, 3), round(gross - cost, 3)
    why = {"stop": "손절", "be_stop": "본전 청산", "t2": "2차 목표 도달", "time": "5일 지나 정리"}.get(reason, reason)
    win = (e.get("r_net") or 0) > 0
    events.append(_evt(e, "📗" if win else "📕", why, price))


def replay_entry(e: dict, cd: dict, at_ms: float, bar_ms: int = HOUR_MS, max_hold_ms: int = MAX_HOLD_HOURS * HOUR_MS) -> list:
    """완성된 캔들을 순서대로 적용. 같은 캔들에서 손절·목표가 모두 가능하면 손절 우선. 이벤트 문자열 목록 반환."""
    events = []
    if e["status"] not in ("pending", "open"):
        return events
    for i in range(len(cd["t"])):
        t = float(cd["t"][i])
        if t < e["cursor_ts"]:
            continue
        if t + bar_ms > at_ms:
            break
        o, h, l, c = (float(cd[k][i]) for k in ("o", "h", "l", "c"))
        e["cursor_ts"] = int(t + bar_ms)
        e["last_price"] = c
        fill_candle = False

        if e["status"] == "pending":
            if t >= e["valid_until_ts"]:
                e["status"], e["exit_reason"], e["exit_ts"] = "expired", "unfilled", int(t)
                events.append(_evt(e, "⚪", "가격이 안 와서 안 샀음 (만료)"))
                return events
            if l <= e["entry"]:
                if o <= e["stop"]:                      # 손절선 아래로 갭 — 진입 무효
                    e["status"], e["exit_reason"], e["exit_ts"] = "expired", "invalidated", int(t)
                    events.append(_evt(e, "⚪", "사기 전에 손절선 아래로 빠짐 (무효)"))
                    return events
                e["status"], e["fill_ts"], e["fill_price"] = "open", int(t), min(e["entry"], o)
                fill_candle = True
                events.append(_evt(e, "🔔", f"{fmt_krw(e['fill_price'])}에 샀다고 가정하고 추적 시작"))
            else:
                continue

        # 여기부터 status == open
        risk = e["entry"] - e["stop"]
        fill = e["fill_price"]
        if risk > 0:
            e["mfe_r"] = round(max(e["mfe_r"], (h - fill) / risk), 3)
            e["mae_r"] = round(min(e["mae_r"], (l - fill) / risk), 3)
        if not e["t1_hit"]:
            if l <= e["stop"]:
                _close(e, t + bar_ms, min(e["stop"], o), "stop", events)
                return events
            if (not fill_candle) and h >= e["t1"]:
                e["t1_hit"], e["t1_ts"] = True, int(t)
                events.append(_evt(e, "📗", f"1차 목표 {fmt_krw(e['t1'])} 도달 (절반 매도, 나머지 손절은 본전으로)"))
        else:
            if t > e["t1_ts"]:
                if l <= fill:
                    _close(e, t + bar_ms, min(fill, o), "be_stop", events)
                    return events
                if h >= e["t2"]:
                    _close(e, t + bar_ms, max(e["t2"], o), "t2", events)
                    return events
        if e["status"] == "open" and e["fill_ts"] is not None and (t + bar_ms - e["fill_ts"]) >= max_hold_ms:
            _close(e, t + bar_ms, c, "time", events)
            return events
    return events


def _agg(rows: list) -> dict:
    closed = [e for e in rows if e["status"] == "closed" and e.get("r_net") is not None]
    filled = [e for e in rows if e.get("fill_ts")]
    expired = [e for e in rows if e["status"] == "expired"]
    rs = [e["r_net"] for e in closed]
    pos, neg = sum(x for x in rs if x > 0), -sum(x for x in rs if x < 0)
    out = {
        "n_signals": len(rows), "n_filled": len(filled), "n_unfilled": len(expired),
        "n_open": sum(1 for e in rows if e["status"] == "open"), "n_pending": sum(1 for e in rows if e["status"] == "pending"),
        "fill_rate": round(len(filled) / (len(filled) + len(expired)) * 100, 1) if (filled or expired) else None,
        "n_closed": len(closed),
        "win_rate": round(sum(1 for x in rs if x > 0) / len(rs) * 100, 1) if rs else None,
        "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
        "median_r": round(statistics.median(rs), 3) if rs else None,
        "profit_factor": round(pos / neg, 2) if neg > 0 else None,
        "avg_mfe_r": round(sum(e["mfe_r"] for e in closed) / len(closed), 2) if closed else None,
        "avg_mae_r": round(sum(e["mae_r"] for e in closed) / len(closed), 2) if closed else None,
        "reliable": len(closed) >= 20,
    }
    return out


def compute_stats(ledger: list) -> dict:
    by_setup, by_gate = {}, {}
    for key, target in (("setup", by_setup), ("gate", by_gate)):
        for val in sorted({e.get(key) for e in ledger if e.get(key)}):
            target[val] = _agg([e for e in ledger if e.get(key) == val])
    closed = sorted([e for e in ledger if e["status"] == "closed" and e.get("r_net") is not None], key=lambda e: e["exit_ts"])
    cum, curve = 0.0, []
    for e in closed:
        cum += e["r_net"]
        curve.append({"ts": e["exit_ts"], "r": round(cum, 3), "ticker": e["ticker"]})
    return {"generated_at": iso_kst(now_ms()), "fee_pct_per_side": FEE_PCT_PER_SIDE, "overall": _agg(ledger),
            "by_setup": by_setup, "by_gate": by_gate, "curve": curve,
            "exit_reasons": {r: sum(1 for e in closed if e["exit_reason"] == r) for r in sorted({e["exit_reason"] for e in closed})}}


def track_ledger(ledger: list, at_ms: int) -> list:
    """활성 항목의 1시간봉을 받아 재생. 이벤트 목록 반환."""
    events = []
    active = [e for e in ledger if e["status"] in ("pending", "open")]
    if not active:
        return events
    cache = {}
    tickers = sorted({e["ticker"] for e in active})
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fetch_candles, tk, "1h", 400): tk for tk in tickers}
        for f in as_completed(futs):
            try:
                cache[futs[f]] = f.result()
            except Exception:
                cache[futs[f]] = None
    for e in active:
        cd = cache.get(e["ticker"])
        if not cd:
            log(f"  ⚠️ {e['ticker']} 1시간봉 수집 실패 — 이번 회차 채점 건너뜀")
            continue
        events += replay_entry(e, cd, at_ms, max_hold_ms=int(e.get("max_hold_h", MAX_HOLD_HOURS) * HOUR_MS))
    return events


def has_recent_stop(ledger: list, ticker: str, at_ms: int) -> bool:
    for e in ledger:
        if e["ticker"] == ticker and e.get("exit_reason") == "stop" and e.get("exit_ts") and at_ms - e["exit_ts"] < COOLDOWN_HOURS * HOUR_MS:
            return True
    return False


# ==========================================================
# 9. 스캔 파이프라인
# ==========================================================
def build_universe(tickers: dict) -> list:
    rows = [(tk, v) for tk, v in tickers.items() if tk not in STABLES and v["value"] >= MIN_VALUE_KRW]
    rows.sort(key=lambda x: x[1]["value"], reverse=True)
    uni = [tk for tk, _ in (rows[:UNIVERSE_N] if UNIVERSE_N > 0 else rows)]
    for tk in ["BTC"] + WATCHLIST:                      # BTC(시장판단)와 관심종목은 항상 포함
        if tk in tickers and tk not in uni:
            uni.append(tk)
    return uni


def gather(tickers: dict, universe: list, at_ms: int) -> tuple:
    ctxs, failed = {}, []

    def one(tk):
        dcd = fetch_candles(tk, "24h", 300)
        return tk, ((dcd, None) if dcd else None)

    with ThreadPoolExecutor(max_workers=6) as ex:
        for f in as_completed([ex.submit(one, tk) for tk in universe]):
            try:
                tk, res = f.result()
            except Exception:
                continue
            if not res:
                failed.append(tk)
                continue
            dcd, hcd = res
            t = tickers[tk]
            ctxs[tk] = {"ticker": tk, "cur": t["price"], "chg24": t["chg"], "value24": t["value"],
                        "d": slice_completed(dcd, DAY_MS, at_ms),
                        "h1": slice_completed(hcd, HOUR_MS, at_ms) if hcd else None}
    return ctxs, failed


def attach_h1(ctxs: dict, tickers: set, at_ms: int):
    """1시간봉은 매수 후보에만 받는다 (전 종목에 받으면 요청이 두 배)."""
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(fetch_candles, tk, "1h", 120): tk for tk in tickers if tk in ctxs}
        for f in as_completed(futs):
            try:
                h = f.result()
            except Exception:
                h = None
            if h:
                ctxs[futs[f]]["h1"] = slice_completed(h, HOUR_MS, at_ms)


def funnel_stats(ctxs: dict, picks: list, watch: list) -> dict:
    """추천이 왜 이만큼인지: 단계별로 몇 종목이 남는지."""
    n_all = n_hist = n_up = n_down = n_side = n_depth = n_rsi = 0
    for tk, cx in ctxs.items():
        if tk == "BTC":
            continue
        n_all += 1
        c = cx["d"]["c"]
        if len(c) < MIN_BARS:
            continue
        n_hist += 1
        e20, e60 = ema(c, 20), ema(c, 60)
        if np.isnan(e60[-8]):
            continue
        up = e20[-1] > e60[-1] and e60[-1] > e60[-8] and c[-1] > e60[-1]
        down = cx["cur"] < e60[-1] and e20[-1] < e60[-1]
        up, down = bool(up), bool(down)
        n_up += up
        n_down += down
        n_side += (not up and not down)
        if not up:
            continue
        hh = float(np.max(cx["d"]["h"][-12:]))
        depth = (hh - cx["cur"]) / hh * 100
        if 4 <= depth <= 18:
            n_depth += 1
            r = rsi(c)
            if r is not None and 33 <= r <= 62:
                n_rsi += 1
    return {"scanned": n_all, "enough_history": n_hist, "uptrend": n_up, "downtrend": n_down, "sideways": n_side,
            "uptrend_pulled_back": n_depth, "pullback_rsi_ok": n_rsi,
            "setups": len(picks) + len([w for w in watch if w.get("setup") != "squeeze"]),
            "squeeze": len([w for w in watch if w.get("setup") == "squeeze"]), "picks": len(picks),
            "min_history_days": MIN_BARS, "min_value_krw": MIN_VALUE_KRW}


# ── 4시간 RSI 상승 다이버전스 (2년 백테스트로 고른 규칙) ──────────────────
#  일봉 상승추세 + 4시간봉 가격 저점↓·RSI 저점↑(두 번째 저점 RSI<40) + 반등 거래량 붙음
#  거래량 붙음 = 저점 이후 4시간봉 3개 중 하나라도 직전 5일(30봉) 평균 거래대금의 1.0배 이상
#  (거래량 안 붙은 다이버전스는 백테스트에서 손실: PF 0.80 / 붙은 경우 PF 4.8, 30건)
DIV_K = 3                  # 저점 판정: 좌우 3봉보다 낮음
DIV_RSI_MAX = 40
DIV_VOL_MIN, DIV_VOL_HOT = 1.0, 3.0
H4_MS = 4 * HOUR_MS


def fetch_h4(ticker: str, count: int = 200) -> Optional[dict]:
    """빗썸 v1 240분봉 → dict(t,o,h,l,c,v). v는 거래대금(원)."""
    j = http_json("https://api.bithumb.com/v1/candles/minutes/240", params={"market": f"KRW-{ticker}", "count": count}, retries=2)
    if not isinstance(j, list) or len(j) < 60:
        return None
    rows = []
    for r in reversed(j):
        try:
            t = datetime.fromisoformat(r["candle_date_time_kst"]).replace(tzinfo=KST).timestamp() * 1000
            o, h, l, c = (float(r[k]) for k in ("opening_price", "high_price", "low_price", "trade_price"))
            v = float(r.get("candle_acc_trade_price") or 0)
        except Exception:
            continue
        lo_, hi_ = min(o, c), max(o, c)
        l = lo_ if l < lo_ * 0.7 else l           # 오류 체결 꼬리 보정
        h = hi_ if h > hi_ * 1.5 else h
        rows.append((t, o, h, l, c, v))
    a = np.array(rows, float)
    return {"t": a[:, 0], "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "v": a[:, 5]}


def rsi_series(c, n: int = 14) -> np.ndarray:
    out = np.full(len(c), np.nan)
    d = np.diff(c)
    if len(d) < n:
        return out
    g, ls = np.where(d > 0, d, 0.0), np.where(d < 0, -d, 0.0)
    ag, al = g[:n].mean(), ls[:n].mean()
    out[n] = 100 - 100 / (1 + ag / al) if al > 0 else 100.0
    for i in range(n, len(d)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + ls[i]) / n
        out[i + 1] = 100 - 100 / (1 + ag / al) if al > 0 else 100.0
    return out


def detect_div4h(ticker: str, h4: dict, at_ms: float, max_age_bars: int = 1) -> Optional[dict]:
    """완성된 4시간봉 기준. 두 번째 저점이 확정된 봉(저점+3봉)이 최근 max_age_bars 안이면 신호."""
    h4 = slice_completed(h4, H4_MS, at_ms)
    o, h, l, c, v, t = h4["o"], h4["h"], h4["l"], h4["c"], h4["v"], h4["t"]
    n = len(c)
    if n < 60:
        return None
    R = rsi_series(c)
    piv = [i for i in range(DIV_K, n - DIV_K) if l[i] == l[i - DIV_K:i + DIV_K + 1].min()]
    if len(piv) < 2:
        return None
    x, y = piv[-2], piv[-1]
    sig_i = y + DIV_K
    if sig_i > n - 1 or sig_i < n - max_age_bars:
        return None
    if not (y - x <= 30 and l[y] < l[x] and R[y] > R[x] + 2 and R[y] < DIV_RSI_MAX):
        return None
    base = v[max(0, y - 30):y].mean() if y >= 10 else 0
    if base <= 0:
        return None
    vol_x = float(v[y + 1:sig_i + 1].max() / base)
    low_smaller = bool(v[y - 1:y + 2].sum() < v[x - 1:x + 2].sum())
    a = atr(h, l, c) or 0
    return {"pivot_ts": int(t[y]), "signal_ts": int(t[sig_i]), "low1": float(l[x]), "low2": float(l[y]),
            "rsi1": round(float(R[x]), 1), "rsi2": round(float(R[y]), 1), "vol_x": round(vol_x, 2),
            "vol_ok": DIV_VOL_MIN <= vol_x, "vol_hot": vol_x >= DIV_VOL_HOT, "low_vol_smaller": low_smaller,
            "swing_low": float(l[max(0, sig_i - 5):sig_i + 1].min()), "atr4h": float(a), "close": float(c[sig_i])}


def daily_uptrend(d: dict) -> bool:
    c = d["c"]
    if len(c) < 70:
        return False
    e20, e60 = ema(c, 20), ema(c, 60)
    return bool(c[-1] > e60[-1] and e20[-1] > e60[-1] and e60[-1] > e60[-6])


def div4h_pick(ticker: str, sig: dict, price: float, chg24: float = 0.0, value24: float = 0.0) -> Optional[dict]:
    entry = price
    stop = sig["swing_low"] - 0.2 * sig["atr4h"]
    plan = make_plan(entry, stop, "now", min(entry, sig["close"]) * 0.995, max(entry, sig["close"]) * 1.005, max_stop=10.0)
    if not plan:
        return None
    nm_t = datetime.fromtimestamp(sig["pivot_ts"] / 1000, KST).strftime("%m/%d %H시")
    reasons = ["일봉 상승추세 (20일선 > 60일선, 60일선 우상향)",
               f"4시간봉 저점 {fmt_krw(sig['low1'])} → {fmt_krw(sig['low2'])}(낮아짐), RSI {sig['rsi1']:.0f} → {sig['rsi2']:.0f}(높아짐)",
               f"반등 거래량 평소의 {sig['vol_x']:.1f}배"]
    risks = []
    if sig["low_vol_smaller"]:
        reasons.append("두 번째 저점 거래량이 첫 번째보다 적음 — 매도세 약화")
    else:
        risks.append("두 번째 저점 거래량이 첫 번째보다 많음 — 신호 약함")
    if sig["vol_hot"]:
        risks.append(f"반등 거래량 {sig['vol_x']:.1f}배 — 과열(3배↑) 구간은 백테스트에서 성과가 나빴음")
    score = 70 + (8 if sig["low_vol_smaller"] else 0) - (15 if sig["vol_hot"] else 0)
    p = {"ticker": ticker, "setup": "div4h", "setup_label": SETUP_LABEL["div4h"], "state": "now", "price": price, "chg24": chg24,
         "entry": plan["entry"], "zone_lo": plan["zone_lo"], "zone_hi": plan["zone_hi"], "stop": plan["stop"], "t1": plan["t1"], "t2": plan["t2"],
         "stop_pct": plan["stop_pct"], "t1_pct": plan["t1_pct"], "t2_pct": plan["t2_pct"], "rr1": plan["rr1"], "rr2": plan["rr2"],
         "score": score, "reasons": reasons, "risks": risks, "metrics": {k: sig[k] for k in ("rsi1", "rsi2", "vol_x", "low_vol_smaller")},
         "rs7": None, "value24": value24, "ai": {"status": "unverified", "note": "", "positive": None},
         "valid_hours": 0, "signal_at": iso_kst(sig["signal_ts"] + H4_MS), "pivot_at": nm_t,
         "sig_key": f"{ticker}-{sig['pivot_ts']}", "vol_ok": sig["vol_ok"]}
    return p


def scan_div4h(tickers: list, at_ms: int, price_map: dict, max_age_bars: int = 1) -> tuple:
    """일봉 상승추세 종목만 4시간봉 확인. 반환: (거래량 붙은 신호, 거래량 안 붙은 참고 신호)"""
    good, weak = [], []

    def one(tk):
        h = fetch_h4(tk)
        return tk, (detect_div4h(tk, h, at_ms, max_age_bars) if h else None)

    with ThreadPoolExecutor(max_workers=5) as ex:
        for f in as_completed([ex.submit(one, tk) for tk in tickers]):
            try:
                tk, sig = f.result()
            except Exception:
                continue
            if not sig:
                continue
            info = price_map.get(tk, {})
            p = div4h_pick(tk, sig, info.get("price") or sig["close"], info.get("chg", 0.0), info.get("value", 0.0))
            if not p:
                continue
            (good if sig["vol_ok"] else weak).append(p)
    return good, weak


def record_div4h(store, good: list, weak: list, ledger: list, at_ms: int, gate: str) -> list:
    """새 신호만 장부에 기록하고 data/div4h.json(최근 7일 신호 목록)을 갱신. 새로 나온 '거래량 붙은' 신호를 반환."""
    seen = {e.get("sig_key") for e in ledger if e.get("sig_key")}
    hist = store.read("div4h.json", {"signals": []})
    if not isinstance(hist, dict):
        hist = {"signals": []}
    known = {x.get("sig_key") for x in hist["signals"]}
    fresh = []
    for p in good:
        if p["sig_key"] in seen:
            continue
        e = new_entry(p, at_ms, gate)
        e["sig_key"] = p["sig_key"]
        e["ref_only"] = not buy_ok(gate, "div4h", store.read("stats.json", {}) or {})[0]
        ledger.append(e)
        p["id"], p["issued_at"] = e["id"], e["issued_at"]
        fresh.append(p)
    for p in good + weak:
        if p["sig_key"] not in known:
            hist["signals"].append({**p, "found_at": iso_kst(at_ms), "found_ts": at_ms, "name": kname(p["ticker"])})
    hist["signals"] = [x for x in hist["signals"] if at_ms - x.get("found_ts", at_ms) < 7 * DAY_MS][-60:]
    hist["checked_at"] = iso_kst(at_ms)
    store.write("div4h.json", hist, "4시간 다이버전스")
    return fresh


def slack_div4h(fresh: list, gate: str = "UNKNOWN", stats: dict = None):
    fresh = [p for p in fresh if float(p.get("value24") or 0) >= ALERT_MIN_VALUE]
    if not fresh:
        return
    ok, why_not = buy_ok(gate, "div4h", stats)
    if not ok:
        lines = "\n".join(f"📌 *{label(p['ticker'])}* 4시간 다이버전스 · 현재 {fmt_krw(p['price'])}" for p in fresh)
        slack_post(f"⚡ 4시간 다이버전스 (참고용) {', '.join(label(p['ticker']) for p in fresh)}",
                   [_md(f"{lines}\n*지금은 매수 안 함* — {why_not} · 참고용"),
                    _ctx("시장이 '매수 가능'일 때만 매수 구간·손절·목표를 붙여 드려요.")])
        return
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"📎 ⚡ 4시간 다이버전스 신호 {len(fresh)}개 (기존 방식 · 참고)", "emoji": True}},
              _ctx("일봉 상승추세 + 4시간 RSI 상승 다이버전스 + 반등 거래량 · 2년 백테스트 승률 77% (30건, 표본 적음) · AI 악재 확인 없음")]
    for p in fresh:
        blocks.append({"type": "divider"})
        blocks += _pick_blocks(p)
        if p["risks"]:
            blocks.append(_ctx("⚠️ " + " · ".join(p["risks"])))
    blocks.append(_ctx(f"<{DASHBOARD_URL}|대시보드 열기> · 투자 판단과 책임은 본인에게 있습니다"))
    slack_post(f"⚡ 4시간 다이버전스 {', '.join(label(p['ticker']) for p in fresh)}", blocks)


# ── 섹터 온도 ─────────────────────────────────────────────────────────
#  data/sector_map.json (CoinGecko 카테고리 + 과거 데이터로 뽑은 섹터별 대장)을 읽어
#  빗썸 24시간 변동률로 섹터별 온도를 계산. 매수 신호가 아니라 '돈이 어디로 몰리는지' 정보.
SECTOR_HOT_N, SECTOR_HOT_PCT, SECTOR_MED_HOT = 2, 10.0, 5.0
SECTOR_ALERT_COOL_H = 12


def sector_heat(tickers: dict, smap: dict) -> list:
    rows = []
    for g, info in (smap.get("groups") or {}).items():
        mem = [t for t in info.get("members", []) if t in tickers]
        if len(mem) < 3:
            continue
        ch = {t: float(tickers[t]["chg"]) for t in mem}
        vals = sorted(ch.values())
        med = float(np.median(vals))
        n10 = sum(v >= SECTOR_HOT_PCT for v in vals)
        lead_tks = [x["tk"] for x in info.get("leaders", [])]
        movers = sorted(mem, key=lambda t: -ch[t])
        need = max(SECTOR_HOT_N, math.ceil(0.15 * len(mem)))     # 큰 섹터는 15% 이상이 움직여야 '뜨거움'
        hot = n10 >= need or med >= SECTOR_MED_HOT
        rows.append({
            "group": g, "n": len(mem), "median": round(med, 2), "n10": n10, "n5": sum(v >= 5 for v in vals),
            "hot": bool(hot), "need": need, "top": [{"tk": t, "chg": round(ch[t], 2), "name": kname(t), "leader": t in lead_tks} for t in movers[:6]],
            "leaders": [{"tk": t, "chg": round(ch[t], 2), "name": kname(t),
                         "excess": next((x["excess"] for x in info["leaders"] if x["tk"] == t), None)} for t in lead_tks if t in ch],
            "laggard_leaders": [t for t in lead_tks if t in ch and ch[t] < 3.0],
            "members": mem,
            "value": round(sum(float(tickers[t].get("value") or 0) for t in mem)),
        })
    rows.sort(key=lambda r: (-int(r["hot"]), -(r["n10"] / r["n"]), -(r["n5"] / r["n"]), -r["median"]))
    return rows


SECTOR_LEAD_MIN_CHG = 10.0
SECTOR_STOP, SECTOR_TGT1, SECTOR_TGT2, SECTOR_HOLD_H = 0.10, 0.20, 0.30, 72


REC_MIN_CLOSED, REC_MIN_WINRATE = 8, 35.0      # 최근 실제 성적이 이보다 나쁘면 추천을 '참고용'으로 낮춤


def live_record(stats: dict, setup: str) -> Optional[dict]:
    r = ((stats or {}).get("by_setup") or {}).get(setup) or {}
    n = r.get("n_closed") or 0
    if not n:
        return None
    wins = round(n * (r.get("win_rate") or 0) / 100)
    return {"n": n, "wins": wins, "win_rate": r.get("win_rate") or 0,
            "poor": n >= REC_MIN_CLOSED and (r.get("win_rate") or 0) < REC_MIN_WINRATE}


def buy_ok(gate: str, setup: str = None, stats: dict = None) -> tuple:
    """(사도 되는지, 안 되는 이유). 시장 신호등이 '매수 가능'이고 최근 실제 성적이 나쁘지 않을 때만 매수 후보."""
    if gate != "GO":
        return False, f"시장 신호등 '{GATE_LABEL.get(gate, gate)}'"
    rec = live_record(stats, setup) if setup else None
    if rec and rec["poor"]:
        return False, f"최근 {rec['n']}건 중 {rec['wins']}승 — 지금 시장에선 잘 안 통함"
    return True, ""


def sector_picks(rows: list, tickers: dict, gate: str) -> list:
    """뜨거운 섹터에서 이미 +10% 이상 달리는 대장(★)을 매수 후보로.
    검증(대장은 앞 1년으로 선정, 뒤 1년 시험): 다음날 시가 매수·손절10/목표20/3일 → 132건 평균 +2.5%, PF 1.60
    (같은 날 아무 종목 -0.5%). 단, 약세장 구간(25-09~26-03)은 +0.1%로 본전 수준."""
    out, seen = [], set()
    for r in rows:
        if not r["hot"]:
            continue
        for x in r["leaders"]:
            tk = x["tk"]
            if tk in seen or x["chg"] < SECTOR_LEAD_MIN_CHG or tk not in tickers \
                    or float(tickers[tk].get("value") or 0) < ALERT_MIN_VALUE:
                continue
            seen.add(tk)
            px = float(tickers[tk]["price"])
            risks = ["이미 많이 오른 종목을 따라 사는 매매 — 하루 변동이 큼, 비중 작게"]
            if gate in ("STOP", "SELECTIVE"):
                risks.append(f"시장 신호등 '{GATE_LABEL.get(gate, gate)}' — 약세 구간에선 이 방법도 본전 수준이었음")
            if x["chg"] >= 40:
                risks.append(f"24시간 {x['chg']:+.0f}% — 과열, 되돌림 위험 큼")
            out.append({"ticker": tk, "setup": "sector_lead", "setup_label": SETUP_LABEL["sector_lead"], "state": "now", "price": px,
                        "chg24": x["chg"], "entry": rp(px), "zone_lo": rp(px * 0.98), "zone_hi": rp(px * 1.01),
                        "stop": rp(px * (1 - SECTOR_STOP)), "t1": rp(px * (1 + SECTOR_TGT1)), "t2": rp(px * (1 + SECTOR_TGT2)),
                        "stop_pct": SECTOR_STOP * 100, "t1_pct": SECTOR_TGT1 * 100, "t2_pct": SECTOR_TGT2 * 100, "rr1": 2.0, "rr2": 3.0,
                        "score": 70, "group": r["group"], "max_hold_h": SECTOR_HOLD_H,
                        "reasons": [f"{r['group']} 섹터 과열 (+10% 넘은 종목 {r['n10']}/{r['n']}, 중앙값 {r['median']:+.1f}%)",
                                    f"이 섹터의 대장 — 과거 섹터가 뜰 때 평균보다 {x.get('excess') or 0:+.1f}%p 더 올랐던 종목",
                                    f"지금 24시간 {x['chg']:+.1f}%로 섹터를 이끄는 중"],
                        "risks": risks, "metrics": {}, "rs7": None, "value24": float(tickers[tk].get("value") or 0),
                        "ai": {"status": "unverified", "note": "", "positive": None}, "valid_hours": 0,
                        "sig_key": f"{tk}-sector-{r['group']}"})
    return out


def _h(t) -> str:
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def sector_entry_plan(tk: str, price: float, at_ms: float) -> dict:
    """'들어간다면' 가격: 4시간 20선 근처까지 눌릴 때. 손절 -7%, +3% 추가, +20% 절반."""
    h4 = fetch_v1(tk, "4h", 25)
    ma4 = None
    if h4 is not None:
        h4 = slice_completed(h4, 4 * HOUR_MS, at_ms)
        if len(h4["c"]) >= 20:
            ma4 = float(np.mean(h4["c"][-20:]))
    if ma4 and ma4 < price:
        lo, hi = ma4 * 0.995, ma4 * 1.015
    else:
        lo, hi = price * 0.98, price
    mid = (lo + hi) / 2
    return {"lo": rp(lo), "hi": rp(min(hi, price)), "stop": rp(mid * 0.93), "add": rp(mid * 1.03), "tp": rp(mid * 1.2),
            "ma4": rp(ma4) if ma4 else None}


def sector_tg_text(fresh: list, gate: str, tickers: dict, held: set, at_ms: float) -> str:
    """텔레그램용 섹터 온도 알림 — 상황 · 많이 오른 코인 · 할 일 · 들어간다면 1~2개."""
    out = []
    small = gate != "GO"
    for r in fresh:
        lines = [f"🔥 <b>섹터 온도 상승 · {_h(r['group'])}</b>", "<i>돈이 몰리는 곳 (매수 신호 아님)</i>", "",
                 "📊 <b>섹터 상황</b>",
                 f"  중앙값 {r['median']:+.1f}% · {r['n']}개 중 {r['n10']}개가 +10%↑", "",
                 "🚀 <b>많이 오른 코인</b>"]
        for k, x in enumerate(r["top"][:5], 1):
            star = "⭐ " if x["leader"] else ""
            lines.append(f"  {k}. {star}{_h(x['name'] or x['tk'])} {x['chg']:+.1f}%" + (" (섹터 대장)" if x["leader"] else ""))
        lines += ["", "👉 <b>할 일</b>"]
        lines.append({"GO": "  🟢 시장 매수 가능 → 아래 자리에서 계획대로",
                      "SELECTIVE": "  🟡 골라서만 → 들어가도 절반 크기로"}.get(gate, "  🔴 시장 매수 금지 → 들어가도 소액(1/4)만"))
        # 들어간다면: 대장 1개 + 거래대금 가장 큰 코인 1개
        cand = []
        lead = next((x for x in r["top"] if x["leader"] and x["tk"] in tickers), None)
        if lead:
            cand.append((lead, "섹터 대장"))
        by_val = sorted([x for x in r["top"][:5] if x["tk"] in tickers and (not lead or x["tk"] != lead["tk"])],
                        key=lambda x: -float(tickers[x["tk"]].get("value") or 0))
        if by_val:
            cand.append((by_val[0], "거래대금 가장 큼"))
        if cand:
            lines += ["", "🎯 <b>들어간다면</b>"]
            for x, why in cand[:2]:
                px = float(tickers[x["tk"]]["price"])
                pl = sector_entry_plan(x["tk"], px, at_ms)
                val = float(tickers[x["tk"]].get("value") or 0) / 1e8
                lines += [f"{'⭐ ' if x['leader'] else '• '}<b>{_h(x['name'] or x['tk'])}</b> ({why}) · 지금 {fmt_krw(px)} · 거래대금 {val:.0f}억",
                          "<pre>" + "\n".join([
                              f"매수  {fmt_krw(pl['lo'])} ~ {fmt_krw(pl['hi'])}" + (" (4시간 20선 근처)" if pl["ma4"] and pl["ma4"] < px else ""),
                              f"손절  {fmt_krw(pl['stop'])} (-7%)",
                              f"2차   {fmt_krw(pl['add'])} (+3%) 오르면 추가",
                              f"매도  {fmt_krw(pl['tp'])} (+20%) 절반",
                              "      10일선 이틀 연속 이탈 시 나머지"]) + "</pre>"]
            lines.append("<i>급등 직후 추격은 손해, 눌림 지지 확인은 본전 수준이었어요 — " + ("소액으로만" if small else "계획 금액 안에서") + "</i>")
        lines += ["", "🚫 이미 +10%↑ 오른 걸 지금 가격에 추격 금지"]
        mine = [t for t in r.get("members", []) if t in held] if r.get("members") else []
        lag = [t for t in r.get("laggard_leaders", [])]
        mine_all = sorted(set(mine) | {t for t in lag if t in held})
        if mine_all:
            lines.append("💼 내 코인 중 이 섹터: " + ", ".join(_h(kname(t) or t) for t in mine_all) + "\n   <i>(따라 오른다는 근거는 약해요)</i>")
        elif lag:
            lines.append("💤 아직 덜 오른 대장: " + ", ".join(_h(kname(t) or t) for t in lag) + " <i>(따라 오른다는 근거는 약해요)</i>")
        out.append("\n".join(lines))
    return "\n\n─────────\n\n".join(out)


def sector_alert(store, rows: list, at_ms: int, tickers: dict = None, ledger: list = None, gate: str = "UNKNOWN") -> list:
    """새로 뜨거워진 섹터만 (같은 섹터는 12시간에 한 번) 슬랙 알림."""
    st = store.read("sector_alerts.json", {}) or {}
    fresh = [r for r in rows if r["hot"] and at_ms - st.get(r["group"], 0) >= SECTOR_ALERT_COOL_H * HOUR_MS]
    if not fresh:
        return []
    for r in fresh:
        st[r["group"]] = at_ms
    store.write("sector_alerts.json", st, "섹터 알림 기록")
    picks = sector_picks(fresh, tickers or {}, gate) if tickers else []
    ok, why_not = buy_ok(gate, "sector_lead", store.read("stats.json", {}) or {})
    if ledger is not None:
        for p in picks:
            e = new_entry(p, at_ms, gate)
            e["ref_only"] = not ok
            e["sig_key"] = f"{p['sig_key']}-{at_ms // (12 * HOUR_MS)}"
            e["max_hold_h"] = SECTOR_HOLD_H
            ledger.append(e)
            p["id"], p["issued_at"] = e["id"], e["issued_at"]
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": "🔥 섹터 온도 상승: " + ", ".join(r["group"] for r in fresh), "emoji": True}},
              _ctx("섹터 종목의 15% 이상(최소 2개)이 24시간 +10%↑ 또는 섹터 중앙값 +5%↑ · 매수 신호 아님 — 돈이 어디로 몰리는지 정보입니다")]
    for r in fresh:
        top = " · ".join(f"{'★' if x['leader'] else ''}{x['name'] or x['tk']} {x['chg']:+.1f}%" for x in r["top"][:5])
        lag = ", ".join(kname(t) or t for t in r["laggard_leaders"])
        txt = f"*{r['group']}* — 중앙값 {r['median']:+.1f}% · +10% 넘은 종목 {r['n10']}/{r['n']}\n{top}"
        if lag:
            txt += f"\n_이 섹터에서 평소 크게 움직이던 대장 중 아직 덜 오른 종목: {lag}_"
        blocks.append(_md(txt))
    if picks and not ok:
        # 매수 구간·손절·목표 없이 참고용 한 줄만 (사라는 말과 사지 말라는 말이 섞이지 않게)
        blocks.append({"type": "divider"})
        blocks.append(_md("\n".join(f"📌 {p['group']} 섹터 대장: *{kname(p['ticker']) or p['ticker']}* {p['chg24']:+.1f}%"
                                    for p in picks)
                          + f"\n*지금은 매수 안 함* — {why_not} · 참고용"))
    elif picks:
        blocks.append({"type": "divider"})
        rec = live_record(store.read("stats.json", {}) or {}, "sector_lead")
        rec_txt = f" 최근 실제 {rec['n']}건 중 {rec['wins']}승." if rec else ""
        blocks.append(_md("🎯 *매수 후보 — 지금 섹터를 이끄는 대장*\n_과거 검증: 섹터 과열 때 이미 +10% 오른 대장을 다음날 사서 손절 -10%/목표 +20%/3일 → 평균 +2.5% (132건)." + rec_txt + "_"))
        for p in picks:
            blocks += _pick_blocks(p)
            blocks.append(_ctx("⚠️ " + " · ".join(p["risks"]) + f" · 3일 안에 결판 안 나면 정리"))
    blocks.append(_ctx("★ = 과거 이 섹터가 뜰 때 평균보다 더 크게 움직였던 종목. 덜 오른 종목이 뒤따라 오른다는 근거는 약합니다."))
    slack_post("🔥 섹터 온도 상승", blocks, tg=False)
    try:
        held = {p.get("ticker") for p in (store.read("positions.json", {}) or {}).get("positions", [])}
        telegram_send(sector_tg_text(fresh, gate, tickers or {}, held, at_ms), html=True)
    except Exception as e:
        log(f"  ⚠️ 섹터 텔레그램 실패: {type(e).__name__} {e}")
    for r in fresh:
        r["picks"] = [p for p in picks if p["group"] == r["group"]]
    return fresh


def rel_strength(ctx: dict, btc_ret7: Optional[float]) -> Optional[float]:
    c = ctx["d"]["c"]
    if len(c) < 8 or btc_ret7 is None:
        return None
    return (ctx["cur"] / c[-7] - 1) * 100 - btc_ret7


def scan_candidates(ctxs: dict, btc_ret7: Optional[float]) -> tuple:
    picks, watch = [], []
    for tk, cx in ctxs.items():
        if tk == "BTC" or tk in STABLES:
            continue
        rs7 = rel_strength(cx, btc_ret7)
        found = [r for r in (detect_pullback(cx, rs7), detect_breakout_retest(cx, rs7)) if r]
        if found:
            best = max(found, key=lambda r: (r["state"] in ("now", "wait"), r["score"]))
            best.update({"ticker": tk, "price": cx["cur"], "chg24": cx["chg24"], "value24": cx["value24"],
                         "rs7": round(rs7, 1) if rs7 is not None else None})
            (picks if best["state"] in ("now", "wait") else watch).append(best)
            continue
        sq = detect_squeeze(cx, rs7)
        if sq:
            sq.update({"ticker": tk, "price": cx["cur"], "chg24": cx["chg24"], "value24": cx["value24"],
                       "rs7": round(rs7, 1) if rs7 is not None else None})
            watch.append(sq)
    return picks, watch


def flatten_pick(c: dict, gate: str) -> dict:
    p = c["plan"]
    return {"ticker": c["ticker"], "setup": c["setup"], "setup_label": SETUP_LABEL[c["setup"]], "state": c["state"],
            "price": c["price"], "chg24": c["chg24"], "entry": p["entry"], "zone_lo": p["zone_lo"], "zone_hi": p["zone_hi"],
            "stop": p["stop"], "t1": p["t1"], "t2": p["t2"], "stop_pct": p["stop_pct"], "t1_pct": p["t1_pct"],
            "t2_pct": p["t2_pct"], "rr1": p["rr1"], "rr2": p["rr2"], "score": c["score"], "reasons": c["reasons"],
            "risks": list(c["risks"]), "metrics": c.get("metrics", {}), "rs7": c.get("rs7"), "value24": c["value24"],
            "gate_at_issue": gate, "ai": {"status": "unverified", "note": "", "positive": None},
            "valid_hours": 0 if c["state"] == "now" else WAIT_VALID_HOURS}


def flatten_watch(c: dict, note: str = "") -> dict:
    p = c.get("plan")
    d = {"ticker": c["ticker"], "setup": c["setup"], "setup_label": SETUP_LABEL[c["setup"]], "price": c["price"],
         "chg24": c["chg24"], "trigger_price": c.get("trigger_price"), "trigger_text": c.get("trigger_text", ""),
         "dist_pct": round((c["price"] / c["trigger_price"] - 1) * 100, 2) if c.get("trigger_price") else None,
         "score": c["score"], "reasons": c["reasons"], "risks": list(c["risks"]), "note": note,
         "preview": ({k: p[k] for k in ("entry", "stop", "t1", "t2", "stop_pct", "t1_pct", "t2_pct")} if p else None)}
    return d


def apply_ledger_to_picks(picks: list, ledger: list, at_ms: int, gate: str) -> list:
    """같은 종목·셋업의 활성 추천이 있으면 그 계획(숫자)을 그대로 쓴다. 없으면 장부에 새로 기록."""
    out = []
    for p in picks:
        active = next((e for e in ledger if e["ticker"] == p["ticker"] and e["setup"] == p["setup"]
                       and e["status"] in ("pending", "open")), None)
        if active:
            for k in ("entry", "zone_lo", "zone_hi", "stop", "t1", "t2"):
                p[k] = active[k]
            risk = active["entry"] - active["stop"]
            p["stop_pct"] = round(risk / active["entry"] * 100, 2)
            p["t1_pct"] = round((active["t1"] / active["entry"] - 1) * 100, 2)
            p["t2_pct"] = round((active["t2"] / active["entry"] - 1) * 100, 2)
            p["id"], p["carried"], p["issued_at"] = active["id"], True, active["issued_at"]
            p["state"] = "now" if active["status"] == "open" and active["state"] == "now" else active["state"]
        else:
            e = new_entry(p, at_ms, gate)
            ledger.append(e)
            p["id"], p["carried"], p["issued_at"] = e["id"], False, e["issued_at"]
        out.append(p)
    return out


def run_scan() -> dict:
    t0 = time.time()
    store = Store()
    at = now_ms()
    log("🚀 코주부 시그널 엔진 v5 — 스캔 시작", iso_kst(at))

    tickers = fetch_tickers_all()
    if not tickers:
        raise SystemExit("❌ 빗썸 시세 수집 실패 — 종료")
    universe = build_universe(tickers)
    fetch_korean_names(store)
    log(f"  🔤 한글명 {len(KR_NAMES)}개")
    log(f"📡 유니버스 {len(universe)}종 (거래대금 ≥ {MIN_VALUE_KRW / 1e8:.0f}억) 캔들 수집 중...")
    ctxs, failed = gather(tickers, universe, at)
    log(f"  ✅ 수집 {len(ctxs)}종 / 실패 {len(failed)}종")

    taker = fetch_taker_ratio()
    market = compute_market(ctxs, taker)
    gate = market["gate"]
    log(f"🚦 시장: {gate} — {market['headline']}")

    btc_ret7 = None
    if "BTC" in ctxs and len(ctxs["BTC"]["d"]["c"]) >= 8:
        btc_ret7 = (ctxs["BTC"]["cur"] / ctxs["BTC"]["d"]["c"][-7] - 1) * 100

    ledger = store.read("ledger.json", [])
    if not isinstance(ledger, list):
        ledger = []
    events = track_ledger(ledger, at)          # 먼저 기존 추천 채점 (쿨다운 판단에 필요)

    raw_picks, raw_watch = scan_candidates(ctxs, btc_ret7)
    if raw_picks:                                   # 후보만 1시간봉 받아 반등 확인 후 다시 판정
        attach_h1(ctxs, {c["ticker"] for c in raw_picks}, at)
        raw_picks, raw_watch = scan_candidates(ctxs, btc_ret7)
    excluded = []
    ai_calls, ai_calls_today = 0, None

    # 최근 손절 종목: 제외하지 않고 경고만 붙인다 (판단은 사용자가)
    for c in raw_picks:
        if has_recent_stop(ledger, c["ticker"], at):
            c["risks"] = list(c["risks"]) + [f"최근 {COOLDOWN_HOURS}시간 안에 같은 종목 손절 — 재진입이면 비중 작게"]
    watch = [flatten_watch(c) for c in raw_watch]
    picks = []
    if gate in ("GO", "SELECTIVE"):
        floor = MIN_SCORE[gate]
        ranked = sorted([c for c in raw_picks if c["score"] >= floor], key=lambda c: c["score"], reverse=True)
        for c in raw_picks:
            if c not in ranked:
                watch.append(flatten_watch({**c, "state": "watch", "trigger_text": f"점수 {c['score']} < 기준 {floor} — 관찰만",
                                            "trigger_price": c["plan"]["zone_hi"]}))
        cand = [flatten_pick(c, gate) for c in ranked[:PICK_CAP[gate]]]
        verdicts, ai_state, ai_calls, ai_calls_today = ai_veto_cached(cand, store, at)
        final = []
        for p in cand:
            v = verdicts.get(p["ticker"])
            if v:
                p["ai"] = {"status": v["verdict"], "note": v["note"], "positive": v.get("positive"), "checked_at": v.get("warn_at") or v.get("checked_at"),
                           "recheck": v.get("recheck")}
                # 악재는 제외하지 않는다 — 내용을 보여주고 판단은 사용자가 한다
                if v["verdict"] == "ok":
                    p["ai"]["status"] = "ok"
            elif ai_state == "ok":
                p["ai"]["status"] = "ok"
            final.append(p)
        final.sort(key=lambda p: p["score"], reverse=True)
        picks = apply_ledger_to_picks(final[:PICK_CAP[gate]], ledger, at, gate)
    else:
        for c in raw_picks:
            watch.append(flatten_watch({**c, "state": "watch", "trigger_price": c["plan"]["zone_hi"]},
                                       note="시장 신호등이 매수 금지 — 관찰만"))
        ai_state, ai_calls, ai_calls_today = "skipped", 0, None

    watch.sort(key=lambda w: (-w["score"], abs(w["dist_pct"] or 99)))
    watch = watch[:25]

    wl_rows = []
    for tk in WATCHLIST:
        cx = ctxs.get(tk)
        if cx:
            row = analyze_for_watchlist(cx, rel_strength(cx, btc_ret7))
            row["flag"] = ("추천 중" if any(p["ticker"] == tk for p in picks)
                           else "감시 중" if any(w["ticker"] == tk for w in watch) else "")
            wl_rows.append(row)

    latest = {"version": 2, "generated_at": iso_kst(at), "generated_ts": at, "horizon": "2~5일 스윙",
              "market": market, "picks": picks, "watch": watch, "excluded": excluded, "watchlist": wl_rows,
              "pumps": live_pumps(ctxs),
              "funnel": funnel_stats(ctxs, picks, watch),
              "universe": {"count": len(universe), "scanned": len(ctxs), "failed": failed},
              "ai_status": ai_state, "ai_calls": ai_calls, "ai_calls_today": ai_calls_today, "params": {"min_stop_pct": MIN_STOP_PCT, "max_stop_pct": MAX_STOP_PCT, "t1_r": T1_R,
                                               "t2_r": T2_R, "max_hold_hours": MAX_HOLD_HOURS, "wait_valid_hours": WAIT_VALID_HOURS,
                                               "fee_pct_per_side": FEE_PCT_PER_SIDE}}
    smap = store.read("sector_map.json", {}) or {}
    latest["sectors"] = sector_heat(tickers, smap)
    sector_alert(store, latest["sectors"], at, tickers, ledger, gate)      # 장부 기록이 저장되도록 쓰기 전에 실행
    latest["sector_picks"] = sector_picks(latest["sectors"], tickers, gate)
    up_list = sorted(tk for tk, cx in ctxs.items() if tk not in STABLES and daily_uptrend(cx["d"]))
    latest["uptrend"] = up_list
    d_good, d_weak = scan_div4h(up_list, at, tickers, max_age_bars=2)
    d_fresh = record_div4h(store, d_good, d_weak, ledger, at, gate)
    latest["div4h"] = d_good
    log(f"⚡ 4시간 다이버전스: 거래량 붙음 {len(d_good)} / 안 붙음 {len(d_weak)} (새 신호 {len(d_fresh)})")
    shown = {p["ticker"] for p in picks} | {w["ticker"] for w in watch} | {x["ticker"] for x in excluded} \
        | {r["ticker"] for r in latest["pumps"]} | {r["ticker"] for r in wl_rows} | {e["ticker"] for e in ledger[-600:]}
    shown |= {p["ticker"] for p in d_good + d_weak}
    latest["names"] = {tk: kname(tk) for tk in sorted(shown) if kname(tk)}
    for group in (picks, watch, excluded, latest["pumps"], wl_rows, d_good):
        for row in group:
            row["name"] = kname(row["ticker"])
    ledger = ledger[-600:]
    stats = compute_stats(ledger)
    store.write("latest.json", latest, f"스캔 {latest['generated_at']}")
    store.write("ledger.json", ledger, "장부 갱신")
    store.write("stats.json", stats, "통계 갱신")

    log(f"✅ 추천 {len(picks)}건 / 감시 {len(watch)}건 / 제외 {len(excluded)}건 — {time.time() - t0:.0f}초")
    slack_scan(latest, events, stats)
    slack_div4h(d_fresh, gate, stats)
    return latest


# ==========================================================
# 가격 알림 (data/price_alerts.json — 사람이 정한 가격 조건, 매시간 확인, AI 없음)
# ==========================================================
TF_PATH = {"1h": ("minutes/60", HOUR_MS), "4h": ("minutes/240", 4 * HOUR_MS), "1d": ("days", 24 * HOUR_MS), "1w": ("weeks", 7 * 24 * HOUR_MS)}
TF_LABEL = {"1h": "1시간봉", "4h": "4시간봉", "1d": "일봉", "1w": "주봉"}


def fetch_v1(ticker: str, tf: str, count: int = 60) -> Optional[dict]:
    path, _ = TF_PATH[tf]
    j = http_json(f"https://api.bithumb.com/v1/candles/{path}", params={"market": f"KRW-{ticker}", "count": count}, retries=2)
    if not isinstance(j, list) or not j:
        return None
    rows = []
    for r in reversed(j):
        try:
            t = datetime.fromisoformat(r["candle_date_time_kst"]).replace(tzinfo=KST).timestamp() * 1000
            rows.append((t, float(r["opening_price"]), float(r["high_price"]), float(r["low_price"]),
                         float(r["trade_price"]), float(r.get("candle_acc_trade_price") or 0)))
        except Exception:
            continue
    a = np.array(rows, float)
    return {"t": a[:, 0], "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "v": a[:, 5]}


def check_alert(al: dict, cd: dict, at_ms: float) -> list:
    """마감된 봉 중 아직 확인 안 한 봉에서 조건을 본다. 돌려주는 값: [(kind, 봉 정보)]  kind = hit / weak"""
    _, bar = TF_PATH[al["tf"]]
    since = max(al.get("created_ts", 0), al.get("checked_ts", 0))
    out = []
    for i in range(len(cd["t"])):
        end = cd["t"][i] + bar
        if end > at_ms or end <= since:
            continue
        c, h, l, v = cd["c"][i], cd["h"][i], cd["l"][i], cd["v"][i]
        prev = cd["v"][max(0, i - 20):i]
        vx = float(v / prev.mean()) if len(prev) >= 5 and prev.mean() > 0 else None
        cond, p = al["cond"], al["price"]
        ok = (cond == "close_above" and c > p) or (cond == "close_below" and c < p) or \
             (cond == "high_above" and h >= p) or (cond == "low_below" and l <= p)
        if not ok:
            continue
        info = {"bar_start": iso_kst(cd["t"][i]), "close": float(c), "high": float(h), "low": float(l), "vol_x": vx}
        need = al.get("vol_x")
        if need and (vx is None or vx < need):
            out.append(("weak", info))
            continue
        out.append(("hit", info))
        break
    return out


COND_TEXT = {"close_above": "위에서 마감", "close_below": "아래에서 마감", "high_above": "도달(고가)", "low_below": "도달(저가)"}


def run_price_alerts(store, at_ms: int) -> list:
    cfg = store.read("price_alerts.json", {"alerts": []}) or {"alerts": []}
    msgs, cache = [], {}
    for al in cfg.get("alerts", []):
        if al.get("status") != "active":
            continue
        if al.get("expires_ts") and at_ms > al["expires_ts"]:
            al["status"] = "expired"
            continue
        key = (al["ticker"], al["tf"])
        if key not in cache:
            cache[key] = fetch_v1(al["ticker"], al["tf"], 60)
        cd = cache[key]
        if cd is None:
            continue
        res = check_alert(al, cd, at_ms)
        al["checked_ts"] = int(at_ms)
        al["checked_at"] = iso_kst(at_ms)
        al["last_price"] = float(cd["c"][-1])
        head = f"{label(al['ticker'])} {TF_LABEL.get(al['tf'], al['tf'])} {fmt_krw(al['price'])} {COND_TEXT[al['cond']]}"
        for kind, b in res:
            vx = f" · 거래량 평소의 {b['vol_x']:.1f}배" if b["vol_x"] is not None else ""
            if kind == "hit":
                al.update(status="fired", fired_at=iso_kst(at_ms), fired_bar=b)
                msgs.append(f"🔔 *{head}*\n{b['bar_start'][5:16]} 봉 종가 {fmt_krw(b['close'])}{vx}\n👉 {al.get('action', '')}")
            elif not al.get("weak_sent"):
                al["weak_sent"] = iso_kst(at_ms)
                msgs.append(f"⚠️ *{head} — 거래량 부족*\n{b['bar_start'][5:16]} 봉 종가 {fmt_krw(b['close'])}{vx} (기준 {al['vol_x']}배)\n"
                            f"👉 아직 약한 돌파입니다. 거래량이 붙은 봉이 나오면 다시 알려드립니다.")
    cfg["checked_at"] = iso_kst(at_ms)
    store.write("price_alerts.json", cfg, "가격 알림 확인")
    if msgs:
        slack_post("🔔 가격 알림", [_md(m) for m in msgs])
    log(f"🔔 가격 알림 {sum(a.get('status') == 'active' for a in cfg.get('alerts', []))}개 감시 중 — 이번 알림 {len(msgs)}건")
    return msgs


# ==========================================================
# 매시간 급등 시작 알림 (AI 없음) — 일봉 상승추세 종목 + 감시 목록
# ==========================================================
MOVE_PCT = 5.0       # 마감된 1시간봉 상승률
MOVE_VOL = 4.0       # 거래대금 평소(직전 20봉 평균) 대비
BREAK_VOL = 2.0      # 감시 종목 기준가 돌파 시 거래량 기준
MOVE_COOLDOWN_H = 24


def scan_hourly_moves(store, latest: dict, at_ms: int, tickers: dict = None) -> list:
    watch = {w["ticker"]: w for w in (latest.get("watch") or []) if w.get("trigger_price")}
    tks = sorted(set(latest.get("uptrend") or []) | set(watch))
    sent = store.read("move_alerts.json", {}) or {}
    out = []
    for tk in tks:
        if tk in sent and at_ms - sent[tk].get("ts", 0) < MOVE_COOLDOWN_H * HOUR_MS:
            continue
        if tickers and float((tickers.get(tk) or {}).get("value") or 0) < ALERT_MIN_VALUE:
            continue                                            # 지금 거래대금 5억 미만이면 알리지 않음
        cd = fetch_v1(tk, "1h", 30)
        if cd is None or len(cd["c"]) < 22:
            continue
        done = np.where(cd["t"] + HOUR_MS <= at_ms)[0]
        if len(done) < 22:
            continue
        i = done[-1]
        if at_ms - (cd["t"][i] + HOUR_MS) > 2 * HOUR_MS:      # 오래된 봉은 무시
            continue
        o, c, prev_c = cd["o"][i], cd["c"][i], cd["c"][i - 1]
        base = cd["v"][i - 20:i].mean()
        vx = float(cd["v"][i] / base) if base > 0 else 0.0
        chg = (c / prev_c - 1) * 100
        w = watch.get(tk)
        kind = None
        if w and prev_c <= w["trigger_price"] < c and vx >= BREAK_VOL:
            kind = "break"
        elif chg >= MOVE_PCT and vx >= MOVE_VOL and c > o and tk in (latest.get("uptrend") or []):
            kind = "move"
        if not kind:
            continue
        row = {"ticker": tk, "kind": kind, "bar": iso_kst(cd["t"][i]), "close": float(c), "chg1h": round(chg, 2), "vol_x": round(vx, 1),
               "high": float(cd["h"][i]), "low": float(cd["l"][i]), "trigger": w["trigger_price"] if w else None,
               "setup_label": w["setup_label"] if w else None, "uptrend": tk in (latest.get("uptrend") or [])}
        sent[tk] = {"ts": int(at_ms), "at": iso_kst(at_ms), **row}
        out.append(row)
    sent = {k: v for k, v in sent.items() if at_ms - v.get("ts", 0) < 7 * 24 * HOUR_MS}
    store.write("move_alerts.json", sent, "급등 시작 알림")
    return out


def slack_moves(rows: list, gate: str = "UNKNOWN"):
    if not rows:
        return
    ok, why_not = buy_ok(gate)
    lines = []
    for r in rows:
        stop = r["low"] * 0.97
        if r["kind"] == "break":
            head = f"🚀 *{label(r['ticker'])}* 감시 기준가 {fmt_krw(r['trigger'])} 돌파 ({r['setup_label']})"
        else:
            head = f"🚀 *{label(r['ticker'])}* 1시간 {r['chg1h']:+.1f}% 급등 시작"
        base = (f"{head}\n{r['bar'][5:16]} 봉 종가 {fmt_krw(r['close'])} · 거래량 평소의 {r['vol_x']}배"
                f"{' · 일봉 상승추세' if r['uptrend'] else ''}")
        if ok:
            base += (f"\n👉 들어간다면 작은 비중 · 손절 {fmt_krw(stop)}(이 봉 저가 −3%, 현재가 대비 −{(1 - stop / r['close']) * 100:.0f}%)"
                     f" · 목표 +15~25% · 3일 안에 정리")
        else:
            base += f"\n📌 *지금은 따라 사지 않음* — {why_not} · 참고용"
        lines.append(base)
    note = ("일봉 상승추세 종목만 알립니다. 과거 100일 검증(232건): 위 손절·목표로 승률 41~47%, 이익/손실 비 1.2 — 크게 먹는 몇 번이 수익을 만드는 방식이라 비중은 작게."
            if ok else "시장이 '매수 가능'일 때만 손절·목표를 붙여 드려요. 지금은 돈이 어디로 몰리는지 정보로만 보세요.")
    blocks = [_md("\n\n".join(lines[:15])), _ctx(note)]
    slack_post(f"🚀 급등 시작 {len(rows)}건", blocks)


# ==========================================================
# 모으기 (장기 분할 매수) — 주 1회: 종목별 지지 구간 3개 + 포기선 계산, 구간 도달 알림 자동 등록
# ==========================================================
ACC_BANDS = [(0.02, 0.10, 0.06), (0.07, 0.18, 0.13), (0.14, 0.30, 0.22)]   # (가까운 끝, 먼 끝, 지지 없을 때 기본) — 현재가 대비 하락폭
ACC_WEIGHTS = {"core": [25, 35, 40], "alt": [20, 30, 50]}
ACC_MIN_VALUE = 1e9          # 후보 선별: 24시간 거래대금 10억 이상
ACC_MIN_WEEKS = 104          # 후보 선별: 2년 이상 거래된 종목


def _pivots(l, k):
    return [i for i in range(k, len(l) - k) if l[i] == min(l[i - k:i + k + 1])]


def acc_supports(w: dict, d: dict, price: float) -> list:
    S = []
    wc, wh, wl = w["c"], w["h"], w["l"]
    n = len(wc)
    mid = lambda i, k: (wh[max(0, i - k + 1):i + 1].max() + wl[max(0, i - k + 1):i + 1].min()) / 2
    if n >= 26:
        S.append((mid(n - 1, 26), "주봉 기준선"))
    if n >= 78:
        j = n - 26
        sa, sb = (mid(j, 9) + mid(j, 26)) / 2, mid(j, 52)
        S += [(min(sa, sb), "주봉 구름 하단"), (max(sa, sb), "주봉 구름 상단")]
    for k in (20, 50, 100, 200):
        if n >= k:
            S.append((float(wc[-k:].mean()), f"주봉 {k}선"))
    for i in _pivots(wl[-60:], 2):
        S.append((float(wl[-60:][i]), "주봉 저점"))
    dc, dl = d["c"], d["l"]
    for k in (60, 120, 200):
        if len(dc) >= k:
            S.append((float(dc[-k:].mean()), f"일봉 {k}선"))
    for i in _pivots(dl[-45:], 3):
        S.append((float(dl[-45:][i]), "최근 일봉 저점"))
    return [(v, lab) for v, lab in S if 0 < v < price * 0.985]


def acc_cluster(S: list, tol: float = 0.025) -> list:
    out = []
    for v, lab in sorted(S, key=lambda x: -x[0]):
        if out and out[-1]["lo"] / v - 1 <= tol and out[-1]["hi"] / v - 1 <= tol * 1.6:
            out[-1]["lo"] = min(out[-1]["lo"], v)
            out[-1]["items"].append((v, lab))
        else:
            out.append({"hi": v, "lo": v, "items": [(v, lab)]})
    for c in out:
        c["n"] = len({lab for _, lab in c["items"]})
    return out


def acc_zones(w: dict, d: dict, price: float, role: str = "alt") -> dict:
    C = acc_cluster(acc_supports(w, d, price))
    Z, floor = [], None
    for (near, far, fb), wt in zip(ACC_BANDS, ACC_WEIGHTS.get(role, ACC_WEIGHTS["alt"])):
        cand = [c for c in C if price * (1 - far) <= c["hi"] <= price * (1 - near) and (floor is None or c["hi"] <= floor * 0.96)]
        if cand:
            c = max(cand, key=lambda c: (c["n"], c["hi"]))
            hi, lo = c["hi"], c["lo"]
            why = list(dict.fromkeys(lab for _, lab in sorted(c["items"], key=lambda x: -x[0])))
        else:
            hi = price * (1 - fb) if floor is None else min(price * (1 - fb), floor * 0.95)
            lo, why = hi, ["가격 기준 (뚜렷한 지지 없음)"]
        if hi / lo - 1 < 0.01:
            hi, lo = hi * 1.006, lo * 0.994
        Z.append({"lo": rp(lo), "hi": rp(hi), "why": why, "weight": wt,
                  "hi_pct": round((hi / price - 1) * 100, 1)})
        floor = lo
    below = [c for c in C if c["hi"] < Z[-1]["lo"]]
    inval = below[0]["lo"] * 0.98 if below and below[0]["hi"] >= Z[-1]["lo"] * 0.9 else Z[-1]["lo"] * 0.95
    return {"zones": Z, "inval": rp(inval), "inval_pct": round((inval / price - 1) * 100, 1)}


def acc_structure(w: dict, btc_w: Optional[dict]) -> dict:
    wc, wh, wl = w["c"], w["h"], w["l"]
    n = len(wc)
    out = {"weeks": n, "ath_pct": round((wc[-1] / wh.max() - 1) * 100), "cloud": None, "wma50_up": None, "rs26": None}
    if n >= 78:
        mid = lambda i, k: (wh[i - k + 1:i + 1].max() + wl[i - k + 1:i + 1].min()) / 2
        j = n - 26
        sa, sb = (mid(j, 9) + mid(j, 26)) / 2, mid(j, 52)
        out["cloud"] = "위" if wc[-1] > max(sa, sb) else ("안" if wc[-1] >= min(sa, sb) else "아래")
    if n >= 55:
        out["wma50_up"] = bool(wc[-50:].mean() > wc[-55:-5].mean())
    if n >= 27 and btc_w is not None and len(btc_w["c"]) >= 27:
        out["rs26"] = round(((wc[-1] / wc[-27]) / (btc_w["c"][-1] / btc_w["c"][-27]) - 1) * 100, 1)
    return out


def run_accumulate():
    store = Store()
    at = now_ms()
    KR_NAMES.update(store.read("names.json", {}) or {})
    cfg = store.read("accumulate_cfg.json", {}) or {}
    watch = cfg.get("watch") or ["BTC", "ETH"]
    core = set(cfg.get("core") or ["BTC", "ETH"])
    manual = cfg.get("manual") or {}
    tickers = fetch_tickers_all() or {}
    btc_w = fetch_v1("BTC", "1w", 200)
    # 후보 선별 대상: 거래대금 10억 이상 전 종목
    uni = [tk for tk, v in tickers.items() if float(v.get("value") or 0) >= ACC_MIN_VALUE and tk not in STABLES]
    items, cands = [], []
    for tk in sorted(set(watch) | set(uni)):
        w = btc_w if tk == "BTC" else fetch_v1(tk, "1w", 200)
        if w is None or len(w["c"]) < 30:
            continue
        st = acc_structure(w, btc_w)
        price = float((tickers.get(tk) or {}).get("price") or w["c"][-1])
        if tk in watch:
            d = fetch_v1(tk, "1d", 200)
            if d is None:
                continue
            role = "core" if tk in core else "alt"
            if tk in manual:
                m = manual[tk]
                plan = {"zones": [{"lo": z[0], "hi": z[1], "why": [z[2]] if len(z) > 2 else ["직접 정한 구간"], "weight": z[3] if len(z) > 3 else None,
                                   "hi_pct": round((z[1] / price - 1) * 100, 1)} for z in m["zones"]],
                        "inval": m.get("inval"), "inval_pct": round((m["inval"] / price - 1) * 100, 1) if m.get("inval") else None}
                src = "manual"
            else:
                plan, src = acc_zones(w, d, price, role), "auto"
            items.append({"ticker": tk, "name": kname(tk), "price": price, "role": role, "source": src, **plan, "structure": st,
                          "note": (cfg.get("notes") or {}).get(tk, "")})
        elif st["weeks"] >= ACC_MIN_WEEKS and st["cloud"] in ("위", "안") and (st["wma50_up"] or (st["rs26"] or 0) > 0) and st["ath_pct"] > -85:
            cands.append({"ticker": tk, "name": kname(tk), "price": price, "structure": st,
                          "value24": float((tickers.get(tk) or {}).get("value") or 0)})
    cands.sort(key=lambda c: (c["structure"]["cloud"] != "위", -(c["structure"]["rs26"] or -999)))
    out = {"checked_at": iso_kst(at), "items": items, "candidates": cands[:10],
           "rules": {"bands": ACC_BANDS, "weights": ACC_WEIGHTS, "cand": "2년 이상 거래, 거래대금 10억↑, 주봉 구름 안/위, 주봉 50선 상승 또는 26주간 BTC보다 강함, 역대 고점 대비 -85% 이내"}}
    store.write("accumulate.json", out, "모으기 구간")
    acc_sync_alerts(store, items, at)
    slack_accumulate(out)
    log(f"🧺 모으기: {len(items)}종목 구간 계산, 후보 {len(cands)}개")
    return out


def acc_sync_alerts(store, items: list, at_ms: int):
    """자동 구간 종목은 매주 'ACC-' 알림을 새 구간으로 교체. 직접 정한 종목은 기존 알림을 그대로 둔다."""
    cfg = store.read("price_alerts.json", {"alerts": []}) or {"alerts": []}
    auto = {it["ticker"] for it in items if it["source"] == "auto"}
    keep = [a for a in cfg["alerts"] if not (a["id"].startswith("ACC-") and a.get("status") == "active" and a["ticker"] in auto)]
    exp = at_ms + 8 * 24 * HOUR_MS
    for it in items:
        if it["source"] != "auto":
            continue
        for i, z in enumerate(it["zones"], 1):
            keep.append({"id": f"ACC-{it['ticker']}-{i}", "ticker": it["ticker"], "tf": "1h", "cond": "low_below", "price": z["hi"],
                         "action": f"모으기 {i}구간 도달 ({fmt_krw(z['lo'])}~{fmt_krw(z['hi'])} · {', '.join(z['why'][:3])}). 이 구간 비중 {z['weight']}%.",
                         "status": "active", "created_ts": int(at_ms), "created_at": iso_kst(at_ms), "expires_ts": exp})
        keep.append({"id": f"ACC-{it['ticker']}-inval", "ticker": it["ticker"], "tf": "1d", "cond": "close_below", "price": it["inval"],
                     "action": f"모으기 포기선 이탈 ({fmt_krw(it['inval'])} 아래 일봉 마감). 추가 매수 중단, 비중 재검토.",
                     "status": "active", "created_ts": int(at_ms), "created_at": iso_kst(at_ms), "expires_ts": exp})
    cfg["alerts"] = keep
    store.write("price_alerts.json", cfg, "모으기 알림 갱신")


def krw_short(v) -> str:
    """1억 820만 → '1억820만', 3,144,000 → '314만', 15,400 → '15,400'"""
    if v is None:
        return "-"
    v = float(v)
    if v >= 1e8:
        eok, man = int(v // 1e8), int(round((v % 1e8) / 1e4))
        return f"{eok}억{man:,}만" if man else f"{eok}억"
    if v >= 1e6:
        return f"{v / 1e4:,.0f}만"
    return fmt_krw(v)[:-1]          # 표 안에서는 '원' 생략


def _hesc(t: str) -> str:
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


ACC_GUIDE = ("구간 = 장기로 모을 때 이 가격대에서 나눠 사기 · 거리 = 지금 가격에서 그 구간까지(−면 지금보다 아래) · "
             "비중 = 그 구간에서 살 몫 · 포기선 = 이 아래로 일봉 마감하면 모으기 멈춤")


def acc_state(it: dict) -> str:
    """'broken' 포기선 아래 / 'above' 구간이 전부 지금 가격보다 위 / 'ok'"""
    p, inv = it.get("price"), it.get("inval")
    if inv and p is not None and p < inv:
        return "broken"
    if it.get("zones") and all((z.get("hi_pct") or 0) > 0 for z in it["zones"]):
        return "above"
    return "ok"


def acc_cand_rows(out: dict, n: int = 8) -> list:
    rows = []
    for x in out["candidates"][:n]:
        st = x["structure"]
        if st.get("rs26") is None:
            continue
        rows.append({"name": (kname(x["ticker"]) or x["ticker"]), "ticker": x["ticker"], "price": x["price"], "cloud": st.get("cloud") or "-",
                     "rs26": st["rs26"], "w50": "↑" if st.get("wma50_up") else ("↓" if st.get("wma50_up") is False else "-"),
                     "ath": st.get("ath_pct"), "years": round((st.get("weeks") or 0) / 52, 1)})
    return rows


def tg_accumulate(out: dict) -> list:
    msgs = ["🧺 <b>주간 모으기 구간</b> (매주 월요일, 주봉 마감 기준)\n<i>" + _hesc(ACC_GUIDE) + "</i>"]
    for it in out["items"]:
        st = it["structure"]
        cloud = {"위": "🟢구름 위", "안": "🟡구름 안", "아래": "🔴구름 아래"}.get(st.get("cloud"), "")
        state = acc_state(it)
        head = f"<b>{_hesc(kname(it['ticker']) or it['ticker'])}</b> {krw_short(it['price'])}원 · {cloud}"
        if it.get("note"):
            head += f"\n<i>{_hesc(it['note'])}</i>"
        if state == "broken":
            msgs.append(head + f"\n⛔ <b>포기선 {krw_short(it['inval'])}원이 이미 깨짐</b> ({(it.get('inval_pct') or 0):+.0f}%) → <b>모으기 멈춤</b>. 다시 올라서면 그때 새로 계산해요.")
            continue
        rows = [f"{'':2}{'구간':<17}{'거리':>5} {'비중':>4}"]
        for i, z in enumerate(it["zones"], 1):
            rng = f"{krw_short(z['lo'])}~{krw_short(z['hi'])}"
            rows.append(f"{i:<2}{rng:<17}{z['hi_pct']:>+5.0f}% {(str(z['weight']) + '%') if z.get('weight') is not None else '-':>4}")
        if it.get("inval"):
            rows.append(f"✋ 포기 {krw_short(it['inval']):<12}{(it.get('inval_pct') or 0):>+5.0f}%")
        tail = "\n⚠️ 구간이 전부 지금 가격보다 위예요 (예전에 정한 값). 지금은 해당 없음." if state == "above" else ""
        msgs.append(head + "\n<pre>" + _hesc("\n".join(rows)) + "</pre>" + tail)
    c = acc_cand_rows(out)
    if c:
        rows = [f"{'코인':<7}{'가격':>9} {'구름':<3}{'BTC대비':>7} {'50주':>3} {'고점대비':>6}"]
        rows += [f"{r['name'][:6]:<7}{krw_short(r['price']):>9} {r['cloud']:<3}{r['rs26']:>+6.0f}% {r['w50']:>3} {(r['ath'] if r['ath'] is not None else 0):>+5.0f}%" for r in c]
        msgs.append("🔎 <b>구조가 좋은 코인</b> — 사라는 신호가 아니라 <b>눈여겨볼 후보</b>예요\n"
                    "<i>2년 이상 거래 · 주봉 구름 안이나 위 · 50주선이 오르거나 최근 반년 비트보다 강함</i>\n"
                    "<pre>" + _hesc("\n".join(rows)) + "</pre>"
                    "<i>구름: 위=장기 상승, 안=다지는 중 · BTC대비: 최근 26주 동안 비트보다 몇 % 더 올랐나 · 50주: 50주 평균선 방향 · 고점대비: 역대 최고가에서 얼마나 내려왔나</i>")
    return ["\n\n".join(msgs)] if sum(len(m) for m in msgs) < 3800 else msgs


def slack_accumulate(out: dict):
    lines = []
    for it in out["items"]:
        st = it["structure"]
        tag = "직접" if it["source"] == "manual" else "자동"
        state = acc_state(it)
        head = f"*{label(it['ticker'])}* {fmt_krw(it['price'])} · 주봉 구름 {st.get('cloud') or '-'} [{tag}]"
        if state == "broken":
            lines.append(head + f"\n  ⛔ 포기선 {fmt_krw(it['inval'])}이 이미 깨짐 ({it['inval_pct']:+.0f}%) → *모으기 멈춤*")
            continue
        zs = " / ".join(f"{fmt_krw(z['lo'])}~{fmt_krw(z['hi'])}({z['hi_pct']:+.0f}%, {z.get('weight') or '-'}%)" for z in it["zones"])
        lines.append(head + f"\n  구간 {zs}\n  포기선 {fmt_krw(it['inval'])}" + (f" ({it['inval_pct']:+.0f}%)" if it.get('inval_pct') is not None else "")
                     + ("\n  ⚠️ 구간이 전부 지금 가격보다 위 — 지금은 해당 없음" if state == "above" else ""))
    blocks = [_md("🧺 *주간 모으기 구간* (매주 월요일, 주봉 마감 기준)\n_" + ACC_GUIDE + "_\n" + "\n".join(lines))]
    c = acc_cand_rows(out)
    if c:
        tbl = [f"{'코인':<8}{'가격':>10}  {'구름':<3}{'BTC대비(26주)':>11}  {'50주선':>4}  {'고점대비':>6}"]
        tbl += [f"{r['name'][:7]:<8}{krw_short(r['price']):>10}  {r['cloud']:<3}{r['rs26']:>+10.0f}%  {r['w50']:>4}  {(r['ath'] if r['ath'] is not None else 0):>+6.0f}%" for r in c]
        blocks.append(_md("*🔎 구조가 좋은 코인* — 사라는 신호가 아니라 눈여겨볼 후보\n_2년 이상 거래 · 주봉 구름 안이나 위 · 50주선 상승 또는 최근 반년 비트보다 강함_\n```" + "\n".join(tbl) + "```"))
        blocks.append(_ctx("구름: 위=장기 상승, 안=다지는 중 · BTC대비: 최근 26주 동안 비트보다 몇 % 더 올랐나 · 50주선: 50주 평균선 방향 · 고점대비: 역대 최고가에서 얼마나 내려왔나"))
    blocks.append(_ctx("구간에 닿으면 알림이 갑니다. 지정가는 직접 걸어 두세요."))
    slack_post("🧺 주간 모으기 구간", blocks, tg=tg_accumulate(out))


# ==========================================================
# 보유 종목 감시 (data/positions.json) — 10분마다: 급등(익절 기회)·급락·수익 반납 알림
# ==========================================================
POS_RULES = {"swing": {"spike": 4.0, "drop": 4.0, "trail": 4.0, "trail_min": 5.0},
             "long": {"spike": 4.5, "drop": 5.0, "trail": None, "trail_min": None},
             "exit": {"spike": 2.5, "drop": 3.0, "trail": None, "trail_min": None}}
POS_COOLDOWN_H = 4


def priv_load(store):
    """보유 종목·평단·감시 상태 (공개 파일). 수량·금액은 저장하지 않음."""
    cfg = store.read("positions.json", {}) or {}
    return {"positions": cfg.get("positions", []), "state": store.read("positions_state.json", {}) or {}, "_cfg": cfg}, [], "plain"


def priv_save(store, data, files, mode):
    cfg = data.get("_cfg") or {}
    cfg["positions"] = [{k: v for k, v in p.items() if k != "qty"} for p in data["positions"]]   # 공개 파일엔 수량 금지
    store.write("positions.json", cfg, "보유 종목")
    store.write("positions_state.json", data["state"], "보유 종목 상태")


def run_position_watch(store, at_ms: int) -> list:
    data, files, mode = priv_load(store)
    state = data["state"]
    msgs = []
    for p in data["positions"]:
        tk, avg, style = p["ticker"], float(p["avg"]), p.get("style", "swing")
        rule = POS_RULES.get(style, POS_RULES["swing"])
        cd = fetch_v1(tk, "1h", 8)            # 마지막 봉은 아직 진행 중인 봉 → 실시간에 가까움
        if cd is None or len(cd["c"]) < 4:
            continue
        cur = float(cd["c"][-1])
        lo3, hi3 = float(cd["l"][-3:].min()), float(cd["h"][-3:].max())
        lo2, hi2 = float(cd["l"][-2:].min()), float(cd["h"][-2:].max())
        st = state.setdefault(tk, {})
        st["peak"] = max(float(st.get("peak") or 0), float(cd["h"][-1] if st.get("peak") else cd["h"].max()))
        ret = (cur / avg - 1) * 100
        name = label(tk)
        def ok(kind):
            return at_ms - st.get(kind, 0) >= POS_COOLDOWN_H * HOUR_MS
        tail = []
        if p.get("t1"):
            tail.append(f"목표 {fmt_krw(p['t1'])}까지 {(p['t1'] / cur - 1) * 100:+.1f}%")
        if p.get("stop"):
            tail.append(f"손절 {fmt_krw(p['stop'])}까지 {(p['stop'] / cur - 1) * 100:+.1f}%")
        tail = " · ".join(tail)
        # 손절·목표 도달 (한 번씩만)
        if p.get("stop") and lo2 <= p["stop"] and not st.get("stop_hit"):
            st["stop_hit"] = iso_kst(at_ms)
            msgs.append(f"🛑 *{name}* 손절가 {fmt_krw(p['stop'])} 도달 → 지금 {fmt_krw(cur)} (평단 대비 {ret:+.1f}%)\n👉 손절 주문 체결 확인, 안 됐으면 정리")
        for key, lab, act in (("t1", "1차 목표", "절반 매도, 남은 물량 손절을 본전 위로"), ("t2", "2차 목표", "나머지 매도")):
            if p.get(key) and hi2 >= p[key] and not st.get(f"{key}_hit"):
                st[f"{key}_hit"] = iso_kst(at_ms)
                msgs.append(f"🎯 *{name}* {lab} {fmt_krw(p[key])} 도달 → 지금 {fmt_krw(cur)} (평단 대비 {ret:+.1f}%)\n👉 {act}")
        up = (cur / lo3 - 1) * 100
        dn = (cur / hi3 - 1) * 100
        if up >= rule["spike"] and ok("spike"):
            st["spike"] = int(at_ms)
            hint = {"swing": "단기 급등 — 일부 익절 고려 자리", "long": "장기 보유라 팔 필요는 없음. 일부 챙기려면 지금이 기회",
                    "exit": "정리하려던 종목 — 지금 반등에 매도"}[style]
            msgs.append(f"📈 *{name}* 3시간 새 {up:+.1f}% 급등 → {fmt_krw(cur)} (평단 대비 {ret:+.1f}%)\n👉 {hint}" + (f"\n{tail}" if tail else ""))
        elif dn <= -rule["drop"] and ok("drop"):
            st["drop"] = int(at_ms)
            msgs.append(f"📉 *{name}* 3시간 새 {dn:.1f}% 급락 → {fmt_krw(cur)} (평단 대비 {ret:+.1f}%)" + (f"\n{tail}" if tail else ""))
        if rule["trail"] and (st["peak"] / avg - 1) * 100 >= rule["trail_min"]:
            back = (cur / st["peak"] - 1) * 100
            if back <= -rule["trail"] and ok("trail"):
                st["trail"] = int(at_ms)
                msgs.append(f"↩️ *{name}* 수익 반납 중 — 고점 {fmt_krw(st['peak'])} 대비 {back:.1f}%, 지금 {fmt_krw(cur)} (평단 대비 {ret:+.1f}%)\n👉 손절을 본전 위로 올리거나 일부 익절 검토")
        st["last"] = cur
        st["checked_at"] = iso_kst(at_ms)
    priv_save(store, data, files, mode)
    if msgs:
        slack_post("💼 보유 종목 알림", [_md(m) for m in msgs])
    log(f"💼 보유 종목 {len(data['positions'])}개 확인 — 알림 {len(msgs)}건")
    return msgs


# ==========================================================
# 빗썸 계좌 동기화 (자산조회 전용 키) — 수량·금액은 저장/로그하지 않고 텔레그램으로만
# ==========================================================
ACC_DUST_KRW = 10_000        # 평가금액 1만 원 미만은 무시


def _bithumb_jwt() -> str:
    import hmac, hashlib, uuid
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64(json.dumps({"access_key": BITHUMB_ACCESS_KEY, "nonce": str(uuid.uuid4()), "timestamp": int(time.time() * 1000)},
                          separators=(",", ":")).encode())
    sig = b64(hmac.new(BITHUMB_SECRET_KEY.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def fetch_accounts() -> Optional[list]:
    if not (BITHUMB_ACCESS_KEY and BITHUMB_SECRET_KEY):
        return None
    try:
        r = requests.get("https://api.bithumb.com/v1/accounts", headers={"Authorization": f"Bearer {_bithumb_jwt()}"}, timeout=15)
        if r.status_code != 200:
            log(f"  ⚠️ 빗썸 계좌 조회 실패: HTTP {r.status_code}")      # 응답 본문은 출력하지 않음
            return None
        j = r.json()
        return j if isinstance(j, list) else None
    except Exception as e:
        log(f"  ⚠️ 빗썸 계좌 조회 오류: {type(e).__name__}")
        return None


def sync_positions(store, at_ms: int, tickers: Optional[dict] = None) -> Optional[dict]:
    """계좌의 보유 종목·평단으로 보유 목록을 갱신. 금고가 있으면 수량·현금까지 금고에만, 없으면 공개 파일엔 종목·평단·비중만."""
    acc = fetch_accounts()
    if acc is None:
        return None
    data, files, mode = priv_load(store)
    tickers = tickers or fetch_tickers_all() or {}
    old = {p["ticker"]: p for p in data["positions"]}
    hold, cash = {}, 0.0
    for a in acc:
        cur = str(a.get("currency", "")).upper()
        qty = fnum(a.get("balance"), 0.0) + fnum(a.get("locked"), 0.0)
        if cur == "KRW":
            cash = qty
            continue
        price = fnum((tickers.get(cur) or {}).get("price"), 0.0)
        if qty <= 0 or price * qty < ACC_DUST_KRW:
            continue
        hold[cur] = {"qty": qty, "avg": fnum(a.get("avg_buy_price"), 0.0), "value": price * qty, "price": price}
    total = cash + sum(h["value"] for h in hold.values())
    new_list, added, removed = [], [], [t for t in old if t not in hold]
    for tk, h in sorted(hold.items(), key=lambda x: -x[1]["value"]):
        p = dict(old.get(tk) or {"ticker": tk, "style": "swing"})
        if tk not in old:
            added.append(tk)
        p["avg"] = rp(h["avg"])
        p["weight_pct"] = round(h["value"] / total * 100, 1) if total else None
        new_list.append(p)
    data["positions"] = new_list
    for t in removed:
        data["state"].pop(t, None)
    data["_cfg"]["synced_at"] = iso_kst(at_ms)
    priv_save(store, data, files, mode)
    log(f"🔐 계좌 동기화: 보유 {len(new_list)}종목 (추가 {len(added)} / 정리 {len(removed)})")   # 금액은 로그에 남기지 않음
    if added or removed:
        lines = [f"🆕 새로 산 종목: {label(t)} 평단 {fmt_krw(hold[t]['avg'])} — 단기/장기 알려주시면 알림 기준을 맞춥니다" for t in added]
        lines += [f"✅ 정리 완료: {label(t)}" for t in removed]
        telegram_send("💼 보유 종목 변화\n" + "\n".join(lines))
    return {"hold": hold, "cash": cash, "total": total}


def telegram_portfolio(snap: dict):
    """총자산·수량은 텔레그램 1:1 대화로만."""
    rows = [f"{'종목':<7}{'비중':>6}{'손익':>8}"]
    for tk, h in sorted(snap["hold"].items(), key=lambda x: -x[1]["value"]):
        pl = (h["price"] / h["avg"] - 1) * 100 if h["avg"] else 0
        rows.append(f"{(kname(tk) or tk)[:5]:<7}{h['value'] / snap['total'] * 100:>5.0f}%{pl:>+7.1f}%")
    rows.append(f"{'현금':<7}{snap['cash'] / snap['total'] * 100:>5.0f}%")
    inv = sum(h["avg"] * h["qty"] for h in snap["hold"].values())
    val = sum(h["value"] for h in snap["hold"].values())
    txt = (f"💼 <b>내 계좌</b> (나만 보는 메시지)\n총자산 {krw_short(snap['total'])}원 · 코인 손익 {krw_short(val - inv) if val >= inv else '-' + krw_short(inv - val)}원"
           f" ({(val / inv - 1) * 100 if inv else 0:+.1f}%)\n<pre>" + _hesc("\n".join(rows)) + "</pre>")
    telegram_send(txt, html=True)


def run_portfolio():
    snap = sync_positions(Store(), now_ms())
    if snap is None:
        log("빗썸 키가 없거나 조회 실패")
        raise SystemExit(1)
    telegram_portfolio(snap)


def run_track():
    store = Store()
    at = now_ms()
    ledger = store.read("ledger.json", [])
    if not isinstance(ledger, list):
        ledger = []
    KR_NAMES.update(store.read("names.json", {}) or {})
    if not KR_NAMES:
        fetch_korean_names(store)
    events = track_ledger(ledger, at) if ledger else []
    # 매시간: 일봉 상승추세 종목(하루 3번 스캔에서 저장)의 4시간 다이버전스 확인
    latest = store.read("latest.json", {}) or {}
    up_list = latest.get("uptrend") or []
    fresh = []
    tickers = fetch_tickers_all() or {}
    smap = store.read("sector_map.json", {}) or {}
    if tickers and smap:
        srows = sector_heat(tickers, smap)
        gate_now = (latest.get("market") or {}).get("gate", "UNKNOWN")
        sector_alert(store, srows, at, tickers, ledger, gate_now)
        spicks = sector_picks(srows, tickers, gate_now)
        store.write("sectors_now.json", {"checked_at": iso_kst(at), "sectors": srows, "picks": spicks}, "섹터 온도")
        log(f"🔥 섹터 온도: 뜨거운 섹터 {[r['group'] for r in srows if r['hot']]}")
    if up_list and tickers:
        good, weak = scan_div4h(up_list, at, tickers, max_age_bars=1)
        fresh = record_div4h(store, good, weak, ledger, at, (latest.get("market") or {}).get("gate", "UNKNOWN"))
        log(f"⚡ 4시간 다이버전스 확인 {len(up_list)}종목 — 거래량 붙음 {len(good)} / 안 붙음 {len(weak)} / 새 신호 {len(fresh)}")
    moves = []
    try:
        moves = scan_hourly_moves(store, latest, at, tickers)
        log(f"🚀 급등 시작 확인 — {len(moves)}건")
    except Exception as e:
        log(f"  ⚠️ 급등 확인 실패: {e}")
    try:
        run_price_alerts(store, at)
    except Exception as e:
        log(f"  ⚠️ 가격 알림 실패: {e}")
    try:
        sync_positions(store, at, tickers)
    except Exception as e:
        log(f"  ⚠️ 계좌 동기화 실패: {type(e).__name__}")
    try:
        run_position_watch(store, at)
    except Exception as e:
        log(f"  ⚠️ 보유 종목 감시 실패: {e}")
    try:
        run_breakout(store, at, (latest.get("market") or {}).get("gate", "UNKNOWN"))
    except Exception as e:
        log(f"  ⚠️ 돌파 추천 확인 실패: {type(e).__name__} {e}")
    store.write("ledger.json", ledger, f"장부 갱신 {iso_kst(at)}")
    store.write("stats.json", compute_stats(ledger), "통계 갱신")
    log(f"✅ 장부 갱신 — 이벤트 {len(events)}건")
    slack_div4h(fresh, (latest.get("market") or {}).get("gate", "UNKNOWN"), store.read("stats.json", {}) or {})
    slack_moves(moves, (latest.get("market") or {}).get("gate", "UNKNOWN"))
    real = [x for x in events if not x.startswith(REF_MARK)]
    refs = [x[len(REF_MARK):] for x in events if x.startswith(REF_MARK)]
    for head, items in (("📒 *추천 결과* (매수 신호 아님)", real),
                        ("📎 *참고로 기록한 것* (매수 안 함 알림이었음)", refs)):
        if items:
            body = "\n\n".join(x.replace("<b>", "*").replace("</b>", "*") for x in items)
            slack_post(head.replace("*", ""), [{"type": "section", "text": {"type": "mrkdwn", "text": head + "\n\n" + body}}])


# ==========================================================
# 돌파 추천 (2026-10-27 검증 규칙) — 기존 추천과 별도 장부(brk_ledger.json)
#  신호: 일봉 20일선 돌파 · 볼린저 수축 후 상단 돌파 · 4시간봉이 일봉 20일선 돌파 + 거래대금 3배
#  매매: 계획 금액 절반 진입(손절 -7%) → +3%에 나머지 추가(손절 평단) → +20%에 절반 → 일봉 10일선 아래 마감 시 전량
#  근거: analysis/2026-10-종합-매매규칙.md (3년 1,262건, 평균 +2.2%, 대박 5% 빼도 본전)
# ==========================================================
BRK_CFG_DEFAULT = {
    "swing": ["WLD", "DOGE", "VIRTUAL", "SUI", "ONDO", "ENA", "ADA", "XLM", "PEPE", "KAIA", "SOON", "NEAR",
              "UNI", "INJ", "ICP", "ARB"],
    "large": ["HBAR", "AAVE", "AVAX", "SEI"],
    "small": ["DEEP", "SNT", "FET", "RENDER"],
    "first_stop_pct": 7.0, "add_pct": 3.0, "tp_pct": 20.0, "exit_ma": 10,
    "vol_x": 3.0, "cooldown_h": 72, "max_hold_days": 60, "exit_days": 2,
}
BRK_LABEL = {"brk_4h": "⚡ 4시간 20일선 돌파", "brk_ma20": "일봉 20일선 돌파", "brk_squeeze": "볼린저 수축 돌파"}
BRK_FEE = 2 * FEE_PCT_PER_SIDE   # 왕복 수수료(%)


def brk_cfg(store) -> dict:
    cfg = dict(BRK_CFG_DEFAULT)
    cfg.update(store.read("brk_cfg.json", {}) or {})
    return cfg


def brk_coins(cfg: dict) -> list:
    out = []
    for k in ("swing", "large", "small"):
        out += [t for t in cfg.get(k, []) if t not in out]
    return out


def _sma_last(c, n: int, upto: int) -> Optional[float]:
    """c[upto-n+1 .. upto] 평균 (upto 포함)."""
    if upto + 1 < n:
        return None
    return float(np.mean(c[upto - n + 1:upto + 1]))


def brk_daily_signal(d: dict, k: int) -> Optional[str]:
    """완성된 일봉 k에서 신호. 20일선 돌파 또는 볼린저 수축 후 상단 돌파."""
    c = d["c"]
    if k < 130:
        return None
    ma_k, ma_p = _sma_last(c, 20, k), _sma_last(c, 20, k - 1)
    if c[k - 1] <= ma_p and c[k] > ma_k:
        return "brk_ma20"
    sd = float(np.std(c[k - 19:k + 1]))
    up = ma_k + 2 * sd
    widths = [4 * float(np.std(c[j - 19:j + 1])) / float(np.mean(c[j - 19:j + 1])) for j in range(k - 120, k)]
    if c[k] > up and widths[-1] <= float(np.percentile(widths, 20)):
        return "brk_squeeze"
    return None


def brk_4h_signal(h4: dict, i: int, ma20: float, vol_x: float) -> Optional[float]:
    """완성된 4시간봉 i가 일봉 20일선(어제까지 기준)을 아래→위로 뚫고 거래대금이 평소의 vol_x배 이상이면 배수 반환."""
    if i < 21 or not ma20:
        return None
    c, v = h4["c"], h4["v"]
    base = float(np.median(v[i - 20:i]))
    x = float(v[i] / base) if base > 0 else 0.0
    if c[i - 1] <= ma20 < c[i] and x >= vol_x:
        return round(x, 1)
    return None


def brk_new_entry(tk: str, setup: str, price: float, at_ms: int, gate: str, cfg: dict, ma10: Optional[float],
                  vol_x: Optional[float] = None) -> dict:
    tier = "small" if tk in cfg.get("small", []) else ("large" if tk in cfg.get("large", []) else "swing")
    return {
        "id": f"{tk}-{setup}-{datetime.fromtimestamp(at_ms / 1000, KST).strftime('%Y%m%d%H%M')}",
        "kind": "brk", "ticker": tk, "setup": setup, "tier": tier, "gate": gate, "vol_x": vol_x,
        "issued_ts": int(at_ms), "issued_at": iso_kst(at_ms),
        "entry": rp(price), "add_px": rp(price * (1 + cfg["add_pct"] / 100)),
        "stop0": rp(price * (1 - cfg["first_stop_pct"] / 100)), "tp_px": rp(price * (1 + cfg["tp_pct"] / 100)),
        "ma10_at_issue": rp(ma10) if ma10 else None,
        "status": "open", "lots": [[0.5, price]], "added": False, "half": False, "realized": 0.0,
        "stop": price * (1 - cfg["first_stop_pct"] / 100), "pending_stop": None,
        "cursor_ts": int((at_ms // HOUR_MS + 1) * HOUR_MS), "last_price": price,
        "exit_ts": None, "exit_price": None, "exit_reason": None, "ret_pct": None, "events": [],
    }


def _brk_close(e: dict, ts: float, px: float, reason: str):
    e["realized"] += sum(w * ((px / p - 1) * 100 - BRK_FEE) for w, p in e["lots"])
    e["lots"] = []
    e.update(status="closed", exit_ts=int(ts), exit_price=rp(px), exit_reason=reason, ret_pct=round(e["realized"], 2))


def brk_replay(e: dict, h1: dict, daily_close: dict, cfg: dict, at_ms: float) -> list:
    """완성된 1시간봉으로 '샀다면' 재생. daily_close: {'YYYY-MM-DD': 종가} (완성된 일봉). 이벤트(문자열) 목록."""
    ev = []
    if e["status"] != "open":
        return ev
    days = sorted(daily_close)
    for i in range(len(h1["t"])):
        t = float(h1["t"][i])
        if t < e["cursor_ts"]:
            continue
        if t + HOUR_MS > at_ms:
            break
        o, h, l, c = (float(h1[k][i]) for k in ("o", "h", "l", "c"))
        e["cursor_ts"] = int(t + HOUR_MS)
        e["last_price"] = c
        if e.get("pending_stop"):
            e["stop"] = max(e["stop"], e["pending_stop"])
            e["pending_stop"] = None
        if l <= e["stop"]:
            px = min(e["stop"], o)
            _brk_close(e, t + HOUR_MS, px, "stop" if not e["added"] else "avg_stop")
            return ev
        if not e["added"] and h >= e["add_px"]:
            e["lots"].append([0.5, e["add_px"]])
            e["added"], e["add_ts"] = True, int(t)
            e["pending_stop"] = (e["entry"] + e["add_px"]) / 2          # 다음 봉부터 평단 손절
        if e["added"] and not e["half"] and h >= e["tp_px"]:
            e["realized"] += sum(w * 0.5 * ((e["tp_px"] / p - 1) * 100 - BRK_FEE) for w, p in e["lots"])
            e["lots"] = [[w * 0.5, p] for w, p in e["lots"]]
            e["half"], e["half_ts"] = True, int(t)
        # 하루 마지막 1시간봉(23시) → 일봉 종가로 10일선 확인
        d = datetime.fromtimestamp(t / 1000, KST)
        if d.hour == 23:
            day = d.strftime("%Y-%m-%d")
            if day in daily_close:
                idx = days.index(day)
                if idx + 1 >= cfg["exit_ma"]:
                    ma = float(np.mean([daily_close[x] for x in days[idx + 1 - cfg["exit_ma"]:idx + 1]]))
                    e["ma10_last"] = rp(ma)
                    if e.get("below_day") != day:
                        e["below_day"] = day
                        e["below_n"] = e.get("below_n", 0) + 1 if daily_close[day] < ma else 0
                    if e["below_n"] >= cfg.get("exit_days", 2):
                        _brk_close(e, t + HOUR_MS, daily_close[day], "ma_exit")
                        return ev
        if (t - e["issued_ts"]) / DAY_MS >= cfg["max_hold_days"]:
            _brk_close(e, t + HOUR_MS, c, "time")
            return ev
    return ev


def brk_outcome(e: dict) -> str:
    """결과를 쉬운 말로: win / even / loss."""
    r = e.get("ret_pct") or 0
    return "win" if r > 0.5 else ("even" if r > -0.5 else "loss")


def brk_result_text(e: dict) -> str:
    """종료된 돌파 추천 결과 — 무슨 일이 있었는지 한 줄씩 쉬운 말로."""
    r = e.get("ret_pct") or 0
    oc = brk_outcome(e)
    icon = {"win": "📗", "even": "⚖️", "loss": "📕"}[oc]
    head = {"win": "수익", "even": "본전 정리", "loss": "손절"}[oc]
    day = (e.get("issued_at") or "")[5:10].replace("-", "/")
    avg = (e["entry"] + e["add_px"]) / 2 if e.get("added") else e["entry"]
    lines = [f"{icon} <b>{label(e['ticker'])} — {head} {r:+.1f}%</b>",
             f"   {day} {BRK_LABEL.get(e['setup'], e['setup'])} 때 {fmt_krw(e['entry'])}에 절반 샀다면"]
    if e.get("added"):
        lines.append(f"   → +3%({fmt_krw(e['add_px'])}) 올라서 나머지 절반 추가 (평단 {fmt_krw(avg)})")
    if e.get("half"):
        lines.append(f"   → +20%({fmt_krw(e['tp_px'])})에서 절반 익절")
    why = e.get("exit_reason")
    if why == "avg_stop":
        lines.append(f"   → 다시 평단({fmt_krw(e['exit_price'])})까지 내려와서 손해 없이 정리"
                     + (" — 수수료만 빠짐" if oc == "even" else ""))
    elif why == "stop":
        lines.append(f"   → 오르지 못하고 손절선(-7%, {fmt_krw(e['exit_price'])}) 닿아서 정리 — 절반만 샀으니 손실은 약 -3.5%")
    elif why == "ma_exit":
        lines.append(f"   → 일봉이 10일선 아래로 이틀 마감해서 {fmt_krw(e['exit_price'])}에 정리")
    elif why == "time":
        lines.append(f"   → 보유 기간이 끝나서 {fmt_krw(e['exit_price'])}에 정리")
    return "\n".join(lines)


def brk_month_line(ledger: list, at_ms: float) -> str:
    """이번 달 끝난 추천(실제 알림 간 것) 성적 한 줄."""
    ym = datetime.fromtimestamp(at_ms / 1000, KST).strftime("%Y-%m")
    rows = [e for e in ledger if e["status"] == "closed" and e.get("gate") != "STOP" and e.get("ret_pct") is not None
            and datetime.fromtimestamp(e["exit_ts"] / 1000, KST).strftime("%Y-%m") == ym]
    if not rows:
        return ""
    c = {"win": 0, "even": 0, "loss": 0}
    for e in rows:
        c[brk_outcome(e)] += 1
    tot = sum(e["ret_pct"] for e in rows)
    return (f"📊 이번 달 {len(rows)}건: 수익 {c['win']} · 본전 {c['even']} · 손절 {c['loss']}"
            f" → 합계 {tot:+.1f}% (추천 하나에 100만 원씩이면 {tot * 1e4:+,.0f}원)")


def brk_stats(ledger: list) -> dict:
    def agg(rows):
        cl = [e["ret_pct"] for e in rows if e["status"] == "closed" and e.get("ret_pct") is not None]
        return {"n": len(rows), "n_closed": len(cl), "n_open": sum(1 for e in rows if e["status"] == "open"),
                "win_rate": round(sum(1 for x in cl if x > 0) / len(cl) * 100, 1) if cl else None,
                "avg_pct": round(float(np.mean(cl)), 2) if cl else None,
                "median_pct": round(float(np.median(cl)), 2) if cl else None,
                "sum_pct": round(float(np.sum(cl)), 2) if cl else 0.0}
    live = [e for e in ledger if e.get("gate") != "STOP"]
    return {"generated_at": iso_kst(now_ms()), "overall": agg(live),
            "by_setup": {s: agg([e for e in live if e["setup"] == s]) for s in BRK_LABEL},
            "stop_gate_reference": agg([e for e in ledger if e.get("gate") == "STOP"])}


def brk_alert_text(e: dict, gate: str, cfg: dict) -> str:
    gl = {"GO": "🟢 매수 가능", "SELECTIVE": "🟢 매수 가능 (선별)"}.get(gate, gate)
    sig = BRK_LABEL.get(e["setup"], e["setup"]) + (f" · 거래대금 {e['vol_x']}배" if e.get("vol_x") else "")
    rows = [
        f"1차 매수  {fmt_krw(e['entry'])}  계획 금액의 절반",
        f"2차 매수  {fmt_krw(e['add_px'])} (+{cfg['add_pct']:.0f}%)  나머지 절반",
        f"손절      {fmt_krw(e['stop0'])} (-{cfg['first_stop_pct']:.0f}%)",
        "          → 2차 매수 후엔 평단",
        f"1차 매도  {fmt_krw(e['tp_px'])} (+{cfg['tp_pct']:.0f}%) 절반",
        f"2차 매도  일봉 {cfg['exit_ma']}일선 아래 {cfg.get('exit_days', 2)}일 연속 마감" + (f" (지금 {fmt_krw(e['ma10_at_issue'])})" if e.get("ma10_at_issue") else ""),
    ]
    note = "💡 금액은 계좌 비서가 계좌 크기에 맞춰 따로 알려 드려요."
    if e["tier"] == "small":
        note = "⚠️ 거래대금이 작은 코인 — 계획 금액의 1/4만, <b>지정가로만</b>.\n" + note
    return (f"🆕 <b>돌파 추천 · {kname(e['ticker'])} {e['ticker']}</b>\n{sig}\n{gl}\n\n<pre>" + "\n".join(rows) + "</pre>\n" + note)


def run_breakout(store, at_ms: int, gate: str) -> list:
    """돌파 신호 확인 + 장부 재생. 새 알림 메시지(HTML) 목록과 종료 결과 이벤트를 store에 반영."""
    cfg = brk_cfg(store)
    ledger = store.read("brk_ledger.json", []) or []
    state = store.read("brk_state.json", {}) or {}
    fresh, results = [], []
    coins = brk_coins(cfg)
    active = {e["ticker"] for e in ledger if e["status"] == "open"}
    recent = {e["ticker"] for e in ledger if at_ms - e["issued_ts"] < cfg["cooldown_h"] * HOUR_MS}
    daily = {}
    for tk in coins:
        d = fetch_v1(tk, "1d", 160)
        if d is None or len(d["c"]) < 140:
            continue
        done = slice_completed(d, DAY_MS, at_ms)       # 완성된 일봉만
        daily[tk] = done
        if len(done["c"]) < 140:
            continue
        k = len(done["c"]) - 1
        last_day = datetime.fromtimestamp(float(done["t"][k]) / 1000, KST).strftime("%Y-%m-%d")
        st = state.setdefault(tk, {})
        ma20 = _sma_last(done["c"], 20, k)
        ma10 = _sma_last(done["c"], cfg["exit_ma"], k)
        sig, vx = None, None
        # 4시간봉: 마지막 완성 봉만 (이미 본 봉은 건너뜀)
        h4 = fetch_v1(tk, "4h", 40)
        if h4 is not None and ma20:
            h4 = slice_completed(h4, 4 * HOUR_MS, at_ms)
            j = len(h4["c"]) - 1
            if j >= 21 and h4["t"][j] > st.get("last_4h", 0):
                st["last_4h"] = float(h4["t"][j])
                vx = brk_4h_signal(h4, j, ma20, cfg["vol_x"])
                if vx:
                    sig = "brk_4h"
        if not sig and st.get("last_day") != last_day:
            st["last_day"] = last_day
            sig = brk_daily_signal(done, k)
            vx = None
        if not sig or tk in active or tk in recent:
            continue
        cur = fetch_v1(tk, "1h", 2)
        price = float(cur["c"][-1]) if cur is not None else float(done["c"][k])
        e = brk_new_entry(tk, sig, price, at_ms, gate, cfg, ma10, vx)
        ledger.append(e)
        recent.add(tk)
        if gate != "STOP":
            fresh.append(e)
        log(f"🆕 돌파 신호 {tk} {sig} {fmt_krw(price)} (시장 {gate}{' — 기록만' if gate == 'STOP' else ''})")
    # 장부 재생
    for e in [x for x in ledger if x["status"] == "open"]:
        h1 = fetch_v1(e["ticker"], "1h", 200)
        dd = daily.get(e["ticker"])
        if dd is None:
            raw = fetch_v1(e["ticker"], "1d", 40)
            dd = slice_completed(raw, DAY_MS, at_ms) if raw is not None else None
        if h1 is None or dd is None:
            continue
        dc = {datetime.fromtimestamp(float(t) / 1000, KST).strftime("%Y-%m-%d"): float(c) for t, c in zip(dd["t"], dd["c"])}
        brk_replay(e, h1, dc, cfg, at_ms)
        if e["status"] == "closed" and e.get("gate") != "STOP":
            results.append(brk_result_text(e))
    store.write("brk_ledger.json", ledger, f"돌파 장부 {iso_kst(at_ms)}")
    store.write("brk_state.json", state, "돌파 상태")
    store.write("brk_stats.json", brk_stats(ledger), "돌파 통계")
    for e in fresh:
        telegram_send(brk_alert_text(e, gate, cfg), html=True)
        if SLACK_BOT_TOKEN:
            slack_post(f"🆕 돌파 추천 {label(e['ticker'])}", [_md(brk_alert_text(e, gate, cfg).replace("<b>", "*").replace("</b>", "*").replace("<pre>", "```").replace("</pre>", "```"))], tg=False)
    if results:
        body = "\n\n".join(results)
        ml = brk_month_line(ledger, at_ms)
        if ml:
            body += "\n\n" + ml
        telegram_send("📒 <b>돌파 추천 결과</b> (매수 신호 아님 — 알림대로 샀다면 어땠는지)\n※ % 는 계획 금액(1차+2차 전부) 대비\n\n" + body, html=True)
        if SLACK_BOT_TOKEN:
            slack_post("📒 돌파 추천 결과", [_md(body.replace("<b>", "*").replace("</b>", "*"))], tg=False)
    return fresh


# ==========================================================
# 10. 슬랙
# ==========================================================
def _tg_inline(t: str) -> str:
    """슬랙 mrkdwn 한 덩어리 → 텔레그램 HTML."""
    links = []
    def keep(m):
        links.append((m.group(1), m.group(2)))
        return f"\x00{len(links) - 1}\x00"
    t = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", keep, t)
    t = re.sub(r"<(https?://[^>]+)>", lambda m: keep(type("M", (), {"group": lambda s, i: m.group(1)})()), t)
    t = t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    t = re.sub(r"```\n?(.+?)```", r"<pre>\1</pre>", t, flags=re.S)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    t = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<b>\1</b>", t)
    t = re.sub(r"(?<![\w_])_([^_\n]+)_(?![\w_])", r"<i>\1</i>", t)
    def link(m):
        url, label = links[int(m.group(1))]
        label = label.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return f'<a href="{url.replace(chr(34), "%22")}">{label}</a>'
    return re.sub(r"\x00(\d+)\x00", link, t)


def _tg_drop_thread(t: str) -> str:
    """텔레그램엔 슬랙 스레드가 안 가므로 '스레드' 안내는 뺀다."""
    t = re.sub(r"\s*_?\(자세히는 스레드\)_?", "", t)
    return " · ".join(x for x in t.split(" · ") if "스레드" not in x)


def _blocks_text(text: str, blocks: list) -> str:
    """슬랙 블록 → 보기 좋게 줄 나눈 텔레그램 HTML."""
    out = []                                  # 문단 목록 (빈 줄로 구분)
    for b in blocks or []:
        typ = b.get("type")
        if typ == "header":
            out.append("<b>" + _tg_inline((b.get("text") or {}).get("text", "")) + "</b>")
        elif typ == "section":
            parts = []
            t = (b.get("text") or {}).get("text")
            if t:
                parts.append(_tg_inline(_tg_drop_thread(t)))
            for f in b.get("fields") or []:
                ft = (f.get("text") or "").strip()
                if ft:
                    head, _, val = ft.partition("\n")
                    parts.append(f"▪️ {_tg_inline(head)}: {_tg_inline(val.strip())}" if val else "▪️ " + _tg_inline(head))
            if parts:
                # 필드만 있는 블록은 앞 문단에 붙인다
                if not t and out:
                    out[-1] += "\n" + "\n".join(parts)
                else:
                    out.append("\n".join(parts))
        elif typ == "context":
            for e in b.get("elements", []):
                et = _tg_drop_thread(e.get("text") or "")
                if not et:
                    continue
                lines = []
                for ln in et.split("\n"):
                    pieces = [x.strip() for x in ln.split(" · ") if x.strip()]
                    if ln.startswith("🚦"):          # 신호등 체크는 항목마다 한 줄
                        lines.append("🚦 시장 체크")
                        lines += ["  " + x.replace("🚦 ", "") for x in pieces]
                    elif len(pieces) >= 4:          # 날짜 · 기간 · 비중 · 설명 → 앞 세 개 한 줄, 나머지는 줄마다
                        lines += [" · ".join(pieces[:3])] + pieces[3:]
                    else:
                        lines += pieces
                out.append("\n".join("<i>" + _tg_inline(x) + "</i>" if not x.startswith("<http") else _tg_inline(x) for x in lines))
        elif typ == "divider":
            out.append("──────────")
    if not out:
        return _tg_inline(text)
    res, prev_div = [], False
    for p in out:                              # 구분선 중복·끝 구분선 정리
        is_div = p == "──────────"
        if is_div and (prev_div or not res):
            continue
        res.append(p)
        prev_div = is_div
    while res and res[-1] == "──────────":
        res.pop()
    return "\n\n".join(res)


def telegram_chat_id(register: bool = False) -> str:
    """보낼 대화방: 시크릿(TELEGRAM_CHAT_ID) → 저장된 등록값 순서.
    새 대화방 등록은 'python bot.py ping' 으로 직접 실행할 때만 한다 (평소 실행에서 남이 등록되는 일 방지)."""
    global TELEGRAM_CHAT_ID
    if TELEGRAM_CHAT_ID or not TELEGRAM_BOT_TOKEN:
        return TELEGRAM_CHAT_ID
    store = Store()
    saved = (store.read("telegram.json", {}) or {}).get("chat_id")
    if saved:
        TELEGRAM_CHAT_ID = str(saved)
        return TELEGRAM_CHAT_ID
    if not register:
        log("  ⚠️ 텔레그램 대화방이 등록돼 있지 않음 — ping 워크플로로 등록하세요")
        return ""
    try:
        j = requests.get(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates", timeout=15).json()
        for u in reversed(j.get("result", [])):
            m = u.get("message") or {}
            if m.get("chat", {}).get("type") == "private" and (m.get("text") or "").startswith("/start"):
                TELEGRAM_CHAT_ID = str(m["chat"]["id"])
                store.write("telegram.json", {"chat_id": TELEGRAM_CHAT_ID, "found_at": iso_kst(now_ms())}, "텔레그램 채팅방")
                log("  📨 텔레그램 채팅방 등록")
                break
    except Exception as e:
        log(f"  ⚠️ 텔레그램 채팅방 확인 실패: {type(e).__name__}")
    return TELEGRAM_CHAT_ID


def telegram_send(text: str, html: bool = False) -> bool:
    if not TELEGRAM_BOT_TOKEN or not telegram_chat_id():
        return False
    chunks, cur = [], ""
    for para in text.split("\n\n"):                    # 텔레그램 한 메시지 4096자 제한 → 문단 단위로 나눔
        if cur and len(cur) + len(para) + 2 > 3900:
            chunks.append(cur)
            cur = ""
        cur = (cur + "\n\n" + para) if cur else para
    if cur:
        chunks.append(cur)
    ok = True
    for c in chunks:
        body = {"chat_id": TELEGRAM_CHAT_ID, "text": c[:4000], "disable_web_page_preview": True}
        if html:
            body["parse_mode"] = "HTML"
        try:
            r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", json=body, timeout=15)
            if not r.json().get("ok") and html:      # 서식 오류면 태그 빼고 다시
                body.pop("parse_mode")
                body["text"] = re.sub(r"<[^>]+>", "", c).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")[:4000]
                r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", json=body, timeout=15)
            if not r.json().get("ok"):
                log(f"  ⚠️ 텔레그램 오류: {r.text[:120]}")
                ok = False
        except Exception as e:
            log(f"  ⚠️ 텔레그램 전송 실패: {e}")
            ok = False
    return ok


def slack_post(text: str, blocks: list, thread_ts: Optional[str] = None, tg: bool = True) -> Optional[str]:
    """메시지를 보내고 ts(스레드 댓글용)를 돌려준다. 실패하면 None.
    텔레그램이 설정돼 있으면 본문(스레드 댓글 제외)을 텔레그램으로도 보낸다."""
    if tg and not thread_ts:
        telegram_send(_blocks_text(text, blocks), html=True)
    if not (SLACK_BOT_TOKEN and SLACK_CHANNEL_ID):
        return None
    body = {"channel": SLACK_CHANNEL_ID, "text": text, "blocks": blocks[:50], "unfurl_links": False}
    if thread_ts:
        body["thread_ts"] = thread_ts
    try:
        r = requests.post("https://slack.com/api/chat.postMessage",
                          headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}"}, json=body, timeout=15)
        j = r.json()
        if not j.get("ok"):
            log(f"  ⚠️ 슬랙 오류: {j.get('error')}")
            return None
        return j.get("ts")
    except Exception as e:
        log(f"  ⚠️ 슬랙 전송 실패: {e}")
        return None


def _md(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}


def _ctx(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text[:2900]}]}


def _short(text: str, n: int = 70) -> str:
    """첫 문장만, 최대 n자."""
    t = re.split(r"(?<=[.!?다])\s", (text or "").strip())[0]
    return t if len(t) <= n else t[:n - 1] + "…"


def _pick_blocks(p: dict) -> list:
    """종목 하나 = 제목 줄 + 가격 4칸 + 근거 한 줄."""
    nm = kname(p["ticker"])
    title = f"*{nm}* `{p['ticker']}`" if nm else f"*{p['ticker']}*"
    if p["state"] == "now":
        action = f"현재 *{fmt_krw(p['price'])}*  ({p['chg24']:+.1f}%)"
    else:
        gap = (p["price"] / p["zone_hi"] - 1) * 100
        action = f"현재 *{fmt_krw(p['price'])}*  →  *{fmt_krw(p['zone_hi'])} 이하로 오면 매수* (-{gap:.1f}%)"
    ai = p.get("ai") or {}
    flag = {"block": "  ⛔ 심각한 악재", "caution": "  ⚠️ 악재 주의"}.get(ai.get("status"), "")
    blocks = [
        _md(f"{title}  ·  {p['setup_label']}{flag}\n{action}"),
        {"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*매수 구간*\n{fmt_krw(p['zone_lo'])} ~ {fmt_krw(p['zone_hi'])}"},
            {"type": "mrkdwn", "text": f"*손절*\n{fmt_krw(p['stop'])}  (-{p['stop_pct']:.1f}%)"},
            {"type": "mrkdwn", "text": f"*1차 목표* (절반 매도)\n{fmt_krw(p['t1'])}  (+{p['t1_pct']:.1f}%)"},
            {"type": "mrkdwn", "text": f"*2차 목표*\n{fmt_krw(p['t2'])}  (+{p['t2_pct']:.1f}%)"},
        ]},
    ]
    why = p["reasons"][1] if len(p["reasons"]) > 1 else p["reasons"][0]
    line = f"📈 {why}"
    if flag:
        line += f"\n{flag.strip()}: {_short(ai.get('note'), 55)}  _(자세히는 스레드)_"
    blocks.append(_ctx(line))
    return blocks


def split_picks(latest: dict, stats: dict = None) -> tuple:
    """(매수 후보, [(참고용, 이유)]) — 신호등·최근 실제 성적 기준."""
    gate = (latest.get("market") or {}).get("gate", "UNKNOWN")
    buy, ref = [], []
    for p in latest.get("picks") or []:
        if p.get("value24") is not None and float(p["value24"]) < ALERT_MIN_VALUE:
            continue                                            # 거래대금 5억 미만은 알림에서 뺌 (장부엔 기록)
        ok, why = buy_ok(gate, p.get("setup"), stats)
        (buy.append(p) if ok else ref.append((p, why)))
    return buy, ref


def telegram_scan_text(latest: dict, events: list, stats: dict = None) -> str:
    """텔레그램 전용 스캔 요약: 핵심은 위에, 상세는 접힘 박스로."""
    e = lambda x: str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    m = latest["market"]
    icon = {"GO": "🟢", "SELECTIVE": "🟡", "STOP": "🔴"}.get(m["gate"], "⚪")
    when = latest["generated_at"][5:16].replace("T", " ").replace("-", "/")
    picks, refs = split_picks(latest, stats)
    out = [f"{icon} <b>{e(m['label'])}</b>  ·  📎 기존 방식 추천 {len(picks)}개" + (f" · 참고 {len(refs)}개" if refs else "") + "\n"
           f"<i>{when} · 2~5일 스윙 · 권장 비중 ×{m['size_mult']:g}</i>\n"
           "<i>📎 기존 방식(눌림목 등)은 실전 성적이 낮아 참고용이에요. 🆕 돌파 추천은 따로 와요.</i>"]
    if m.get("headline"):
        out.append(f"<blockquote>{e(m['headline'])}</blockquote>")
    if not picks:
        out.append("지금은 사라고 할 종목이 없습니다.\n억지로 사지 않는 것도 전략입니다.")
    if refs:
        out.append("📌 <b>참고용 — 지금은 매수 안 함</b>\n" + "\n".join(
            f"• {e(label(p['ticker']))} · {e(p['setup_label'])} · {fmt_krw(p['price'])} — {e(why)}" for p, why in refs))
    for head, group in (("✅ <b>지금 매수 구간</b>", [p for p in picks if p["state"] == "now"]),
                        ("⏳ <b>지정가 대기</b>", [p for p in picks if p["state"] != "now"])):
        if not group:
            continue
        out.append(f"{head} ({len(group)})")
        for p in group:
            ai = p.get("ai") or {}
            flag = {"block": " ⛔ 심각한 악재", "caution": " ⚠️ 악재 주의"}.get(ai.get("status"), "")
            if p["state"] == "now":
                act = f"현재 <b>{fmt_krw(p['price'])}</b> → 지금 매수 가능"
            else:
                gap = (p["price"] / p["zone_hi"] - 1) * 100
                act = f"현재 {fmt_krw(p['price'])} → <b>{fmt_krw(p['zone_hi'])} 이하에서 매수</b> (-{gap:.1f}%)"
            why = p["reasons"][1] if len(p["reasons"]) > 1 else p["reasons"][0]
            card = (f"<b>{e(label(p['ticker']))}</b> · {e(p['setup_label'])}{flag}\n{act}\n"
                    f"<code>매수  {fmt_krw(p['zone_lo'])} ~ {fmt_krw(p['zone_hi'])}</code>\n"
                    f"<code>손절  {fmt_krw(p['stop'])}  -{p['stop_pct']:.1f}%</code>\n"
                    f"<code>1차   {fmt_krw(p['t1'])}  +{p['t1_pct']:.1f}%  절반 매도</code>\n"
                    f"<code>2차   {fmt_krw(p['t2'])}  +{p['t2_pct']:.1f}%</code>\n"
                    f"📈 {e(why)}")
            if flag and ai.get("note"):
                card += f"\n{flag.strip()}: {e(_short(ai['note'], 80))}"
            out.append(card)

    # ── 상세 (접힘) ──
    checks = m.get("checks") or []
    if checks:
        okn = sum(1 for k in checks if k["ok"])
        out.append(f"🚦 <b>시장 체크</b>  {okn}/{len(checks)} 통과\n<blockquote expandable>"
                   + "\n".join(("✅ " if k["ok"] else "⚠️ ") + e(k["text"]) for k in checks) + "</blockquote>")
    watch = (latest.get("watch") or [])[:8]
    if watch:
        rows = []
        for w in watch:
            d = f" ({w['dist_pct']:+.1f}%)" if w.get("dist_pct") is not None else ""
            rows.append(f"• <b>{e(label(w['ticker']))}</b> · {e(w['setup_label'])} · 기준가 {fmt_krw(w['trigger_price'])}{d}")
        out.append(f"👀 <b>감시 후보</b>  {len(watch)}개 · 조건 맞으면 추천으로\n<blockquote expandable>" + "\n".join(rows) + "</blockquote>")
    ai_rows = []
    for p in latest.get("picks") or []:
        ai = p.get("ai") or {}
        if ai.get("status") in ("block", "caution") and ai.get("note"):
            ai_rows.append(f"<b>{e(label(p['ticker']))}</b> — {e(ai['note'])}")
        if ai.get("positive"):
            ai_rows.append(f"<b>{e(label(p['ticker']))}</b> 💡 {e(ai['positive'])}")
    if ai_rows:
        out.append("🤖 <b>AI 뉴스 확인</b>  원문 확인 필요\n<blockquote expandable>" + "\n\n".join(ai_rows) + "</blockquote>")
    pumps = (latest.get("pumps") or [])[:6]
    if pumps:
        out.append("🚀 <b>최근 7일 급등</b>  관찰용 · 매수 신호 아님\n<blockquote expandable>" + "\n".join(
            f"• <b>{e(label(x['ticker']))}</b> +{x['pump_pct']:.0f}% → 고점 대비 {x['from_peak_pct']:+.0f}%" for x in pumps) + "</blockquote>")
    if events:
        out.append("📣 <b>지난 추천 진행</b>\n<blockquote expandable>" + "\n".join("• " + e(x) for x in events[:10]) + "</blockquote>")
    f = latest.get("funnel")
    tail = []
    if f:
        tail.append(f"🔎 스캔 {f['scanned']} → 상승추세 {f['uptrend']} → 눌림 {f['uptrend_pulled_back']} → 매수 조건 {f['picks']}")
    tail.append(f'📊 <a href="{DASHBOARD_URL}">대시보드에서 실시간 가격 보기</a>')
    tail.append("<i>투자 판단과 책임은 본인에게 있습니다</i>")
    out.append("\n".join(tail))
    return "\n\n".join(out)


def slack_scan(latest: dict, events: list, stats: dict = None):
    m = latest["market"]
    icon = {"GO": "🟢", "SELECTIVE": "🟡", "STOP": "🔴"}.get(m["gate"], "⚪")
    when = latest["generated_at"][5:16].replace("T", " ").replace("-", "/")
    picks, refs = split_picks(latest, stats)
    now = [p for p in picks if p["state"] == "now"]
    wait = [p for p in picks if p["state"] != "now"]

    # ── 본문: 신호등 + 추천만 ──
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{icon} {m['label']} · 📎 기존 방식 추천 {len(picks)}개", "emoji": True}},
        _ctx(f"{when} · 2~5일 스윙 · 권장 비중 ×{m['size_mult']:g} · {m['headline']}"),
    ]
    if not picks:
        blocks.append(_md("지금은 사라고 할 종목이 없습니다. 억지로 사지 않는 것도 전략입니다."))
    if refs:
        blocks.append(_md("📌 *참고용 — 지금은 매수 안 함*\n" + "\n".join(
            f"• {label(p['ticker'])} · {p['setup_label']} · {fmt_krw(p['price'])} — {why}" for p, why in refs)))
    for head, group in (("✅ 지금 매수 구간", now), ("⏳ 지정가 대기", wait)):
        if not group:
            continue
        blocks.append({"type": "divider"})
        blocks.append(_md(f"*{head}*  ({len(group)})"))
        for p in group:
            blocks += _pick_blocks(p)
    blocks.append({"type": "divider"})
    blocks.append(_ctx(f"<{DASHBOARD_URL}|대시보드에서 실시간 가격 보기> · 감시 후보·AI 설명은 스레드에 · 투자 판단과 책임은 본인에게 있습니다"))
    telegram_send(telegram_scan_text(latest, events, stats), html=True)
    ts = slack_post(f"{icon} {m['label']} — 추천 {len(picks)}개", blocks, tg=False)

    # ── 스레드: 자세한 내용 ──
    th = []
    ai_lines = []
    for p in picks:
        ai = p.get("ai") or {}
        nm = label(p["ticker"])
        if ai.get("status") in ("block", "caution") and ai.get("note"):
            head = "⛔ 심각한 악재" if ai["status"] == "block" else "⚠️ 악재 주의"
            ai_lines.append(f"*{nm}* — {head}\n{ai['note']}" + (f"\n_{ai['recheck']}_" if ai.get("recheck") else ""))
        if ai.get("positive"):
            ai_lines.append(f"*{nm}* — 💡 호재\n{ai['positive']}")
    if ai_lines:
        th.append(_md("🤖 *AI 뉴스 확인* (검색 요약이므로 원문을 확인하세요)"))
        th += [_md(x) for x in ai_lines]
    near = latest["watch"][:8]
    if near:
        rows = []
        for w in near:
            d = f"{w['dist_pct']:+.1f}%" if w.get("dist_pct") is not None else ""
            rows.append(f"• *{label(w['ticker'])}* · {w['setup_label']} · 기준가 {fmt_krw(w['trigger_price'])} ({d})")
        th.append(_md("👀 *감시 후보* — 조건이 맞으면 추천으로 올라옵니다\n" + "\n".join(rows)))
    pumps = latest.get("pumps") or []
    if pumps:
        th.append(_md("🚀 *최근 7일 급등 종목* — 매수 신호 아님, 관찰용\n" + "\n".join(
            f"• *{label(x['ticker'])}* 급등 +{x['pump_pct']:.0f}% → 고점 대비 {x['from_peak_pct']:+.0f}%" for x in pumps[:6])))
    if latest.get("excluded"):
        th.append(_md("🚫 *규칙으로 제외*\n" + "\n".join(f"• *{label(x['ticker'])}* — {x['reason']}" for x in latest["excluded"][:5])))
    if events:
        th.append(_md("📣 *지난 추천 진행 상황*\n" + "\n".join(f"• {x}" for x in events[:10])))
    f = latest.get("funnel")
    chk = " · ".join(("✅ " if c["ok"] else "⚠️ ") + c["text"] for c in m.get("checks", []))
    tail = []
    if chk:
        tail.append(f"🚦 {chk}")
    if f:
        tail.append(f"🔎 스캔 {f['scanned']} → 상승추세 {f['uptrend']} → 눌림 {f['uptrend_pulled_back']} → 매수 조건 {f['picks']}")
    if latest.get("ai_calls_today") is not None:
        tail.append(f"🤖 AI 호출 오늘 {latest['ai_calls_today']}회")
    if tail:
        th.append(_ctx("\n".join(tail)))
    if not ts:
        return
    for i in range(0, len(th), 45):
        slack_post("상세", th[i:i + 45], thread_ts=ts)


# ==========================================================
# 11. 백테스트 (일봉 기반 · 생존 편향 있음)
# ==========================================================
def backtest_coin(ticker: str, d: dict, btc_flag: Optional[dict] = None, step: int = 1) -> list:
    """과거 각 날짜를 '그날 종가 시점'으로 되감아 셋업을 찾고 이후 일봉으로 채점."""
    trades = []
    n = len(d["c"])
    busy_until = {}
    for t in range(MIN_BARS + 5, n - 2, step):
        sub = {k: v[:t + 1] for k, v in d.items()}
        cx = {"ticker": ticker, "cur": float(sub["c"][-1]), "chg24": 0.0, "value24": float(sub["c"][-1] * sub["v"][-1]),
              "d": sub, "h1": None}
        found = [r for r in (detect_pullback(cx, None), detect_breakout_retest(cx, None)) if r and r["state"] in ("now", "wait")]
        if not found:
            continue
        best = max(found, key=lambda r: r["score"])
        if t < busy_until.get(best["setup"], -1):
            continue
        p = best["plan"]
        issued = float(d["t"][t] + DAY_MS)
        pick = {"ticker": ticker, "setup": best["setup"], "state": best["state"], "price": cx["cur"], "entry": p["entry"],
                "zone_lo": p["zone_lo"], "zone_hi": p["zone_hi"], "stop": p["stop"], "t1": p["t1"], "t2": p["t2"], "score": best["score"]}
        e = new_entry(pick, int(issued), "BTC>20일선" if (btc_flag or {}).get(float(d["t"][t]), None) else "BTC<20일선" if btc_flag else "n/a")
        e["cursor_ts"] = int(issued)
        e["valid_until_ts"] = int(issued) + (0 if best["state"] == "now" else 2 * DAY_MS)
        fut = {k: v[t + 1:] for k, v in d.items()}
        replay_entry(e, fut, issued + 10 * DAY_MS * 100, bar_ms=DAY_MS, max_hold_ms=5 * DAY_MS)
        if e["status"] in ("pending", "open"):
            continue                                    # 아직 결론 안 난 최신 신호는 제외
        busy_until[best["setup"]] = t + 5
        e["date"] = datetime.fromtimestamp(d["t"][t] / 1000, KST).strftime("%Y-%m-%d")
        trades.append(e)
    return trades


def run_backtest(args: list):
    log("🔬 백테스트 — 일봉 기준(같은 날 손절·목표 동시 도달 시 손절 우선), 수수료 반영")
    tickers = fetch_tickers_all()
    if not tickers:
        raise SystemExit("❌ 빗썸 시세 수집 실패")
    names = [a.upper() for a in args] or [tk for tk, _ in sorted(
        ((tk, v) for tk, v in tickers.items() if tk not in STABLES and tk != "BTC"), key=lambda x: -x[1]["value"])][:30]
    btc = fetch_candles("BTC", "24h", None)
    btc_flag = {}
    if btc:
        e20 = ema(btc["c"], 20)
        btc_flag = {float(btc["t"][i]): bool(btc["c"][i] > e20[i]) for i in range(len(btc["t"])) if not np.isnan(e20[i])}
    trades = []
    for tk in names:
        d = fetch_candles(tk, "24h", None)
        if not d or len(d["c"]) < MIN_BARS + 20:
            log(f"  - {tk}: 데이터 부족")
            continue
        d = {k: v[:-1] for k, v in d.items()}           # 진행 중인 오늘 봉 제외
        tr = backtest_coin(tk, d, btc_flag)
        log(f"  - {tk}: {len(d['c'])}일 / 신호 {len(tr)}건")
        trades += tr
    lines = [f"종목 {len(names)}개 · 신호 {len(trades)}건 · 수수료 편도 {FEE_PCT_PER_SIDE}%",
             "※ 현재 거래대금 상위 종목만 대상이라 '살아남은 종목' 편향이 있어 실제보다 좋게 나올 수 있음", ""]

    def row(label, rows):
        a = _agg(rows)
        if not a["n_closed"]:
            return f"{label:<22} 체결/종료 없음 (신호 {a['n_signals']})"
        return (f"{label:<22} 신호 {a['n_signals']:>3} · 체결률 {a['fill_rate'] or 0:>5.1f}% · 종료 {a['n_closed']:>3} · "
                f"승률 {a['win_rate']:>5.1f}% · 평균 {a['avg_r']:+.2f}R · PF {a['profit_factor'] or 0:.2f}")

    lines.append(row("전체", trades))
    for s in sorted({e["setup"] for e in trades}):
        lines.append(row(f"  {SETUP_LABEL.get(s, s)}", [e for e in trades if e["setup"] == s]))
    for g in sorted({e["gate"] for e in trades}):
        lines.append(row(f"  {g}", [e for e in trades if e["gate"] == g]))
    closed = [e for e in trades if e["status"] == "closed"]
    if len(closed) < 30:
        lines.append("")
        lines.append(f"⚠️ 종료된 거래가 {len(closed)}건뿐이라 결론을 내리기엔 표본이 부족합니다.")
    report = "\n".join(lines)
    log("\n" + report)
    if SLACK_BOT_TOKEN and SLACK_CHANNEL_ID:
        slack_post("백테스트 결과", [{"type": "section", "text": {"type": "mrkdwn", "text": "🔬 *백테스트 결과*\n```" + report[:2800] + "```"}}])


# ==========================================================
# 12. 급등 후 눌림 (pump → dip) 연구 + 실시간 관찰
# ==========================================================
PUMP_MIN_PCT = float(ENV("PUMP_MIN_PCT", "30"))   # 급등 기준: 직전 3일 종가 저점 대비 고가 +30% 이상
PUMP_LOOKBACK = 3                                  # 급등을 만든 기간(일)
PUMP_WATCH_DAYS = 7                                # 고점 이후 관찰 기간
PUMP_DIP_LEVELS = (15, 20, 25, 30)                 # 고점 대비 하락 매수 레벨(%)
PUMP_PATH_DAYS = 12                                # 연구용으로 저장할 고점 이후 일봉 수


def pump_at(d: dict, k: int) -> Optional[dict]:
    """k일 고가가 직전 PUMP_LOOKBACK일 종가 저점 대비 PUMP_MIN_PCT% 이상이면 급등 이벤트."""
    if k < 30 or k >= len(d["c"]):
        return None
    base = float(np.min(d["c"][k - PUMP_LOOKBACK:k]))
    if base <= 0:
        return None
    pct = (float(d["h"][k]) / base - 1) * 100
    if pct < PUMP_MIN_PCT:
        return None
    val20 = float(np.mean((d["c"] * d["v"])[k - 20 - PUMP_LOOKBACK:k - PUMP_LOOKBACK])) if k >= 20 + PUMP_LOOKBACK else None
    return {"k": k, "base": base, "pump_pct": round(pct, 1), "pre_value_krw": val20}


def collect_pump_events(ticker: str, d: dict, since_ms: float = 0) -> list:
    """과거 급등 이벤트와 고점 이후 일봉 경로(고점 대비 비율)를 수집. 같은 급등은 고점 기준 하나로 합친다."""
    out = []
    n = len(d["c"])
    k = 30
    while k < n:
        ev = pump_at(d, k)
        if not ev or d["t"][k] < since_ms:
            k += 1
            continue
        # 급등이 이어지는 동안 고점 갱신 (최대 PUMP_LOOKBACK+2일)
        peak_k = k
        for j in range(k + 1, min(n, k + PUMP_LOOKBACK + 3)):
            if d["h"][j] > d["h"][peak_k]:
                peak_k = j
            else:
                break
        H = float(d["h"][peak_k])
        path = []
        for j in range(peak_k + 1, min(n, peak_k + 1 + PUMP_PATH_DAYS)):
            path.append([round(float(d[x][j]) / H, 5) for x in ("o", "h", "l", "c")])
        pre_c = [round(float(x) / H, 5) for x in d["c"][max(0, k - 10):peak_k + 1]]
        vol_ratio = float(d["v"][peak_k] / np.mean(d["v"][max(0, k - 20):k])) if k >= 5 and np.mean(d["v"][max(0, k - 20):k]) > 0 else None
        out.append({"ticker": ticker, "date": datetime.fromtimestamp(d["t"][peak_k] / 1000, KST).strftime("%Y-%m-%d"),
                    "peak": H, "base": ev["base"], "pump_pct": round((H / ev["base"] - 1) * 100, 1),
                    "pump_days": peak_k - k + 1, "pre_value_krw": ev["pre_value_krw"],
                    "peak_close_ratio": round(float(d["c"][peak_k]) / H, 4), "vol_ratio": round(vol_ratio, 1) if vol_ratio else None,
                    "pre_closes": pre_c, "path": path})
        k = peak_k + PUMP_WATCH_DAYS                     # 같은 급등의 중복 집계 방지
    return out


def sim_pump_dip(ev: dict, dip: float, stop: Optional[float], target: Optional[float], hold: int = 5,
                 wait: int = PUMP_WATCH_DAYS, fee_pct: float = None) -> Optional[dict]:
    """고점 대비 dip% 하락 지정가 매수 → 손절 stop%, 목표 target%, hold일 후 종가 청산.
    일봉만 있으므로 같은 날 손절·목표 동시 가능 시 손절, 체결일엔 목표 미인정(보수적)."""
    fee = (FEE_PCT_PER_SIDE if fee_pct is None else fee_pct) * 2
    path = ev["path"]
    peak = 1.0
    entry_i, fill = None, None
    for i, (o, h, l, c) in enumerate(path[:wait]):
        lvl = peak * (1 - dip / 100)
        if l <= lvl:
            entry_i, fill = i, min(o, lvl)
            break
        peak = max(peak, h)
    if entry_i is None:
        return None
    sp = fill * (1 - stop / 100) if stop else None
    tp = fill * (1 + target / 100) if target else None
    exit_px, why = None, None
    o, h, l, c = path[entry_i]
    if sp and l <= sp:
        exit_px, why = min(sp, fill), "stop"
    else:
        end = min(len(path), entry_i + 1 + hold)
        for j in range(entry_i + 1, end):
            o, h, l, c = path[j]
            if sp and l <= sp:
                exit_px, why = min(sp, o), "stop"
                break
            if tp and h >= tp:
                exit_px, why = max(tp, o), "target"
                break
        if exit_px is None:
            if end - (entry_i + 1) < hold:
                return None                             # 데이터 끝 — 결론 안 남
            exit_px, why = path[end - 1][3], "time"
    j_last = path[entry_i + 1:entry_i + 1 + hold]
    mfe = (max([x[1] for x in j_last] or [fill]) / fill - 1) * 100
    mae = (min([x[2] for x in path[entry_i:entry_i + 1 + hold]]) / fill - 1) * 100
    return {"ret": (exit_px / fill - 1) * 100 - fee, "why": why, "days_to_fill": entry_i + 1,
            "below_base": fill < ev["base"] / ev["peak"], "mfe": mfe, "mae": mae}


def summarize_pump(events: list) -> dict:
    def agg(rs):
        if not rs:
            return None
        v = [r["ret"] for r in rs]
        w = [x for x in v if x > 0]
        l = [x for x in v if x <= 0]
        return {"n": len(v), "win": round(len(w) / len(v) * 100, 1), "avg": round(sum(v) / len(v), 2),
                "median": round(statistics.median(v), 2), "pf": round(sum(w) / -sum(l), 2) if sum(l) < 0 else None,
                "stop_rate": round(sum(r["why"] == "stop" for r in rs) / len(rs) * 100, 1)}
    grid = []
    for dip in PUMP_DIP_LEVELS:
        for stop in (8, 12, 15, None):
            for target in (8, 12, 20, None):
                for hold in (2, 5):
                    rs = [x for x in (sim_pump_dip(e, dip, stop, target, hold) for e in events) if x]
                    a = agg(rs)
                    if a:
                        grid.append({"dip": dip, "stop": stop, "target": target, "hold": hold, **a})
    # 고점 이후 행동 기초 통계
    reach = {}
    for dip in (15, 20, 25, 30, 40, 50):
        hits = sum(1 for e in events if any(p[2] <= 1 - dip / 100 for p in e["path"][:PUMP_WATCH_DAYS]))
        reach[f"-{dip}%"] = round(hits / len(events) * 100, 1) if events else None
    back_to_base = sum(1 for e in events if any(p[2] <= e["base"] / e["peak"] for p in e["path"][:PUMP_WATCH_DAYS]))
    return {"events": len(events), "tickers": len({e["ticker"] for e in events}),
            "reach_within_7d": reach,
            "back_to_base_within_7d_pct": round(back_to_base / len(events) * 100, 1) if events else None,
            "grid": sorted(grid, key=lambda g: -g["avg"])}


def run_pumpdip(args: list):
    days = int(args[0]) if args and args[0].isdigit() else 730
    log(f"🔬 급등 후 눌림 연구 — 최근 {days}일, 빗썸 원화마켓 전 종목 (상장폐지 종목은 빠져 있음 → 실제보다 좋게 나올 수 있음)")
    tickers = fetch_tickers_all()
    if not tickers:
        raise SystemExit("❌ 빗썸 시세 수집 실패")
    names = sorted(tk for tk in tickers if tk not in STABLES)
    since = now_ms() - days * DAY_MS
    events = []

    def one(tk):
        d = fetch_candles(tk, "24h", None)
        if not d or len(d["c"]) < 40:
            return []
        d = slice_completed(d, DAY_MS, now_ms())
        return collect_pump_events(tk, d, since)

    with ThreadPoolExecutor(max_workers=4) as ex:
        for f in as_completed([ex.submit(one, tk) for tk in names]):
            try:
                events += f.result()
            except Exception as e:
                log(f"  ⚠️ {e}")
    events.sort(key=lambda e: e["date"])
    log(f"  ✅ {len(names)}종 스캔, 급등 이벤트 {len(events)}건")
    summary = summarize_pump(events)
    store = Store()
    store.write("pumpdip_events.json", {"generated_at": iso_kst(now_ms()), "days": days, "pump_min_pct": PUMP_MIN_PCT,
                                        "fee_pct_per_side": FEE_PCT_PER_SIDE, "events": events}, "급등 눌림 이벤트")
    store.write("pumpdip_summary.json", {"generated_at": iso_kst(now_ms()), **summary}, "급등 눌림 요약")
    lines = [f"이벤트 {summary['events']}건 / {summary['tickers']}종목 (급등 기준 +{PUMP_MIN_PCT:.0f}%)",
             "고점 이후 7일 안에 도달한 하락폭: " + ", ".join(f"{k} {v}%" for k, v in summary["reach_within_7d"].items()),
             f"급등 전 가격까지 되돌림: {summary['back_to_base_within_7d_pct']}%", "", "상위 조합 (평균 수익 순, n≥30):"]
    for g in [g for g in summary["grid"] if g["n"] >= 30][:8]:
        lines.append(f"  -{g['dip']}% 매수 · 손절 {g['stop'] or '없음'} · 목표 {g['target'] or '없음'} · {g['hold']}일 → "
                     f"n={g['n']} 승률 {g['win']}% 평균 {g['avg']:+.2f}% PF {g['pf']}")
    report = "\n".join(lines)
    log("\n" + report)
    slack_post("급등 후 눌림 연구", [{"type": "section", "text": {"type": "mrkdwn", "text": "🔬 *급등 후 눌림 연구*\n```" + report[:2800] + "```"}}])


def live_pumps(ctxs: dict) -> list:
    """최근 7일 안에 +30% 이상 급등한 종목과 고점 대비 현재 위치 (관찰용)."""
    rows = []
    for tk, cx in ctxs.items():
        d = cx["d"]
        n = len(d["c"])
        if n < 40:
            continue
        best = None
        for k in range(max(30, n - PUMP_WATCH_DAYS), n):
            ev = pump_at(d, k)
            if ev and (best is None or d["h"][k] > d["h"][best["k"]]):
                best = ev
        if not best:
            continue
        H = float(max(np.max(d["h"][best["k"]:]), cx["cur"]))
        cur = cx["cur"]
        rows.append({"ticker": tk, "price": cur, "peak": rp(H), "base": rp(best["base"]),
                     "pump_pct": round((H / best["base"] - 1) * 100, 1),
                     "from_peak_pct": round((cur / H - 1) * 100, 1),
                     "days_since_peak": int(n - 1 - (best["k"] + int(np.argmax(d["h"][best["k"]:])))),
                     "levels": {str(x): rp(H * (1 - x / 100)) for x in PUMP_DIP_LEVELS},
                     "below_base": bool(cur < best["base"]), "value24": cx["value24"]})
    rows.sort(key=lambda r: r["from_peak_pct"])
    return rows[:15]


# ==========================================================
# 13. 시세 스냅샷 (연구용: 전 종목 일봉 60개 + 1시간봉 120개)
# ==========================================================
def run_snapshot(args: list):
    at = now_ms()
    tickers = fetch_tickers_all()
    if not tickers:
        raise SystemExit("❌ 빗썸 시세 수집 실패")
    fetch_korean_names(Store())
    uni = build_universe(tickers)
    out = {}

    def one(tk):
        d = fetch_candles(tk, "24h", None)
        h = fetch_candles(tk, "1h", 121)
        return tk, d, h

    with ThreadPoolExecutor(max_workers=6) as ex:
        for f in as_completed([ex.submit(one, tk) for tk in uni]):
            try:
                tk, d, h = f.result()
            except Exception:
                continue
            if not d:
                continue
            row = {"name": kname(tk), "price": tickers[tk]["price"], "chg24": tickers[tk]["chg"], "value24": tickers[tk]["value"],
                   "d": [[int(d["t"][i]), d["o"][i], d["h"][i], d["l"][i], d["c"][i], d["v"][i]] for i in range(len(d["t"]))]}
            if h:
                row["h"] = [[int(h["t"][i]), h["o"][i], h["h"][i], h["l"][i], h["c"][i], h["v"][i]] for i in range(len(h["t"]))]
            out[tk] = row
    Store().write("snapshot.json", {"generated_at": iso_kst(at), "generated_ts": at, "coins": out}, "시세 스냅샷")
    log(f"✅ 스냅샷 {len(out)}종목")


# ==========================================================
def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "scan"
    if cmd == "scan":
        run_scan()
    elif cmd == "track":
        run_track()
    elif cmd == "backtest":
        run_backtest(argv[1:])
    elif cmd == "pumpdip":
        run_pumpdip(argv[1:])
    elif cmd == "snapshot":
        run_snapshot(argv[1:])
    elif cmd == "accumulate":
        run_accumulate()
    elif cmd == "portfolio":
        run_portfolio()
    elif cmd == "ping":
        telegram_chat_id(register=True)
        ok = telegram_send("✅ <b>텔레그램 알림 서식 개선</b>\n\n줄바꿈·굵은 글씨·링크가 적용됩니다. 아래는 오늘 스캔 요약을 새 서식으로 다시 보낸 것입니다.", html=True)
        log("텔레그램 테스트:", "성공" if ok else ("채팅방을 못 찾음 — 봇에게 /start 를 보내주세요" if TELEGRAM_BOT_TOKEN else "토큰 없음"))
        if not ok:
            raise SystemExit(1)
        if "preview" in argv[1:]:                    # 마지막 스캔 요약을 텔레그램으로만 다시 보내 서식 확인
            latest = Store().read("latest.json", {}) or {}
            if latest.get("market"):
                slack_scan(latest, [])
    else:
        raise SystemExit("사용법: python bot.py [scan|track|backtest 티커...]")


if __name__ == "__main__":
    main()
