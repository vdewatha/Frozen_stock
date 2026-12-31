"""Trade lifecycle review: what happened to each paper position after entry, and under exit rules fixed in advance."""
import inspect
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.core.security import required_role
from app.db.base import Base
from app.models import MarketPrice, Strategy
from app.models import StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperTrial, StockPaperTrialLot
from app.services import trade_lifecycle as life
from app.services.exchange_sessions import is_nyse_session
from app.services.stock_paper_ledger import active_paper_broker_name

FIRST = date(2026, 6, 1)
DAYS = [FIRST + timedelta(days=i) for i in range(120) if is_nyse_session(FIRST + timedelta(days=i))][:70]
ENTRY = 30                # index of the entry session in DAYS
UTC = timezone.utc


def at(day: date, hour: int = 15) -> datetime:
    return datetime(day.year, day.month, day.day, hour, 0, tzinfo=UTC)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        life._CACHE.clear()
        yield session


def add_bars(db, symbol, bars):
    """``bars``: {day index: (open, high, low, close)}; every other day is a flat 100 with a 1-point range."""
    for index, day in enumerate(DAYS):
        open_, high, low, close = bars.get(index, (100, 100.5, 99.5, 100))
        db.add(MarketPrice(symbol=symbol, price_date=day, open=Decimal(str(open_)), high=Decimal(str(high)),
                           low=Decimal(str(low)), close=Decimal(str(close)), volume=1_000_000, source="test"))


def add_position(db, n, symbol, *, entry=100.0, exit_=None, exit_index=None, reason="horizon", trial="trial-a"):
    buy = StockPaperOrder(account_id=1, client_order_id=f"b{n}", symbol=symbol, side="buy", quantity=Decimal("10"),
                          status="filled", source="test")
    db.add(buy)
    db.flush()
    lot = StockPaperTrialLot(trial_id=trial, symbol=symbol, entry_decision_id=n, entry_order_id=buy.id,
                             quantity=Decimal("10"), entry_session=DAYS[ENTRY].isoformat(), exit_reason=reason if exit_ else None)
    db.add(lot)
    db.flush()
    db.add(StockPaperFill(account_id=1, order_id=buy.id, broker_activity_id=f"fb{n}", symbol=symbol, side="buy",
                          quantity=Decimal("10"), price=Decimal(str(entry)), cost_known=True, filled_at=at(DAYS[ENTRY]), raw_payload={}))
    if exit_ is not None:
        sell = StockPaperOrder(account_id=1, client_order_id=f"s{n}", symbol=symbol, side="sell", quantity=Decimal("10"),
                               status="filled", source="test", trial_lot_id=lot.id)
        db.add(sell)
        db.flush()
        db.add(StockPaperFill(account_id=1, order_id=sell.id, broker_activity_id=f"fs{n}", symbol=symbol, side="sell",
                              quantity=Decimal("10"), price=Decimal(str(exit_)), cost_known=True,
                              filled_at=at(DAYS[exit_index], 19), raw_payload={}))
    return lot


def add_trial(db, trial_id, name):
    strategy = Strategy(name=name, strategy_type="x", parameters={})
    db.add(strategy)
    db.flush()
    db.add(StockPaperTrial(id=trial_id, binding_id=1, actor="test", status="running", policy={}, lineage={},
                           baseline_equity=Decimal("1000"), peak_equity=Decimal("1000"), strategy_id=strategy.id))


# The path: up to 108 on day 2, down to 94 on day 4, sold at 97 on day 5, back to 103 five sessions later.
PATH = {ENTRY: (100, 101, 99.5, 100.5), ENTRY + 1: (100.5, 104, 100, 103), ENTRY + 2: (103, 108, 102, 106),
        ENTRY + 3: (106, 106.5, 98, 99), ENTRY + 4: (99, 99.5, 94, 96), ENTRY + 5: (96, 98, 95.5, 97),
        ENTRY + 6: (97, 99, 96.5, 98.5), ENTRY + 10: (102, 103.5, 101.5, 103)}


def one_position(db):
    add_bars(db, "AAPL", PATH)
    add_bars(db, "SPY", {ENTRY: (400, 402, 399, 401), ENTRY + 5: (404, 409, 403, 408)})
    add_trial(db, "trial-a", "Dip buyer")
    add_position(db, 1, "AAPL", exit_=97.0, exit_index=ENTRY + 5, reason="stop")
    db.commit()


def test_one_position_is_measured_from_entry_to_exit(db):
    one_position(db)
    view = life.build(db)
    assert view["status"] == "ok" and view["research_only"] is True
    assert view["counts"] == {"closed": 1, "open": 0, "without_bars": 0}
    row = view["positions"][0]
    path = row["path"]
    assert row["strategy"] == "Dip buyer" and row["status"] == "closed" and row["exit_reason"] == "stop"
    assert path["sessions_held"] == 6 and path["result"] == -0.03
    assert path["best"] == 0.08 and path["sessions_to_best"] == 2
    assert path["worst"] == -0.06 and path["sessions_to_worst"] == 4
    assert path["kept_share"] == -0.375 and path["given_back"] == 0.11
    # closes 100.5, 103, 106, 99, 96, 97: three of six under the entry price
    assert path["sessions_under_water"] == 3 and path["under_water_share"] == 0.5
    assert path["spy_same_days"] == 0.02 and path["against_spy"] == -0.05
    assert path["dollars"] == -30.0 and path["dollars_against_spy"] == -50.0
    assert path["after_exit"] == {"1": round(98.5 / 97 - 1, 5), "5": round(103 / 97 - 1, 5)}
    closed = view["closed"]
    assert closed["losers_that_were_up_1pct"] == 1 and closed["rose_after_exit_5_share"] == 1.0
    assert view["by_strategy"][0]["name"] == "Dip buyer" and view["by_exit"][0]["name"] == "stop"


def test_exit_rules_fixed_in_advance_start_the_session_after_entry(db):
    one_position(db)
    rules = life.build(db)["positions"][0]["policies"]
    assert rules["time_3"] == {"return": -0.01, "sessions": 3, "how": "time"}
    assert rules["time_5"] == {"return": -0.03, "sessions": 5, "how": "time"}
    # day 2's high of 108 passes the 6% target
    assert rules["fixed_3_6"] == {"return": 0.06, "sessions": 2, "how": "target"}
    # 10% is never reached; day 4's low of 94 passes the 5% stop
    assert rules["fixed_5_10"] == {"return": -0.05, "sessions": 4, "how": "stop"}
    # highest 108: the trail sits at 102.6 and day 3's low of 98 crosses it
    assert rules["trail_5"] == {"return": round(108 * 0.95 / 100 - 1, 5), "sessions": 3, "how": "stop"}
    # flat days before entry have a 1-point range: stop 98, target 104, reached on day 1
    assert rules["atr_2_4"] == {"return": 0.04, "sessions": 1, "how": "target"}


def test_a_day_that_touches_stop_and_target_counts_as_the_stop_and_a_gap_fills_at_the_open():
    both = [(date(2026, 1, 2), 100, 107, 96, 101)]
    assert life.policy_exit(life.POLICIES[3], 100.0, both, None) == {"return": pytest.approx(-0.03), "sessions": 1, "how": "stop"}
    gap = [(date(2026, 1, 2), 92, 93, 90, 91)]
    assert life.policy_exit(life.POLICIES[3], 100.0, gap, None) == {"return": pytest.approx(-0.08), "sessions": 1, "how": "stop"}
    up = [(date(2026, 1, 2), 109, 110, 108, 109)]
    assert life.policy_exit(life.POLICIES[3], 100.0, up, None) == {"return": pytest.approx(0.09), "sessions": 1, "how": "target"}
    # nothing touched and the window not over: no verdict yet
    quiet = [(date(2026, 1, 2), 100, 101, 99, 100)] * 5
    assert life.policy_exit(life.POLICIES[3], 100.0, quiet, None) is None
    assert life.policy_exit(life.POLICIES[3], 100.0, quiet * 4, None) == {"return": 0.0, "sessions": 20, "how": "time"}
    assert life.policy_exit(life.POLICIES[6], 100.0, quiet, None) is None  # no range known
    assert life.policy_exit(life.POLICIES[0], 100.0, quiet[:2], None) is None


def test_rules_are_compared_with_the_real_exits_on_the_same_positions(db):
    one_position(db)
    add_bars(db, "MSFT", {ENTRY + 1: (100, 103, 99.8, 102), ENTRY + 2: (102, 105, 101, 104), ENTRY + 3: (104, 107, 103, 106)})
    add_position(db, 2, "MSFT", exit_=106.0, exit_index=ENTRY + 3, reason="horizon")
    db.commit()
    view = life.build(db)
    table = {row["id"]: row for row in view["policies"]}
    three = table["time_3"]
    assert three["positions"] == 2 and three["entry_days"] == 1
    assert three["mean"] == round((-0.01 + 0.06) / 2, 5) and three["actual_mean"] == round((-0.03 + 0.06) / 2, 5)
    assert three["difference"] == 0.01 and three["better_share"] == 0.5 and three["t"] is None
    assert view["ceiling"] == {"positions": 2, "mean": round((0.08 + 0.07) / 2, 5)}
    assert "ceiling" in view["ceiling_note"] and "not a result" in view["ceiling_note"]


def test_open_positions_are_marked_at_the_last_close_and_missing_bars_are_said(db):
    add_bars(db, "AAPL", PATH)
    add_bars(db, "SPY", {})
    add_position(db, 1, "AAPL")
    add_position(db, 2, "NOBARS")
    db.commit()
    view = life.build(db)
    assert view["counts"] == {"closed": 0, "open": 2, "without_bars": 1}
    rows = {row["symbol"]: row for row in view["positions"]}
    held = rows["AAPL"]
    assert held["status"] == "open" and held["strategy"] == "Unattributed" and held["exit_price"] is None
    assert held["path"]["sessions_held"] == len(DAYS) - ENTRY and held["path"]["result"] == 0.0
    assert "after_exit" not in held["path"]
    assert rows["NOBARS"]["path"] is None and rows["NOBARS"]["why"] == "no daily bar for the entry session"
    assert view["policies"][0]["positions"] == 0


def test_nothing_is_written_and_the_database_is_asked_a_handful_of_times(db):
    one_position(db)
    before = {table.name: db.execute(select(func.count()).select_from(table)).scalar() for table in Base.metadata.sorted_tables}
    statements = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    life.build(db)
    assert len(statements) <= 7             # six, and one look for the paper account
    assert not [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert not db.new and not db.dirty
    after = {table.name: db.execute(select(func.count()).select_from(table)).scalar() for table in Base.metadata.sorted_tables}
    assert before == after
    source = inspect.getsource(life)
    for word in ("db.add", "db.commit", "db.delete", "db.flush", "exit_reason =", "stop_fraction ="):
        assert word not in source


def test_empty_failure_cache_and_role(db, monkeypatch):
    assert life.build(db)["status"] == "no positions"
    one_position(db)
    first = life.lifecycle_view(db)
    assert first["status"] == "ok" and life.lifecycle_view(db) is first
    life._CACHE.clear()

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(life, "build", broken)
    view = life.lifecycle_view(db)
    assert view["status"] == "unavailable" and "RuntimeError" in view["reason"]
    assert required_role("GET", "/stock-paper/trade-lifecycle") == "viewer"


def test_the_paper_accounts_own_trades_are_followed_not_only_trial_lots(db):
    """Seen on production: 61 closed trades, and this screen said "no positions", because they are not trial lots."""
    add_bars(db, "AAPL", PATH)
    add_bars(db, "KO", {})
    add_bars(db, "XLF", {})
    add_bars(db, "VOO", {})
    add_bars(db, "SPY", {ENTRY: (400, 402, 399, 401), ENTRY + 5: (404, 409, 403, 408)})
    account = StockPaperAccount(broker=active_paper_broker_name(), broker_account_id="acct", currency="USD", cash=Decimal("50000"),
                                buying_power=Decimal("50000"), equity=Decimal("100000"), last_equity=Decimal("100000"),
                                status="reconciled", raw_payload={})
    strategy = Strategy(name="Dip buyer", strategy_type="x", parameters={})
    db.add_all([account, strategy])
    db.flush()

    def order(n, symbol, side, source, **more):
        row = StockPaperOrder(account_id=account.id, client_order_id=f"o{n}", symbol=symbol, side=side, quantity=Decimal("10"),
                              status="filled", source=source, **more)
        db.add(row)
        db.flush()
        return row

    def filled(n, row, price, index, hour=15):
        db.add(StockPaperFill(account_id=account.id, order_id=row.id, broker_activity_id=f"f{n}", symbol=row.symbol, side=row.side,
                              quantity=Decimal("10"), price=Decimal(str(price)), cost_known=True, filled_at=at(DAYS[index], hour),
                              raw_payload={}))

    buy = order(1, "AAPL", "buy", "scheduled_paper_signal", strategy_id=strategy.id, order_class="bracket")
    filled(1, buy, 100, ENTRY)
    filled(2, order(2, "AAPL", "sell", "scheduled_paper_signal", leg_role="stop_loss", parent_order_id=buy.id), 97, ENTRY + 5, 19)
    filled(3, order(3, "KO", "buy", "paper_exploration", strategy_id=strategy.id), 100, ENTRY)        # still held
    probe = order(4, "XLF", "buy", "cost_probe")                                                      # a cost probe is not a trade
    filled(4, probe, 100, ENTRY)
    filled(5, order(5, "XLF", "sell", "cost_probe"), 100, ENTRY, 16)
    filled(6, order(6, "VOO", "buy", "target_weight_book"), 100, ENTRY)                               # nor is the slow book
    db.commit()
    view = life.build(db)
    assert view["status"] == "ok" and view["counts"] == {"closed": 1, "open": 1, "without_bars": 0}
    rows = {row["symbol"]: row for row in view["positions"]}
    assert set(rows) == {"AAPL", "KO"}
    closed = rows["AAPL"]
    assert closed["strategy"] == "Dip buyer" and closed["status"] == "closed" and closed["exit_reason"] == "stop"
    assert closed["path"]["result"] == -0.03 and closed["path"]["best"] == 0.08 and closed["path"]["sessions_held"] == 6
    assert rows["KO"]["status"] == "open" and rows["KO"]["exit_reason"] is None
    assert view["by_strategy"][0]["name"] == "Dip buyer" and view["by_exit"][0]["name"] == "stop"
    assert not db.new and not db.dirty


def test_an_open_position_counts_the_shares_already_sold_at_what_they_fetched(db):
    """Six of ten shares sold at 120, the last close back at 100: a gain of $120, not nothing."""
    add_bars(db, "AAPL", {ENTRY + 5: (118, 121, 117, 120)})
    add_bars(db, "SPY", {})
    add_trial(db, "trial-a", "Dip buyer")
    lot = add_position(db, 1, "AAPL")
    sell = StockPaperOrder(account_id=1, client_order_id="part", symbol="AAPL", side="sell", quantity=Decimal("6"),
                           status="filled", source="test", trial_lot_id=lot.id)
    db.add(sell)
    db.flush()
    db.add(StockPaperFill(account_id=1, order_id=sell.id, broker_activity_id="part", symbol="AAPL", side="sell",
                          quantity=Decimal("6"), price=Decimal("120"), cost_known=True, filled_at=at(DAYS[ENTRY + 5], 19),
                          raw_payload={}))
    db.commit()
    view = life.build(db)
    row = view["positions"][0]
    assert row["status"] == "open" and row["path"]["dollars"] == 120.0 and row["path"]["result"] == 0.12
    assert view["open"]["dollars"] == 120.0
