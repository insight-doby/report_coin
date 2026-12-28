"""추세 추종 가상 매매 테스트 — 판단, 가상 체결, 하루 한 번, 안전장치(1회 상한·누적 손실 정지·비상 정지), 실제 주문 없음."""
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))
os.environ.update(BITHUMB_ACCESS_KEY="a", BITHUMB_SECRET_KEY="b", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
import coinbot as c

import pytest
SENT = []
CLOCK = {"t": c.datetime(2026, 12, 29, 0, 5, tzinfo=c.KST).timestamp()}
MKT = {"closes": {"BTC": [100.0] * 25, "ETH": [10.0] * 25}, "px": {"BTC": 100.0, "ETH": 10.0}}
CALLS = []


def bget(path, params=None, private=True):
    CALLS.append((path, private))
    assert not private, "가상 매매는 계좌(비공개) API를 쓰면 안 됨"
    if path == "/v1/candles/days":
        coin = params["market"][4:]
        today = c.kst(c.now_ts()).date()
        cl = MKT["closes"][coin]
        rows = []
        for i, v in enumerate(cl):          # 마지막 값 = 어제(완성), 오늘 진행 중인 봉도 하나 섞어 둠
            d = today - c.timedelta(days=len(cl) - i)
            rows.append({"candle_date_time_kst": f"{d}T00:00:00", "opening_price": v, "trade_price": v})
        rows.append({"candle_date_time_kst": f"{today}T00:00:00", "opening_price": 1e9, "trade_price": 1e9})
        return list(reversed(rows))
    raise AssertionError(path)


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    monkeypatch.setattr(c, "send", lambda t: SENT.append(t))
    monkeypatch.setattr(c, "now_ts", lambda: CLOCK["t"])
    monkeypatch.setattr(c, "bget", bget)
    monkeypatch.setattr(c, "fetch_prices", lambda coins: {k: MKT["px"][k] for k in coins})


def fresh():
    SENT.clear()
    db = c.DB(os.path.join(tempfile.mkdtemp(), "t.db"))
    return db, c.TrendPaper(db)


def test_decide_and_replay():
    assert c.trend_decide([1.0] * 19) is None
    hold, close, ma, gap = c.trend_decide([1.0] * 19 + [2.0])
    assert hold and abs(ma - 1.05) < 1e-9 and gap > 0
    assert not c.trend_decide([2.0] * 19 + [1.0])[0]
    q, spent = c.trend_fill("buy", 100.0, krw=10000)
    assert spent == 10000 and q < 100 and q > 99.8
    _, got = c.trend_fill("sell", 100.0, qty=100)
    assert 9995 > got > 9985
    rows = [(f"d{i}", 100 + i, 100 + i) for i in range(60)]            # 계속 오르면 한 번 사서 들고 감
    final, buys, mdd, bh = c.trend_replay(rows, 1000.0)
    assert buys == 1 and final > 1000 and mdd > -1


def test_buy_sell_once_per_day_and_no_private_api():
    db, tp = fresh()
    tp.save(tp.state())
    MKT["closes"]["BTC"] = [100.0] * 24 + [110.0]; MKT["px"]["BTC"] = 111.0     # 어제 종가가 평균 위 → 매수
    MKT["closes"]["ETH"] = [10.0] * 24 + [9.0]                                  # 평균 아래 → 현금
    msgs = tp.run_daily()
    s = tp.state()
    assert s["sleeves"]["BTC"]["qty"] > 0 and s["sleeves"]["ETH"]["qty"] == 0
    assert any("BTC 가상 매수" in m for m in msgs) and "실제 주문 아님" in SENT[-1]
    assert tp.run_daily() is None                                               # 같은 날 두 번 안 함
    assert all(not p for _, p in CALLS)
    CLOCK["t"] += 86400                                                         # 다음날 자정 뒤: 평균 아래로
    MKT["closes"]["BTC"] = [110.0] * 24 + [100.0]; MKT["px"]["BTC"] = 101.0
    msgs = tp.run_daily()
    s = tp.state()
    assert s["sleeves"]["BTC"]["qty"] == 0 and any("BTC 가상 매도" in m for m in msgs)
    assert s["trades"][-1]["side"] == "sell" and s["trades"][-1]["pnl"] < 0
    assert "가상 매매 중" in tp.status_text() and "BTC" in tp.brief_line()


def test_window_and_pause_and_drawdown_stop():
    db, tp = fresh()
    tp.save(tp.state())
    CLOCK["t"] = c.datetime(2027, 1, 5, 14, 0, tzinfo=c.KST).timestamp()       # 자정 판단 시각이 지났으면 매매 안 함
    MKT["closes"]["BTC"] = [100.0] * 24 + [110.0]; MKT["px"]["BTC"] = 111.0
    assert tp.run_daily() is None and tp.state()["sleeves"]["BTC"]["qty"] == 0
    CLOCK["t"] = c.datetime(2027, 1, 6, 0, 10, tzinfo=c.KST).timestamp()
    tp.set_paused(True)
    tp.run_daily()
    assert tp.state()["sleeves"]["BTC"]["qty"] == 0                             # 정지 중엔 매수 안 함
    tp.set_paused(False)
    CLOCK["t"] += 86400
    tp.run_daily()
    assert tp.state()["sleeves"]["BTC"]["qty"] > 0
    CLOCK["t"] += 86400                                                         # 폭락: 계좌 -15% 넘으면 자동 정지
    MKT["px"]["BTC"] = 40.0; MKT["closes"]["BTC"] = [100.0] * 24 + [120.0]
    tp.run_daily()
    assert tp.state()["paused"] and "자동으로 멈췄어요" in SENT[-1]


def test_order_cap():
    db, tp = fresh()
    s = tp.state(); s["sleeves"]["BTC"]["cash"] = 10_000_000; tp.save(s)
    CLOCK["t"] = c.datetime(2027, 2, 1, 0, 5, tzinfo=c.KST).timestamp()
    MKT["closes"]["BTC"] = [100.0] * 24 + [110.0]; MKT["px"]["BTC"] = 111.0
    tp.run_daily()
    s = tp.state()
    assert s["trades"][-1]["krw"] <= c.TREND_MAX_ORDER and s["sleeves"]["BTC"]["cash"] >= 10_000_000 - c.TREND_MAX_ORDER


def test_commands_route():
    db, tp = fresh()
    b = c.Bot.__new__(c.Bot); b.db = db
    b.handle("추세")
    assert "가상 매매 중" in SENT[-1]
    b.handle("정지")
    assert tp.state()["paused"] and "멈췄어요" in SENT[-1]
    b.handle("재개")
    assert not tp.state()["paused"]


def test_no_order_function():
    src = open(os.path.join(os.path.dirname(__file__), "..", "server", "coinbot.py"), encoding="utf-8").read()
    start = src.index("# ───────────────────────── 추세 추종 자동매매")
    end = src.index("# ───────────────────────── 호가·체결 실시간 기록")
    block = src[start:end]
    assert "/v1/orders" not in block and "bpost" not in block and "private=True" not in block
