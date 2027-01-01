from __future__ import annotations

import json
import hmac
import re
from decimal import Decimal
import os
from functools import lru_cache
from typing import Literal, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, SecretStr, field_validator, model_validator

# Liquid paper execution universe: broad/sector ETFs plus US megacaps. Kept in
# sync with PAPER_EXECUTION_SYMBOLS in .replit (see trading_universe.py).
DEFAULT_PAPER_EXECUTION_SYMBOLS: tuple[str, ...] = (
    "SPY", "QQQ", "IWM", "DIA",
    "XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLU", "XLB", "XLRE", "XLC", "SMH",
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "JPM", "V", "MA",
    "UNH", "XOM", "LLY", "COST", "HD", "PG", "JNJ", "ABBV", "MRK", "PEP", "KO", "BAC",
    "WMT", "NFLX", "AMD", "CRM", "ORCL", "ADBE",
)
MAX_PAPER_EXECUTION_SYMBOLS = 60
# Hedge instruments the paper cycle may trade on top of the execution
# universe: SH (inverse S&P 500) only when reports/hedge-20261106.md adopted a
# hedge size (``strategies.market_hedge.ADOPTED_HEDGE_FRACTION``).  Research
# scripts replay ``DEFAULT_PAPER_EXECUTION_SYMBOLS`` and never see them.
DEFAULT_PAPER_HEDGE_SYMBOLS: tuple[str, ...] = ()
MAX_PAPER_HEDGE_SYMBOLS = 5


class Settings(BaseSettings):
    app_name: str = "Paper Trading Research API"
    environment: str = "local"
    # Local paper development intentionally uses deployment role keys. Production
    # must use an attributable identity assertion/JWT issued by the identity
    # boundary configured below.
    auth_mode: str = "local_role_keys"
    auth_identity_signing_secret: SecretStr = SecretStr("")
    auth_identity_previous_signing_secret: SecretStr = SecretStr("")
    auth_identity_roles: dict[str, str] = {}
    auth_identity_principal_types: dict[str, str] = {}
    auth_identity_issuer: str = ""
    auth_identity_audience: str = ""
    auth_identity_revoked_before: int = 0
    auth_identity_max_token_seconds: int = 900
    internal_auth_secret: SecretStr = SecretStr("")
    clerk_secret_key: SecretStr = SecretStr("")
    clerk_publishable_key: str = ""
    database_url: str = "sqlite:///./trading_app.db"
    redis_url: str = "redis://localhost:6379/0"
    allow_live_trading: bool = False
    # Public paper deployments may expose viewer-only GET pages without a
    # bearer key. Mutations and elevated research routes remain authenticated.
    allow_anonymous_viewer: bool = False
    live_environment_name: str = "approved-live"
    live_broker_name: str = ""
    freqtrade_paper_execution_enabled: bool = False
    freqtrade_url: str = "http://127.0.0.1:8080"
    freqtrade_username: str = ""
    freqtrade_password: SecretStr = SecretStr("")
    auth_viewer_key: SecretStr = SecretStr("")
    auth_researcher_key: SecretStr = SecretStr("")
    auth_operator_key: SecretStr = SecretStr("")
    auth_admin_key: SecretStr = SecretStr("")
    # The legacy Alpaca pair remains the local-paper compatibility name. In
    # production it is intentionally ignored; the explicit paper pair must be
    # configured and live credentials are a separate pair.
    paper_alpaca_api_key: SecretStr = SecretStr("")
    paper_alpaca_api_secret: SecretStr = SecretStr("")
    live_alpaca_api_key: SecretStr = SecretStr("")
    live_alpaca_api_secret: SecretStr = SecretStr("")
    paper_broker_account_id: str = ""
    live_broker_account_id: str = ""
    # Development-only paper binding. Replit secrets are shared between the
    # workspace and the published deployment, so the development database
    # cannot bind its own paper account by overwriting the PAPER_* names
    # without also rebinding production. These values replace the paper pair
    # and account binding only when ``environment == "local"``; every other
    # environment ignores them. Each database must be the sole owner of the
    # broker account it reconciles.
    dev_paper_alpaca_api_key: SecretStr = SecretStr("")
    dev_paper_alpaca_api_secret: SecretStr = SecretStr("")
    dev_paper_broker_account_id: SecretStr = SecretStr("")
    # Derived by ``apply_development_paper_binding``; never read from the env.
    paper_binding_source: str = "shared"
    # Separate short pilot. Locally it uses the DEV_PAPER_* account; a hosted
    # deployment uses its own SHORT_PAPER_* paper account, never the long one.
    dev_paper_shorts_enabled: bool = False
    dev_paper_shorts_automation_enabled: bool = False
    short_paper_alpaca_api_key: SecretStr = SecretStr("")
    short_paper_alpaca_api_secret: SecretStr = SecretStr("")
    short_paper_broker_account_id: SecretStr = SecretStr("")
    # Standing policy the hosted worker grants itself (and renews) while flat.
    short_pilot_auto_authorize: bool = False
    short_pilot_symbols: list[str] = ["AAPL", "MSFT", "SPY", "QQQ"]
    short_pilot_max_order_notional: Decimal = Decimal("1000")
    short_pilot_max_gross_notional: Decimal = Decimal("3000")
    paper_workers_enabled: bool = True
    alpaca_api_key: SecretStr = SecretStr("")
    alpaca_api_secret: SecretStr = SecretStr("")
    alpaca_data_url: str = "https://data.alpaca.markets"
    alpaca_feed: str = "sip"
    # Alpaca paper equity trades are commission-free, but this must be an
    # explicit provider-contract choice. It never authorizes live trading and
    # does not suppress separately reported account-level cash activities.
    alpaca_paper_zero_commission_contract: bool = False
    # The paper Activity SSE provides bounded historical replay and structured
    # cash-impact evidence. It does not turn missing commissions into zero.
    alpaca_activity_sse_enabled: bool = False
    # Alpaca settles each order's cash to the cent while the ledger replays
    # fills at full precision, so a fractional-share fill leaves a sub-cent
    # residual (2026-11-10: the slow book's first SGOV/VOO tranche halted the
    # account on $0.00084). When the cent diagnostic explains the whole residual
    # per order, the reconciliation counts as matched under the account's own
    # policy instead of halting for an operator. Never a cost or trading approval.
    alpaca_paper_cent_rounding_explained: bool = True
    # Days for which every minute's "nothing to do" signal is kept (signal_retention.py).
    signal_detail_days: int = Field(default=10, ge=2)
    # Alpaca lists the regulatory fees of a sale around 03:00 New York time the
    # next morning and takes them out of cash some minutes later. While the gap
    # is exactly those listed fees (at most $1, at most 24 hours) the account is
    # held as reconciled instead of halted; see paper_fee_debit.
    alpaca_paper_fee_debit_hold: bool = True
    # Bounded warm-up after a supervised restart (see stock_restart_grace).
    # Only stale-heartbeat / stale-data findings that predate the recorded
    # worker start are deferred, new entries stay blocked while warming up,
    # and any other breach still pauses. Requires the gateway boot markers
    # (PAPER_BOOT_ID / PAPER_WORKERS_STARTED_AT); without them there is no grace.
    stock_restart_grace_enabled: bool = True
    stock_restart_grace_seconds: int = Field(default=300, ge=0, le=900)
    # The previous process generation must have produced a watchdog heartbeat
    # within this long before the restart; longer gaps are outages, not deploys.
    stock_restart_grace_max_downtime_seconds: int = Field(default=1800, ge=60, le=7200)
    # Restart-storm guard: more grace windows than this per rolling hour are denied.
    stock_restart_grace_max_boots_per_hour: int = Field(default=3, ge=1, le=12)
    tradier_market_data_api_key: SecretStr = SecretStr("")
    tradier_api_key: SecretStr = SecretStr("")
    tradier_account_id: str = ""
    tradier_market_data_url: str = "https://api.tradier.com/v1"
    tradier_sandbox_url: str = "https://sandbox.tradier.com/v1"
    active_market_data_provider: str = "tradier"
    active_paper_broker: str = "tradier_sandbox"
    intraday_backfill_chunks_per_cycle: int = Field(default=1, ge=1, le=8)
    # Longest run of consecutive bar-less minutes, bracketed by real bars, that a
    # partial-venue feed (Alpaca IEX) may resolve as provider-verified no-trade
    # minutes. Longer runs stay missing and keep readiness fail-closed. 0 disables.
    intraday_no_trade_max_run_minutes: int = Field(default=5, ge=0, le=10)
    # After the close, a longer bar-less run (or one at the open or close) is
    # resolved the same way when a fresh query still returns no bar and at least
    # this many other symbols printed real bars in every one of those minutes, so
    # the feed was up. 0 disables, and only the short bracketed runs above count.
    intraday_no_trade_min_live_symbols: int = Field(default=10, ge=0, le=500)
    # Provider publication lag tolerated by feed_status, on top of the 60-second
    # late-trade allowance. Alpaca IEX publishes a 1-minute bar ~1-2 minutes
    # after the minute closes, so with no extra lag readiness flipped between
    # ready and stale every minute. With 120s, a bar is required once its
    # minute closed more than 3 minutes ago. A feed that stops updating is still
    # marked stale after that. 0 restores the strict boundary.
    intraday_publication_lag_seconds: int = Field(default=120, ge=0, le=300)
    # Broker-side exit re-arm (app/services/stock_exit_rearm.py): place an
    # Alpaca OCO (or a stop-only GTC order) for whole shares of a long position
    # that no live broker stop leg covers. It only adds protective sell orders,
    # and only ever for shares the broker reports as available.
    paper_exit_rearm_enabled: bool = True
    # Re-arm may also run while the account is halted or the kill switch is on.
    # Protective exits reduce risk. Recovery cancel/flatten always blocks it.
    paper_exit_rearm_while_halted: bool = True
    # While halted or paused the app-side stop does not run. Shares with no live
    # stop whose price is already below it are then sold at the market, in the
    # regular session only. Off: they wait for the resume.
    paper_sell_below_stop_while_paused: bool = True
    # A bracket entry that stays partially filled this long is cancelled, so its
    # filled shares can be covered by an OCO. Bracket legs only activate on a
    # complete fill.
    paper_exit_rearm_partial_entry_grace_minutes: int = Field(default=5, ge=1, le=390)
    iex_research_enabled: bool = False
    # A successful IEX research observation may queue a full feature refresh
    # (at most one per throttle window). Each refresh retrains every active
    # symbol; on a small VM that pegs the CPU all session and starves the
    # minutely intraday import, so small hosts turn this off and rely on the
    # off-hours feature-generation crontab instead.
    iex_feature_refresh_enabled: bool = True
    delayed_sip_research_enabled: bool = False
    # After-close research shadow book (research_shadow_book.py): a wider list
    # of stocks observed once a day on the research worker.  It places no
    # order and feeds no strategy.  ``extra_symbols`` grows the list beyond
    # the built-in 100 once the measured cost allows it.  Its weekly learner
    # (research_shadow_learner.py) ranks the same list for observation only.
    research_shadow_enabled: bool = True
    research_shadow_learner_enabled: bool = True
    research_shadow_universe_size: int = Field(default=100, ge=10, le=500)
    research_shadow_extra_symbols: list[str] = []
    research_shadow_batch_symbols: int = Field(default=25, ge=5, le=50)
    research_shadow_round_trip_cost_bps: float = Field(default=25.0, ge=0, le=200)
    research_shadow_max_vm_used_fraction: float = Field(default=0.80, gt=0.3, le=0.95)
    research_shadow_max_rss_mb: int = Field(default=700, ge=200, le=1400)
    research_shadow_max_seconds: int = Field(default=900, ge=60, le=3600)
    # The overnight research cycle (research_lab.py): reads what the day added
    # and writes the morning briefing.  It shares the shadow book's memory and
    # time limits, starts no experiment and places no order.
    research_lab_enabled: bool = True
    research_observation_only: bool = False
    stock_training_artifact_root: str = "./stock_training_artifacts"
    # Read-only launch preflight defaults are deliberately limited to the
    # supported paper-learning universe.  A cycle request always overrides
    # these values with its immutable symbols and provider.
    stock_learning_default_symbols: list[str] = ["AAPL", "MSFT", "QQQ", "SPY"]
    stock_learning_default_provider: str = "yfinance"
    # Research can cover a wider universe than the symbols admitted to paper
    # decisions. A symbol with incomplete execution data stays research-only.
    # The default is a liquid ~45-name list (index/sector ETFs + megacaps);
    # PAPER_EXECUTION_SYMBOLS in .replit carries the same list.
    paper_execution_symbols: list[str] = list(DEFAULT_PAPER_EXECUTION_SYMBOLS)
    # Hedge instruments (``trading_universe.hedge_symbols``); see
    # DEFAULT_PAPER_HEDGE_SYMBOLS.  An operator admitting the market hedge
    # later sets PAPER_HEDGE_SYMBOLS=SH.
    paper_hedge_symbols: list[str] = list(DEFAULT_PAPER_HEDGE_SYMBOLS)
    # Stale market data blocks only the affected symbol unless more than this
    # fraction of the execution universe (or SPY/QQQ) is stale: a broad outage
    # still blocks everything.
    paper_feed_broad_outage_fraction: float = Field(default=0.2, gt=0, le=1)
    # Correlation guard: max open (or pending-entry) positions per sector ETF
    # group for scheduled paper entries. The risk rule key
    # ``max_positions_per_sector`` overrides it; 0 disables the cap.
    paper_max_positions_per_sector: int = Field(default=3, ge=0, le=50)
    # Upper bound on extra (repair/backfill) intraday provider requests one
    # ingestion cycle may make across all symbols. The newest window for all
    # symbols is fetched with multi-symbol requests and does not count here.
    intraday_backfill_request_budget: int = Field(default=40, ge=0, le=150)
    # Server-side limit for sessions left idle inside a transaction (0 disables).
    # Re-arm paper trading automatically once a system pause has cleared every
    # recovery gate (see app/services/auto_revalidation.py); never for live.
    paper_auto_revalidation_enabled: bool = True
    paper_auto_revalidation_max_per_day: int = Field(default=6, ge=0, le=50)
    # Self-healing: fix the known routine stalls (missing meta-label model, stale
    # intraday symbols, expired learning leases) with per-case cooldowns and
    # daily caps (see app/services/self_healing.py); paper only.
    self_healing_enabled: bool = True
    database_idle_in_transaction_timeout_seconds: int = Field(default=600, ge=0, le=3600)
    # Wall-clock cap on repair requests per minutely import. Repairs run before
    # the import reports, so 40 sequential repair requests (~160 s on the VM)
    # made every live minute arrive late; leftover gaps wait for a later cycle.
    intraday_backfill_time_budget_seconds: float = Field(default=25.0, ge=0, le=120)
    # During the regular session the minutely import must finish inside its
    # minute: with the 25 s repair budget plus per-symbol reads it took 85-92 s
    # on 2026-11-06, runs expired and nine symbols went stale. Repairs during
    # the session get this smaller budget; the post-close job keeps the larger.
    intraday_backfill_session_time_budget_seconds: float = Field(default=8.0, ge=0, le=120)
    # Paper exploration lets candidate/research strategies place small, tagged
    # paper orders to generate learning data before they earn trial evidence.
    # Exploration fills never count as promotion evidence. Off by default.
    paper_exploration_enabled: bool = False
    paper_exploration_risk_fraction: float = Field(default=0.0025, gt=0, le=0.01)
    paper_exploration_max_positions: int = Field(default=12, ge=1, le=40)
    # Exploration budget (exploration_budget.py): each session may spend this
    # fraction of equity on learning-sized lots, allotted to the learning
    # BUYs whose evidence is scarcest; an item far from its evidence minimum
    # with a positive backtest expectancy may trade up to exploration_lift_max
    # times the learning size (never above the scheduled size).
    exploration_budget_fraction: float = Field(default=0.01, gt=0, le=0.05)
    exploration_lift_max: float = Field(default=2.0, ge=1.0, le=2.0)
    # Learning lots bought over any seven days may not exceed this fraction of
    # equity (0 = no weekly limit).  Lots opened days apart still fall together
    # in one market drop; the session budget alone lets 25 open in a week.
    exploration_weekly_budget_fraction: float = Field(default=0.0, ge=0, le=0.25)
    # Exploration lane (exploration_universe.py, reports/liquid-universe-*.md):
    # "core" keeps every entry on the execution list; "liquid_pit" admits the
    # top ``exploration_universe_terciles`` liquidity terciles of today's
    # S&P 500 members (spread proxy under ``exploration_universe_max_spread``)
    # for learning-sized exploration entries only.  At most
    # ``exploration_universe_max_candidates`` names with a daily-replica BUY
    # join the cycle (and the intraday feed) each day, admitted for
    # ``exploration_universe_admit_hours``.  Lane positions have their own
    # ``exploration_max_open`` slots, apart from the core caps.  Defaults set
    # by the pre-registered rule in scripts/run_liquid_universe_check.py: on
    # 2026-11-07 no tercile traded within 5 bps of the core list (T1 -45 bps
    # vs +7 per trade, 2015+), so the lane stays closed.
    exploration_universe: Literal["core", "liquid_pit"] = "core"
    exploration_universe_terciles: int = Field(default=1, ge=1, le=3)
    exploration_universe_max_spread: float = Field(default=0.01, gt=0, le=0.05)
    exploration_universe_min_price: float = Field(default=10.0, ge=1)
    exploration_universe_max_candidates: int = Field(default=30, ge=0, le=60)
    exploration_universe_admit_hours: int = Field(default=30, ge=1, le=96)
    exploration_max_open: int = Field(default=40, ge=0, le=100)
    # Per-entry-date caps on exploration entries (entry_protections.py):
    # same-day lots of one strategy, or in one sector, are one bet.
    exploration_max_entries_per_strategy_per_date: int = Field(default=3, ge=0, le=50)
    exploration_max_entries_per_sector_per_date: int = Field(default=3, ge=0, le=50)
    # Same-date correlation of trade returns for evidence accounting: m trades
    # opened on one date count as m / (1 + (m - 1) rho) effective trades.
    # 0.17: the raw same-date correlation within (strategy, date), 2015+
    # (residual 0.08; reports/liquid-universe-20261107.md).
    exploration_effective_rho: float = Field(default=0.17, ge=0, le=1)
    # Parallel read-only data loads for the signal batch (one session each);
    # 1 keeps the sequential path.
    paper_signal_load_workers: int = Field(default=6, ge=1, le=16)
    # Volatility-scaled sizing for daily-bar strategies (``daily_bar_execution``):
    # the risk-sized notional is multiplied by target / realized volatility
    # (annualized, from the last ``lookback`` daily close-to-close returns),
    # capped at 1.0 (never larger than the unscaled size) and floored at
    # ``floor``. When volatility cannot be computed the floor is used (fail
    # closed). A target of 0 disables scaling.
    # A risk-sized BUY of at least this many shares (but under one) buys one
    # whole share, since broker-side brackets need whole shares. At most twice
    # the sized notional. 0 keeps skipping sub-share sizes.
    paper_min_share_round_up: float = Field(default=0.5, ge=0, le=1)
    # A sub-share size still buys one whole share when that share costs at
    # most this fraction of equity. Exploration probes (0.25% of equity) were
    # below one share of every symbol over ~$250 and never traded, so those
    # strategies produced no learning data. 0 disables the floor.
    paper_min_one_share_equity_fraction: float = Field(default=0.015, ge=0, le=0.05)
    # Loss diagnosis checks whether an earnings report landed inside each
    # closed stock trade's hold (yfinance, cached; tests turn it off).
    loss_diagnosis_earnings_lookup: bool = True
    # One open (or pending) position per symbol across strategies: several
    # strategies holding the same name turned one bad move into 2-3 losses.
    paper_one_position_per_symbol: bool = True
    # Slow book (app/services/target_weight_book.py, reports/slow-book-20261107.md):
    # netted target-weight sleeves outside the slot and bracket system, four
    # monthly tranches on four weeks.  The passive arm holds the capital the
    # other strategies do not use in ``passive_arm_equity_symbol`` (an S&P 500
    # fund that no slot strategy trades: never SPY, QQQ, IWM or DIA) and
    # ``passive_arm_tbill_symbol``; ``passive_arm_equity_weight`` is the arm's
    # equity share, a risk budget the owner sets.  Paper only.
    target_weight_book_enabled: bool = True
    passive_arm_equity_weight: float = Field(default=0.20, ge=0, le=1)
    passive_arm_equity_symbol: str = "VOO"
    passive_arm_tbill_symbol: str = "SGOV"
    # A tranche skips a symbol whose change is under this fraction of the
    # tranche's capital; above the soft turnover budget the band is
    # multiplied by ``target_weight_band_widen_factor``.
    target_weight_rebalance_band: float = Field(default=0.02, ge=0, le=0.5)
    target_weight_band_widen_factor: float = Field(default=2.0, ge=1, le=10)
    # One-sided turnover (half of buys plus sells) of the book's own fills
    # over the trailing 12 months, in multiples of average equity.  Above the
    # soft budget the bands widen; at the hard cap only risk-reducing sells go out.
    target_weight_turnover_soft: float = Field(default=8.0, gt=0, le=50)
    target_weight_turnover_hard: float = Field(default=10.0, gt=0, le=50)
    # Equity left free outside the passive arm when it is sized, and a cash
    # buffer for the marketable limit collar and price moves before the fill.
    # The reserve was 10% for IBS / RSI(2) entries; both moved to shadow in the
    # short-horizon re-verdict (reports/short-horizon-reverdict-20261107.md), so
    # it is 2%: enough headroom under the gross-exposure cap for a cost probe
    # (up to cost_probe_max_notional) and exploration lots, the rest goes to
    # the passive arm.
    target_weight_slot_reserve: float = Field(default=0.02, ge=0, le=1)
    target_weight_cash_buffer: float = Field(default=0.005, ge=0, le=0.1)
    # Weekday (0 = Monday) of the four tranche dates: tranche k rebalances on
    # the k-th such weekday of each month (or the next session of that week).
    target_weight_rebalance_weekday: int = Field(default=1, ge=0, le=4)
    # Marketable limit: buys at the decision price plus the collar, sells minus it.
    target_weight_limit_collar_bps: float = Field(default=20.0, ge=0, le=150)
    target_weight_min_order_notional: float = Field(default=5.0, ge=1)
    # Step 2 pass rule (first three complete monthly cycles).
    target_weight_weight_tolerance: float = Field(default=0.01, gt=0, le=0.1)
    target_weight_tracking_tolerance_bps: float = Field(default=15.0, gt=0, le=500)
    target_weight_pass_cycles: int = Field(default=3, ge=1, le=24)
    # Same-day re-entries (app/services/stock_paper_autotrader.py _buy_key):
    # each new entry after an ended one gets a fresh order key; these cap how
    # often one strategy re-enters one symbol per session, and how soon it
    # retries after the broker rejected an entry.
    paper_max_entries_per_symbol_per_day: int = Field(default=3, ge=1, le=20)
    paper_entry_reject_retry_minutes: int = Field(default=30, ge=0, le=390)
    # Wait before re-sending an exit sell the broker rejected (a new key each time, capped by SELL_RETRY_LIMIT).
    paper_exit_reject_retry_minutes: int = Field(default=5, ge=0, le=390)
    # News symbol discovery (news_discovery.py): Alpaca news admits up to
    # ``news_discovery_max_symbols`` listed stocks outside the execution
    # universe for ``news_discovery_admit_days``. The strategies still decide
    # entries; every entry on a discovered symbol is learning-sized.
    news_discovery_enabled: bool = True
    news_discovery_max_symbols: int = Field(default=8, ge=0, le=15)
    news_discovery_lookback_hours: int = Field(default=24, ge=1, le=96)
    news_discovery_min_articles: int = Field(default=2, ge=1, le=20)
    news_discovery_min_sentiment: float = Field(default=0.25, ge=0, le=1)
    # Stories with a direction (not routine notes) a symbol needs; one story
    # admitted OKLO on a sales beat next to a wider loss.
    news_discovery_min_directional: int = Field(default=2, ge=1, le=10)
    news_discovery_admit_days: int = Field(default=3, ge=1, le=10)
    # Per-session news tone history (news_history.py): each discovery run
    # spends this many Alpaca news requests (50 items each, 200 a minute
    # allowed) extending the cached per symbol-day tone series back to 2015
    # for the single-stock universe. 0 turns the backfill off.
    news_history_backfill_requests_per_run: int = Field(default=120, ge=0, le=1000)
    news_discovery_min_price: float = Field(default=5.0, ge=1)
    news_discovery_min_dollar_volume: float = Field(default=20_000_000, ge=0)
    paper_vol_target_annual: float = Field(default=0.15, ge=0, le=2)
    paper_vol_lookback_days: int = Field(default=20, ge=5, le=252)
    paper_vol_scale_floor: float = Field(default=0.25, gt=0, le=1)
    # Meta-label filter for BUY signals (app/services/meta_label.py).
    # "shadow" records the calibrated probability, threshold and the take/skip
    # decision it would make on every actionable BUY without changing orders;
    # it degrades to "off" when the model artifact is missing or invalid.
    # "enforce" skips BUYs the filter rejects and fails closed (skips every
    # BUY) when the artifact is unavailable. Never enable enforce without a
    # forward paper review of the shadow records.
    paper_meta_label_mode: str = "shadow"
    # Empty = <backend>/stock_training_artifacts/meta_label/meta_label_model.joblib
    # (produced by scripts/train_meta_label.py).
    paper_meta_label_model_path: str = ""
    # Earnings blackout (app/services/earnings_calendar.py): skip new paper
    # BUYs when an earnings report falls within this many sessions (today
    # included), so a lot is not held through the gap. Funds are unaffected
    # and an unavailable calendar does not block. 0 disables.
    paper_earnings_blackout_sessions: int = Field(default=10, ge=0, le=60)
    # Real economic data (app/services/economic_data.py). Without a key the
    # placeholder rows stay, labelled mock_macro, and nothing trades on them.
    fred_api_key: SecretStr = SecretStr("")
    # Scheduled market-wide announcements (app/services/market_events.py):
    # FOMC decisions, CPI and the jobs report. Overnight-holding strategies
    # skip new BUYs the session before each one and the FOMC day until
    # 14:30 ET; intraday strategies skip only the FOMC morning.
    market_event_blackout_enabled: bool = True
    market_events_fomc_url: str = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
    # Market-wide gauges (app/services/market_gauges.py): the VIX and the share
    # of S&P 500 members above their 200-day average. Always recorded on each
    # entry for loss diagnosis; sizing on them is opt-in until backtested.
    paper_market_gauge_sizing_enabled: bool = False
    market_gauge_high_vix: float = Field(default=30.0, gt=0)
    market_gauge_weak_breadth_pct: float = Field(default=40.0, ge=0, le=100)
    # Entry protections (app/services/entry_protections.py): entry-only
    # circuit breakers for scheduled and exploration paper BUYs.  They never
    # block sells/exits.  A risk-rule key with the same name minus the
    # ``paper_`` prefix overrides each value; 0 disables that protection.
    paper_stoploss_guard_count: int = Field(default=3, ge=0, le=100)
    paper_stoploss_guard_global_count: int = Field(default=0, ge=0, le=100)
    paper_stoploss_guard_lookback_minutes: int = Field(default=360, ge=0, le=10080)
    paper_stoploss_guard_pause_minutes: int = Field(default=120, ge=0, le=10080)
    paper_exit_cooldown_minutes: int = Field(default=30, ge=0, le=10080)
    paper_low_profit_trades: int = Field(default=4, ge=0, le=100)
    paper_low_profit_lock_minutes: int = Field(default=1440, ge=0, le=43200)
    paper_session_drawdown_lock_pct: float = Field(default=0.02, ge=0, le=1)
    paper_entry_open_buffer_minutes: int = Field(default=15, ge=0, le=390)
    paper_entry_close_buffer_minutes: int = Field(default=10, ge=0, le=390)
    # Per-strategy drawdown lock (entry_protections #6): realized drawdown over
    # the strategy's last N closed trades >= pct x (allocation fraction x
    # equity) blocks that strategy's new entries for the rest of the session
    # plus N sessions.  Exits are never blocked.
    paper_strategy_drawdown_trades: int = Field(default=10, ge=0, le=500)
    paper_strategy_drawdown_lock_sessions: int = Field(default=3, ge=0, le=60)
    paper_strategy_drawdown_lock_pct: float = Field(default=0.05, ge=0, le=1)
    paper_strategy_allocation_fraction: float = Field(default=0.10, ge=0, le=1)
    # Autonomous BUY entries with no fill this long after submission (same
    # session) are cancelled; 0 disables.  Sells/exit legs are never touched.
    paper_stale_entry_cancel_minutes: int = Field(default=30, ge=0, le=390)
    # App-side exit sells (signal, policy and protective-stop SELLs are limit
    # orders at the cycle's price) still unfilled this long are cancelled and
    # re-issued by the next cycle at the current price; 0 disables.
    paper_stale_exit_cancel_minutes: int = Field(default=10, ge=0, le=390)
    # Broker-rejected stock paper orders in 24h that raise one warning
    # notification (never critical, so it cannot gate exits); 0 disables.
    paper_order_reject_alert_count: int = Field(default=3, ge=0, le=1000)
    # Entry window for daily-bar strategies (``daily_bar_execution``, e.g.
    # RSI(2) Pullback / IBS Mean Reversion), in minutes after the session open
    # from ``exchange_sessions.session_bounds``.  The backtester fills these
    # entries at the next session's open, so paper BUYs are allowed only in
    # [open + start, open + end) (clamped to the session close); outside it
    # they open no new positions.  Exits are not affected.  An empty window
    # (end <= start) disables their entries.  The time-of-day entry protection
    # (``paper_entry_open_buffer_minutes``) still applies on top of this.
    paper_daily_bar_entry_window_start_minutes: int = Field(default=5, ge=0, le=390)
    paper_daily_bar_entry_window_end_minutes: int = Field(default=45, ge=0, le=390)
    # Stock monitor pause tuning.  Broker/reconciliation health breaches while
    # the market is closed (outside [open - N minutes, close]) are recorded but
    # do not pause the stock path; a breach still present N minutes before the
    # open pauses as before.  In the first M minutes after the open the
    # current-session minute bars are still arriving, so a broad freshness
    # gap is a warning (each order still checks its own symbol's feed).
    paper_monitor_offhours_deferral_enabled: bool = True
    paper_monitor_offhours_resume_minutes_before_open: int = Field(default=30, ge=0, le=240)
    paper_monitor_open_feed_grace_minutes: int = Field(default=10, ge=0, le=60)
    # Unattended paper operation.  Explained technical halts auto-resume only
    # after cooldown plus fresh clean evidence; 0 disables the auto-resume.
    paper_auto_resume_enabled: bool = True
    # Edge-decay re-admission: quarantine before the first governed retry,
    # exponential backoff base on repeated failures, retire after N failures.
    strategy_readmission_quarantine_hours: int = Field(default=72, ge=1, le=24 * 90)
    strategy_readmission_backoff_factor: int = Field(default=2, ge=1, le=10)
    strategy_readmission_max_attempts: int = Field(default=3, ge=1, le=20)
    # Drift-triggered retraining (app/services/drift_retraining.py): a
    # persistent model.* monitoring breach starts one governed challenger
    # cycle (trigger "drift"; every gate intact) instead of waiting for the
    # calendar retrain (weekdays 11:15 and 13:15).  One open drift cycle at a time, a cooldown after
    # a cycle ends, exponential back-off on repeated failures, a daily cap.
    drift_retrain_enabled: bool = True
    drift_retrain_cooldown_hours: int = Field(default=48, ge=1, le=24 * 90)
    drift_retrain_max_per_day: int = Field(default=1, ge=0, le=20)
    drift_retrain_backoff_factor: int = Field(default=2, ge=1, le=10)
    # Paper-only loss feedback loop (app/services/loss_feedback.py).
    # Attribution window feeding the research agenda and weights.
    loss_feedback_lookback_days: int = Field(default=30, ge=1, le=365)
    loss_agenda_max_strategies: int = Field(default=3, ge=1, le=25)
    loss_agenda_max_symbols: int = Field(default=4, ge=1, le=25)
    # Passing experiments become versioned parameter sets that must clear a
    # governed cycle (fresh holdout, challenger, forward trial, promotion).
    # Off: that cycle trains the stock model and never reads the parameters, so
    # its promotion says nothing about them, and each try uses up fresh dates.
    # Turn on only once a cycle tests the parameters themselves.
    paper_parameter_application_enabled: bool = False
    # Meta-label auto-enforce bar (only when paper_meta_label_mode="shadow").
    meta_label_auto_enforce_enabled: bool = True
    meta_label_enforce_min_samples: int = Field(default=30, ge=5, le=10000)
    meta_label_enforce_min_precision: float = Field(default=0.55, ge=0, le=1)
    meta_label_enforce_min_recall: float = Field(default=0.5, ge=0, le=1)
    meta_label_enforce_min_lift: float = Field(default=0.05, ge=0, le=1)
    meta_label_demote_min_samples: int = Field(default=20, ge=5, le=10000)
    meta_label_demote_precision: float = Field(default=0.5, ge=0, le=1)
    # Meta-label threshold. The owner's goal is profit after costs (2026-11-06),
    # not a win rate: the cutoff maximises validation total net return
    # (expectancy x trades), so it keeps every trade that adds money. The
    # win-rate floor stays available but is off by default.
    meta_label_min_win_rate: float = Field(default=0.0, ge=0, le=1)
    meta_label_objective: str = Field(default="total", pattern="^(expectancy|total)$")
    # Self-retraining off hours on replayed history plus closed paper round
    # trips; each realised paper outcome weighs this many replayed events.
    meta_label_retrain_enabled: bool = True
    meta_label_retrain_max_age_days: int = Field(default=7, ge=1, le=365)
    meta_label_retrain_min_new_outcomes: int = Field(default=10, ge=1, le=10000)
    meta_label_paper_outcome_weight: float = Field(default=3.0, ge=0, le=100)
    meta_label_history_start: str = "2008-06-01"
    # Empty = <backend>/stock_training_artifacts/meta_label/history
    meta_label_history_dir: str = ""
    # Strategy discovery: weekly off-hours test of the rule-candidate library;
    # admissible candidates become rule_<id> paper_trading_candidate rows
    # (exploration only).  require_proven also demands the deflated Sharpe.
    strategy_discovery_enabled: bool = True
    strategy_discovery_admission_enabled: bool = True
    strategy_discovery_require_proven: bool = False
    strategy_discovery_max_new: int = Field(default=3, ge=0, le=20)
    strategy_discovery_max_live: int = Field(default=10, ge=0, le=50)
    strategy_discovery_history_start: str = "2000-01-01"
    # Mutation: each run breeds children of the near-misses (rule_mutation),
    # charges every child ever tried to the deflated Sharpe, and stops when
    # three runs in a row produced no child better than its parent.
    # Paused (off by default) since 2026-11-10 by the frozen forward
    # experiments of reports/local-sweep-20261110/forward-experiments.md:
    # no new rule, gate, lookback or universe is tested on history while the
    # six pre-registered candidates collect their forward samples; the
    # library's weekly re-grading (same hashes, no new trials) continues.
    strategy_discovery_mutation_enabled: bool = False
    strategy_discovery_mutation_budget_seconds: int = Field(default=300, ge=0, le=3600)
    # Experiment engine: weekly, the repeating loss lessons choose which gate
    # experiments to replay; a candidate that passes the pre-registered rule is
    # adopted on the strategy row (adoption_enabled) and judged on its forward
    # paper trades (verdict_min/max_trades) with an automatic revert.
    experiment_engine_enabled: bool = True
    experiment_engine_adoption_enabled: bool = True
    experiment_engine_max_experiments: int = Field(default=4, ge=0, le=20)
    experiment_engine_cooldown_days: int = Field(default=28, ge=1, le=365)
    experiment_engine_history_start: str = "2000-01-01"
    # Point-in-time universe: the experiment engine and strategy discovery
    # replay every past S&P 500 member that still has history, and a single
    # stock can only be entered while it was a member (ETFs always).  Off =
    # today's survivorship-biased list.  On by the pre-registered rule of
    # scripts/run_survivorship_check.py (coverage since 2010 80.9% >= 70%,
    # worst-case engine run 2 min of 30; reports/survivorship-20261106.md).
    replay_point_in_time_universe: bool = True
    # Discovery's own switch (None follows replay_point_in_time_universe). The
    # point-in-time universe takes discovery from the execution list to ~485
    # symbols of history since 2000; on the compact deployed worker the memory
    # guard killed that run on 2026-11-10, so production turns it off and the
    # full-history research runs locally (scripts/local_sweep.py).
    strategy_discovery_point_in_time: Optional[bool] = None
    # Research data snapshots (research_data.py).  ``research_snapshot_root``
    # is where snapshot folders live (default ~/.paper-training).  With
    # ``research_snapshot_id`` set, strategy discovery and the experiment
    # engine replay that snapshot instead of the app's cached yfinance history
    # and record its id; unset (production), they record that they used the
    # app's own history.
    research_snapshot_root: str = ""
    research_snapshot_id: str = ""
    # Admission requirement for new experiments (experiment_admission.py): a
    # new rule row, engine experiment or forward-spec candidate starts only if
    # it can reach its verdict within this many years under favourable inputs,
    # its family is not closed in the hypothesis register, and the run has
    # compute left.  The six experiments frozen on 2026-11-10 are unaffected.
    experiment_admission_enabled: bool = True
    experiment_admission_max_years: float = Field(default=2.0, gt=0, le=50)
    experiment_admission_compute_minutes: float = Field(default=60.0, gt=0, le=1440)
    experiment_admission_minutes_per_experiment: float = Field(default=2.0, ge=0, le=120)
    experiment_verdict_min_trades: int = Field(default=20, ge=5, le=500)
    experiment_verdict_max_trades: int = Field(default=60, ge=5, le=1000)
    # Which forward judge acts on an adopted change (verdict_stats.py):
    # "fixed_20" (20 trades after vs 20 before, 10 bps revert margin) or
    # "e_process" (always-valid betting e-process on SPY-adjusted paired
    # differences, e-LOND confirmations, 120-trade cap).  Both are computed
    # and recorded in every change_verdict payload; only this one acts.
    # "e_process" since 2026-12-07: fixed_20 compared 20 unpaired trades with
    # the 20 before, checked daily, and confirmed or reverted on noise.
    experiment_verdict_method: Literal["fixed_20", "e_process"] = "e_process"
    # Multiplicity hurdle on adoption: the adopted candidate's backtest
    # expectancy must clear t >= 3 or a deflated Sharpe > 0.95 counting every
    # candidate ever tried for the strategy; an additional check beside RULE,
    # reported in the decision payload.  Default from the pre-registered rule
    # of scripts/replay_verdicts.py (reports/verdict-replay-20261107.md).
    experiment_multiplicity_hurdle: bool = True
    # Gate cost: each withheld BUY of the last N sessions is replayed under the
    # strategy's tested exits.  The window must outlast the longest holding
    # time: a day is judged only once that is over (gate_cost.py).
    gate_cost_lookback_sessions: int = Field(default=60, ge=30, le=250)
    # Setup shadow: every candidate gate value is decided alongside the live
    # one on each BUY and scored from the next open; the per-candidate
    # record covers the last N sessions (setup_shadow.py).
    setup_shadow_lookback_sessions: int = Field(default=120, ge=1, le=500)
    # Paper cost calibration: the replay cost model is fitted to the last N
    # sessions of paper fills; a (symbol class, time bucket) cell needs
    # min_fills fills before its multiplier is fitted (paper_cost_calibration.py).
    paper_cost_calibration_lookback_sessions: int = Field(default=60, ge=1, le=250)
    paper_cost_calibration_min_fills: int = Field(default=20, ge=1, le=1000)
    # The yardstick (yardstick.py, reports/yardstick-20261107.md): every verdict
    # is also read at 5/10/25 bps a round trip, the published model and any
    # calibrated cell with >= 20 fills; turnover uses this slot size (the
    # replayed book's 5% of equity a trade). The short-hold veto (median hold
    # < 20 sessions needs out-of-sample gross >= max(30 bps, 3 x round-trip
    # cost)) blocks engine adoptions and new discovery admissions when on.
    yardstick_slot_fraction: float = Field(default=0.05, gt=0, le=1)
    yardstick_short_hold_veto: bool = True
    # Event logs (event_logs.py, reports/event-logs-20261107.md): zero-cost
    # forward logs of the market-adjusted earnings window (close two sessions
    # before the report to one after) and the pre-ex-dividend week for
    # point-in-time S&P 500 members.  The calendar refresh fetches at most N
    # yfinance calendars a run.  Off stops both logs; nothing trades on them.
    event_logs_enabled: bool = True
    event_logs_calendar_fetches_per_run: int = Field(default=120, ge=0, le=600)
    # Cost probes (cost_probes.py): one-share paper round trips spread over the
    # week on the liquid ETFs and a few large caps, so the cost cells keep
    # filling when the strategies stop trading. 0 per week disables them.
    cost_probe_per_week: int = Field(default=3, ge=0, le=20)
    cost_probe_quantity: int = Field(default=1, ge=1, le=10)
    cost_probe_max_notional: float = Field(default=1000.0, gt=0, le=10000)
    cost_probe_hold_minutes: int = Field(default=30, ge=1, le=360)
    cost_probe_symbols: list[str] = ["SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "AAPL", "MSFT", "AMZN", "GOOGL"]
    # Monthly sleeves (sleeve_guardrail.py): skipped by the fixed_20 verdict and
    # judged by the pre-registered harm guardrail on daily active P&L against
    # the passive arm; action_enabled lets a harmful sleeve be paused.
    sleeve_guardrail_enabled: bool = True
    sleeve_guardrail_action_enabled: bool = True
    # Defensive sleeve (defensive_sleeve.py, reports/defensive-sleeve-20261107.md):
    # Design A failed the step 3 rule, so it runs as a zero-capital shadow (no
    # orders) with daily shadow P&L against the passive arm and one re-decision.
    defensive_shadow_enabled: bool = True
    # Performance-weighted paper risk fractions (bounded, shrink-first).
    paper_allocation_weighting_enabled: bool = True
    paper_allocation_floor: float = Field(default=0.5, gt=0, le=1)
    paper_allocation_ceiling: float = Field(default=1.25, ge=1, le=2)
    paper_allocation_min_trades: int = Field(default=5, ge=1, le=500)
    paper_allocation_lookback_trades: int = Field(default=20, ge=1, le=500)
    paper_allocation_lookback_days: int = Field(default=60, ge=1, le=365)
    paper_allocation_return_scale: float = Field(default=0.02, gt=0, le=1)
    paper_allocation_shrinkage_trades: int = Field(default=10, ge=0, le=500)
    paper_allocation_max_share: float = Field(default=0.5, gt=0, le=1)
    # Regime-aware multiplier on the weight (reports/regime-allocation-20261106.md decides the default).
    paper_allocation_regime_enabled: bool = False
    # Warn this long before a standing paper mandate expires.
    paper_mandate_expiry_warning_hours: int = Field(default=48, ge=1, le=24 * 30)
    # Warn from this database size. The app cannot see Replit's limit; its billing
    # page gives 100 GiB for a production database on a paid plan.
    database_size_warn_gib: float = Field(default=80.0, gt=0)
    # External alert delivery.  Channels are enabled only when configured.
    alert_min_severity: str = "warning"
    alert_dedupe_window_minutes: int = Field(default=60, ge=1, le=24 * 60)
    alert_max_attempts: int = Field(default=5, ge=1, le=20)
    alert_webhook_url: SecretStr = SecretStr("")
    alert_webhook_signing_secret: SecretStr = SecretStr("")
    alert_telegram_bot_token: SecretStr = SecretStr("")
    alert_telegram_chat_id: str = ""
    alert_email_smtp_host: str = ""
    alert_email_smtp_port: int = Field(default=587, ge=1, le=65535)
    alert_email_smtp_username: str = ""
    alert_email_smtp_password: SecretStr = SecretStr("")
    alert_email_from: str = ""
    alert_email_to: str | list[str] = []  # always a list once read: see read_alert_addresses
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # A shared workspace .env also contains frontend and provider-specific
    # values. The backend should consume only its declared settings rather
    # than refusing to start because another service added a valid variable.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("stock_learning_default_symbols")
    @classmethod
    def validate_learning_universe(cls, values: list[str]) -> list[str]:
        symbols = sorted({value.strip().upper() for value in values})
        if not symbols or len(symbols) > 25 or any(
            not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", symbol) for symbol in symbols
        ):
            raise ValueError("Learning universe requires 1 to 25 valid stock symbols")
        return symbols

    @field_validator("paper_execution_symbols")
    @classmethod
    def validate_paper_execution_universe(cls, values: list[str]) -> list[str]:
        symbols = sorted({value.strip().upper() for value in values})
        if not symbols or len(symbols) > MAX_PAPER_EXECUTION_SYMBOLS or any(
            not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", symbol) for symbol in symbols
        ):
            raise ValueError(
                f"Paper execution universe requires 1 to {MAX_PAPER_EXECUTION_SYMBOLS} valid stock symbols"
            )
        return symbols

    @field_validator("paper_hedge_symbols")
    @classmethod
    def validate_paper_hedge_symbols(cls, values: list[str]) -> list[str]:
        symbols = sorted({value.strip().upper() for value in values if str(value).strip()})
        if len(symbols) > MAX_PAPER_HEDGE_SYMBOLS or any(
            not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", symbol) for symbol in symbols
        ):
            raise ValueError(f"Paper hedge universe allows at most {MAX_PAPER_HEDGE_SYMBOLS} valid stock symbols")
        return symbols

    @field_validator("passive_arm_equity_symbol", "passive_arm_tbill_symbol")
    @classmethod
    def validate_passive_arm_symbol(cls, value: str) -> str:
        symbol = str(value).strip().upper()
        if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,15}", symbol):
            raise ValueError("Passive arm symbols must be valid stock symbols")
        # The slot strategies (IBS, RSI(2)) trade the four index ETFs; one
        # position per symbol would block them if the arm held one.
        if symbol in {"SPY", "QQQ", "IWM", "DIA"}:
            raise ValueError("The passive arm never holds SPY, QQQ, IWM or DIA")
        return symbol

    @model_validator(mode="after")
    def validate_target_weight_book(self) -> "Settings":
        if self.passive_arm_equity_symbol == self.passive_arm_tbill_symbol:
            raise ValueError("The passive arm's equity and T-bill symbols must differ")
        if self.target_weight_turnover_soft > self.target_weight_turnover_hard:
            raise ValueError("The soft turnover budget must not exceed the hard cap")
        return self

    @field_validator("database_url", mode="before")
    @classmethod
    def use_psycopg_v3(cls, value: str) -> str:
        if value.startswith("postgresql://"):
            return value.replace("postgresql://", "postgresql+psycopg://", 1)
        if value.startswith("postgres://"):
            return value.replace("postgres://", "postgresql+psycopg://", 1)
        return value

    @model_validator(mode="before")
    @classmethod
    def trim_pasted_values(cls, values):
        """A key pasted with a space or line end is refused by the broker library, and ``true `` is no yes or no."""
        return {name: value.strip() if isinstance(value, str) else value for name, value in values.items()} if isinstance(values, dict) else values

    # The owner types these by hand. A slip may cost the alerts, never the start of the app.
    @field_validator("alert_email_to", mode="before")
    @classmethod
    def read_alert_addresses(cls, value) -> list[str]:
        """``a@b.com``, ``a@b.com, c@d.com`` or a JSON list."""
        rows = value if isinstance(value, list) else re.split(r"[,;\s]+", str(value or "").strip("[] "))
        return [row for row in (str(item).strip(" \"'") for item in rows) if row]

    @field_validator("alert_email_smtp_port", mode="before")
    @classmethod
    def read_alert_port(cls, value):
        text = str(value)
        return int(text) if text.isdecimal() and 1 <= int(text) <= 65535 else 587

    @field_validator("alert_min_severity")
    @classmethod
    def read_alert_severity(cls, value: str) -> str:
        return value.lower() if value.lower() in {"info", "warning", "critical"} else "warning"

    @field_validator("auth_identity_roles", "auth_identity_principal_types", mode="before")
    @classmethod
    def parse_identity_roles(cls, value):
        if value is None or value == "":
            return {}
        if isinstance(value, str):
            return json.loads(value)
        return value

    @model_validator(mode="after")
    def validate_auth_mode(self) -> "Settings":
        if self.auth_mode not in {"local_role_keys", "production_identity", "clerk_gateway"}:
            raise ValueError("auth_mode must be local_role_keys, production_identity, or clerk_gateway")
        if self.active_market_data_provider not in {"tradier", "alpaca_iex", "alpaca_sip"}:
            raise ValueError("active_market_data_provider must be tradier, alpaca_iex, or alpaca_sip")
        if self.active_market_data_provider in {"alpaca_iex", "alpaca_sip"} and (
            self.allow_live_trading or self.active_paper_broker != "alpaca_paper"
        ):
            raise ValueError("Alpaca intraday feeds are available only for live-disabled Alpaca paper operation")
        if self.active_paper_broker not in {"tradier_sandbox", "alpaca_paper"}:
            raise ValueError("active_paper_broker must be tradier_sandbox or alpaca_paper")
        if self.paper_meta_label_mode not in {"off", "shadow", "enforce"}:
            raise ValueError("paper_meta_label_mode must be off, shadow, or enforce")
        return self

    @model_validator(mode="after")
    def apply_development_paper_binding(self) -> "Settings":
        """Bind the local database to its own paper account when configured.

        All three development values are required together; a partial set
        fails closed rather than mixing one account's keys with another
        account's binding. Non-local environments never read them.
        """
        dev_values = (
            self.dev_paper_alpaca_api_key.get_secret_value().strip(),
            self.dev_paper_alpaca_api_secret.get_secret_value().strip(),
            self.dev_paper_broker_account_id.get_secret_value().strip(),
        )
        self.paper_binding_source = "shared"
        if self.environment != "local" or not any(dev_values):
            return self
        if not all(dev_values):
            raise ValueError(
                "Development paper binding requires DEV_PAPER_ALPACA_API_KEY, "
                "DEV_PAPER_ALPACA_API_SECRET, and DEV_PAPER_BROKER_ACCOUNT_ID together"
            )
        self.paper_alpaca_api_key = SecretStr(dev_values[0])
        self.paper_alpaca_api_secret = SecretStr(dev_values[1])
        self.paper_broker_account_id = dev_values[2]
        self.paper_binding_source = "development"
        return self

    def validate_production_configuration(self) -> list[str]:
        """Return non-secret production blockers without exposing secret values."""
        blockers: list[str] = []
        if self.production_identity_required:
            if self.auth_mode == "clerk_gateway":
                if len(self.internal_auth_secret.get_secret_value()) < 32:
                    blockers.append("internal Clerk gateway authentication is unavailable")
                if not self.clerk_secret_key.get_secret_value() or not self.clerk_publishable_key:
                    blockers.append("Clerk production authentication is not configured")
            elif self.auth_mode == "production_identity":
                signing_secret = self.auth_identity_signing_secret.get_secret_value()
                if len(signing_secret) < 32:
                    blockers.append("identity signing secret is missing or too short")
                if not self.auth_identity_roles:
                    blockers.append("identity-to-role mapping is missing")
                elif any(role not in {"viewer", "researcher", "operator", "admin"} for role in self.auth_identity_roles.values()):
                    blockers.append("identity-to-role mapping contains an unknown role")
                principal_types = set(self.auth_identity_principal_types.values())
                required_types = {"operator", "reviewer", "service", "worker", "scheduler", "emergency"}
                if set(self.auth_identity_principal_types) != set(self.auth_identity_roles):
                    blockers.append("identity principal inventory does not match the role mapping")
                elif not required_types.issubset(principal_types):
                    blockers.append("identity principal inventory is missing a required production class")
                if not self.auth_identity_issuer:
                    blockers.append("identity issuer is missing")
                if not self.auth_identity_audience:
                    blockers.append("identity audience is missing")
                if self.auth_identity_max_token_seconds < 60 or self.auth_identity_max_token_seconds > 3600:
                    blockers.append("identity token lifetime limit is invalid")
            else:
                blockers.append("production identity authentication is not enabled")
            if not self.paper_credentials_configured:
                blockers.append("explicit paper broker credentials are missing")
            if not self.paper_account_binding:
                blockers.append("explicit paper broker account binding is missing")
            live_pair = bool(
                self.live_alpaca_api_key.get_secret_value()
                or self.live_alpaca_api_secret.get_secret_value()
            )
            if live_pair and not (
                self.live_alpaca_api_key.get_secret_value()
                and self.live_alpaca_api_secret.get_secret_value()
            ):
                blockers.append("live broker credentials must be provided as a complete pair")
            if live_pair and not self.live_broker_account_id.strip():
                blockers.append("explicit live broker account binding is missing")
            if live_pair and (
                hmac.compare_digest(
                    self.paper_alpaca_api_key.get_secret_value(),
                    self.live_alpaca_api_key.get_secret_value(),
                )
                or hmac.compare_digest(
                    self.paper_alpaca_api_secret.get_secret_value(),
                    self.live_alpaca_api_secret.get_secret_value(),
                )
            ):
                blockers.append("paper and live broker credentials must be distinct")
            if (
                self.paper_broker_account_id.strip()
                and self.live_broker_account_id.strip()
                and hmac.compare_digest(
                    self.paper_broker_account_id.strip(),
                    self.live_broker_account_id.strip(),
                )
            ):
                blockers.append("paper and live broker account bindings must be distinct")
            if self.allow_live_trading:
                admin_count = sum(role == "admin" for role in self.auth_identity_roles.values())
                if self.environment != self.live_environment_name or self.live_environment_name != "approved-live":
                    blockers.append("live trading requires the approved-live runtime environment")
                if not self.live_broker_name.strip():
                    blockers.append("live trading requires an explicit live broker")
                if not self.live_credentials_configured:
                    blockers.append("live trading requires explicit live broker credentials")
                if admin_count < 2:
                    blockers.append("live trading requires two distinct mapped admin identities")
        return blockers

    @property
    def paper_credentials_configured(self) -> bool:
        if self.active_paper_broker == "tradier_sandbox":
            return bool(
                self.tradier_api_key.get_secret_value()
                and self.tradier_account_id.strip()
            )
        if self.environment == "local":
            return bool(
                (self.paper_alpaca_api_key.get_secret_value() or self.alpaca_api_key.get_secret_value())
                and (self.paper_alpaca_api_secret.get_secret_value() or self.alpaca_api_secret.get_secret_value())
            )
        return bool(
            self.paper_alpaca_api_key.get_secret_value()
            and self.paper_alpaca_api_secret.get_secret_value()
        )

    @property
    def paper_account_binding(self) -> str:
        if self.paper_broker_account_id.strip():
            return self.paper_broker_account_id.strip()
        if self.active_paper_broker == "tradier_sandbox":
            return self.tradier_account_id.strip()
        return ""

    @property
    def production_identity_required(self) -> bool:
        return self.environment == "production" or self.environment == self.live_environment_name

    def paper_broker_credentials(self) -> tuple[str, str]:
        """Return paper credentials without ever falling back across environments."""
        if self.environment == "local":
            return (
                self.paper_alpaca_api_key.get_secret_value() or self.alpaca_api_key.get_secret_value(),
                self.paper_alpaca_api_secret.get_secret_value() or self.alpaca_api_secret.get_secret_value(),
            )
        return (
            self.paper_alpaca_api_key.get_secret_value(),
            self.paper_alpaca_api_secret.get_secret_value(),
        )

    @property
    def paper_account_belongs_to_published_app(self) -> bool:
        """True in the Replit workspace when it has no paper account of its own.

        Workspace and published app share their secrets, so without the
        DEV_PAPER_* values the workspace would hold the published app's broker
        keys with a different database. ``REPL_ID`` is set by Replit only, so a
        copy on someone's own machine is not affected.
        """
        return (
            self.environment == "local"
            and self.paper_binding_source != "development"
            and bool(os.environ.get("REPL_ID", "").strip())
        )

    def short_paper_hosted(self) -> bool:
        return self.environment != "local" and all(v.get_secret_value().strip() for v in (
            self.short_paper_alpaca_api_key, self.short_paper_alpaca_api_secret,
            self.short_paper_broker_account_id))

    def short_paper_credentials(self) -> tuple[str, str, str]:
        """Key, secret and account for the short pilot; never the long lane's pair when hosted."""
        if self.environment == "local":
            key, secret = self.paper_broker_credentials()
            return key, secret, self.dev_paper_broker_account_id.get_secret_value().strip()
        return (self.short_paper_alpaca_api_key.get_secret_value().strip(),
                self.short_paper_alpaca_api_secret.get_secret_value().strip(),
                self.short_paper_broker_account_id.get_secret_value().strip())

    def research_alpaca_credentials(self) -> tuple[str, str]:
        """Return credentials scoped to read-only Alpaca market-data research.

        A legacy ``ALPACA_API_*`` pair may be used for the data API only. It is
        never used by the paper broker adapter or any order endpoint.
        """
        paper_key = self.paper_alpaca_api_key.get_secret_value()
        paper_secret = self.paper_alpaca_api_secret.get_secret_value()
        if paper_key and paper_secret:
            return paper_key, paper_secret
        return self.alpaca_api_key.get_secret_value(), self.alpaca_api_secret.get_secret_value()

    @property
    def live_credentials_configured(self) -> bool:
        return bool(
            self.live_alpaca_api_key.get_secret_value()
            and self.live_alpaca_api_secret.get_secret_value()
        )

    def live_broker_credentials(self) -> tuple[str, str]:
        """Return only the explicitly configured live credential pair."""
        return (
            self.live_alpaca_api_key.get_secret_value(),
            self.live_alpaca_api_secret.get_secret_value(),
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
