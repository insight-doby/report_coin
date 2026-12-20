"""돌파 추천 — '추가매수 뒤 본전(평단) 손절' 규칙 비교 백테스트.
신호(일봉 20일선 돌파 / 볼린저 수축 돌파 / 4시간 20일선 거래량 돌파)는 bot.py와 같은 함수를 쓰고,
추가매수 이후의 손절 방식만 바꿔서 비교한다. 결과 → data/research/brk_be_bt.txt
공개 시세만 사용 (주문·계좌·키 없음).
"""
import os, sys, json, time, math, requests
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import subprocess
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "cryptography"], check=False)
import numpy as np
sys.path.insert(0, os.getcwd())
os.environ["TELEGRAM_BOT_TOKEN"] = ""; os.environ["SLACK_BOT_TOKEN"] = ""
import bot

KST = timezone(timedelta(hours=9))
H = 3600 * 1000
FEE = bot.BRK_FEE
DAYS_BACK = int(os.environ.get("DAYS_BACK", "730"))
S = requests.Session()


def get(url, params=None):
    for i in range(5):
        try:
            r = S.get(url, params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(1 + i)
    return None


def fetch_h1(tk):
    rows, to = [], None
    pages = DAYS_BACK * 24 // 200 + 2
    for _ in range(pages):
        p = {"market": f"KRW-{tk}", "count": 200}
        if to:
            p["to"] = to
        j = get("https://api.bithumb.com/v1/candles/minutes/60", p)
        if not isinstance(j, list) or not j:
            break
        rows += j
        to = j[-1]["candle_date_time_kst"]
        if len(j) < 200:
            break
        time.sleep(0.04)
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r["candle_date_time_kst"]):
        k = r["candle_date_time_kst"]
        if k in seen:
            continue
        seen.add(k)
        t = datetime.fromisoformat(k).replace(tzinfo=KST).timestamp() * 1000
        out.append((t, r["opening_price"], r["high_price"], r["low_price"], r["trade_price"], r["candle_acc_trade_price"]))
    return tk, np.array(out, float) if out else None


def agg(a, hours):
    """1시간봉 → KST 기준 n시간봉 (일봉 24, 4시간봉 4). 완성된 봉만."""
    if hours == 24:
        key = ((a[:, 0] + 9 * H) // (24 * H))
    else:
        key = ((a[:, 0] + 9 * H) // (hours * H))
    out = []
    i = 0
    n = len(a)
    while i < n:
        j = i
        while j + 1 < n and key[j + 1] == key[i]:
            j += 1
        cnt = j - i + 1
        if cnt >= hours * 0.75:
            t0 = key[i] * hours * H - 9 * H
            out.append((t0, a[i, 1], a[i:j + 1, 2].max(), a[i:j + 1, 3].min(), a[j, 4], a[i:j + 1, 5].sum()))
        i = j + 1
    b = np.array(out, float)
    return {"t": b[:, 0], "o": b[:, 1], "h": b[:, 2], "l": b[:, 3], "c": b[:, 4], "v": b[:, 5]}


# ───────── 추가매수 이후 손절 방식 ─────────
VARIANTS = {
    "V0 지금 규칙 (+3% 추가 → 바로 평단 손절)": dict(add=True, be_mode="avg", be_trigger=3),
    "V1 본전 손절 없음 (-7% 손절 유지)": dict(add=True, be_mode="none"),
    "V2 +6% 오른 뒤에 평단 손절": dict(add=True, be_mode="avg", be_trigger=6),
    "V3 +10% 오른 뒤에 평단 손절": dict(add=True, be_mode="avg", be_trigger=10),
    "V4 평단 손절을 4시간봉 종가로 확인": dict(add=True, be_mode="avg4h", be_trigger=3),
    "V5 손절을 1차 매수가(평단보다 1.5% 아래)로": dict(add=True, be_mode="entry", be_trigger=3),
    "V6 추가매수 없이 한 번에 (-7% 손절)": dict(add=False, be_mode="none"),
}


def simulate(entry_t, entry, h1, dclose_by_day, cfg, v):
    """1시간봉으로 재생. 결과 (수익률%, 사유, 보유시간h)."""
    first_stop = entry * (1 - cfg["first_stop_pct"] / 100)
    add_px = entry * (1 + cfg["add_pct"] / 100)
    tp_px = entry * (1 + cfg["tp_pct"] / 100)
    lots = [[0.5, entry]] if v["add"] else [[1.0, entry]]
    added = not v["add"]
    half = False
    realized = 0.0
    stop = first_stop
    be_on = False
    be_level = None
    pending = None
    peak = entry
    below_n, below_day = 0, None
    t_arr = h1[:, 0]
    i0 = int(np.searchsorted(t_arr, entry_t))
    days = None

    def close(px, reason, t):
        nonlocal realized
        realized += sum(w * ((px / p - 1) * 100 - FEE) for w, p in lots)
        return round(realized, 3), reason, (t - entry_t) / H

    for i in range(i0, len(h1)):
        t, o, h, l, c = h1[i, 0], h1[i, 1], h1[i, 2], h1[i, 3], h1[i, 4]
        if pending is not None:
            stop = max(stop, pending)
            pending = None
        if l <= stop:
            return close(min(stop, o), "본전" if be_on else "손절", t + H)
        # 4시간봉 종가 확인형 본전 손절
        if v["be_mode"] == "avg4h" and be_on:
            kst_h = datetime.fromtimestamp(t / 1000, KST).hour
            if kst_h % 4 == 3 and c < be_level:
                return close(c, "본전", t + H)
        if v["add"] and not added and h >= add_px:
            lots.append([0.5, add_px])
            added = True
        peak = max(peak, h)
        if added and not be_on and v["be_mode"] != "none" and peak >= entry * (1 + v["be_trigger"] / 100):
            be_on = True
            avg = sum(w * p for w, p in lots) / sum(w for w, _ in lots)
            be_level = entry if v["be_mode"] == "entry" else avg
            if v["be_mode"] in ("avg", "entry"):
                pending = be_level
        if added and not half and h >= tp_px:
            realized += sum(w * 0.5 * ((tp_px / p - 1) * 100 - FEE) for w, p in lots)
            lots = [[w * 0.5, p] for w, p in lots]
            half = True
        d = datetime.fromtimestamp(t / 1000, KST)
        if d.hour == 23:
            day = d.strftime("%Y-%m-%d")
            if day in dclose_by_day:
                if days is None:
                    days = sorted(dclose_by_day)
                idx = days.index(day)
                if idx + 1 >= cfg["exit_ma"]:
                    ma = np.mean([dclose_by_day[x] for x in days[idx + 1 - cfg["exit_ma"]:idx + 1]])
                    if below_day != day:
                        below_day = day
                        below_n = below_n + 1 if dclose_by_day[day] < ma else 0
                    if below_n >= cfg.get("exit_days", 2):
                        return close(dclose_by_day[day], "10일선", t + H)
        if (t - entry_t) / (24 * H) >= cfg["max_hold_days"]:
            return close(c, "기간", t + H)
    return None   # 아직 안 끝남


def gate_series(btc_d):
    """STOP = 비트 일봉 종가 < 20일선 이고 20일선 하락."""
    c = btc_d["c"]
    out = {}
    for k in range(21, len(c)):
        ma = c[k - 19:k + 1].mean(); mp = c[k - 20:k].mean()
        day = datetime.fromtimestamp(btc_d["t"][k] / 1000, KST).strftime("%Y-%m-%d")
        out[day] = "STOP" if (c[k] < ma and ma < mp) else "OK"
    return out


def signals(tk, h1, cfg):
    d = agg(h1, 24)
    h4 = agg(h1, 4)
    out = []
    last_t = -1e18
    dc = d["c"]
    day_idx = {datetime.fromtimestamp(t / 1000, KST).strftime("%Y-%m-%d"): k for k, t in enumerate(d["t"])}
    # 일봉 신호: 일봉 k 마감 = 다음날 00시
    cand = []
    for k in range(130, len(dc)):
        s = bot.brk_daily_signal(d, k)
        if s:
            cand.append((d["t"][k] + 24 * H, s, None))
    # 4시간 신호: 일봉 20일선은 '어제까지 완성된 일봉' 기준
    for j in range(21, len(h4["c"])):
        tj = h4["t"][j]
        day = datetime.fromtimestamp(tj / 1000, KST).strftime("%Y-%m-%d")
        k = day_idx.get(day)
        if k is None or k < 21:
            continue
        ma20 = dc[k - 20:k].mean()
        vx = bot.brk_4h_signal(h4, j, ma20, cfg["vol_x"])
        if vx:
            cand.append((tj + 4 * H, "brk_4h", vx))
    cand.sort(key=lambda z: z[0])
    return cand, d


def main():
    cfg = dict(bot.BRK_CFG_DEFAULT); cfg.update(json.load(open("data/brk_cfg.json")))
    base = bot.brk_coins(cfg)
    tick = get("https://api.bithumb.com/public/ticker/ALL_KRW")["data"]
    stable = {"USDT", "USDC", "DAI", "USDS", "USDE", "USD1", "PYUSD", "FDUSD", "TUSD"}
    top = sorted([k for k in tick if k != "date" and k not in stable and k != "BTC"],
                 key=lambda k: -float(tick[k].get("acc_trade_value_24H") or 0))[:40]
    wide = [t for t in top if t not in base]
    coins = ["BTC"] + base + wide
    data = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for tk, a in ex.map(fetch_h1, coins):
            if a is not None and len(a) > 24 * 140:
                data[tk] = a
    print("데이터", len(data), "코인")
    gate = gate_series(agg(data["BTC"], 24))
    now = time.time() * 1000

    trades = {name: [] for name in VARIANTS}
    for tk in coins:
        if tk == "BTC" or tk not in data:
            continue
        h1 = data[tk]
        cand, d = signals(tk, h1, cfg)
        dclose = {datetime.fromtimestamp(t / 1000, KST).strftime("%Y-%m-%d"): c for t, c in zip(d["t"], d["c"])}
        busy_until = -1e18
        last_issue = -1e18
        names = list(VARIANTS)
        for t_sig, setup, vx in cand:
            if t_sig - last_issue < cfg["cooldown_h"] * H or t_sig < busy_until:
                continue
            i = int(np.searchsorted(h1[:, 0], t_sig))
            if i >= len(h1):
                continue
            entry = h1[i, 1]   # 다음 1시간봉 시가
            prev_day = (datetime.fromtimestamp((t_sig - H) / 1000, KST) - timedelta(days=1)).strftime("%Y-%m-%d")
            g = gate.get(prev_day, "OK")
            res = {n: simulate(h1[i, 0], entry, h1, dclose, cfg, VARIANTS[n]) for n in names}
            if res[names[0]] is None:      # 지금 규칙 기준으로 아직 안 끝난 추천은 뺌
                continue
            busy_until = h1[i, 0] + res[names[0]][2] * H     # 모든 변형이 같은 신호를 쓰도록 지금 규칙 기준으로 관리
            last_issue = t_sig
            for n in names:
                if res[n] is None:
                    continue
                ret, why, hold = res[n]
                trades[n].append(dict(tk=tk, t=t_sig, setup=setup, gate=g, ret=ret, why=why, hold=hold,
                                      grp="base" if tk in base else "wide"))

    L = []
    def p(*a):
        s = " ".join(str(x) for x in a); print(s); L.append(s)

    def summary(rows):
        if not rows:
            return "  -"
        r = np.array([x["ret"] for x in rows])
        cum = np.cumsum(r); dd = (cum - np.maximum.accumulate(cum)).min()
        why = {}
        for x in rows:
            why[x["why"]] = why.get(x["why"], 0) + 1
        return (f"{len(r):4d}건  평균 {r.mean():+.2f}%  승률 {(r > 0.1).mean() * 100:3.0f}%  합계 {r.sum():+7.1f}%  "
                f"최대낙폭 {dd:+.1f}%  | " + " ".join(f"{k}{v}" for k, v in sorted(why.items(), key=lambda z: -z[1])))

    start = datetime.fromtimestamp(min(min(x["t"] for x in v) for v in trades.values() if v) / 1000, KST).strftime("%Y-%m-%d")
    p(f"돌파 추천 — 본전 손절 규칙 비교 ({start} ~ {datetime.now(KST):%Y-%m-%d}, 1시간봉 재생, 수수료 왕복 {FEE:.2f}%)")
    p(f"코인: 추천 대상 {len([c for c in base if c in data])}개(base) + 거래대금 상위 추가 {len([c for c in wide if c in data])}개(wide)")
    p("수익률은 '계획 금액(1차+2차 전부)' 대비. 승률 = +0.1% 넘게 번 비율.")
    sections = [
        ("① 추천 대상 코인, 전체 시장", lambda x: x["grp"] == "base"),
        ("② 추천 대상 코인, 시장 STOP 아닐 때 (실제 알림이 가는 경우)", lambda x: x["grp"] == "base" and x["gate"] != "STOP"),
        ("③ 추천 대상 코인, 시장 STOP일 때 (기록만)", lambda x: x["grp"] == "base" and x["gate"] == "STOP"),
        ("④ 추가 코인(wide) — 과적합 확인용, STOP 아닐 때", lambda x: x["grp"] == "wide" and x["gate"] != "STOP"),
        ("⑤ 최근 90일, 추천 대상 코인 전체", lambda x: x["grp"] == "base" and now - x["t"] < 90 * 24 * H),
    ]
    for title, f in sections:
        p(""); p(title)
        for name in VARIANTS:
            p(f"  {name:34s} " + summary([x for x in trades[name] if f(x)]))
    # 연도별
    p(""); p("⑥ 연도별 (추천 대상 코인, STOP 아닐 때) 평균 수익률 / 건수")
    years = sorted({datetime.fromtimestamp(x["t"] / 1000, KST).year for v in trades.values() for x in v})
    for name in VARIANTS:
        parts = []
        for y in years:
            rows = [x["ret"] for x in trades[name] if x["grp"] == "base" and x["gate"] != "STOP"
                    and datetime.fromtimestamp(x["t"] / 1000, KST).year == y]
            parts.append(f"{y}: {np.mean(rows):+.2f}% ({len(rows)})" if rows else f"{y}: -")
        p(f"  {name:34s} " + "   ".join(parts))
    os.makedirs("data/research", exist_ok=True)
    open("data/research/brk_be_bt.txt", "w").write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
