from __future__ import annotations

from typing import Optional

from app.services.strategies.base import BaseStrategy
from app.services.strategies.market_gate import apply_market_gate
from app.services.strategies.market_hedge import MarketHedgeStrategy, fenced_class
from app.services.strategies.news_tone import NewsToneStrategy
from app.services.strategies.regime import apply_regime_gate
from app.services.strategies.rules import RULE_SLUG_PREFIX, RuleStrategy
from app.services.strategies.scope import apply_scope
from app.services.strategies.sector_reversal import SectorReversalStrategy
from app.services.strategies.short_term_reversion import IBSMeanReversionStrategy, RSI2PullbackStrategy
from app.services.strategies.vix_gate import apply_vix_gate
from app.services.strategies.technical import (
    BollingerMeanReversionStrategy,
    ChannelBreakoutStrategy,
    EnsembleStrategy,
    MACDMomentumStrategy,
    ModelPredictiveLongStrategy,
    MovingAverageCrossoverStrategy,
    RSIMeanReversionStrategy,
    TrendPullbackStrategy,
)

STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {
    MovingAverageCrossoverStrategy.slug: MovingAverageCrossoverStrategy,
    RSIMeanReversionStrategy.slug: RSIMeanReversionStrategy,
    MACDMomentumStrategy.slug: MACDMomentumStrategy,
    EnsembleStrategy.slug: EnsembleStrategy,
    ModelPredictiveLongStrategy.slug: ModelPredictiveLongStrategy,
    BollingerMeanReversionStrategy.slug: BollingerMeanReversionStrategy,
    ChannelBreakoutStrategy.slug: ChannelBreakoutStrategy,
    TrendPullbackStrategy.slug: TrendPullbackStrategy,
    # Short-term reversion candidates: seeded as paper_trading_candidate with
    # their own exit policy and index-ETF symbol scope (see seed.py).
    RSI2PullbackStrategy.slug: RSI2PullbackStrategy,
    IBSMeanReversionStrategy.slug: IBSMeanReversionStrategy,
    # Long SH while the SPY market gate is closed (reports/hedge-20261106.md);
    # seeded by ``seed.admit_market_hedge`` as a candidate or paused.
    MarketHedgeStrategy.slug: MarketHedgeStrategy,
    NewsToneStrategy.slug: NewsToneStrategy,  # reports/news-entries-20261106.md; never seeded, operator-admitted
    # Sector-relative reversal (reports/sector-reversal-20261107.md); seeded once by seed.admit_sector_reversal.
    SectorReversalStrategy.slug: SectorReversalStrategy,
}

# Registered strategies that must never be seeded or traded. Empty since the
# RSI(2)/IBS candidates got paper exit handling (exit policy + indicator and
# time-stop exits in the paper cycle); kept so research-only slugs added later
# have an explicit home.
RESEARCH_ONLY_STRATEGY_SLUGS: frozenset[str] = frozenset()


def is_known_strategy(slug: str) -> bool:
    """A registry slug or a discovered rule (``rule_<id>``, resolved from its parameters)."""
    return slug in STRATEGY_REGISTRY or (isinstance(slug, str) and slug.startswith(RULE_SLUG_PREFIX))


def get_strategy(slug: str, parameters: Optional[dict] = None, *, market_prices=None) -> BaseStrategy:
    """The strategy for ``slug`` behind the gates its parameters set.

    ``market_prices`` (SPY daily bars) is for backtests only: with it, a row
    that sets ``market_gate_sma`` is also held behind the SPY market gate
    (``strategies/market_gate.py``).  Paper trading leaves it out, because the
    entry protections already apply that gate there.
    """
    if isinstance(slug, str) and slug.startswith(RULE_SLUG_PREFIX):
        strategy = _apply_gates(fenced_class(RuleStrategy)(parameters, slug=slug), parameters)
    else:
        try:
            strategy = fenced_class(STRATEGY_REGISTRY[slug])(parameters)
        except KeyError as exc:
            raise ValueError(f"Unknown strategy: {slug}") from exc
        strategy = _apply_gates(strategy, parameters)
    return strategy if market_prices is None else apply_market_gate(strategy, parameters, market_prices)


def _apply_gates(strategy: BaseStrategy, parameters: Optional[dict]) -> BaseStrategy:
    # Opt-in ``regime_gate`` (strategies/regime.py), ``vix_gate``
    # (strategies/vix_gate.py) and ``scope`` (strategies/scope.py, written by
    # the experiment engine from the signal autopsy) parameters; each is a
    # no-op when unset.  The strategy itself is a ``fenced_class``
    # (strategies/market_hedge.py), so no strategy but the hedge can buy a
    # hedge instrument.  ``market_gate_sma`` is applied by the entry
    # protections in paper trading and by ``get_strategy(market_prices=...)``
    # in a backtest.
    return apply_scope(apply_vix_gate(apply_regime_gate(strategy, parameters), parameters), parameters)
