"""Independent reference implementations for the calculation audit.

Written from the textbook definition or the cited paper, not from the app's
code, and deliberately plain: loops and exact fractions where that is clearer
than a vectorised expression. Nothing under ``app/`` may import this module.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from fractions import Fraction
from statistics import NormalDist
from typing import Iterable, Optional, Sequence

NORMAL = NormalDist()
EULER_GAMMA = 0.57721566490153286


# --- Accounting --------------------------------------------------------------

def fifo_ledger(fills: Iterable[tuple]) -> dict:
    """First-in first-out accounting for one symbol, long or short, exact.

    ``fills`` are (side, quantity, price[, fee]) in execution order, side being
    "buy" or "sell". Fees are taken from realized P&L as they are paid.
    """
    lots: deque = deque()  # (signed quantity, price)
    realized, fees = Fraction(0), Fraction(0)
    for fill in fills:
        side, quantity, price = fill[0], Fraction(str(fill[1])), Fraction(str(fill[2]))
        fees += Fraction(str(fill[3])) if len(fill) > 3 else 0
        sign = 1 if side == "buy" else -1
        while quantity and lots and lots[0][0] * sign < 0:
            held, cost = lots[0]
            matched = min(abs(held), quantity)
            realized += matched * (price - cost) * (1 if held > 0 else -1)
            quantity -= matched
            left = abs(held) - matched
            lots.popleft()
            if left:
                lots.appendleft((left if held > 0 else -left, cost))
        if quantity:
            lots.append((sign * quantity, price))
    held = sum((lot[0] for lot in lots), Fraction(0))
    return {"realized": realized - fees, "gross_realized": realized, "fees": fees, "quantity": held,
            "cost_basis": sum((q * p for q, p in lots), Fraction(0)), "lots": list(lots)}


def average_cost_ledger(fills: Iterable[tuple]) -> dict:
    """Average-cost accounting for one symbol, long or short, exact."""
    quantity, cost, realized, fees = Fraction(0), Fraction(0), Fraction(0), Fraction(0)
    for fill in fills:
        side, size, price = fill[0], Fraction(str(fill[1])), Fraction(str(fill[2]))
        fees += Fraction(str(fill[3])) if len(fill) > 3 else 0
        delta = size if side == "buy" else -size
        if quantity and quantity * delta < 0:
            closed = min(abs(quantity), abs(delta))
            average = cost / quantity
            direction = 1 if quantity > 0 else -1
            realized += closed * (price - average) * direction
            quantity -= closed * direction
            cost -= closed * average * direction
            delta += closed * direction
            if not quantity:
                cost = Fraction(0)
        quantity += delta
        cost += delta * price
    return {"realized": realized - fees, "gross_realized": realized, "quantity": quantity,
            "average": cost / quantity if quantity else None, "cost_basis": cost}


def unrealized(quantity, average, mark) -> Fraction:
    return Fraction(str(quantity)) * (Fraction(str(mark)) - Fraction(str(average)))


# --- Returns -----------------------------------------------------------------

def compound(returns: Iterable[float]) -> float:
    growth = 1.0
    for value in returns:
        growth *= 1.0 + value
    return growth - 1.0


def time_weighted_return(values: Sequence[float], flows: Sequence[float]) -> float:
    """``flows[i]`` arrives after valuation i-1 and before valuation i (start of period)."""
    growth = 1.0
    for index in range(1, len(values)):
        growth *= values[index] / (values[index - 1] + flows[index])
    return growth - 1.0


def simple_returns(values: Sequence[float]) -> list[float]:
    return [later / earlier - 1.0 for earlier, later in zip(values, values[1:])]


def max_drawdown(equity: Sequence[float]) -> float:
    """Largest peak-to-trough fall as a positive fraction. ``equity`` must hold the starting value."""
    peak, worst = -math.inf, 0.0
    for value in equity:
        peak = max(peak, value)
        worst = max(worst, 1.0 - value / peak)
    return worst


def max_drawdown_of_returns(returns: Iterable[float]) -> float:
    equity = [1.0]
    for value in returns:
        equity.append(equity[-1] * (1.0 + value))
    return max_drawdown(equity)


def max_dollar_drawdown(pnls: Iterable[float]) -> float:
    total = peak = worst = 0.0
    for value in pnls:
        total += value
        peak = max(peak, total)
        worst = max(worst, peak - total)
    return worst


# --- Risk-adjusted performance ----------------------------------------------

def mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def variance(values: Sequence[float], ddof: int = 1) -> float:
    centre = mean(values)
    return math.fsum((v - centre) ** 2 for v in values) / (len(values) - ddof)


def sharpe(returns: Sequence[float], periods: int = 1, risk_free: float = 0.0, ddof: int = 1) -> Optional[float]:
    """Sharpe (1994): mean excess return over its standard deviation, times sqrt(periods)."""
    excess = [r - risk_free for r in returns]
    if len(excess) <= ddof:
        return None
    spread = math.sqrt(variance(excess, ddof))
    return mean(excess) / spread * math.sqrt(periods) if spread > 1e-15 else None


def sortino(returns: Sequence[float], periods: int = 1, target: float = 0.0) -> Optional[float]:
    """Sortino & Price (1994): shortfalls are squared and averaged over ALL periods, not only the losing ones."""
    downside = math.sqrt(math.fsum(min(0.0, r - target) ** 2 for r in returns) / len(returns))
    return (mean(returns) - target) / downside * math.sqrt(periods) if downside > 0 else None


def moments(values: Sequence[float]) -> tuple[float, float]:
    """Population skewness and non-excess kurtosis (3 for a normal)."""
    centre, second = mean(values), variance(values, 0)
    third = math.fsum((v - centre) ** 3 for v in values) / len(values)
    fourth = math.fsum((v - centre) ** 4 for v in values) / len(values)
    return third / second ** 1.5, fourth / second ** 2


def probabilistic_sharpe(sr: float, benchmark: float, n: int, skew: float = 0.0, kurtosis: float = 3.0) -> float:
    """Bailey & Lopez de Prado (2012), eq. for PSR; per-period Sharpe, non-excess kurtosis."""
    denominator = 1.0 - skew * sr + (kurtosis - 1.0) / 4.0 * sr ** 2
    return NORMAL.cdf((sr - benchmark) * math.sqrt(n - 1) / math.sqrt(denominator))


def expected_max_sharpe(trials: int, sharpe_variance: float) -> float:
    """Bailey & Lopez de Prado (2014), False Strategy theorem."""
    if trials <= 1:
        return 0.0
    return math.sqrt(sharpe_variance) * (
        (1 - EULER_GAMMA) * NORMAL.inv_cdf(1 - 1 / trials) + EULER_GAMMA * NORMAL.inv_cdf(1 - 1 / (trials * math.e)))


# --- Trade statistics --------------------------------------------------------

def trade_stats(pnls: Sequence[float]) -> dict:
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_loss = -math.fsum(losses)
    return {
        "win_rate": len(wins) / len(pnls) if pnls else None,
        "expectancy": math.fsum(pnls) / len(pnls) if pnls else None,
        "profit_factor": math.fsum(wins) / gross_loss if gross_loss > 0 else None,
        "average_win": mean(wins) if wins else None,
        "average_loss": mean(losses) if losses else None,
    }


def slippage_bps(fill: float, reference: float, side: str) -> float:
    """Cost in basis points; positive is worse than the reference for either side."""
    return (fill - reference) / reference * 10_000 * (1 if side == "buy" else -1)


def net_long_return(entry: float, exit_: float, cost_per_side: float) -> float:
    """Pay cost on the purchase and on the sale, each as a fraction of that leg's price."""
    return exit_ * (1 - cost_per_side) / (entry * (1 + cost_per_side)) - 1.0


# --- Intervals and sample sizes ----------------------------------------------

def wilson(successes: int, trials: int, confidence: float = 0.95) -> tuple[float, float]:
    """Wilson (1927) score interval, by solving |p_hat - p| = z sqrt(p(1-p)/n) for p."""
    z = NORMAL.inv_cdf(0.5 + confidence / 2)
    p = successes / trials
    # (1 + z^2/n) x^2 - (2p + z^2/n) x + p^2 = 0
    a, b, c = 1 + z * z / trials, -(2 * p + z * z / trials), p * p
    root = math.sqrt(max(0.0, b * b - 4 * a * c))
    return max(0.0, (-b - root) / (2 * a)), min(1.0, (-b + root) / (2 * a))


def intraclass_correlation(values: Sequence[float], groups: Sequence) -> Optional[float]:
    """One-way ANOVA estimator with the unequal-group-size correction (Donner 1986). Not clipped."""
    members = defaultdict(list)
    for value, group in zip(values, groups):
        members[group].append(value)
    n, k = len(values), len(members)
    if k < 2 or n <= k:
        return None
    grand = mean(values)
    between = math.fsum(len(m) * (mean(m) - grand) ** 2 for m in members.values()) / (k - 1)
    within = math.fsum((v - mean(m)) ** 2 for m in members.values() for v in m) / (n - k)
    size = (n - sum(len(m) ** 2 for m in members.values()) / n) / (k - 1)
    bottom = between + (size - 1) * within
    return (between - within) / bottom if bottom > 0 else None


def effective_sample(groups: Iterable, rho: float) -> float:
    """n^2 / sum over clusters of m(1 + (m-1) rho): the count whose mean is as precise as the clustered mean's."""
    sizes = defaultdict(int)
    for group in groups:
        sizes[group] += 1
    n = sum(sizes.values())
    return n * n / sum(m * (1 + (m - 1) * rho) for m in sizes.values()) if n else 0.0


def holm(p_values: Sequence[float]) -> list[float]:
    """Holm (1979) step-down adjusted p-values, in input order."""
    order, m = sorted(range(len(p_values)), key=lambda i: p_values[i]), len(p_values)
    adjusted, running = [0.0] * m, 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (m - rank) * p_values[index]))
        adjusted[index] = running
    return adjusted


def benjamini_hochberg(p_values: Sequence[float]) -> list[float]:
    order, m = sorted(range(len(p_values)), key=lambda i: p_values[i], reverse=True), len(p_values)
    adjusted, running = [0.0] * m, 1.0
    for position, index in enumerate(order):
        running = min(running, p_values[index] * m / (m - position))
        adjusted[index] = running
    return adjusted


# --- Probability forecasts ---------------------------------------------------

def brier(probabilities: Sequence[float], outcomes: Sequence[int]) -> float:
    return mean([(p - o) ** 2 for p, o in zip(probabilities, outcomes)])


def log_loss(probabilities: Sequence[float], outcomes: Sequence[int], floor: float = 1e-15) -> float:
    total = [-math.log(min(max(p if o else 1 - p, floor), 1.0)) for p, o in zip(probabilities, outcomes)]
    return mean(total)


def calibration_error(probabilities: Sequence[float], outcomes: Sequence[int], bins: int = 10) -> float:
    """Expected calibration error, equal-width bins, the last one closed at 1."""
    cells = defaultdict(list)
    for p, o in zip(probabilities, outcomes):
        cells[min(int(p * bins), bins - 1)].append((p, o))
    return sum(len(c) / len(outcomes) * abs(mean([p for p, _ in c]) - mean([o for _, o in c])) for c in cells.values())


# --- Indicators --------------------------------------------------------------

def sma(values: Sequence[float], window: int) -> list[Optional[float]]:
    return [None if i + 1 < window else mean(values[i + 1 - window:i + 1]) for i in range(len(values))]


def ema(values: Sequence[float], span: int) -> list[float]:
    """Recursive EMA seeded with the first value (pandas ``adjust=False``)."""
    alpha, out = 2 / (span + 1), []
    for value in values:
        out.append(value if not out else alpha * value + (1 - alpha) * out[-1])
    return out


def _rsi_value(gain: float, loss: float) -> float:
    if loss == 0:
        return 50.0 if gain == 0 else 100.0
    return 100 - 100 / (1 + gain / loss)


def rsi_wilder(closes: Sequence[float], window: int) -> list[Optional[float]]:
    """Wilder (1978): seed with the simple mean of the first ``window`` changes, then smooth by 1/window."""
    out: list[Optional[float]] = [None] * len(closes)
    changes = [b - a for a, b in zip(closes, closes[1:])]
    if len(changes) < window:
        return out
    gain = mean([max(c, 0.0) for c in changes[:window]])
    loss = mean([max(-c, 0.0) for c in changes[:window]])
    out[window] = _rsi_value(gain, loss)
    for index in range(window, len(changes)):
        gain = (gain * (window - 1) + max(changes[index], 0.0)) / window
        loss = (loss * (window - 1) + max(-changes[index], 0.0)) / window
        out[index + 1] = _rsi_value(gain, loss)
    return out


def rsi_simple(closes: Sequence[float], window: int) -> list[Optional[float]]:
    """Cutler's RSI: plain moving averages of gains and losses."""
    out: list[Optional[float]] = [None] * len(closes)
    for end in range(window, len(closes)):
        changes = [closes[i] - closes[i - 1] for i in range(end - window + 1, end + 1)]
        out[end] = _rsi_value(mean([max(c, 0.0) for c in changes]), mean([max(-c, 0.0) for c in changes]))
    return out


def true_range(high: Sequence[float], low: Sequence[float], close: Sequence[float]) -> list[float]:
    return [h - l if i == 0 else max(h - l, abs(h - close[i - 1]), abs(l - close[i - 1]))
            for i, (h, l) in enumerate(zip(high, low))]


def adx_wilder(high: Sequence[float], low: Sequence[float], close: Sequence[float], window: int) -> list[Optional[float]]:
    """Wilder (1978) with his own seeds: simple means of the first ``window`` values, then 1/window smoothing."""
    n, out = len(close), [None] * len(close)
    ranges = true_range(high, low, close)
    plus, minus = [0.0], [0.0]
    for i in range(1, n):
        up, down = high[i] - high[i - 1], low[i - 1] - low[i]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
    if n <= 2 * window:
        return out
    smooth = [mean(series[1:window + 1]) for series in (ranges, plus, minus)]
    dx = []
    for i in range(window, n):
        if i > window:
            smooth = [(s * (window - 1) + series[i]) / window for s, series in zip(smooth, (ranges, plus, minus))]
        total = smooth[1] + smooth[2]
        dx.append(100 * abs(smooth[1] - smooth[2]) / total if total > 0 else 0.0)
        if len(dx) == window:
            out[i] = mean(dx)
        elif len(dx) > window:
            out[i] = (out[i - 1] * (window - 1) + dx[-1]) / window
    return out


def bollinger(closes: Sequence[float], window: int, width: float, ddof: int) -> list[Optional[tuple[float, float, float]]]:
    out: list = []
    for i in range(len(closes)):
        if i + 1 < window:
            out.append(None)
            continue
        view = closes[i + 1 - window:i + 1]
        centre, spread = mean(view), math.sqrt(max(0.0, variance(view, ddof)))
        out.append((centre - width * spread, centre, centre + width * spread))
    return out


def internal_bar_strength(high: float, low: float, close: float) -> Optional[float]:
    return (close - low) / (high - low) if high > low else None


# --- Sizing ------------------------------------------------------------------

def risk_sized_notional(equity: float, stop_distance: float, risk_fraction: float, cap: float) -> float:
    """Notional at which hitting a stop ``stop_distance`` away loses ``risk_fraction`` of equity, capped."""
    return min(equity * risk_fraction / stop_distance, cap)


def fractional_kelly(win_rate: float, payoff: float, fraction: float = 1.0) -> float:
    return max(0.0, win_rate - (1 - win_rate) / payoff) * fraction
