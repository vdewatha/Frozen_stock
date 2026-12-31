"""Mistakes in the entry rules that the existing tests did not notice (12-31 deliberate-mistake run).

Each test here fails when one of those single-character mistakes is made:
fees added instead of taken off, a gate that opens when the market state is
unknown, a daily count that reads the wrong orders, or a limit off by one at
its exact edge.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.models.stock_paper import StockPaperOrder
from app.services import entry_protections as rules
from app.services.entry_protections import EntryProtections, FillRecord, ProtectionConfig, reconstruct_trades
from app.services.intraday_data import session_bounds
from app.services.stock_paper_ledger import EXPLORATION_SOURCE
from tests.test_entry_protections import CFG, ET, NOW, _seed_account, _seed_order, _stop, _trade, sqlite_db  # noqa: F401


def _fill(side, price, minutes, *, fee="0", strategy="s", order_id=None, quantity="1"):
    return FillRecord("SPY", side, Decimal(quantity), Decimal(price), NOW + timedelta(minutes=minutes),
                      Decimal(fee), order_id or minutes, strategy)


def test_fees_reduce_the_result_on_both_sides():
    _, trades = reconstruct_trades([_fill("buy", "100", 1, fee="2"), _fill("sell", "110", 2, fee="3")])
    assert [row.net_pnl for row in trades] == [Decimal("5")]


def test_a_sell_that_closes_one_lot_exactly_leaves_the_next_strategy_alone():
    events, trades = reconstruct_trades([
        _fill("buy", "100", 1, strategy="a"), _fill("buy", "100", 2, strategy="b"),
        _fill("sell", "90", 3, strategy="a")])
    assert [row.strategies for row in events] == [("a",)] and [row.strategy for row in trades] == ["a"]


def test_a_sell_keeps_its_own_strategy_when_it_closes_another_ones_lot():
    events, _ = reconstruct_trades([_fill("buy", "100", 1, strategy="a"), _fill("sell", "90", 2, strategy="b")])
    assert events[0].strategies == ("b", "a")


def test_a_worthless_account_has_no_known_drawdown():
    assert rules.session_drawdown(Decimal("0"), [], Decimal("0")) is None


def test_each_pause_covers_its_window_edge_and_ends_exactly_on_time():
    # The oldest stop sits exactly on the six-hour edge and still counts.
    assert rules.stoploss_guard_block([_stop(360), _stop(100), _stop(30)], "macd_momentum", NOW, CFG)
    assert rules.stoploss_guard_block([_stop(300), _stop(200), _stop(120)], "macd_momentum", NOW, CFG) is None
    cooldown = ProtectionConfig(exit_cooldown_minutes=30)
    assert rules.cooldown_block([_stop(29)], "SPY", NOW, cooldown)
    assert rules.cooldown_block([_stop(30)], "SPY", NOW, cooldown) is None
    low = ProtectionConfig(low_profit_trades=2, low_profit_lock_minutes=120)
    losses = [_trade(-5, 3), _trade(-5, 2)]
    assert rules.low_profit_block(losses, "SPY", "macd_momentum", NOW - timedelta(minutes=1), low)
    assert rules.low_profit_block(losses, "SPY", "macd_momentum", NOW, low) is None


def test_trades_that_net_exactly_nothing_do_not_lock_the_symbol():
    low = ProtectionConfig(low_profit_trades=2, low_profit_lock_minutes=600)
    assert rules.low_profit_block([_trade(-5, 3), _trade(5, 2)], "SPY", "macd_momentum", NOW, low) is None


def test_a_strategy_with_no_money_allocated_has_no_drawdown_lock():
    config = ProtectionConfig(strategy_drawdown_trades=2, strategy_drawdown_lock_pct=Decimal("0.01"),
                              strategy_drawdown_lock_sessions=5)
    losses = [_trade(-500, 3), _trade(-500, 2)]
    assert rules.strategy_drawdown_state(losses, "macd_momentum", NOW, config, Decimal("1000"))
    assert rules.strategy_drawdown_state(losses, "macd_momentum", NOW, config, Decimal("-1000")) is None


def test_an_unknown_market_state_blocks_the_gated_strategy():
    protections = EntryProtections(NOW, CFG, bounds=session_bounds(NOW.astimezone(ET).date()), market_gates={"macd_momentum": 200})
    assert "market state unavailable" in protections.market_gate_block("macd_momentum")["reason"]
    assert protections.market_gate_block("another") is None


def test_the_summary_names_a_block_that_covers_the_whole_cycle():
    bounds = session_bounds(NOW.astimezone(ET).date())
    assert "cycle_block" in EntryProtections(bounds[0] + timedelta(minutes=1), CFG, bounds=bounds).summary()
    assert "cycle_block" in EntryProtections(NOW, CFG, bounds=bounds, drawdown=Decimal("0.5")).summary()
    assert "cycle_block" not in EntryProtections(NOW, CFG, bounds=bounds, drawdown=Decimal("0")).summary()


def test_the_loader_reads_equity_and_fills_from_the_first_moment_it_should(sqlite_db):  # noqa: F811
    from app.models.stock_paper import StockPaperEquitySnapshot

    account = _seed_account(sqlite_db, equity="98000", last_equity="98000")
    opened = session_bounds(NOW.astimezone(ET).date())[0]
    sqlite_db.add(StockPaperEquitySnapshot(account_id=account.id, cash=Decimal("1"), equity=Decimal("100000"),
                                           buying_power=Decimal("1"), observed_at=opened, raw_payload={}))
    _seed_order(sqlite_db, account, id=1, side="buy", strategy_id=3, at=NOW - timedelta(days=rules.HISTORY_DAYS))
    _seed_order(sqlite_db, account, id=2, side="sell", strategy_id=3, at=NOW - timedelta(minutes=5))
    sqlite_db.commit()
    loaded = rules.load_entry_protections(sqlite_db, account, now=NOW, rules={}, type_by_id={3: "macd_momentum"})
    assert loaded.load_error is None and loaded.drawdown == Decimal("0.02")
    assert [row.net_pnl for row in loaded.trades] == [Decimal("-3")]


def _exploring(db, account, *, id, side="buy", at=NOW, status="filled", source=EXPLORATION_SOURCE):
    db.add(StockPaperOrder(id=id, account_id=account.id, strategy_id=3, client_order_id=f"x{id}", symbol="SPY",
                           side=side, quantity=Decimal("1"), status=status, source=source, created_at=at, updated_at=at))


def test_todays_exploration_count_reads_todays_live_buys_only(sqlite_db):  # noqa: F811
    account = _seed_account(sqlite_db)
    opened = session_bounds(NOW.astimezone(ET).date())[0]
    _exploring(sqlite_db, account, id=1, at=opened)
    _exploring(sqlite_db, account, id=2)
    _exploring(sqlite_db, account, id=3, at=opened - timedelta(minutes=1))
    _exploring(sqlite_db, account, id=4, side="sell")
    _exploring(sqlite_db, account, id=5, status="cancelled")
    _exploring(sqlite_db, account, id=6, source="scheduled_paper_signal")
    sqlite_db.commit()

    def caps(per_strategy, per_sector):
        return rules.load_exploration_date_caps(
            sqlite_db, account, now=NOW, type_by_id={3: "macd_momentum"}, sector_of=lambda _symbol: "tech",
            per_strategy=per_strategy, per_sector=per_sector)

    for limits in ((3, 3), (3, 0), (0, 3)):  # one limit on its own must still count
        loaded = caps(*limits)
        assert loaded.load_error is None
        assert loaded.by_strategy == {"macd_momentum": 2} and loaded.by_sector == {"tech": 2}, limits
