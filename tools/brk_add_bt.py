"""돌파 추천 — 2차 추매를 '+3% 고정' 대신 '지지 확인 후'로 하면 나은가? 비교 백테스트.
1차(절반)는 신호 때 똑같이 사고, 2차를 언제 사는지 + 2차 뒤 손절 위치만 바꾼다.
결과 → data/research/brk_add_bt.txt   (공개 시세만, 주문·계좌·키 없음)
"""
import os, sys, json, time
from datetime import datetime, timedelta
import numpy as np
sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import brk_be_bt as B           # 데이터 받기·신호·게이트 재사용
bot = B.bot
KST, H, FEE = B.KST, B.H, B.FEE
WIN_D = 7          # 신호 뒤 며칠 안에 지지 확인이 나와야 추매

VARIANTS = {
    "A 지금 규칙: +3% 오르면 추매 → 평단 손절": "plus3",
    "B 추매 없이 절반만 (지지 안 오면 이것과 같음)": "half",
    "C 한 번에 전부 (추매 없음)": "full",
    "D 돌파선 되돌림 지지: 20일선 근처까지 눌렸다가 4시간 양봉이 다시 올라서면 추매 → 눌림 저점 아래 손절": "retest",
    "E 다음날 일봉 확인: 다음 일봉도 20일선·진입가 위 마감이면 추매 → 20일선 -2% 손절": "dayhold",
    "F 4시간 20선 지지: 4시간봉이 20선 찍고 양봉 마감하면 추매 → 그 봉 저점 아래 손절": "h4ma",
}


def simulate(entry_t, entry, ma20_sig, h1, h4, dclose, cfg, mode):
    first_stop = entry * (1 - cfg["first_stop_pct"] / 100)
    tp_px = entry * (1 + cfg["tp_pct"] / 100)
    lots = [[1.0, entry]] if mode == "full" else [[0.5, entry]]
    added = mode in ("full", "half")
    half = False
    realized = 0.0
    stop, pending, be_on = first_stop, None, False
    touched, swing_low = False, None
    L = max(ma20_sig, entry * 0.95)         # 되돌림 지지선 (돌파한 20일선, 너무 멀면 -5%)
    below_n, below_day, days = 0, None, None
    add_info = None
    dh_done = False
    i0 = int(np.searchsorted(h1[:, 0], entry_t))
    h4t = h4["t"]; h4c = h4["c"]

    def close(px, why, t):
        nonlocal realized
        realized += sum(w * ((px / p - 1) * 100 - FEE) for w, p in lots)
        return round(realized, 3), why, (t - entry_t) / H, add_info

    for i in range(i0, len(h1)):
        t, o, h, l, c = h1[i, 0], h1[i, 1], h1[i, 2], h1[i, 3], h1[i, 4]
        if pending is not None:
            stop = max(stop, pending); pending = None
        if l <= stop:
            return close(min(stop, o), "본전" if be_on else ("지지깨짐" if added and mode not in ("full", "half", "plus3") else "손절"), t + H)
        within = (t - entry_t) < WIN_D * 24 * H
        kst = datetime.fromtimestamp(t / 1000, KST)
        end4h = kst.hour % 4 == 3
        if not added and within:
            if mode == "plus3":
                ap = entry * 1.03
                if h >= ap:
                    lots.append([0.5, ap]); added = True; add_info = "추매"
                    pending = (entry + ap) / 2; be_on = True
            elif mode == "retest":
                if l <= L * 1.01:
                    touched = True
                if touched:
                    swing_low = l if swing_low is None else min(swing_low, l)
                if touched and end4h:
                    o4 = h1[max(i0, i - 3), 1]
                    if c > L * 1.02 and c > o4:
                        lots.append([0.5, c]); added = True; add_info = "추매"
                        pending = max(first_stop, swing_low * 0.99)
            elif mode == "dayhold" and not dh_done:
                if kst.hour == 23:
                    day = kst.strftime("%Y-%m-%d")
                    if day in dclose:
                        if days is None: days = sorted(dclose)
                        k = days.index(day)
                        ma = np.mean([dclose[x] for x in days[k - 19:k + 1]])
                        if dclose[day] > ma and dclose[day] >= entry:
                            lots.append([0.5, dclose[day]]); added = True; add_info = "추매"
                            pending = max(first_stop, ma * 0.98)
                        dh_done = True
            elif mode == "h4ma":
                if end4h:
                    j = int(np.searchsorted(h4t, t - 3 * H))       # 지금 끝난 4시간봉
                    if j < len(h4t) and abs(h4t[j] - (t - 3 * H)) < 1 and j >= 20:
                        ma4 = h4c[j - 19:j + 1].mean()
                        if h4["l"][j] <= ma4 * 1.005 and h4c[j] > ma4 and h4c[j] > h4["o"][j]:
                            lots.append([0.5, h4c[j]]); added = True; add_info = "추매"
                            pending = max(first_stop, h4["l"][j] * 0.99)
        if added and not half and h >= tp_px:
            realized += sum(w * 0.5 * ((tp_px / p - 1) * 100 - FEE) for w, p in lots)
            lots = [[w * 0.5, p] for w, p in lots]; half = True
        if kst.hour == 23:
            day = kst.strftime("%Y-%m-%d")
            if day in dclose:
                if days is None: days = sorted(dclose)
                k = days.index(day)
                if k + 1 >= cfg["exit_ma"]:
                    ma10 = np.mean([dclose[x] for x in days[k + 1 - cfg["exit_ma"]:k + 1]])
                    if below_day != day:
                        below_day = day
                        below_n = below_n + 1 if dclose[day] < ma10 else 0
                    if below_n >= cfg.get("exit_days", 2):
                        return close(dclose[day], "10일선", t + H)
        if (t - entry_t) / (24 * H) >= cfg["max_hold_days"]:
            return close(c, "기간", t + H)
    return None


def main():
    cfg = dict(bot.BRK_CFG_DEFAULT); cfg.update(json.load(open("data/brk_cfg.json")))
    base = bot.brk_coins(cfg)
    tick = B.get("https://api.bithumb.com/public/ticker/ALL_KRW")["data"]
    stable = {"USDT", "USDC", "DAI", "USDS", "USDE", "USD1", "PYUSD", "FDUSD", "TUSD"}
    top = sorted([k for k in tick if k != "date" and k not in stable and k != "BTC"],
                 key=lambda k: -float(tick[k].get("acc_trade_value_24H") or 0))[:40]
    wide = [t for t in top if t not in base]
    coins = ["BTC"] + base + wide
    data = {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as ex:
        for tk, a in ex.map(B.fetch_h1, coins):
            if a is not None and len(a) > 24 * 140:
                data[tk] = a
    gate = B.gate_series(B.agg(data["BTC"], 24))
    now = time.time() * 1000
    names = list(VARIANTS)
    trades = {n: [] for n in names}
    for tk in coins:
        if tk == "BTC" or tk not in data:
            continue
        h1 = data[tk]
        cand, d = B.signals(tk, h1, cfg)
        h4 = B.agg(h1, 4)
        dclose = {datetime.fromtimestamp(t / 1000, KST).strftime("%Y-%m-%d"): c for t, c in zip(d["t"], d["c"])}
        dts = d["t"]
        busy, last_issue = -1e18, -1e18
        for t_sig, setup, vx in cand:
            if t_sig - last_issue < cfg["cooldown_h"] * H or t_sig < busy:
                continue
            i = int(np.searchsorted(h1[:, 0], t_sig))
            if i >= len(h1):
                continue
            entry = h1[i, 1]
            kd = int(np.searchsorted(dts, t_sig - 24 * H, side="right")) - 1   # 신호 직전 완성 일봉
            if kd < 20:
                continue
            ma20 = d["c"][kd - 19:kd + 1].mean()
            prev_day = (datetime.fromtimestamp((t_sig - H) / 1000, KST) - timedelta(days=1)).strftime("%Y-%m-%d")
            g = gate.get(prev_day, "OK")
            res = {n: simulate(h1[i, 0], entry, ma20, h1, h4, dclose, cfg, VARIANTS[n]) for n in names}
            if res[names[0]] is None:
                continue
            busy = h1[i, 0] + res[names[0]][2] * H
            last_issue = t_sig
            for n in names:
                if res[n] is None:
                    continue
                ret, why, hold, ai = res[n]
                trades[n].append(dict(tk=tk, t=t_sig, gate=g, ret=ret, why=why, add=bool(ai),
                                      grp="base" if tk in base else "wide"))
    L = []
    def p(*a):
        s = " ".join(str(x) for x in a); print(s); L.append(s)

    def summ(rows):
        if not rows:
            return "  -"
        r = np.array([x["ret"] for x in rows]); cum = np.cumsum(r)
        dd = (cum - np.maximum.accumulate(cum)).min()
        addr = np.mean([x["add"] for x in rows]) * 100
        return (f"{len(r):4d}건 평균 {r.mean():+.2f}% 중앙 {np.median(r):+.2f}% 승률 {(r > 0.1).mean()*100:3.0f}% "
                f"합계 {r.sum():+7.1f} 최대낙폭 {dd:+6.1f} 추매 {addr:3.0f}% 큰손실(-3%↓) {(r <= -3).mean()*100:3.0f}%")

    p(f"돌파 추천 — 2차 추매 방식 비교 (1시간봉 재생, 수수료 왕복 {FEE:.2f}%, 지지 확인 기한 {WIN_D}일)")
    p("수익률·합계·낙폭은 '계획 금액(1차+2차) 대비 %'. 승률 = +0.1% 넘게 번 비율.")
    for i, n in enumerate(names):
        p(f"  {n}")
    secs = [
        ("① 추천 대상 코인, 시장 STOP 아닐 때 (실제 알림)", lambda x: x["grp"] == "base" and x["gate"] != "STOP"),
        ("② 추천 대상 코인, 시장 STOP일 때", lambda x: x["grp"] == "base" and x["gate"] == "STOP"),
        ("③ 추가 코인(wide), STOP 아닐 때 — 과적합 확인", lambda x: x["grp"] == "wide" and x["gate"] != "STOP"),
        ("④ 최근 90일, 추천 대상 코인 전체", lambda x: x["grp"] == "base" and now - x["t"] < 90 * 24 * H),
    ]
    for title, f in secs:
        p(""); p(title)
        for n in names:
            p(f"  {n[:1]} " + summ([x for x in trades[n] if f(x)]))
    p(""); p("⑤ 연도별 평균 (추천 대상, STOP 아닐 때)")
    years = sorted({datetime.fromtimestamp(x["t"] / 1000, KST).year for v in trades.values() for x in v})
    for n in names:
        parts = []
        for y in years:
            r = [x["ret"] for x in trades[n] if x["grp"] == "base" and x["gate"] != "STOP"
                 and datetime.fromtimestamp(x["t"] / 1000, KST).year == y]
            parts.append(f"{y}: {np.mean(r):+.2f}% ({len(r)})" if r else f"{y}: -")
        p(f"  {n[:1]} " + "   ".join(parts))
    p(""); p("⑥ 추매가 실제로 된 경우만 (추천 대상, STOP 아닐 때) — 추매 뒤 성적")
    for n in names:
        if VARIANTS[n] in ("half", "full"):
            continue
        p(f"  {n[:1]} " + summ([x for x in trades[n] if x["grp"] == "base" and x["gate"] != "STOP" and x["add"]]))
    os.makedirs("data/research", exist_ok=True)
    open("data/research/brk_add_bt.txt", "w").write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
