"""Overview reads never call a broker, evaluate a strategy or change the book."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import app.models  # noqa: F401
from app.db.base import Base
from app.models import Strategy, StrategySignal, StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperPosition
from app.services.paper_overview import paper_overview
from app.services.target_weight_book import PASSIVE_ARM_TYPE

NOW = datetime(2026, 10, 30, 17, 0, tzinfo=timezone.utc)


@pytest.fixture
def book():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        account = StockPaperAccount(
            broker="alpaca_paper", broker_account_id="overview-test",
            cash=Decimal("9000"), buying_power=Decimal("9000"), equity=Decimal("10000"),
            status="reconciled", costs_known=True, accounting_verified=True,
            reconciliation_required=False, last_reconciled_at=NOW, raw_payload={},
        )
        strategy = Strategy(name="RSI(2)", strategy_type="rsi2_pullback", parameters={},
                            current_status="paper_trading_active")
        db.add_all([account, strategy])
        db.commit()
        with patch("app.services.paper_overview.active_paper_account", return_value=account):
            yield db, account, strategy
    engine.dispose()


def add_holding(db, account, strategy, *, shares=10, fill_shares=None, unknown=False,
                source="test", with_fill=True):
    position = StockPaperPosition(
        account_id=account.id, symbol="SPY", quantity=Decimal(shares),
        average_entry_price=Decimal("100"), current_price=Decimal("110"),
        market_value=Decimal(shares * 110), cost_basis=Decimal(shares * 100),
        unrealized_pl=Decimal(shares * 10), observed_at=NOW, raw_payload={},
    )
    order = StockPaperOrder(
        account_id=account.id, strategy_id=None if unknown else strategy.id,
        client_order_id="overview-entry", symbol="SPY", side="buy", quantity=Decimal(shares),
        status="filled", source=source,
    )
    db.add_all([position, order])
    db.flush()
    if with_fill:
        db.add(StockPaperFill(
            account_id=account.id, order_id=order.id, broker_activity_id="overview-fill",
            symbol="SPY", side="buy", quantity=Decimal(fill_shares or shares),
            price=Decimal("100"), fee=Decimal("0"), cost_known=True, filled_at=NOW,
            raw_payload={},
        ))
    db.commit()
    return position, order


def add_fill(db, account, *, order_id, shares, activity, side="buy", symbol="SPY"):
    db.add(StockPaperFill(
        account_id=account.id, order_id=order_id, broker_activity_id=activity,
        symbol=symbol, side=side, quantity=Decimal(shares), price=Decimal("100"),
        fee=Decimal("0"), cost_known=True, filled_at=NOW, raw_payload={},
    ))
    db.commit()


def evidence_codes(result):
    return [issue["code"] for issue in result["positions"][0]["attribution_evidence"]["issues"]]


def test_exact_fill_attribution_and_broker_values(book):
    db, account, strategy = book
    add_holding(db, account, strategy)
    result = paper_overview(db, now=NOW)
    row = result["positions"][0]
    assert row["strategy"] == "RSI(2)"
    assert row["attribution"] == "attributed"
    assert Decimal(row["quantity"]) == 10
    assert Decimal(row["unrealized_pl"]) == 100
    assert row["unrealized_pl_pct"] == 10
    # No matching durable lot: the owner strategy's time stop, labelled as such.
    assert row["horizon_source"] == "strategy_time_stop"
    assert row["horizon_sessions"] == 10
    # The single buy fill explains the holding, so its time is the entry.
    assert row["entry_at"] == NOW.isoformat()
    assert result["strategies"][0]["open_positions"] == 1
    assert Decimal(result["account"]["exposure"]) == 1100
    evidence = row["attribution_evidence"]
    assert evidence["issues"] == []
    assert Decimal(evidence["unexplained_quantity"]) == 0
    assert evidence["owner_assigned_automatically"] is False
    assert "net exactly" in evidence["summary"]


@pytest.mark.parametrize("unknown,fill_shares", [(True, 10), (False, 9)])
def test_partial_or_unowned_fills_never_hide_the_broker_position(book, unknown, fill_shares):
    db, account, strategy = book
    add_holding(db, account, strategy, unknown=unknown, fill_shares=fill_shares)
    result = paper_overview(db, now=NOW)
    assert len(result["positions"]) == 1
    assert result["positions"][0]["attribution"] == "unknown"
    assert result["positions"][0]["strategy"] is None
    assert result["positions"][0]["entry_at"] is None


def test_imported_external_orders_are_explained_without_assigning_an_owner(book):
    """The production book: every fill traces to a broker_import order with no strategy."""
    db, account, strategy = book
    add_holding(db, account, strategy, unknown=True, source="broker_import")
    db.add(StrategySignal(strategy_id=strategy.id, symbol="SPY", signal_time=NOW, action="BUY",
                          reason="latest signal must not become ownership", features={}))
    db.commit()
    result = paper_overview(db, now=NOW)
    row = result["positions"][0]
    assert row["attribution"] == "unknown" and row["strategy_ids"] == []
    assert evidence_codes(result) == ["external_orders"]
    issue = row["attribution_evidence"]["issues"][0]
    assert issue["fills"] == 1 and Decimal(issue["quantity"]) == 10
    assert "outside this app" in issue["detail"]
    assert "explicit, reviewed attribution record" in issue["proposed_review"]
    assert Decimal(row["attribution_evidence"]["unexplained_quantity"]) == 0
    assert result["strategies"][0]["open_positions"] == 0


def test_missing_order_link_and_wrong_symbol_order_are_distinguished(book):
    db, account, strategy = book
    position, _ = add_holding(db, account, strategy, shares=10, with_fill=False)
    add_fill(db, account, order_id=None, shares=6, activity="orphan")
    other = StockPaperOrder(account_id=account.id, strategy_id=strategy.id, client_order_id="qqq-entry",
                            symbol="QQQ", side="buy", quantity=4, status="filled", source="test")
    db.add(other)
    db.flush()
    add_fill(db, account, order_id=other.id, shares=4, activity="wrong-symbol-link")
    result = paper_overview(db, now=NOW)
    assert evidence_codes(result) == ["missing_order_link"]
    issue = result["positions"][0]["attribution_evidence"]["issues"][0]
    assert issue["fills"] == 2 and Decimal(issue["quantity"]) == 10
    assert result["positions"][0]["attribution"] == "unknown"


def test_unowned_app_fills_including_deleted_strategy_owner(book):
    db, account, strategy = book
    _, order = add_holding(db, account, strategy, shares=10, fill_shares=7, unknown=True, source="manual_control_room")
    ghost = StockPaperOrder(account_id=account.id, strategy_id=999_999, client_order_id="ghost-entry",
                            symbol="SPY", side="buy", quantity=3, status="filled", source="scheduled_paper_signal")
    db.add(ghost)
    db.flush()
    add_fill(db, account, order_id=ghost.id, shares=3, activity="ghost-fill")
    result = paper_overview(db, now=NOW)
    assert evidence_codes(result) == ["unowned_fills"]
    issue = result["positions"][0]["attribution_evidence"]["issues"][0]
    assert issue["fills"] == 2 and Decimal(issue["quantity"]) == 10
    assert "never inference from later signals" in issue["proposed_review"]


def test_quantity_mismatch_reports_uncovered_shares(book):
    db, account, strategy = book
    add_holding(db, account, strategy, shares=10, fill_shares=9)
    result = paper_overview(db, now=NOW)
    assert evidence_codes(result) == ["quantity_mismatch"]
    evidence = result["positions"][0]["attribution_evidence"]
    assert Decimal(evidence["strategy_net_quantity"]) == 9
    assert Decimal(evidence["unexplained_quantity"]) == 1
    assert "1 shares are not covered" in evidence["issues"][0]["detail"]


def test_oversold_strategy_net_is_a_quantity_mismatch(book):
    db, account, strategy = book
    _, order = add_holding(db, account, strategy, shares=10, fill_shares=10)
    second = Strategy(name="IBS", strategy_type="ibs_mean_reversion", parameters={}, current_status="paper_trading_active")
    db.add(second)
    db.flush()
    seller = StockPaperOrder(account_id=account.id, strategy_id=second.id, client_order_id="ibs-sell",
                             symbol="SPY", side="sell", quantity=5, status="filled", source="test")
    buyer = StockPaperOrder(account_id=account.id, strategy_id=strategy.id, client_order_id="rsi-rebuy",
                            symbol="SPY", side="buy", quantity=5, status="filled", source="test")
    db.add_all([seller, buyer])
    db.flush()
    add_fill(db, account, order_id=seller.id, shares=5, side="sell", activity="ibs-sold")
    add_fill(db, account, order_id=buyer.id, shares=5, activity="rsi-rebought")
    result = paper_overview(db, now=NOW)
    assert result["positions"][0]["attribution"] == "unknown"
    assert evidence_codes(result) == ["quantity_mismatch"]
    assert "below zero" in result["positions"][0]["attribution_evidence"]["issues"][0]["detail"]


def test_holding_without_any_fill_history(book):
    db, account, strategy = book
    add_holding(db, account, strategy, with_fill=False)
    result = paper_overview(db, now=NOW)
    assert evidence_codes(result) == ["no_fill_history"]
    evidence = result["positions"][0]["attribution_evidence"]
    assert evidence["fill_count"] == 0
    assert Decimal(evidence["unexplained_quantity"]) == 10
    assert result["positions"][0]["attribution"] == "unknown"


def test_mixed_evidence_lists_every_applicable_diagnostic(book):
    db, account, strategy = book
    _, order = add_holding(db, account, strategy, shares=10, fill_shares=4)
    external = StockPaperOrder(account_id=account.id, strategy_id=None, client_order_id="broker-x",
                               symbol="SPY", side="buy", quantity=3, status="filled", source="broker_import")
    db.add(external)
    db.flush()
    add_fill(db, account, order_id=external.id, shares=3, activity="external-fill")
    add_fill(db, account, order_id=None, shares=1, activity="unlinked-fill")
    result = paper_overview(db, now=NOW)
    assert evidence_codes(result) == ["external_orders", "missing_order_link", "quantity_mismatch"]
    evidence = result["positions"][0]["attribution_evidence"]
    assert Decimal(evidence["strategy_net_quantity"]) == 4
    assert Decimal(evidence["fill_net_quantity"]) == 8
    assert Decimal(evidence["unexplained_quantity"]) == 2
    assert result["positions"][0]["unrealized_pl"] is not None  # verified account keeps P/L


def test_attribution_evidence_never_unmasks_pl_or_mutates(book):
    db, account, strategy = book
    add_holding(db, account, strategy, unknown=True, source="broker_import")
    account.accounting_verified = False
    db.commit()
    statements = []
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(db.bind, "before_cursor_execute", capture)
    try:
        result = paper_overview(db, now=NOW)
    finally:
        event.remove(db.bind, "before_cursor_execute", capture)
    assert result["positions"][0]["unrealized_pl"] is None
    assert evidence_codes(result) == ["external_orders"]
    assert all(s.lstrip().upper().startswith("SELECT") for s in statements)
    assert not db.new and not db.dirty and not db.deleted


def test_unverified_account_still_shows_holdings_but_never_invents_pl(book):
    db, account, strategy = book
    add_holding(db, account, strategy)
    account.accounting_verified = False
    account.status = "halted"
    account.halt_reason = "Reconciliation required"
    account.last_reconciled_at = NOW - timedelta(minutes=10)
    db.commit()
    result = paper_overview(db, now=NOW)
    assert len(result["positions"]) == 1
    assert result["positions"][0]["unrealized_pl"] is None
    assert result["positions"][0]["unrealized_pl_pct"] is None
    # The broker's own mark stays visible, labelled before fees.
    assert Decimal(result["positions"][0]["broker_unrealized_pl"]) == 100
    assert result["positions"][0]["broker_unrealized_pl_pct"] == 10
    assert Decimal(result["account"]["broker_unrealized_pl"]) == 100
    assert result["account"]["pnl_verified"] is False
    assert result["account"]["stale"] is True
    assert result["bot"]["state"] == "Blocked"


def test_empty_is_distinct_from_uninitialized(book):
    db, _, _ = book
    empty = paper_overview(db, now=NOW)
    assert empty["positions"] == []
    assert empty["account"]["status"] == "reconciled"
    assert Decimal(empty["account"]["exposure"]) == 0
    with patch("app.services.paper_overview.active_paper_account", return_value=None):
        unavailable = paper_overview(db, now=NOW)
    assert unavailable["account"]["equity"] is None
    assert unavailable["account"]["exposure"] is None
    assert unavailable["bot"]["state"] == "Not initialized"


def test_persisted_entry_withholding_and_unknown_schedule_are_explicit(book):
    db, account, strategy = book
    db.add(StrategySignal(
        strategy_id=strategy.id, symbol="SPY", signal_time=NOW, action="HOLD",
        reason="BUY withheld", features={"entry_timing": {"withheld_action": "BUY"}},
    ))
    db.commit()
    result = paper_overview(db, now=NOW)
    assert result["strategies"][0]["last_signal"]["withheld"] is True
    # No per-strategy next-run time exists, so none is sent (it only ever read "Unknown").
    assert "next_evaluation_at" not in result["strategies"][0]
    assert "stop_fraction" not in result["bounds"]
    assert result["activity"][0]["kind"] == "withheld"
    assert result["activity"][0]["detail"] == "BUY withheld · entry window"
    assert result["bounds"]["starts_at"] is None


def test_repeated_withheld_buys_show_as_one_activity_row(book):
    db, account, strategy = book
    for minute in range(12):
        for symbol in ("SPY", "QQQ"):
            db.add(StrategySignal(
                strategy_id=strategy.id, symbol=symbol, signal_time=NOW - timedelta(minutes=minute), action="HOLD",
                reason="BUY withheld", features={"entry_timing": {"withheld_action": "BUY"}},
            ))
    db.commit()
    rows = [row for row in paper_overview(db, now=NOW)["activity"] if row["kind"] == "withheld"]
    assert sorted(row["symbol"] for row in rows) == ["QQQ", "SPY"]
    assert all(row["repeats"] == 12 and row["detail"].endswith("· 12 times") for row in rows)


def test_an_open_overview_searches_only_signals_it_has_not_seen(book):
    """A page left open read the details of up to 200,000 signals every 30 seconds to find withheld buys."""
    db, account, strategy = book

    def add(signal_id, symbol, buy=True):
        db.add(StrategySignal(id=signal_id, strategy_id=strategy.id, symbol=symbol, signal_time=NOW, action="HOLD", reason="x",
                              features={"entry_timing": {"withheld_action": "BUY"}} if buy else {}))
        db.commit()

    def shown():
        return [row["symbol"] for row in paper_overview(db, now=NOW)["activity"] if row["kind"] == "withheld"]

    asked = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda c, cur, sql, values, ctx, many:
                 asked.append(values[0]) if "features" in sql and "strategy_signals.id >" in sql and "signal_time" not in sql else None)
    add(1, "SPY"), add(50_000, "QQQ")
    assert sorted(shown()) == ["QQQ", "SPY"]
    add(50_001, "IWM", buy=False), add(50_002, "DIA")
    add(49_999, "GLD")  # written by a slower job: a lower number, saved later
    assert sorted(shown()) == ["DIA", "GLD", "QQQ", "SPY"]
    assert asked[0] <= 0 and asked[1] == 45_000
    # Too old to be recent, and a table that starts again after a restore.
    add(200_500, "XLE")
    assert sorted(shown()) == ["DIA", "GLD", "QQQ", "XLE"]
    db.query(StrategySignal).delete()
    add(1, "TLT")
    assert shown() == ["TLT"]


def _later(minutes):
    return NOW + timedelta(minutes=minutes)


def test_closed_out_external_round_trip_does_not_unattribute_the_current_holding(book):
    """AAPL on 2026-11-12: a QA buy/sell on 09-30 kept a 11-06 strategy holding unattributed."""
    db, account, strategy = book
    position, order = add_holding(db, account, strategy, shares=2)
    qa_buy = StockPaperOrder(account_id=account.id, strategy_id=None, client_order_id="qa-buy",
                             symbol="SPY", side="buy", quantity=Decimal("0.03"), status="filled",
                             source="broker_import")
    qa_sell = StockPaperOrder(account_id=account.id, strategy_id=None, client_order_id="qa-sell",
                              symbol="SPY", side="sell", quantity=Decimal("0.03"), status="filled",
                              source="broker_import")
    db.add_all([qa_buy, qa_sell])
    db.flush()
    for activity, side, order_id, minutes in [("qa-b", "buy", qa_buy.id, -600), ("qa-s", "sell", qa_sell.id, -599)]:
        db.add(StockPaperFill(account_id=account.id, order_id=order_id, broker_activity_id=activity,
                              symbol="SPY", side=side, quantity=Decimal("0.03"), price=Decimal("100"),
                              fee=Decimal("0"), cost_known=True, filled_at=_later(minutes), raw_payload={}))
    db.commit()
    row = paper_overview(db, now=NOW)["positions"][0]
    assert row["attribution"] == "attributed" and row["strategy"] == "RSI(2)"
    assert row["attribution_evidence"]["earlier_fill_count"] == 2
    assert row["attribution_evidence"]["issues"] == []


def test_external_round_trip_inside_the_current_holding_still_fails_closed(book):
    db, account, strategy = book
    add_holding(db, account, strategy, shares=2)
    outside = StockPaperOrder(account_id=account.id, strategy_id=None, client_order_id="outside",
                              symbol="SPY", side="buy", quantity=1, status="filled", source="broker_import")
    db.add(outside)
    db.flush()
    add_fill(db, account, order_id=outside.id, shares=1, activity="outside-buy")
    add_fill(db, account, order_id=outside.id, shares=1, side="sell", activity="outside-sell")
    row = paper_overview(db, now=NOW)["positions"][0]
    assert row["attribution"] == "unknown"
    assert evidence_codes({"positions": [row]}) == ["external_orders"]


def test_cost_probe_share_is_owned_by_the_probe(book):
    db, account, strategy = book
    position, order = add_holding(db, account, strategy, shares=1, unknown=True, source="cost_probe")
    row = paper_overview(db, now=NOW)["positions"][0]
    assert row["attribution"] == "cost_probe"
    assert row["strategy"] == "Cost probe" and row["strategy_ids"] == []
    assert row["attribution_evidence"]["issues"] == []
    assert Decimal(row["attribution_evidence"]["probe_quantity"]) == 1
    assert row["horizon_source"] == "cost_probe"
    assert row["exit_intent"] == "Probe sell at the next probe tick"
    assert row["entry_at"] == NOW.isoformat()


def test_probe_share_next_to_a_strategy_holding_is_multiple(book):
    db, account, strategy = book
    position, _ = add_holding(db, account, strategy, shares=3, fill_shares=2)
    probe = StockPaperOrder(account_id=account.id, strategy_id=None, client_order_id="sp-probe-x",
                            symbol="SPY", side="buy", quantity=1, status="filled", source="cost_probe")
    db.add(probe)
    db.flush()
    add_fill(db, account, order_id=probe.id, shares=1, activity="probe-fill")
    row = paper_overview(db, now=NOW)["positions"][0]
    assert row["attribution"] == "multiple"
    assert row["strategy"] == "RSI(2) / Cost probe"
    assert row["strategy_ids"] == [strategy.id]


def test_target_weight_holding_says_it_holds_to_target(book):
    db, account, strategy = book
    strategy.name, strategy.current_status = "Passive Arm", "target_weight_active"
    strategy.strategy_type = PASSIVE_ARM_TYPE
    db.commit()
    add_holding(db, account, strategy, shares=6)
    row = paper_overview(db, now=NOW)["positions"][0]
    assert row["attribution"] == "attributed"
    assert row["horizon_sessions"] is None
    assert row["horizon_source"] == "target_weight"
    assert row["exit_intent"] == "Held at target weight · rebalanced by the slow book"


def test_read_issues_no_mutating_sql_or_broker_calls(book):
    db, account, strategy = book
    add_holding(db, account, strategy)
    statements = []
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(db.bind, "before_cursor_execute", capture)
    try:
        with patch("app.services.stock_paper_ledger.active_paper_gateway", side_effect=AssertionError("broker call")):
            paper_overview(db, now=NOW)
            paper_overview(db, now=NOW)
    finally:
        event.remove(db.bind, "before_cursor_execute", capture)
    assert statements
    assert all(s.lstrip().upper().startswith("SELECT") for s in statements)
    assert not db.new and not db.dirty and not db.deleted


def test_decisions_report_blockers_and_only_todays_outcomes(book):
    from app.services.stock_paper_autotrader import _record_buy_outcomes
    from app.models import AuditLog
    db, _, _ = book
    _record_buy_outcomes(db, [{"symbol": "SPY", "signal_action": "BUY", "status": "blocked",
                               "reason": "Daily limit reached", "strategy": "Pullback"}], NOW)
    db.query(AuditLog).filter_by(action="buy_signal_outcomes").update({"created_at": NOW.replace(tzinfo=None)})
    evidence = paper_overview(db, now=NOW)["decisions"]
    assert evidence["buys"][0]["reason"] == "Daily limit reached"
    assert "No recovery state recorded" in evidence["blockers"]
    assert paper_overview(db, now=NOW + timedelta(days=1))["decisions"]["buys"] == []


def test_early_close_and_holiday_session(book):
    db, _, _ = book
    early = datetime(2026, 11, 27, 17, 59, tzinfo=timezone.utc)
    with patch("app.services.strategy_execution_policy.settings.paper_daily_bar_entry_window_end_minutes", 375):
        result = paper_overview(db, now=early)
    assert result["session"]["entry_end"].startswith("2026-11-27T18:00")
    assert result["session"]["state"] == "open"
    holiday = paper_overview(db, now=datetime(2026, 11, 26, 17, tzinfo=timezone.utc))
    assert holiday["session"]["state"] == "closed"
    assert holiday["session"]["entry_end"] is None


def test_viewer_route_is_explicitly_classified():
    from app.core.security import READ_PATHS
    assert "/stock-paper/overview" in READ_PATHS


def test_multiple_owners_and_other_account_fills(book):
    db, account, strategy = book
    _, order = add_holding(db, account, strategy, fill_shares=6)
    second = Strategy(name="IBS", strategy_type="ibs_mean_reversion", parameters={},
                      current_status="paper_trading_candidate")
    db.add(second)
    db.flush()
    order2 = StockPaperOrder(
        account_id=account.id, strategy_id=second.id, client_order_id="other-strategy",
        symbol="SPY", side="buy", quantity=Decimal(4), status="filled", source="test",
    )
    db.add(order2)
    db.flush()
    db.add(StockPaperFill(
        account_id=account.id, order_id=order2.id, broker_activity_id="second-fill",
        symbol="SPY", side="buy", quantity=Decimal(4), price=Decimal(100),
        fee=Decimal(0), cost_known=True, filled_at=NOW, raw_payload={},
    ))
    db.commit()
    result = paper_overview(db, now=NOW)
    assert result["positions"][0]["attribution"] == "multiple"
    assert result["positions"][0]["strategy_ids"] == [strategy.id, second.id]
    assert [s["open_positions"] for s in result["strategies"]] == [1, 1]
    # A second broker account must never contaminate the active book.
    other = StockPaperAccount(
        broker="tradier_sandbox", broker_account_id="other-account",
        cash=0, buying_power=0, equity=0, raw_payload={},
    )
    db.add(other)
    db.flush()
    db.add(StockPaperFill(
        account_id=other.id, order_id=None, broker_activity_id="foreign-fill",
        symbol="SPY", side="buy", quantity=1000, price=100,
        cost_known=False, filled_at=NOW, raw_payload={},
    ))
    db.commit()
    assert paper_overview(db, now=NOW)["positions"] == result["positions"]


def test_full_attribution_history_is_not_limited_to_display_tail(book):
    db, account, strategy = book
    _, order = add_holding(db, account, strategy, shares=250, fill_shares=1)
    db.add_all([StockPaperFill(
        account_id=account.id, order_id=order.id, broker_activity_id=f"extra-{i}",
        symbol="SPY", side="buy", quantity=1, price=100,
        cost_known=False, filled_at=NOW, raw_payload={},
    ) for i in range(249)])
    db.commit()
    result = paper_overview(db, now=NOW)
    assert result["positions"][0]["attribution"] == "attributed"
    assert len(result["activity"]) == 12


def test_durable_lot_exit_metadata_and_partial_sales(book):
    from app.models import StockPaperTrialLot
    db, account, strategy = book
    position, order = add_holding(db, account, strategy)
    order.stop_price = Decimal("98")
    db.add(StockPaperTrialLot(
        trial_id="isolated-test-trial", symbol="SPY", entry_decision_id=1,
        entry_order_id=order.id, quantity=10, entry_session="2026-10-29",
        planned_horizon_sessions=5, stop_fraction=Decimal("0.02"),
        exited_quantity=0,
    ))
    db.commit()
    row = paper_overview(db, now=NOW)["positions"][0]
    assert row["sessions_held"] == 1
    assert row["horizon_sessions"] == 5
    assert row["exit_intent"] == "Horizon exit · session 5"
    assert Decimal(row["stop_price"]) == 98
    assert row["entry_at"] is not None
    # The same symbol in an unrelated lot must not change the active lot.
    db.add(StockPaperTrialLot(
        trial_id="old-test-trial", symbol="SPY", entry_decision_id=2,
        quantity=99, entry_session="2020-01-01", planned_horizon_sessions=99,
        stop_fraction=Decimal("0.9"), exited_quantity=0,
    ))
    db.commit()
    assert paper_overview(db, now=NOW)["positions"][0] == row


def test_equity_curve_is_chronological_and_survives_halt(book):
    from app.models import StockPaperEquitySnapshot
    db, account, _ = book
    for i, equity in enumerate(["100", "101", "99"]):
        db.add(StockPaperEquitySnapshot(
            account_id=account.id, cash=1, equity=Decimal(equity), buying_power=1,
            observed_at=NOW - timedelta(hours=3 - i), raw_payload={},
        ))
    account.status = "halted"
    db.commit()
    curve = paper_overview(db, now=NOW)["equity_curve"]
    assert [Decimal(p["equity"]) for p in curve] == [100, 101, 99]
    assert curve[0]["observed_at"] < curve[-1]["observed_at"]


def test_multi_buy_holding_reports_entry_after_last_flat_and_the_working_stop(book):
    """2026-11-09: holdings built from several buys showed entry, horizon and stop as Unknown."""
    db, account, strategy = book
    position, first = add_holding(db, account, strategy, shares=6, with_fill=False)

    def fill(order, side, shares, at, activity):
        db.add(StockPaperFill(
            account_id=account.id, order_id=order.id, broker_activity_id=activity, symbol="SPY",
            side=side, quantity=Decimal(shares), price=Decimal("100"), fee=Decimal("0"),
            cost_known=True, filled_at=at, raw_payload={},
        ))

    # An earlier round trip, flat again, then two buys that make up today's 6 shares.
    fill(first, "buy", 2, NOW - timedelta(days=9), "old-buy")
    fill(first, "sell", 2, NOW - timedelta(days=8), "old-sell")
    second = StockPaperOrder(account_id=account.id, strategy_id=strategy.id, client_order_id="second",
                             symbol="SPY", side="buy", quantity=Decimal(4), status="filled", source="test")
    stop_leg = StockPaperOrder(account_id=account.id, strategy_id=strategy.id, client_order_id="stop-leg",
                               symbol="SPY", side="sell", quantity=Decimal(6), status="accepted",
                               source="test", order_type="stop", leg_role="stop_loss", stop_price=Decimal("97"))
    db.add_all([second, stop_leg])
    db.flush()
    fill(first, "buy", 2, NOW - timedelta(days=3), "new-buy-1")
    fill(second, "buy", 4, NOW - timedelta(days=1), "new-buy-2")
    db.commit()

    row = paper_overview(db, now=NOW)["positions"][0]
    assert row["attribution"] == "attributed"
    assert row["entry_at"] == (NOW - timedelta(days=3)).isoformat()
    assert row["sessions_held"] is not None
    assert row["horizon_sessions"] is not None and row["horizon_source"] == "strategy_time_stop"
    assert row["stop_price"] is not None and Decimal(row["stop_price"]) == Decimal("97")


def test_equity_curve_spans_the_whole_history_not_the_newest_365_snapshots(book):
    """2026-11-09: snapshots every minute made the 365-row chart cover about a day and a half."""
    from app.models import StockPaperEquitySnapshot
    from app.services.equity_curve import equity_curve_points

    db, account, _ = book
    start = NOW - timedelta(days=40)
    minute = timedelta(minutes=3)
    stamp, rows = start, []
    while stamp <= NOW:
        rows.append(StockPaperEquitySnapshot(account_id=account.id, cash=Decimal(0), equity=Decimal(100000),
                                             buying_power=Decimal(0), observed_at=stamp, raw_payload={}))
        stamp += minute if stamp > NOW - timedelta(days=2) else timedelta(hours=6)
    db.add_all(rows)
    db.commit()

    points = equity_curve_points(db, account.id, now=NOW)
    assert points[0][0].date() == start.date()  # the first day is kept
    assert points[-1][0] == NOW  # the newest snapshot is always kept
    assert [p[0] for p in points] == sorted(p[0] for p in points)
    days = {p[0].date() for p in points if p[0] < NOW - timedelta(days=2)}
    assert len(days) >= 38  # one end-of-day point per older day
    assert len(points) < 300  # 15-minute buckets for the last two days, not every snapshot


def test_a_holding_says_how_many_shares_have_no_stop_loss(book):
    """A holding whose stop was gone showed only its planned exit ("Horizon exit")."""
    db, account, strategy = book
    _, entry = add_holding(db, account, strategy)

    def warning():
        db.commit()
        return paper_overview(db, now=NOW)["positions"][0]["stop_warning"]

    def leg(shares, **values):
        values = {"order_type": "stop", "leg_role": "stop_loss", "status": "new", "side": "sell", "source": "test",
                  "strategy_id": strategy.id} | values
        row = StockPaperOrder(account_id=account.id, symbol="SPY", quantity=Decimal(shares),
                              client_order_id=f"leg-{db.query(StockPaperOrder).count()}", **values)
        db.add(row)
        return row

    assert warning() == "No stop-loss"
    target = leg(10, order_type="limit", leg_role="take_profit", parent_order_id=entry.id)
    assert warning() == "No stop-loss", "a take-profit does not stop a loss"
    stop = leg(4, parent_order_id=entry.id)
    assert warning() == "Stop-loss on 4 of 10 shares"
    stop.quantity = Decimal(10)
    assert warning() is None
    stop.status = target.status = "cancelled"
    assert warning() == "No stop-loss"
    for gone in ("replaced", "done_for_day"):  # the stop repair does not count these either
        stop.status = gone
        assert warning() == "No stop-loss"
        assert paper_overview(db, now=NOW)["positions"][0]["stop_price"] is None
    stop.status = "held"  # waits at the broker beside the take-profit
    assert warning() is None
    stop.status = "cancelled"
    sale = leg(4, order_type="limit", leg_role=None)
    assert warning() is None, "the app is selling it"
    sale.status = "cancelled"
    by_hand = leg(10, leg_role=None)
    assert warning() is None, "a stop placed by hand at the broker counts too"
    by_hand.quantity = Decimal(7)
    assert warning() == "Stop-loss on 7 of 10 shares"
    # One more share was bought and sold by the cost test: it protects nothing and is not missing one.
    for side in ("buy", "sell"):
        leg(1, side=side, source="cost_probe", strategy_id=None, order_type="limit", leg_role=None, status="filled")
    assert warning() == "Stop-loss on 7 of 10 shares"


def test_a_test_share_sold_by_another_order_hides_no_missing_stop(book):
    """It counted as the cost test's own share for ever, so a later holding of one share showed no warning."""
    from app.services import cost_probes

    db, account, strategy = book
    _, entry = add_holding(db, account, strategy)
    probe = StockPaperOrder(account_id=account.id, symbol="SPY", quantity=Decimal(1), client_order_id=cost_probes.probe_client_order_id("b"),
                            side="buy", source="cost_probe", order_type="limit", status="filled")
    db.add(probe)
    db.query(StockPaperPosition).one().quantity = entry.quantity = Decimal(1)
    db.query(StockPaperFill).one().quantity = Decimal(1)
    db.flush()
    cost_probes._audit(db, cost_probes.ACTION_BUY, {"buy_key": "b", "sell_key": "s", "buy_order_id": probe.id, "symbol": "SPY"}, "bought")
    db.commit()
    assert paper_overview(db, now=NOW)["positions"][0]["stop_warning"] is None  # the one share held is the test's
    cost_probes._audit(db, cost_probes.ACTION_CLOSED_ELSEWHERE, {"buy_key": "b"}, "sold")
    db.commit()
    assert paper_overview(db, now=NOW)["positions"][0]["stop_warning"] == "No stop-loss"


def test_holdings_that_never_carry_a_stop_get_no_warning(book):
    db, account, strategy = book
    strategy.strategy_type, strategy.current_status = PASSIVE_ARM_TYPE, "target_weight_active"
    _, order = add_holding(db, account, strategy)
    with patch("app.services.target_weight_book.book_symbols", return_value=frozenset({"SPY"})):
        db.commit()
        assert paper_overview(db, now=NOW)["positions"][0]["stop_warning"] is None
    order.source, order.strategy_id = "cost_probe", None
    db.commit()
    assert paper_overview(db, now=NOW)["positions"][0]["stop_warning"] is None
