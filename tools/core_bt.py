"""핵심 전략 후보 검증 (빗썸 일봉, 가능한 가장 긴 기간)
1) 추세 추종: 이동평균 위면 보유, 아래면 현금 — 그냥 들고 있기와 비교
2) 목표 수익형: 매주 +2% / 매달 +5% 되면 팔고 쉬기 (손절 여러 가지, 비트 추세 거르기 유무)
결과 → data/research/core_bt.txt   (공개 시세만, 주문·계좌·키 없음)
"""
import os, sys, time, requests
from datetime import datetime, timedelta, timezone
import numpy as np

KST = timezone(timedelta(hours=9))
FEE = 0.10          # 편도 % (수수료 0.04 + 미끄러짐 여유)
COINS = ["BTC", "ETH", "XRP", "SOL", "DOGE"]
S = requests.Session()


def get(url, params):
    for i in range(5):
        try:
            r = S.get(url, params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(1 + i)
    return None


def fetch_days(tk):
    rows, to = [], None
    for _ in range(40):
        p = {"market": f"KRW-{tk}", "count": 200}
        if to:
            p["to"] = to
        j = get("https://api.bithumb.com/v1/candles/days", p)
        if not isinstance(j, list) or not j:
            break
        rows += j
        to = j[-1]["candle_date_time_kst"].replace("T", " ")
        if len(j) < 200:
            break
        time.sleep(0.05)
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r["candle_date_time_kst"]):
        k = r["candle_date_time_kst"][:10]
        if k in seen:
            continue
        seen.add(k)
        out.append((k, r["opening_price"], r["high_price"], r["low_price"], r["trade_price"]))
    today = datetime.now(KST).strftime("%Y-%m-%d")
    out = [x for x in out if x[0] < today]          # 완성된 일봉만
    return out


def stats(eq, dates, inmkt=None, trades=None):
    eq = np.asarray(eq); yrs = (datetime.fromisoformat(dates[-1]) - datetime.fromisoformat(dates[0])).days / 365.25
    cagr = eq[-1] ** (1 / yrs) - 1 if yrs > 0 else 0
    dd = (eq / np.maximum.accumulate(eq) - 1).min()
    s = f"연 {cagr*100:+6.1f}%  최대낙폭 {dd*100:6.1f}%  최종 {eq[-1]:6.2f}배"
    if inmkt is not None:
        s += f"  보유기간 {inmkt*100:3.0f}%"
    if trades is not None:
        s += f"  매매 {trades}번"
    return s


def yearly(eq, dates):
    out, prev = [], 1.0
    ys = sorted({d[:4] for d in dates})
    for y in ys:
        idx = [i for i, d in enumerate(dates) if d[:4] == y]
        e = eq[idx[-1]]
        out.append(f"{y} {(e / prev - 1)*100:+.0f}%")
        prev = e
    return " ".join(out)


def ma(arr, n):
    out = np.full(len(arr), np.nan)
    cs = np.cumsum(np.insert(arr, 0, 0))
    out[n - 1:] = (cs[n:] - cs[:-n]) / n
    return out


def trend(rows, n, filt=None):
    """종가가 n일선 위면 다음날 시가에 사고, 아래면 다음날 시가에 판다. filt: 날짜→bool 추가 조건."""
    d = [r[0] for r in rows]; o = np.array([r[1] for r in rows]); c = np.array([r[4] for r in rows])
    m = ma(c, n) if n else None
    eq, cash, pos, units = [], 1.0, False, 0.0
    inm, trades = 0, 0
    for i in range(len(rows)):
        if i > 0:
            want = True if n == 0 else (not np.isnan(m[i - 1]) and c[i - 1] > m[i - 1])
            if filt is not None:
                want = want and filt.get(d[i - 1], False)
            if want and not pos:
                units = cash * (1 - FEE / 100) / o[i]; cash = 0; pos = True; trades += 1
            elif not want and pos:
                cash = units * o[i] * (1 - FEE / 100); units = 0; pos = False
        inm += pos
        eq.append(cash + units * c[i])
    return eq, d, inm / len(rows), trades


def target(rows, period, tgt, stop, filt=None):
    """기간(주/월) 첫날 시가에 사서 +tgt% 지정가 매도, 손절 -stop%(None=없음), 안 되면 기간 마지막 종가에 매도.
    같은 날 목표와 손절 둘 다 닿으면 손절로 계산(보수적). filt: 직전 날짜 기준 진입 허용."""
    d = [r[0] for r in rows]
    key = (lambda s: datetime.fromisoformat(s).isocalendar()[:2]) if period == "w" else (lambda s: s[:7])
    groups, cur, ck = [], [], None
    for i, s in enumerate(d):
        k = key(s)
        if k != ck and cur:
            groups.append(cur); cur = []
        ck = k; cur.append(i)
    if cur:
        groups.append(cur)
    eq_v, eq_d, rets, hits, skipped = 1.0, [], [], 0, 0
    eqs = []
    for g in groups:
        i0 = g[0]
        if i0 == 0 or (period == "w" and len(g) < 7) or (period == "m" and len(g) < 28):
            continue
        if filt is not None and not filt.get(d[i0 - 1], False):
            skipped += 1; eqs.append(eq_v); eq_d.append(d[g[-1]]); continue
        entry = rows[i0][1]; tp = entry * (1 + tgt / 100); sl = entry * (1 - stop / 100) if stop else None
        out = None
        for i in g:
            h, l = rows[i][2], rows[i][3]
            if sl is not None and l <= sl:
                out = min(sl, rows[i][1]) if i != i0 else sl; break
            if h >= tp:
                out = tp; hits += 1; break
        if out is None:
            out = rows[g[-1]][4]
        r = (out / entry) * (1 - FEE / 100) ** 2 - 1
        rets.append(r); eq_v *= 1 + r; eqs.append(eq_v); eq_d.append(d[g[-1]])
    rets = np.array(rets)
    return eqs, eq_d, rets, hits, skipped


def main():
    data = {tk: fetch_days(tk) for tk in COINS}
    L = []
    def p(*a):
        s = " ".join(str(z) for z in a); print(s); L.append(s)
    btc = data["BTC"]
    bc = np.array([r[4] for r in btc]); bd = [r[0] for r in btc]
    btc50 = ma(bc, 50)
    btc_up50 = {bd[i]: (not np.isnan(btc50[i]) and bc[i] > btc50[i]) for i in range(len(bd))}
    btc20 = ma(bc, 20)
    btc_up20 = {bd[i]: (not np.isnan(btc20[i]) and bc[i] > btc20[i]) for i in range(len(bd))}

    p(f"핵심 전략 후보 검증 — 빗썸 일봉, 수수료+미끄러짐 편도 {FEE}%, 신호는 종가, 매매는 다음날 시가")
    for tk in COINS:
        rows = data[tk]
        if len(rows) < 400:
            p(f"\n{tk}: 데이터 부족 ({len(rows)}일)"); continue
        p(f"\n━━ {tk} ({rows[0][0]} ~ {rows[-1][0]}, {len(rows)}일) ━━")
        p("[1] 추세 추종")
        for name, n, f in [("그냥 들고 있기", 0, None), ("20일선 위면 보유", 20, None), ("50일선 위면 보유", 50, None),
                           ("100일선 위면 보유", 100, None), ("200일선 위면 보유", 200, None), ("20주선(140일) 위면 보유", 140, None)] + \
                          ([] if tk == "BTC" else [("비트가 50일선 위일 때만 보유", 0, btc_up50),
                                                   ("자기 50일선 위 + 비트 50일선 위", 50, btc_up50)]):
            eq, d, inm, tr = trend(rows, n, f)
            p(f"  {name:26s} {stats(eq, d, inm, tr)}")
            p(f"  {'':26s}   {yearly(eq, d)}")
        p("[2] 목표 수익형 (기간 첫날 시가 매수 → 목표 지정가 / 손절 / 기간 끝 종가)")
        for per, tgt, label in [("w", 2, "매주 +2%"), ("m", 5, "매달 +5%")]:
            for stop in ([None, 3, 5] if per == "w" else [None, 5, 10]):
                for fname, f in [("항상", None), ("비트 50일선 위일 때만", btc_up50)]:
                    eqs, ed, rets, hits, sk = target(rows, per, tgt, stop, f)
                    if len(rets) == 0:
                        continue
                    nm = f"{label} 손절{'없음' if stop is None else '-' + str(stop) + '%'} {fname}"
                    p(f"  {nm:34s} {stats(eqs, ed)}  목표달성 {hits/len(rets)*100:3.0f}%  평균 {rets.mean()*100:+.2f}%  "
                      f"최악 {rets.min()*100:+.1f}%  쉰 기간 {sk}")
                    p(f"  {'':34s}   {yearly(np.array(eqs), ed)}")
    os.makedirs("data/research", exist_ok=True)
    open("data/research/core_bt.txt", "w").write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
