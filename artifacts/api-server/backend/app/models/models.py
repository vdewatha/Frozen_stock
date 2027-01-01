from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import JSON, BigInteger, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, Numeric, String, Text, UniqueConstraint, func, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class Asset(Base):
    __tablename__ = "assets"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    name: Mapped[Optional[str]] = mapped_column(String(255))
    asset_type: Mapped[str] = mapped_column(String(32), default="stock")
    sector: Mapped[Optional[str]] = mapped_column(String(128))
    industry: Mapped[Optional[str]] = mapped_column(String(128))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class MarketPrice(Base):
    __tablename__ = "market_prices"
    __table_args__ = (
        UniqueConstraint(
            "symbol", "price_date", "source",
            name="uq_market_prices_symbol_date_source",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    price_date: Mapped[date] = mapped_column(Date, index=True)
    open: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    high: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    low: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    close: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    adjusted_close: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    volume: Mapped[Optional[int]] = mapped_column(BigInteger)
    source: Mapped[str] = mapped_column(String(64), default="unknown")
    imported_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class IntradayBar(Base):
    __tablename__ = "intraday_bars"
    __table_args__ = (
        UniqueConstraint(
            "symbol", "timeframe", "opened_at", "provider",
            name="uq_intraday_bar_provider",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    timeframe: Mapped[str] = mapped_column(String(8), default="1m")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    open: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    high: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    low: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    close: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    volume: Mapped[int] = mapped_column(BigInteger)
    provider: Mapped[str] = mapped_column(String(32), default="tradier")
    feed_class: Mapped[str] = mapped_column(String(32), default="sip")
    exchange_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Latest authenticated provider observation. This is separate from
    # ingested_at, which preserves the original research-bar observation time.
    last_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class IntradayNoTradeInterval(Base):
    """Provider-verified regular-session minute with no printed bar.

    Partial-venue feeds such as Alpaca IEX only publish a minute bar when that
    venue traded. A closed minute that an authenticated re-query still returns
    without a bar, while bars exist on both sides, is recorded here so gap
    accounting can tell it apart from an outage. It is deliberately not an
    ``IntradayBar``: no price is fabricated and research/training readers of
    ``intraday_bars`` never see it.
    """

    __tablename__ = "intraday_no_trade_intervals"
    __table_args__ = (
        UniqueConstraint(
            "symbol", "timeframe", "opened_at", "provider",
            name="uq_intraday_no_trade_provider",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False, default="1m")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    feed_class: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False, default="provider_returned_no_bar")
    # Authenticated provider re-query that returned no bar for this minute.
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    query_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    query_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Real bars that bracket the no-trade run and prove the feed was live. For
    # reason "quiet_while_feed_live" (longer runs and session edges, judged
    # after the close) other symbols' bars are the proof, and the session open
    # or close stands in where this symbol has no bar on that side.
    previous_bar_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    next_bar_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_minutes: Mapped[int] = mapped_column(Integer, nullable=False)


class CorporateAction(Base):
    __tablename__ = "corporate_actions"
    __table_args__ = (UniqueConstraint("symbol", "action_type", "ex_date", "value", name="uq_corporate_action"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    action_type: Mapped[str] = mapped_column(String(32))
    ex_date: Mapped[date] = mapped_column(Date, index=True)
    value: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    provider: Mapped[str] = mapped_column(String(32), default="alpaca")
    raw_payload: Mapped[Optional[dict]] = mapped_column(JSON)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class NewsArticle(Base):
    __tablename__ = "news_articles"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[Optional[str]] = mapped_column(String(16), index=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    source: Mapped[Optional[str]] = mapped_column(String(128))
    title: Mapped[Optional[str]] = mapped_column(Text)
    url: Mapped[Optional[str]] = mapped_column(Text)
    summary: Mapped[Optional[str]] = mapped_column(Text)
    sentiment_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4))
    relevance_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4))
    raw_payload: Mapped[Optional[dict]] = mapped_column(JSON)


class EconomicIndicator(Base):
    __tablename__ = "economic_indicators"
    __table_args__ = (UniqueConstraint("indicator_name", "observation_date", name="uq_economic_indicator_name_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    indicator_name: Mapped[str] = mapped_column(String(128), index=True)
    observation_date: Mapped[date] = mapped_column(Date, index=True)
    value: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    unit: Mapped[Optional[str]] = mapped_column(String(64))
    source: Mapped[Optional[str]] = mapped_column(String(128))
    raw_payload: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class MarketRegime(Base):
    __tablename__ = "market_regimes"

    id: Mapped[int] = mapped_column(primary_key=True)
    regime_date: Mapped[date] = mapped_column(Date, unique=True)
    spy_trend: Mapped[Optional[str]] = mapped_column(String(64))
    volatility_regime: Mapped[Optional[str]] = mapped_column(String(64))
    rate_regime: Mapped[Optional[str]] = mapped_column(String(64))
    market_regime: Mapped[Optional[str]] = mapped_column(String(64))
    features: Mapped[Optional[dict]] = mapped_column(JSON)


class Strategy(Base):
    __tablename__ = "strategies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    strategy_type: Mapped[str] = mapped_column(String(64))
    description: Mapped[Optional[str]] = mapped_column(Text)
    parameters: Mapped[dict] = mapped_column(JSON)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    current_status: Mapped[str] = mapped_column(String(64), default="research")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    backtests: Mapped[list["StrategyBacktest"]] = relationship(back_populates="strategy")
    signals: Mapped[list["StrategySignal"]] = relationship(back_populates="strategy")
    paper_trades: Mapped[list["PaperTrade"]] = relationship(back_populates="strategy")


class StrategyBacktest(Base):
    __tablename__ = "strategy_backtests"

    id: Mapped[int] = mapped_column(primary_key=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"))
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    train_start: Mapped[Optional[date]] = mapped_column(Date)
    train_end: Mapped[Optional[date]] = mapped_column(Date)
    test_start: Mapped[Optional[date]] = mapped_column(Date)
    test_end: Mapped[Optional[date]] = mapped_column(Date)
    parameters: Mapped[Optional[dict]] = mapped_column(JSON)
    total_return: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    annualized_return: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    sharpe_ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    sortino_ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    max_drawdown: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    win_rate: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    profit_factor: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    number_of_trades: Mapped[Optional[int]]
    score: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    strategy: Mapped[Optional[Strategy]] = relationship(back_populates="backtests")


class StrategySignal(Base):
    __tablename__ = "strategy_signals"
    __table_args__ = (Index("ix_strategy_signals_strategy_time", "strategy_id", "signal_time"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"))
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    signal_time: Mapped[datetime] = mapped_column(DateTime)
    action: Mapped[str] = mapped_column(String(16))
    probability_up: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4))
    probability_down: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4))
    confidence: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4))
    reason: Mapped[Optional[str]] = mapped_column(Text)
    features: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    strategy: Mapped[Optional[Strategy]] = relationship(back_populates="signals")


class PaperTrade(Base):
    __tablename__ = "paper_trades"

    id: Mapped[int] = mapped_column(primary_key=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"))
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    side: Mapped[str] = mapped_column(String(16))
    entry_time: Mapped[Optional[datetime]] = mapped_column(DateTime)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime)
    entry_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    exit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    quantity: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    status: Mapped[Optional[str]] = mapped_column(String(32))
    profit_loss: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6))
    profit_loss_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    reason_entered: Mapped[Optional[str]] = mapped_column(Text)
    reason_exited: Mapped[Optional[str]] = mapped_column(Text)
    features_at_entry: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    strategy: Mapped[Optional[Strategy]] = relationship(back_populates="paper_trades")


class StrategyMemory(Base):
    __tablename__ = "strategy_memory"

    id: Mapped[int] = mapped_column(primary_key=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"))
    market_regime: Mapped[Optional[str]] = mapped_column(String(64))
    symbol: Mapped[Optional[str]] = mapped_column(String(16))
    sample_size: Mapped[Optional[int]]
    avg_return: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    avg_drawdown: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    win_rate: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    profit_factor: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    confidence_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    last_updated: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    notes: Mapped[Optional[str]] = mapped_column(Text)


class RiskRule(Base):
    __tablename__ = "risk_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    value: Mapped[dict] = mapped_column(JSON)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class StrategyExperiment(Base):
    __tablename__ = "strategy_experiments"
    __table_args__ = (Index("ix_strategy_experiments_strategy_created", "strategy_id", "created_at", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"))
    experiment_name: Mapped[Optional[str]] = mapped_column(String(255))
    old_parameters: Mapped[Optional[dict]] = mapped_column(JSON)
    new_parameters: Mapped[Optional[dict]] = mapped_column(JSON)
    hypothesis: Mapped[Optional[str]] = mapped_column(Text)
    backtest_result_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategy_backtests.id"))
    paper_result_summary: Mapped[Optional[dict]] = mapped_column(JSON)
    decision: Mapped[Optional[str]] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class StockLearningWorkerDispatch(Base):
    """Durable publication state for one symbol/strategy research scope."""

    __tablename__ = "stock_learning_worker_dispatches"
    __table_args__ = (
        UniqueConstraint("batch_id", "symbol", "strategy_slug", name="uq_stock_learning_worker_scope"),
        Index("ix_stock_learning_worker_dispatches_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(36), index=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    strategy_slug: Mapped[str] = mapped_column(String(64), index=True)
    max_candidates: Mapped[int] = mapped_column(Integer, default=3)
    status: Mapped[str] = mapped_column(String(24), default="planned")
    task_id: Mapped[Optional[str]] = mapped_column(String(100))
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), index=True)
    error_type: Mapped[Optional[str]] = mapped_column(String(128))
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class CandidateDecisionJournal(Base):
    __tablename__ = "candidate_decision_journal"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"), index=True)
    strategy_type: Mapped[str] = mapped_column(String(64), index=True)
    decision: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(64), index=True)
    reason: Mapped[Optional[str]] = mapped_column(Text)
    evidence_snapshot: Mapped[dict] = mapped_column(JSON)
    paper_trade_id: Mapped[Optional[int]] = mapped_column(ForeignKey("paper_trades.id"), index=True)
    realized_return: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    realized_status: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_event_action", "event_type", "action", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    entity_type: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    entity_id: Mapped[Optional[int]] = mapped_column(index=True)
    action: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(64))
    message: Mapped[Optional[str]] = mapped_column(Text)
    payload: Mapped[Optional[dict]] = mapped_column(JSON)
    previous_event_sha256: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    event_sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(64), index=True)
    severity: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(32), default="open", index=True)
    source: Mapped[str] = mapped_column(String(128), index=True)
    title: Mapped[str] = mapped_column(String(255))
    message: Mapped[Optional[str]] = mapped_column(Text)
    entity_type: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    entity_id: Mapped[Optional[int]] = mapped_column(index=True)
    payload: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class StockMonitoringSnapshot(Base):
    """Append-only evidence from the continuous stock monitor."""
    __tablename__ = "stock_monitoring_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    monitor_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    checks: Mapped[list] = mapped_column(JSON, nullable=False)
    actions: Mapped[list] = mapped_column(JSON, nullable=False)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockMonitoringBreach(Base):
    """Mutable state for persistence tracking; each evaluation is also snapshotted."""
    __tablename__ = "stock_monitoring_breaches"
    __table_args__ = (
        UniqueConstraint("breach_key", name="uq_stock_monitoring_breach_key"),
        CheckConstraint(
            "status IN ('unknown', 'observed', 'persistent', 'cleared')",
            name="ck_stock_monitoring_breach_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    breach_key: Mapped[str] = mapped_column(String(128), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    metric: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(24), nullable=False)
    observed_value: Mapped[Optional[dict]] = mapped_column(JSON)
    threshold: Mapped[Optional[dict]] = mapped_column(JSON)
    consecutive_count: Mapped[int] = mapped_column(nullable=False, default=0)
    first_observed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    details: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockPaperRecoveryState(Base):
    """Singleton coordination state for fail-closed paper recovery."""
    __tablename__ = "stock_paper_recovery_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_stock_paper_recovery_state_singleton"),
        CheckConstraint(
            "status IN ('armed', 'paused', 'cooldown', 'revalidation_required', 'resumable')",
            name="ck_stock_paper_recovery_status",
        ),
        CheckConstraint(
            "flatten_policy IN ('none', 'positions')",
            name="ck_stock_paper_recovery_flatten_policy",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="armed", index=True)
    flatten_policy: Mapped[str] = mapped_column(String(16), nullable=False, default="none")
    cooldown_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    pause_reason: Mapped[Optional[str]] = mapped_column(Text)
    last_known_good_model_run_id: Mapped[Optional[str]] = mapped_column(String(64))
    last_known_good_binding_id: Mapped[Optional[int]] = mapped_column()
    last_monitor_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_watchdog_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_revalidation_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    accounting_review_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    accounting_reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    accounting_reviewed_by: Mapped[Optional[str]] = mapped_column(String(128))
    accounting_review_reason: Mapped[Optional[str]] = mapped_column(Text)
    accounting_review_digest: Mapped[Optional[str]] = mapped_column(String(64))
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False, default="system")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class StockPaperRecoveryEvent(Base):
    """Append-only evidence for cancellation, rollback, watchdog, and resume actions."""
    __tablename__ = "stock_paper_recovery_events"
    __table_args__ = (
        UniqueConstraint("event_sha256", name="uq_stock_paper_recovery_event_digest"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    event_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class ModelPrediction(Base):
    __tablename__ = "model_predictions"
    __table_args__ = (
        UniqueConstraint(
            "symbol", "prediction_date", "horizon_days", "source",
            name="uq_model_prediction_identity",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    prediction_date: Mapped[date] = mapped_column(Date, index=True)
    horizon_days: Mapped[int] = mapped_column(index=True)
    probability_up: Mapped[Decimal] = mapped_column(Numeric(8, 4))
    probability_down: Mapped[Decimal] = mapped_column(Numeric(8, 4))
    expected_return: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    source: Mapped[str] = mapped_column(String(64))
    features: Mapped[Optional[dict]] = mapped_column(JSON)
    probabilities_by_model: Mapped[Optional[dict]] = mapped_column(JSON)
    realized_return: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    realized_up: Mapped[Optional[bool]] = mapped_column(Boolean)
    brier_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 6))
    is_realized: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class ModelValidationFold(Base):
    __tablename__ = "model_validation_folds"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    horizon_days: Mapped[int] = mapped_column(index=True)
    fold: Mapped[int]
    train_start: Mapped[date] = mapped_column(Date)
    train_end: Mapped[date] = mapped_column(Date)
    test_start: Mapped[date] = mapped_column(Date)
    test_end: Mapped[date] = mapped_column(Date)
    sample_size: Mapped[int]
    accuracy: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    brier_score: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class TradeCandidateSnapshot(Base):
    __tablename__ = "trade_candidate_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON)
    source: Mapped[str] = mapped_column(String(64), default="scanner")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class ScannerRefreshJob(Base):
    __tablename__ = "scanner_refresh_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    trigger: Mapped[str] = mapped_column(String(64), default="manual", index=True)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    message: Mapped[Optional[str]] = mapped_column(Text)
    payload: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class ResearchModelRun(Base):
    __tablename__ = "research_model_runs"
    __table_args__ = (
        CheckConstraint("status = 'experimental'", name="ck_research_run_experimental"),
        CheckConstraint("eligible_for_trading = false", name="ck_research_run_ineligible"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_path: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="experimental")
    eligible_for_trading: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    training_metadata: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class AgentResearchRun(Base):
    """Bounded, non-trading output from the pinned TradingAgents research lane."""

    __tablename__ = "agent_research_runs"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_agent_research_run_dedupe"),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'unavailable')",
            name="ck_agent_research_run_status",
        ),
        CheckConstraint("eligible_for_trading = false", name="ck_agent_research_run_ineligible"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    eligible_for_trading: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    framework_version: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    source_snapshot: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    result: Mapped[Optional[dict]] = mapped_column(JSON)
    evaluation: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    usage: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error: Mapped[Optional[str]] = mapped_column(Text)
    decision_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class ScalpResearchRun(Base):
    """Independent, paper-only intraday research; never an order authority."""

    __tablename__ = "scalp_research_runs"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_scalp_research_run_id"),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'blocked')",
            name="ck_scalp_research_run_status",
        ),
        CheckConstraint("eligible_for_trading = false", name="ck_scalp_research_run_ineligible"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    symbols: Mapped[list] = mapped_column(JSON, nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False, default="1m")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    eligible_for_trading: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    data_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    metrics: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    assumptions: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error: Mapped[Optional[str]] = mapped_column(Text)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)


class AgentResearchReport(Base):
    """Immutable, structured snapshots of the comparison research projection."""

    __tablename__ = "agent_research_reports"
    __table_args__ = (
        UniqueConstraint("report_id", name="uq_agent_research_report_id"),
        UniqueConstraint("content_sha256", name="uq_agent_research_report_content"),
        CheckConstraint("eligible_for_trading = false", name="ck_agent_research_report_ineligible"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[str] = mapped_column(String(36), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    eligible_for_trading: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    report: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class StockDatasetSnapshot(Base):
    __tablename__ = "stock_dataset_snapshots"

    snapshot_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # The bytes can legitimately be identical under distinct cutoff/horizon
    # snapshot identities; snapshot_id, not content hash, is immutable identity.
    dataset_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    cutoff_date: Mapped[date] = mapped_column(Date, nullable=False)
    universe: Mapped[list] = mapped_column(JSON, nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    feature_config_id: Mapped[str] = mapped_column(String(128), nullable=False)
    horizon_days: Mapped[int] = mapped_column(nullable=False)
    artifact_path: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockHoldoutReservation(Base):
    __tablename__ = "stock_holdout_reservations"
    __table_args__ = (UniqueConstraint("snapshot_id", "horizon_days", name="uq_stock_holdout_snapshot_horizon"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    universe_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    universe: Mapped[list] = mapped_column(JSON, nullable=False)
    horizon_days: Mapped[int] = mapped_column(nullable=False, index=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("stock_dataset_snapshots.snapshot_id"), nullable=False)
    reserved_by_job_id: Mapped[Optional[str]] = mapped_column(String(36), unique=True)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False, default="model_selection")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockHoldoutConsumption(Base):
    """Append-only, fenced proof that a reserved holdout may be scored once."""
    __tablename__ = "stock_holdout_consumptions"
    __table_args__ = (
        UniqueConstraint("reservation_id", name="uq_stock_holdout_consumption_reservation"),
        UniqueConstraint("claim_sha256", name="uq_stock_holdout_consumption_claim"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    reservation_id: Mapped[int] = mapped_column(
        ForeignKey("stock_holdout_reservations.id"), nullable=False
    )
    job_id: Mapped[str] = mapped_column(ForeignKey("stock_training_jobs.id"), nullable=False)
    attempt: Mapped[int] = mapped_column(nullable=False)
    claim_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    consumed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StockModelRegistry(Base):
    __tablename__ = "stock_model_registry"
    __table_args__ = (
        CheckConstraint(
            "lifecycle_state IN ('challenger', 'eligible', 'paper_canary', 'champion', 'demoted', 'retired')",
            name="ck_stock_model_lifecycle_state",
        ),
    )

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("stock_dataset_snapshots.snapshot_id"), nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    artifact_path: Mapped[str] = mapped_column(Text, nullable=False)
    training_metadata: Mapped[dict] = mapped_column(JSON, nullable=False)
    lifecycle_state: Mapped[str] = mapped_column(String(24), nullable=False, default="challenger", server_default="challenger", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockModelPredictionFile(Base):
    """A trained model's scored predictions, kept where a publish cannot remove them."""
    __tablename__ = "stock_model_prediction_files"

    run_id: Mapped[str] = mapped_column(ForeignKey("stock_model_registry.run_id"), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    row_count: Mapped[int] = mapped_column(nullable=False)
    content_gzip: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockArtifactBlob(Base):
    """One file of a model or dataset snapshot, by content, so a publish cannot remove it."""
    __tablename__ = "stock_artifact_blobs"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    byte_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content_gzip: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ResearchShadowBar(Base):
    """One adjusted daily bar of the research shadow book. Never read by trading or training."""
    __tablename__ = "research_shadow_bars"

    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    session: Mapped[date] = mapped_column(Date, primary_key=True, index=True)
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    volume: Mapped[float] = mapped_column(Float, nullable=False)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ResearchShadowSession(Base):
    """One session of the shadow book: when its picks were frozen, their digest, and the scored summary."""
    __tablename__ = "research_shadow_sessions"

    session: Mapped[date] = mapped_column(Date, primary_key=True)
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    rank_version: Mapped[str] = mapped_column(String(32), nullable=False)
    frozen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    prediction_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    candidates: Mapped[int] = mapped_column(Integer, nullable=False)
    eligible: Mapped[int] = mapped_column(Integer, nullable=False)
    conditions: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class ResearchShadowCandidate(Base):
    """One stock on one session: what was recorded at the close, then what happened."""
    __tablename__ = "research_shadow_candidates"
    __table_args__ = (
        UniqueConstraint("session", "symbol", name="uq_research_shadow_candidate"),
        Index("ix_research_shadow_candidates_pending", "pending", "session"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    session: Mapped[date] = mapped_column(Date, nullable=False)
    symbol: Mapped[str] = mapped_column(String(16), nullable=False)
    eligible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reject_reason: Mapped[Optional[str]] = mapped_column(String(64))
    close: Mapped[Optional[float]] = mapped_column(Float)
    score: Mapped[Optional[float]] = mapped_column(Float)
    rank: Mapped[Optional[int]] = mapped_column(Integer)
    bucket: Mapped[Optional[str]] = mapped_column(String(8))
    buy_signals: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    features: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    signals: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    entry_session: Mapped[Optional[date]] = mapped_column(Date)
    entry_price: Mapped[Optional[float]] = mapped_column(Float)
    outcomes: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())


class ResearchShadowRun(Base):
    """One after-close run: how far it got, what it used, and why it stopped if it did."""
    __tablename__ = "research_shadow_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    session: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class ResearchShadowFit(Base):
    """One weekly refit of the shadow book's learner. Never read by trading or qualified training."""
    __tablename__ = "research_shadow_fits"
    __table_args__ = (UniqueConstraint("recipe_sha256", "through_session", name="uq_research_shadow_fit"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    recipe_version: Mapped[str] = mapped_column(String(32), nullable=False)
    recipe_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    fitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    through_session: Mapped[date] = mapped_column(Date, nullable=False)
    first_session: Mapped[date] = mapped_column(Date, nullable=False)
    last_session: Mapped[date] = mapped_column(Date, nullable=False)
    sessions: Mapped[int] = mapped_column(Integer, nullable=False)
    stock_sessions: Mapped[int] = mapped_column(Integer, nullable=False)
    protected_left_out: Mapped[int] = mapped_column(Integer, nullable=False)
    weights: Mapped[dict] = mapped_column(JSON, nullable=False)
    data_sha256: Mapped[str] = mapped_column(String(64), nullable=False)


class ResearchShadowPick(Base):
    """The learner's ranking of one session, frozen before the next open, then compared once."""
    __tablename__ = "research_shadow_picks"
    __table_args__ = (UniqueConstraint("recipe_sha256", "session", name="uq_research_shadow_pick"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    recipe_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    session: Mapped[date] = mapped_column(Date, nullable=False)
    fit_id: Mapped[int] = mapped_column(ForeignKey("research_shadow_fits.id"), nullable=False)
    frozen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    picks: Mapped[list] = mapped_column(JSON, nullable=False)
    prediction_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    scored_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    summary: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class ResearchLabReport(Base):
    """One overnight research cycle: the morning briefing it wrote and how the cycle went."""
    __tablename__ = "research_lab_reports"
    __table_args__ = (UniqueConstraint("session", name="uq_research_lab_report_session"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    session: Mapped[date] = mapped_column(Date, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    briefing: Mapped[Optional[dict]] = mapped_column(JSON)
    detail: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class StockTrainingJob(Base):
    __tablename__ = "stock_training_jobs"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_stock_training_job_dedupe"),
        CheckConstraint("status IN ('queued', 'running', 'cancel_requested', 'cancelled', 'succeeded', 'failed', 'deferred')", name="ck_stock_training_job_status"),
        CheckConstraint("attempts >= 0 AND attempts <= 3", name="ck_stock_training_job_attempts"),
        CheckConstraint("delivery_attempts >= 0 AND delivery_attempts <= 3", name="ck_stock_training_job_deliveries"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    requested_by: Mapped[str] = mapped_column(String(32), nullable=False)
    request_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("stock_dataset_snapshots.snapshot_id"), nullable=False)
    holdout_reservation_id: Mapped[Optional[int]] = mapped_column(ForeignKey("stock_holdout_reservations.id"))
    celery_task_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True)
    attempts: Mapped[int] = mapped_column(nullable=False, default=0)
    delivery_attempts: Mapped[int] = mapped_column(nullable=False, default=0)
    queue_error: Mapped[Optional[str]] = mapped_column(Text)
    failure_code: Mapped[Optional[str]] = mapped_column(String(96))
    failure_detail: Mapped[Optional[str]] = mapped_column(Text)
    result_run_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_model_registry.run_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    recovery_attempted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

class StockLearningCycle(Base):
    """Mutable current pointer for one governed learning-cycle run.

    The linked datasets, models, holdout claims, trials, bindings, monitoring
    snapshots, and recovery events remain immutable or independently governed.
    This row only answers where the cycle is now; its history is in the event
    table below.
    """
    __tablename__ = "stock_learning_cycles"
    __table_args__ = (
        UniqueConstraint("request_sha256", name="uq_stock_learning_cycle_request"),
        CheckConstraint(
            "status IN ('blocked', 'deferred', 'queued', 'running', "
            "'awaiting_admission', 'awaiting_preflight', 'running_forward_trial', "
            "'awaiting_forward_evidence', 'operator_review', 'complete', 'promoted', "
            "'demoted', 'rolled_back', 'failed')",
            name="ck_stock_learning_cycle_status",
        ),
        UniqueConstraint("binding_id", name="uq_stock_learning_cycle_binding"),
    )

    cycle_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="blocked", index=True)
    stage: Mapped[str] = mapped_column(String(48), nullable=False, default="preflight", index=True)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    symbols: Mapped[list] = mapped_column(JSON, nullable=False)
    cutoff_date: Mapped[date] = mapped_column(Date, nullable=False)
    horizon_days: Mapped[int] = mapped_column(nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    seed: Mapped[int] = mapped_column(nullable=False, default=42)
    snapshot_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_dataset_snapshots.snapshot_id"))
    training_job_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_training_jobs.id"))
    model_run_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_model_registry.run_id"))
    binding_id: Mapped[Optional[int]] = mapped_column(ForeignKey("stock_paper_model_bindings.id"))
    trial_id: Mapped[Optional[str]] = mapped_column(String(36))
    active_binding_id: Mapped[Optional[int]] = mapped_column()
    monitor_snapshot_id: Mapped[Optional[int]] = mapped_column()
    recovery_event_id: Mapped[Optional[int]] = mapped_column()
    gates: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    last_reason: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class StockPaperRunApproval(Base):
    """Immutable, cycle-scoped authorization for one paper run handoff."""
    __tablename__ = "stock_paper_run_approvals"
    __table_args__ = (
        CheckConstraint("environment = 'paper'", name="ck_stock_paper_approval_environment"),
        CheckConstraint("paper_only = true", name="ck_stock_paper_approval_paper_only"),
        CheckConstraint("live_authorized = false", name="ck_stock_paper_approval_live_disabled"),
        UniqueConstraint("approval_sha256", name="uq_stock_paper_run_approval_digest"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    cycle_id: Mapped[str] = mapped_column(
        ForeignKey("stock_learning_cycles.cycle_id"), nullable=False, index=True
    )
    environment: Mapped[str] = mapped_column(String(16), nullable=False, default="paper")
    execution_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_switch: Mapped[Optional[dict]] = mapped_column(JSON)
    symbols: Mapped[list] = mapped_column(JSON, nullable=False)
    exposure_limits: Mapped[dict] = mapped_column(JSON, nullable=False)
    loss_limits: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    duration_sessions: Mapped[int] = mapped_column(nullable=False)
    schedule: Mapped[dict] = mapped_column(JSON, nullable=False)
    stop_conditions: Mapped[list] = mapped_column(JSON, nullable=False)
    stop_authority: Mapped[str] = mapped_column(String(64), nullable=False, default="operator_and_system")
    pending_order_treatment: Mapped[str] = mapped_column(String(32), nullable=False, default="cancel")
    remaining_position_policy: Mapped[str] = mapped_column(String(32), nullable=False, default="hold")
    approving_actors: Mapped[list] = mapped_column(JSON, nullable=False)
    approval_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    paper_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    live_authorized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class StockLearningScheduleControl(Base):
    """Singleton control for scheduled paper-learning decisions only."""
    __tablename__ = "stock_learning_schedule_control"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_stock_learning_schedule_control_singleton"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    pause_reason: Mapped[Optional[str]] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False, default="system")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class LiveSafetyState(Base):
    """Singleton, fail-closed control plane for the future live executor."""
    __tablename__ = "live_safety_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_live_safety_state_singleton"),
        CheckConstraint(
            "mode IN ('research', 'paper', 'shadow', 'canary-live', 'approved-live', 'emergency-stop')",
            name="ck_live_safety_mode",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mode: Mapped[str] = mapped_column(String(24), nullable=False, default="research", index=True)
    approval_actor: Mapped[Optional[str]] = mapped_column(String(128))
    approval_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    secondary_approval_actor: Mapped[Optional[str]] = mapped_column(String(128))
    secondary_approval_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    gates: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    lineage: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    last_reason: Mapped[str] = mapped_column(Text, nullable=False, default="Live execution is not approved")
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False, default="system")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class LiveSafetyEvent(Base):
    """Append-only evidence for every live-safety transition or denial."""
    __tablename__ = "live_safety_events"
    __table_args__ = (
        CheckConstraint(
            "from_mode IS NULL OR from_mode IN ('research', 'paper', 'shadow', 'canary-live', 'approved-live', 'emergency-stop')",
            name="ck_live_safety_event_from_mode",
        ),
        CheckConstraint(
            "to_mode IN ('research', 'paper', 'shadow', 'canary-live', 'approved-live', 'emergency-stop')",
            name="ck_live_safety_event_to_mode",
        ),
        UniqueConstraint("event_sha256", name="uq_live_safety_event_digest"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    from_mode: Mapped[Optional[str]] = mapped_column(String(24))
    to_mode: Mapped[str] = mapped_column(String(24), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    approval_actor: Mapped[Optional[str]] = mapped_column(String(128))
    secondary_approval_actor: Mapped[Optional[str]] = mapped_column(String(128))
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    gates: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    event_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class StockPaperModelBinding(Base):
    __tablename__ = "stock_paper_model_bindings"
    __table_args__ = (
        CheckConstraint("paper_only = true", name="ck_stock_binding_paper_only"),
        CheckConstraint("live_authorized = false", name="ck_stock_binding_live_disabled"),
        UniqueConstraint("binding_sha256", name="uq_stock_binding_digest"),
        UniqueConstraint("source_cycle_id", name="uq_stock_binding_source_cycle"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    model_run_id: Mapped[str] = mapped_column(ForeignKey("stock_model_registry.run_id"), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("stock_dataset_snapshots.snapshot_id"), nullable=False)
    binding_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    paper_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    live_authorized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    bound_by: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # Scheduled cycles use this immutable idempotency key. Manual bindings
    # leave it null so the existing operator workflow remains unchanged.
    source_cycle_id: Mapped[Optional[str]] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockPaperBindingState(Base):
    """Singleton pointer to the one currently active paper binding.

    Binding rows remain immutable activation events. This row is the mutable
    coordination point used to enforce one active paper binding atomically.
    """
    __tablename__ = "stock_paper_binding_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_stock_paper_binding_state_singleton"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    active_binding_id: Mapped[int] = mapped_column(
        ForeignKey("stock_paper_model_bindings.id"), nullable=False, unique=True
    )
    changed_by: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockModelLifecycleState(Base):
    """Mutable current lifecycle state for an otherwise immutable model row."""
    __tablename__ = "stock_model_lifecycle_state"
    __table_args__ = (
        CheckConstraint(
            "lifecycle_state IN ('challenger', 'eligible', 'paper_canary', 'champion', 'demoted', 'retired')",
            name="ck_stock_model_current_lifecycle_state",
        ),
        Index(
            "uq_stock_model_one_champion",
            "lifecycle_state",
            unique=True,
            sqlite_where=text("lifecycle_state = 'champion'"),
            postgresql_where=text("lifecycle_state = 'champion'"),
        ),
    )

    model_run_id: Mapped[str] = mapped_column(
        ForeignKey("stock_model_registry.run_id"), primary_key=True
    )
    lifecycle_state: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockModelLifecycleEvent(Base):
    """Append-only evidence for every explicit model lifecycle transition."""
    __tablename__ = "stock_model_lifecycle_events"
    __table_args__ = (
        CheckConstraint(
            "to_state IN ('challenger', 'eligible', 'paper_canary', 'champion', 'demoted', 'retired')",
            name="ck_stock_model_lifecycle_event_to_state",
        ),
        CheckConstraint(
            "from_state IS NULL OR from_state IN ('challenger', 'eligible', 'paper_canary', 'champion', 'demoted', 'retired')",
            name="ck_stock_model_lifecycle_event_from_state",
        ),
        UniqueConstraint("event_sha256", name="uq_stock_model_lifecycle_event_digest"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    model_run_id: Mapped[str] = mapped_column(ForeignKey("stock_model_registry.run_id"), nullable=False, index=True)
    binding_id: Mapped[Optional[int]] = mapped_column(ForeignKey("stock_paper_model_bindings.id"), index=True)
    from_state: Mapped[Optional[str]] = mapped_column(String(24))
    to_state: Mapped[str] = mapped_column(String(24), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    event_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockPaperPromotionDecision(Base):
    """Append-only result of one automated paper promotion evaluation."""
    __tablename__ = "stock_paper_promotion_decisions"
    __table_args__ = (
        CheckConstraint("paper_only = true", name="ck_stock_promotion_decision_paper_only"),
        CheckConstraint("live_authorized = false", name="ck_stock_promotion_decision_live_disabled"),
        UniqueConstraint("decision_sha256", name="uq_stock_promotion_decision_digest"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    cycle_id: Mapped[str] = mapped_column(ForeignKey("stock_learning_cycles.cycle_id"), nullable=False, index=True)
    trial_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_paper_trials.id"), index=True)
    report_id: Mapped[Optional[int]] = mapped_column(ForeignKey("stock_paper_promotion_readiness_reports.id"), index=True)
    model_run_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_model_registry.run_id"), index=True)
    snapshot_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_dataset_snapshots.snapshot_id"))
    decision: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    gates: Mapped[dict] = mapped_column(JSON, nullable=False)
    lineage: Mapped[dict] = mapped_column(JSON, nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    source_job: Mapped[str] = mapped_column(String(128), nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    before_binding_id: Mapped[Optional[int]] = mapped_column()
    before_model_run_id: Mapped[Optional[str]] = mapped_column(String(64))
    after_binding_id: Mapped[Optional[int]] = mapped_column()
    after_model_run_id: Mapped[Optional[str]] = mapped_column(String(64))
    decision_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    paper_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    live_authorized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class StockPaperTrial(Base):
    """Immutable, separately governed controlled forward-paper trial."""
    __tablename__ = "stock_paper_trials"
    __table_args__ = (
        CheckConstraint("status IN ('approved','blocked','paused','running','stopped','completed')", name="ck_stock_trial_status"),
        UniqueConstraint("source_cycle_id", name="uq_stock_trial_source_cycle"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    binding_id: Mapped[int] = mapped_column(ForeignKey("stock_paper_model_bindings.id"), nullable=False)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"), index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="approved", index=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    # A scheduled handoff owns at most one trial. Manual trials leave this
    # nullable and continue to be governed by binding_id.
    source_cycle_id: Mapped[Optional[str]] = mapped_column(String(64))
    policy: Mapped[dict] = mapped_column(JSON, nullable=False)
    lineage: Mapped[dict] = mapped_column(JSON, nullable=False)
    blocked_reason: Mapped[Optional[str]] = mapped_column(Text)
    pause_reason: Mapped[Optional[str]] = mapped_column(Text)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    baseline_equity: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 8))
    baseline_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    peak_equity: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 8))
    stopped_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockPaperTrialDecision(Base):
    """Deduplicated completed-bar decision, including rejected decisions."""
    __tablename__ = "stock_paper_trial_decisions"
    __table_args__ = (
        UniqueConstraint("trial_id", "symbol", "bar_timestamp", name="uq_stock_trial_decision_bar"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    trial_id: Mapped[str] = mapped_column(ForeignKey("stock_paper_trials.id"), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    bar_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decision_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    rejection_reason: Mapped[Optional[str]] = mapped_column(Text)
    qualifying: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lineage: Mapped[dict] = mapped_column(JSON, nullable=False)
    order_id: Mapped[Optional[int]] = mapped_column(ForeignKey("stock_paper_orders.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockPaperTrialMetric(Base):
    __tablename__ = "stock_paper_trial_metrics"
    __table_args__ = (UniqueConstraint("trial_id", "as_of", name="uq_stock_trial_metric_asof"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    trial_id: Mapped[str] = mapped_column(ForeignKey("stock_paper_trials.id"), nullable=False, index=True)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    classification: Mapped[str] = mapped_column(String(24), nullable=False, default="accumulating")
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class StockPaperTrialOutcome(Base):
    """One immutable, point-in-time label for one forward-paper decision."""
    __tablename__ = "stock_paper_trial_outcomes"
    __table_args__ = (
        UniqueConstraint("decision_id", name="uq_stock_trial_outcome_decision"),
        CheckConstraint(
            "label_status IN ('resolved', 'unknown', 'blocked', 'restated')",
            name="ck_stock_trial_outcome_label_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    trial_id: Mapped[str] = mapped_column(ForeignKey("stock_paper_trials.id"), nullable=False, index=True)
    decision_id: Mapped[int] = mapped_column(ForeignKey("stock_paper_trial_decisions.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    label_status: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text)
    label_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    realized_return: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8))
    cost_adjusted_return: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8))
    realized_up: Mapped[Optional[bool]] = mapped_column(Boolean)
    costs_known: Mapped[Optional[bool]] = mapped_column(Boolean)
    label_lineage: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockPaperAccuracyReport(Base):
    """Append-only bounded accuracy, calibration, coverage, and drift evidence."""
    __tablename__ = "stock_paper_accuracy_reports"
    __table_args__ = (
        UniqueConstraint("report_hash", name="uq_stock_accuracy_report_hash"),
        Index("ix_stock_accuracy_report_trial_asof", "trial_id", "as_of"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    trial_id: Mapped[str] = mapped_column(ForeignKey("stock_paper_trials.id"), nullable=False, index=True)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    classification: Mapped[str] = mapped_column(String(24), nullable=False)
    report_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    lineage: Mapped[dict] = mapped_column(JSON, nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockPaperPromotionReadinessReport(Base):
    """Append-only, paper-only readiness evidence; never grants promotion."""
    __tablename__ = "stock_paper_promotion_readiness_reports"
    __table_args__ = (
        CheckConstraint("paper_only = true", name="ck_stock_readiness_paper_only"),
        CheckConstraint("live_authorized = false", name="ck_stock_readiness_live_disabled"),
        UniqueConstraint("report_hash", name="uq_stock_readiness_report_hash"),
        Index(
            "uq_stock_readiness_report_trial_version",
            "trial_id",
            "report_version",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    trial_id: Mapped[str] = mapped_column(ForeignKey("stock_paper_trials.id"), nullable=False, index=True)
    source_metric_id: Mapped[Optional[int]] = mapped_column(ForeignKey("stock_paper_trial_metrics.id"), index=True)
    report_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    gates: Mapped[dict] = mapped_column(JSON, nullable=False)
    lineage: Mapped[dict] = mapped_column(JSON, nullable=False)
    policy: Mapped[dict] = mapped_column(JSON, nullable=False)
    paper_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    live_authorized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Later reports carry a self-contained, versioned evidence bundle.  These
    # remain nullable only so evidence created before this schema can be read
    # without rewriting an immutable row.
    report_version: Mapped[Optional[int]] = mapped_column(Integer)
    as_of: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    evidence: Mapped[Optional[dict]] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockPaperGraduationPackage(Base):
    """Append-only human disposition over one immutable paper evidence package."""
    __tablename__ = "stock_paper_graduation_packages"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('approved', 'rejected')",
            name="ck_stock_graduation_decision",
        ),
        CheckConstraint("paper_only = true", name="ck_stock_graduation_paper_only"),
        CheckConstraint("live_authorized = false", name="ck_stock_graduation_live_disabled"),
        UniqueConstraint("package_hash", name="uq_stock_graduation_package_hash"),
        Index(
            "ix_stock_graduation_trial_created",
            "trial_id",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    trial_id: Mapped[str] = mapped_column(ForeignKey("stock_paper_trials.id"), nullable=False, index=True)
    cycle_id: Mapped[Optional[str]] = mapped_column(ForeignKey("stock_learning_cycles.cycle_id"), index=True)
    readiness_report_id: Mapped[int] = mapped_column(
        ForeignKey("stock_paper_promotion_readiness_reports.id"), nullable=False, index=True
    )
    accuracy_report_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("stock_paper_accuracy_reports.id"), index=True
    )
    package_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    readiness_report_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    soak_report_hash: Mapped[Optional[str]] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    blockers: Mapped[list] = mapped_column(JSON, nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False)
    reviewer_actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reviewer_reason: Mapped[str] = mapped_column(Text, nullable=False)
    authorization: Mapped[dict] = mapped_column(JSON, nullable=False)
    paper_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    live_authorized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


class StockLearningCycleEvent(Base):
    """Append-only stage and gate evidence for a learning-cycle run."""
    __tablename__ = "stock_learning_cycle_events"
    __table_args__ = (
        UniqueConstraint("decision_sha256", name="uq_stock_learning_cycle_event_digest"),
        CheckConstraint(
            "decision IN ('pass', 'fail', 'unknown', 'blocked', 'deferred', 'complete')",
            name="ck_stock_learning_cycle_event_decision",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    cycle_id: Mapped[str] = mapped_column(ForeignKey("stock_learning_cycles.cycle_id"), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    decision_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
