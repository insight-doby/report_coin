"""돌파 추천 — 시장 판단 기준(게이트)을 조이면 성적이 나아지나?
brk_be_bt.py의 데이터·신호·지금 매매 규칙(V0)을 그대로 쓰고, 신호마다 그 시점의 비트·시장 상태를 붙여
게이트 정의별로 성적을 나눠 본다. 결과 → data/research/gate_bt.txt  (공개 시세만)
"""
import os, sys, json, time
from datetime import datetime, timedelta
import numpy as np
sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
import brk_be_bt as B
bot = B.bot
KST, H = B.KST, B.H
V0 = B.VARIANTS["V0 지금 규칙 (+3% 추가 → 바로 평단 손절)"]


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
    # 날짜별 시장 상태 (그날 일봉 마감 기준)
    bd = B.agg(data["BTC"], 24)
    c = bd["c"]
    st = {}
    for k in range(60, len(c)):
        day = datetime.fromtimestamp(bd["t"][k] / 1000, KST).strftime("%Y-%m-%d")
        ma20, ma20p = c[k - 19:k + 1].mean(), c[k - 20:k].mean()
        ma50 = c[k - 49:k + 1].mean()
        st[day] = dict(above20=c[k] > ma20, rising20=ma20 > ma20p, above50=c[k] > ma50,
                       stop=(c[k] < ma20 and ma20 < ma20p), chg7=c[k] / c[k - 7] - 1)
    # 시장 폭: 받은 알트 중 일봉 20일선 위 비율
    above = {}
    for tk, a in data.items():
        if tk == "BTC":
            continue
        d = B.agg(a, 24)
        for k in range(20, len(d["c"])):
            day = datetime.fromtimestamp(d["t"][k] / 1000, KST).strftime("%Y-%m-%d")
            x = above.setdefault(day, [0, 0]); x[1] += 1; x[0] += d["c"][k] > d["c"][k - 19:k + 1].mean()
    for day, (u, n) in above.items():
        if day in st and n >= 20:
            st[day]["breadth"] = u / n

    trades = []
    now = time.time() * 1000
    for tk in coins:
        if tk == "BTC" or tk not in data:
            continue
        h1 = data[tk]
        cand, d = B.signals(tk, h1, cfg)
        dclose = {datetime.fromtimestamp(t / 1000, KST).strftime("%Y-%m-%d"): x for t, x in zip(d["t"], d["c"])}
        busy, last = -1e18, -1e18
        for t_sig, setup, vx in cand:
            if t_sig - last < cfg["cooldown_h"] * H or t_sig < busy:
                continue
            i = int(np.searchsorted(h1[:, 0], t_sig))
            if i >= len(h1):
                continue
            r = B.simulate(h1[i, 0], h1[i, 1], h1, dclose, cfg, V0)
            if r is None:
                continue
            busy = h1[i, 0] + r[2] * H; last = t_sig
            prev = (datetime.fromtimestamp((t_sig - H) / 1000, KST) - timedelta(days=1)).strftime("%Y-%m-%d")
            s = st.get(prev)
            if not s:
                continue
            trades.append(dict(tk=tk, t=t_sig, ret=r[0], grp="base" if tk in base else "wide", **s))

    gates = [
        ("지금: STOP만 쉼 (비트<20일선 & 20일선 하락일 때만 쉼)", lambda x: not x["stop"]),
        ("비트 일봉이 20일선 위 마감", lambda x: x["above20"]),
        ("비트 20일선 위 + 20일선 상승", lambda x: x["above20"] and x["rising20"]),
        ("비트 50일선 위", lambda x: x["above50"]),
        ("비트 20일선 위 + 알트 절반 이상 20일선 위", lambda x: x["above20"] and x.get("breadth", 0) >= 0.5),
        ("비트 20·50일선 모두 위", lambda x: x["above20"] and x["above50"]),
        ("(참고) 지금 기준에서 새로 쉬게 될 구간: STOP 아님 & 비트<20일선", lambda x: (not x["stop"]) and not x["above20"]),
        ("(참고) 아무 거르기 없음", lambda x: True),
    ]
    L = []
    def p(*a):
        s = " ".join(str(z) for z in a); print(s); L.append(s)

    def summ(rows):
        if not rows:
            return "-"
        r = np.array([x["ret"] for x in rows]); cum = np.cumsum(r)
        dd = (cum - np.maximum.accumulate(cum)).min()
        months = len({datetime.fromtimestamp(x["t"] / 1000, KST).strftime("%Y-%m") for x in rows})
        return (f"{len(r):4d}건 평균 {r.mean():+.2f}% 승(+0.5%↑) {(r > 0.5).mean()*100:3.0f}% 합계 {r.sum():+7.1f} "
                f"최대낙폭 {dd:+6.1f} 활동한 달 {months}")
    start = datetime.fromtimestamp(min(x["t"] for x in trades) / 1000, KST).strftime("%Y-%m-%d")
    p(f"시장 판단 기준별 돌파 추천 성적 ({start} ~ {datetime.now(KST):%Y-%m-%d}, 지금 매매 규칙 그대로, 1시간봉 재생)")
    p("수익률·합계·낙폭: 계획 금액(1차+2차) 대비 %. 추천 하나에 100만 원이면 합계 +100 = +100만 원.")
    for title, grp in [("① 추천 대상 코인", "base"), ("② 추가 코인(wide) — 과적합 확인", "wide")]:
        p(""); p(title)
        for name, f in gates:
            p(f"  {name:44s} " + summ([x for x in trades if x["grp"] == grp and f(x)]))
    p(""); p("③ 반기별 평균 (추천 대상 코인)")
    halves = sorted({datetime.fromtimestamp(x["t"] / 1000, KST).strftime("%Y") + ("H1" if datetime.fromtimestamp(x["t"] / 1000, KST).month <= 6 else "H2") for x in trades})
    for name, f in gates[:6]:
        parts = []
        for hlf in halves:
            rr = [x["ret"] for x in trades if x["grp"] == "base" and f(x) and
                  datetime.fromtimestamp(x["t"] / 1000, KST).strftime("%Y") + ("H1" if datetime.fromtimestamp(x["t"] / 1000, KST).month <= 6 else "H2") == hlf]
            parts.append(f"{hlf} {np.mean(rr):+.2f}%({len(rr)})" if rr else f"{hlf} -")
        p(f"  {name[:22]:22s} " + "  ".join(parts))
    p(""); p("④ 최근 90일 (추천 대상 코인)")
    for name, f in gates:
        p(f"  {name:44s} " + summ([x for x in trades if x["grp"] == "base" and f(x) and now - x["t"] < 90 * 24 * H]))
    os.makedirs("data/research", exist_ok=True)
    open("data/research/gate_bt.txt", "w").write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
