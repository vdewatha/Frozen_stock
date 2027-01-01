"""Each limit of the two pre-trade gates refuses on its own, at its edge, and nothing else does."""
import pytest

from app.services.risk import PortfolioState, StrategyState, approve_target_weight_order, approve_trade

NAN, INF = float("nan"), float("inf")
BUY = {"symbol": "SPY", "strategy": "1", "action": "BUY", "confidence": 0.58, "proposed_exposure": 0.01}
# A book just inside every limit.
BOOK = dict(daily_drawdown=0.0299, open_positions_count=19, kill_switch_enabled=False,
            open_positions_by_symbol={"SPY": 0.09, "AAA": 0.90}, open_positions_by_strategy={"1": 4, "2": 9})
STRATEGY = dict(status="paper_trading_active", drawdown=0.0999, consecutive_losses=4)
SLOW_BUY = {"symbol": "SGOV", "action": "BUY", "order_tag": "target_weight", "proposed_exposure": 0.01}


def _scheduled(signal=None, book=None, strategy=None, rules=None):
    return approve_trade(BUY | (signal or {}), PortfolioState(**BOOK | (book or {})),
                         StrategyState(**STRATEGY | (strategy or {})), rules)


def _slow(signal=None, book=None, rules=None, exempt=False):
    return approve_target_weight_order(SLOW_BUY | (signal or {}), PortfolioState(**BOOK | {
        "open_positions_by_symbol": {"SGOV": 0.09, "VOO": 0.90}} | (book or {})), rules, exemption_active=exempt)


def test_a_purchase_just_inside_every_limit_is_approved():
    assert _scheduled()[0] and _slow()[0] and _slow(exempt=True)[0]


@pytest.mark.parametrize("change, reason", [
    (dict(book={"kill_switch_enabled": True}), "kill switch"),
    (dict(rules={"paper_only": False}), "Live trading is disabled"),
    (dict(strategy={"status": "paused"}), "not active"),
    (dict(signal={"action": "HOLD"}), "not actionable"),
    (dict(signal={"confidence": 0.5799}), "Confidence below"),
    (dict(signal={"confidence": None}), "confidence is missing"),
    (dict(book={"daily_drawdown": 0.03}), "Daily drawdown limit"),
    (dict(book={"daily_drawdown": NAN}), "Daily drawdown is unknown"),
    (dict(strategy={"drawdown": 0.10}), "Strategy drawdown limit"),
    (dict(strategy={"drawdown": None}), "Strategy drawdown is unknown"),
    (dict(strategy={"consecutive_losses": 5}), "consecutive-loss"),
    (dict(book={"open_positions_count": 20}), "too many open positions"),
    (dict(book={"open_positions_by_strategy": {"1": 5}}), "Strategy has too many"),
    (dict(book={"open_positions_by_symbol": {"AAA": NAN}}), "exposure is not finite"),
    (dict(signal={"proposed_exposure": INF}), "finite non-negative"),
    (dict(signal={"proposed_exposure": -0.01}), "finite non-negative"),
    (dict(book={"open_positions_by_symbol": {"SPY": 0.10}}), "Symbol exposure limit reached"),
    (dict(signal={"proposed_exposure": 0.0101}), "exceed the symbol exposure"),
    (dict(book={"open_positions_by_symbol": {"AAA": 1.0}}), "Gross exposure limit reached"),
    (dict(book={"open_positions_by_symbol": {"AAA": 0.995}}), "exceed the gross exposure"),
])
def test_each_limit_refuses_a_scheduled_purchase(change, reason):
    approved, said = _scheduled(**change)
    assert not approved and reason.lower() in said.lower()


@pytest.mark.parametrize("change, reason", [
    (dict(signal={"order_tag": None}), "not tagged"),
    (dict(book={"kill_switch_enabled": True}), "kill switch"),
    (dict(rules={"paper_only": False}), "Live trading is disabled"),
    (dict(signal={"action": "HOLD"}), "not actionable"),
    (dict(book={"daily_drawdown": 0.03}), "Daily drawdown limit"),
    (dict(book={"daily_drawdown": NAN}), "Daily drawdown is unknown"),
    (dict(book={"open_positions_by_symbol": {"VOO": NAN}}), "exposure is not finite"),
    (dict(signal={"proposed_exposure": None}), "finite non-negative"),
    (dict(signal={"proposed_exposure": -0.01}), "finite non-negative"),
    (dict(book={"open_positions_by_symbol": {"VOO": 0.995}}), "exceed the gross exposure"),
])
def test_each_limit_refuses_a_slow_book_purchase_even_with_its_exemption(change, reason):
    for exempt in (True, False):
        approved, said = _slow(**change, exempt=exempt)
        assert not approved and reason.lower() in said.lower()


def test_without_its_exemption_the_slow_book_has_the_ordinary_two_caps():
    above_one_percent = {"signal": {"proposed_exposure": 0.0101}, "book": {"open_positions_by_symbol": {}}}
    above_ten_percent = {"book": {"open_positions_by_symbol": {"SGOV": 0.0901}}}
    for change, reason in ((above_one_percent, "Risk-per-trade"), (above_ten_percent, "symbol exposure")):
        approved, said = _slow(**change)
        assert not approved and reason in said
        assert _slow(**change, exempt=True)[0]


def test_a_sale_is_possible_over_the_limits_but_not_with_the_kill_switch_on():
    over = {"daily_drawdown": 0.5, "open_positions_by_symbol": {"SGOV": 0.9, "VOO": 0.9}}
    assert _slow({"action": "SELL"}, over)[0]
    assert not _slow({"action": "SELL"}, over | {"kill_switch_enabled": True})[0]
