"""비트·이더 20일선 추세 추종 — '언제/얼마나 자주 확인하나'에 따라 결과가 바뀌나?
1시간봉(빗썸, 가능한 가장 긴 기간)으로
 A) 일봉 마감 시각을 바꿔 보기 (KST 0시 / 9시(세계 기준 0시) / 4·8·12·16·20시)
 B) 확인 주기를 바꿔 보기 (하루 1번 / 4시간 / 2시간 / 1시간마다, 20일 평균은 같은 길이)
 C) 자주 확인 + 여유폭(±1%, ±2%)으로 가짜 신호 줄이기
신호 확인 시점 종가로 판단 → 다음 1시간봉 시가에 매매. 수수료+미끄러짐 편도 0.1%.
결과 → data/research/tf_bt.txt   (공개 시세만)
"""
import os, sys, time
from datetime import datetime, timedelta, timezone
import numpy as np
sys.path.insert(0, os.path.join(os.getcwd(), "tools"))
os.environ.setdefault("DAYS_BACK", "2100")
import brk_be_bt as B

KST, H = B.KST, B.H
FEE = 0.10


def run(h1, check_every_h, anchor_h, ma_bars_h, band=0.0):
    """check_every_h 시간마다(KST anchor_h 기준 정렬) 그 시점 종가와 '최근 20일' 평균(ma_bars_h 시간 간격 샘플)을 비교.
    ma: 같은 확인 간격의 종가 20일치 평균. band: 위 band% 넘으면 매수, 아래 band% 넘으면 매도."""
    t, o, c = h1[:, 0], h1[:, 1], h1[:, 4]
    hr = ((t + 9 * H) // H) % 24
    # 확인 시점 = 그 시각에 끝나는 1시간봉 (hour+1 이 anchor 기준 check_every 배수)
    is_chk = ((hr + 1 - anchor_h) % check_every_h) == 0
    idx = np.where(is_chk)[0]
    n = int(20 * 24 / check_every_h)
    chk_c = c[idx]
    cash, units, pos = 1.0, 0.0, False
    eq = np.empty(len(c)); trades = 0
    want_at = {}
    for j in range(n, len(idx)):
        m = chk_c[j - n + 1:j + 1].mean()
        px = chk_c[j]
        if pos:
            w = not (px < m * (1 - band / 100))
        else:
            w = px > m * (1 + band / 100)
        want_at[idx[j] + 1] = w
    start = idx[n] + 1 if len(idx) > n else len(c)
    for i in range(len(c)):
        if i in want_at:
            w = want_at[i]
            if w and not pos:
                units = cash * (1 - FEE / 100) / o[i]; cash = 0; pos = True; trades += 1
            elif not w and pos:
                cash = units * o[i] * (1 - FEE / 100); units = 0; pos = False
        eq[i] = cash + units * c[i]
    return eq[start:], t[start:], trades


def stats(eq, t, trades):
    yrs = (t[-1] - t[0]) / (365.25 * 24 * H)
    cagr = eq[-1] / eq[0]
    cagr = cagr ** (1 / yrs) - 1
    dd = (eq / np.maximum.accumulate(eq) - 1).min()
    per_y = trades / yrs
    ys = {}
    for e, tt in zip(eq, t):
        ys[datetime.fromtimestamp(tt / 1000, KST).year] = e
    prev, parts = eq[0], []
    for y in sorted(ys):
        parts.append(f"{y} {(ys[y] / prev - 1) * 100:+.0f}%"); prev = ys[y]
    return f"연 {cagr*100:+6.1f}%  최대낙폭 {dd*100:6.1f}%  매수 {per_y:4.1f}번/년", " ".join(parts)


def main():
    out = []
    def p(*a):
        s = " ".join(str(x) for x in a); print(s); out.append(s)
    p("비트·이더 20일선 추세 추종 — 확인 시각·주기 비교 (빗썸 1시간봉, 수수료+미끄러짐 편도 0.1%, 다음 1시간봉 시가 매매)")
    for tk in ["BTC", "ETH"]:
        _, h1 = B.fetch_h1(tk)
        if h1 is None:
            p(tk, "데이터 없음"); continue
        t0 = datetime.fromtimestamp(h1[0, 0] / 1000, KST); t1 = datetime.fromtimestamp(h1[-1, 0] / 1000, KST)
        bh = h1[:, 4] / h1[0, 4]
        p(f"\n━━ {tk} ({t0:%Y-%m-%d} ~ {t1:%Y-%m-%d}) ━━")
        s, y = stats(bh, h1[:, 0], 1); p(f"  {'그냥 들고 있기':30s} {s}"); p(f"  {'':30s}   {y}")
        p("[A] 하루 1번, 일봉 마감 시각만 바꿈")
        for a in [0, 4, 8, 9, 12, 16, 20]:
            eq, t, tr = run(h1, 24, a, 24)
            s, y = stats(eq, t, tr)
            p(f"  {f'KST {a:02d}시 마감' + (' (빗썸 일봉)' if a == 0 else ' (세계 기준 일봉)' if a == 9 else ''):30s} {s}")
            p(f"  {'':30s}   {y}")
        p("[B] 확인 주기 (20일 평균은 같은 기간)")
        for every in [24, 12, 4, 2, 1]:
            eq, t, tr = run(h1, every, 0, every)
            s, y = stats(eq, t, tr)
            p(f"  {f'{every}시간마다 확인':30s} {s}"); p(f"  {'':30s}   {y}")
        p("[C] 자주 확인 + 여유폭 (평균보다 n% 넘게 위면 매수, n% 넘게 아래면 매도)")
        for every in [24, 4, 1]:
            for band in [1, 2]:
                eq, t, tr = run(h1, every, 0, every, band)
                s, y = stats(eq, t, tr)
                p(f"  {f'{every}시간마다 ±{band}%':30s} {s}"); p(f"  {'':30s}   {y}")
    os.makedirs("data/research", exist_ok=True)
    open("data/research/tf_bt.txt", "w").write("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
