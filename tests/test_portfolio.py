import pytest

from investbot.data.markets import PairInfo
from investbot.data.store import CandleStore
from investbot.portfolio import (
    FeeModel,
    Fill,
    OrderRequest,
    Portfolio,
    PortfolioError,
    Rejection,
    SimBroker,
    Side,
)
from investbot.portfolio.broker import round_down

BTC = PairInfo("BTC/EUR", "XBTEUR", "XXBTZEUR", "XBT/EUR", ordermin=0.00006, costmin=0.45, pair_decimals=1, lot_decimals=8)
ETH = PairInfo("ETH/EUR", "ETHEUR", "XETHZEUR", "ETH/EUR", ordermin=0.002, costmin=0.45, pair_decimals=2, lot_decimals=8)
FEES = FeeModel(taker_pct=0.40, maker_pct=0.25, slippage_bps=5)
STRAT = "ma_cross"


def setup(cash=1000.0, fees=FEES):
    return Portfolio(cash), SimBroker(fees, {"BTC/EUR": BTC, "ETH/EUR": ETH})


def buy(pair, amount, ts=0, reason="signal"):
    return OrderRequest(pair, Side.BUY, STRAT, reason, ts, quote_amount=amount)


def sell(pair, qty=None, ts=1, reason="signal"):
    return OrderRequest(pair, Side.SELL, STRAT, reason, ts, quantity=qty)


# -- fees -----------------------------------------------------------------

def test_fee_model_slippage_and_fee():
    assert FEES.fill_price(Side.BUY, 100) == pytest.approx(100.05)
    assert FEES.fill_price(Side.SELL, 100) == pytest.approx(99.95)
    assert FEES.fee(1000) == pytest.approx(4.0)


def test_round_down_is_exact():
    assert round_down(0.3, 8) == 0.3  # naive floor(0.3*1e8)/1e8 gives 0.29999999
    assert round_down(0.123456789, 8) == 0.12345678


# -- buys -----------------------------------------------------------------

def test_buy_books_cash_fee_and_position():
    pf, br = setup()
    fill = br.execute(buy("BTC/EUR", 100), ref_price=50_000, ts=10, portfolio=pf)
    assert isinstance(fill, Fill)
    assert fill.price == pytest.approx(50_025)
    assert fill.quantity == 0.001999  # 100/50025 = 0.0019990005 -> rounded down to lot
    assert fill.notional == pytest.approx(0.001999 * 50_025)
    assert fill.fee == pytest.approx(fill.notional * 0.004)
    assert pf.cash == pytest.approx(1000 - fill.notional - fill.fee)
    pos = pf.position("BTC/EUR")
    assert pos.quantity == 0.001999 and pos.cost_basis == pytest.approx(fill.notional + fill.fee)
    assert pos.strategy == STRAT and pos.opened_ts == 10


def test_buy_is_capped_by_available_cash():
    pf, br = setup(cash=50)
    fill = br.execute(buy("ETH/EUR", 100), 2000, 0, pf)
    assert isinstance(fill, Fill)
    assert fill.notional + fill.fee <= 50
    assert pf.cash == pytest.approx(0, abs=0.01)


@pytest.mark.parametrize(
    "amount,match",
    [(2.0, "ordermin"), (0.40, "ordermin")],
)
def test_buy_below_kraken_minimums_is_rejected(amount, match):
    pf, br = setup()
    res = br.execute(buy("ETH/EUR", amount), 2000, 0, pf)
    assert isinstance(res, Rejection) and match in res.reason
    assert pf.cash == 1000 and not pf.positions


def test_costmin_is_enforced():
    cheap = PairInfo("ETH/EUR", "ETHEUR", "XETHZEUR", "ETH/EUR", ordermin=0.002, costmin=5.0, pair_decimals=2, lot_decimals=8)
    pf = Portfolio(1000)
    br = SimBroker(FEES, {"ETH/EUR": cheap})
    res = br.execute(buy("ETH/EUR", 4.5), 2000, 0, pf)
    assert isinstance(res, Rejection) and "costmin" in res.reason


def test_unknown_pair_and_bad_price_are_rejected():
    pf, br = setup()
    assert isinstance(br.execute(buy("SOL/EUR", 100), 100, 0, pf), Rejection)
    assert isinstance(br.execute(buy("BTC/EUR", 100), 0, 0, pf), Rejection)


# -- sells and PnL --------------------------------------------------------

def test_round_trip_at_flat_price_costs_fees_and_slippage():
    pf, br = setup()
    b = br.execute(buy("ETH/EUR", 100), 2000, 0, pf)
    s = br.execute(sell("ETH/EUR"), 2000, 1, pf)
    expected_pnl = (s.notional - s.fee) - (b.notional + b.fee)
    assert s.realized_pnl == pytest.approx(expected_pnl)
    # ~0.4% x2 fees + ~0.05% x2 slippage on 100 EUR
    assert s.realized_pnl == pytest.approx(-0.90, abs=0.02)
    assert pf.cash == pytest.approx(1000 + expected_pnl)
    assert not pf.positions
    assert pf.fees_paid == pytest.approx(b.fee + s.fee)
    assert pf.realized_pnl == pytest.approx(expected_pnl)


def test_profitable_trade_and_closed_trade_record():
    pf, br = setup()
    b = br.execute(buy("ETH/EUR", 100, ts=100, reason="sma20 crossed above sma50"), 2000, 100, pf)
    s = br.execute(sell("ETH/EUR", ts=200, reason="stop_loss"), 2200, 200, pf)
    (t,) = pf.closed_trades
    assert t.strategy == STRAT and t.exit_reason == "stop_loss"
    assert (t.entry_ts, t.exit_ts) == (100, 200)
    assert t.quantity == b.quantity
    assert t.fees == pytest.approx(b.fee + s.fee)
    assert t.pnl == pytest.approx(s.realized_pnl) and t.pnl > 0
    assert t.pnl_pct == pytest.approx(t.pnl / (b.notional + b.fee) * 100)
    assert s.strategy == STRAT and s.reason == "stop_loss"


def test_partial_sell_then_close():
    pf, br = setup()
    b = br.execute(buy("ETH/EUR", 200), 2000, 0, pf)
    half = round_down(b.quantity / 2, 8)
    s1 = br.execute(sell("ETH/EUR", qty=half), 2100, 1, pf)
    assert s1.quantity == half
    assert pf.position("ETH/EUR").quantity == pytest.approx(b.quantity - half)
    s2 = br.execute(sell("ETH/EUR"), 2100, 2, pf)
    assert not pf.positions
    total = sum(t.pnl for t in pf.closed_trades)
    assert total == pytest.approx((s1.notional - s1.fee) + (s2.notional - s2.fee) - (b.notional + b.fee))
    assert pf.cash == pytest.approx(1000 + total)


def test_sell_leaving_dust_closes_whole_position():
    pf, br = setup()
    b = br.execute(buy("ETH/EUR", 100), 2000, 0, pf)
    s = br.execute(sell("ETH/EUR", qty=b.quantity - 0.001), 2000, 1, pf)
    assert s.quantity == b.quantity and not pf.positions


def test_sell_without_position_is_rejected():
    pf, br = setup()
    res = br.execute(sell("BTC/EUR"), 50_000, 0, pf)
    assert isinstance(res, Rejection) and "long-only" in res.reason


def test_portfolio_refuses_impossible_fills():
    pf = Portfolio(10)
    big = Fill(1, "BTC/EUR", Side.BUY, 1, 50_000, 50_000, 50_000, 200, 0, STRAT, "x")
    with pytest.raises(PortfolioError):
        pf.apply_fill(big)
    with pytest.raises(PortfolioError):
        pf.apply_fill(Fill(2, "BTC/EUR", Side.SELL, 1, 1, 1, 1, 0, 0, STRAT, "x"))


# -- valuation and ids -----------------------------------------------------

def test_equity_and_snapshot():
    pf, br = setup()
    b = br.execute(buy("BTC/EUR", 100), 50_000, 0, pf)
    eq = pf.equity({"BTC/EUR": 55_000})
    assert eq == pytest.approx(pf.cash + b.quantity * 55_000)
    snap = pf.snapshot(5, {"BTC/EUR": 55_000})
    assert snap.equity == pytest.approx(eq) and snap.ts == 5
    assert pf.unrealized_pnl({"BTC/EUR": 55_000}) == pytest.approx(b.quantity * 55_000 - b.notional - b.fee)
    with pytest.raises(PortfolioError, match="no price"):
        pf.equity({})


def test_order_ids_increment_and_rejections_do_not_consume_ids():
    pf, br = setup()
    a = br.execute(buy("BTC/EUR", 100), 50_000, 0, pf)
    br.execute(buy("ETH/EUR", 1), 2000, 0, pf)  # rejected
    b = br.execute(buy("ETH/EUR", 100), 2000, 0, pf)
    assert (a.order_id, b.order_id) == (1, 2)
    assert SimBroker(FEES, {}, next_order_id=42)._new_id() == 42


def test_order_request_validation():
    with pytest.raises(ValueError):
        OrderRequest("BTC/EUR", Side.BUY, STRAT, "", 0)
    with pytest.raises(ValueError):
        OrderRequest("BTC/EUR", Side.BUY, STRAT, "", 0, quote_amount=-5)
    with pytest.raises(ValueError):
        OrderRequest("BTC/EUR", Side.SELL, STRAT, "", 0, quote_amount=5)


def test_pair_metadata_round_trip_in_store():
    s = CandleStore(":memory:")
    s.save_pairs([BTC, ETH])
    assert s.load_pairs(["BTC/EUR", "ETH/EUR"]) == {"BTC/EUR": BTC, "ETH/EUR": ETH}
    with pytest.raises(KeyError, match="investbot pairs"):
        s.load_pairs(["SOL/EUR"])
