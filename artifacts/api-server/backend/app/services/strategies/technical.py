from __future__ import annotations

import math
from typing import Optional

import pandas as pd

from app.services.probabilistic_model import HistoryModel, predict_probabilities
from app.services.strategies.base import (
    BaseStrategy,
    ExitPolicy,
    PreparedSignals,
    StrategySignalResult,
    clamp,
    float_closes,
    has_valid_history,
    neutral_signal,
    prepared_signals,
    prepares,
    rsi as compute_rsi,
    valid_history_by_rows,
)
from app.services.strategies.model_prediction_cache import cached_predictions

# The exits every strategy in this module was scored with
# (reports/strategy-scorecard-20261028.md): the backtester's default 3% stop,
# 6% target and 20-session time stop, and no exit on a SELL signal.  Paper
# used a 3% / 3% bracket and SELL exits instead, which needs a win rate
# above 50% to break even where the tested plan needs about 38%, so paper
# results could not confirm or refute the backtest.
BACKTESTED_BRACKET_EXIT_POLICY = ExitPolicy(stop_loss_pct=0.03, take_profit_pct=0.06, max_holding_sessions=20,
                                            sell_signal_exit=False)


class MovingAverageCrossoverStrategy(BaseStrategy):
    name = "Moving Average Crossover"
    slug = "moving_average_crossover"
    default_exit_policy = BACKTESTED_BRACKET_EXIT_POLICY
    reads_daily_bars_only = True

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        short_window = int(self.parameters.get("short_window", 20))
        long_window = int(self.parameters.get("long_window", 50))
        if not has_valid_history(data, max(short_window, long_window)):
            return self._insufficient(short_window, long_window, len(data))
        frame = data.copy()
        frame["short_ma"] = frame["close"].rolling(short_window).mean()
        frame["long_ma"] = frame["close"].rolling(long_window).mean()
        latest = frame.iloc[-1]
        return self._decide(short_window, long_window, latest["short_ma"], latest["long_ma"], latest["close"])

    @prepares(generate_signal)
    def prepare_signals(self, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
        short_window = int(self.parameters.get("short_window", 20))
        long_window = int(self.parameters.get("long_window", 50))
        close = float_closes(prices)
        if close is None or min(short_window, long_window) < 1:
            return None
        valid = valid_history_by_rows(close, max(short_window, long_window))
        short_ma = close.rolling(short_window).mean().to_numpy()
        long_ma = close.rolling(long_window).mean().to_numpy()
        closes = close.to_numpy()

        def signal_after(rows: int) -> StrategySignalResult:
            if not valid[rows]:
                return self._insufficient(short_window, long_window, rows)
            last = rows - 1
            return self._decide(short_window, long_window, short_ma[last], long_ma[last], closes[last])

        return signal_after

    @staticmethod
    def _insufficient(short_window: int, long_window: int, rows: int) -> StrategySignalResult:
        return neutral_signal(
            f"Insufficient history for the {short_window}/{long_window}-day crossover.",
            {"required_rows": max(short_window, long_window), "rows": rows},
        )

    @staticmethod
    def _decide(short_window: int, long_window: int, short_ma: float, long_ma: float,
                close: float) -> StrategySignalResult:
        distance = (short_ma - long_ma) / close
        confidence = clamp(0.5 + abs(distance) * 6)
        if short_ma > long_ma:
            action = "BUY"
        elif short_ma < long_ma:
            action = "SELL"
        else:
            action = "HOLD"
        probability_up = clamp(0.5 + distance * 5)
        return StrategySignalResult(
            action=action,
            probability_up=probability_up,
            probability_down=1 - probability_up,
            confidence=confidence,
            reason=f"{short_window}-day average is {'above' if action == 'BUY' else 'below' if action == 'SELL' else 'equal to'} the {long_window}-day average.",
            features={"short_ma": float(short_ma), "long_ma": float(long_ma), "distance": float(distance)},
        )


class RSIMeanReversionStrategy(BaseStrategy):
    name = "RSI Mean Reversion"
    slug = "rsi_mean_reversion"
    default_exit_policy = BACKTESTED_BRACKET_EXIT_POLICY
    reads_daily_bars_only = True

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        buy_threshold = float(self.parameters.get("buy_threshold", 30))
        sell_threshold = float(self.parameters.get("sell_threshold", 70))
        if not has_valid_history(data, 15):
            return self._insufficient(len(data))
        latest_rsi = float(compute_rsi(data["close"].astype(float), 14).iloc[-1])
        return self._decide(buy_threshold, sell_threshold, latest_rsi)

    @prepares(generate_signal)
    def prepare_signals(self, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
        buy_threshold = float(self.parameters.get("buy_threshold", 30))
        sell_threshold = float(self.parameters.get("sell_threshold", 70))
        close = float_closes(prices)
        if close is None:
            return None
        valid = valid_history_by_rows(close, 15)
        rsi = compute_rsi(close, 14).to_numpy()

        def signal_after(rows: int) -> StrategySignalResult:
            if not valid[rows]:
                return self._insufficient(rows)
            return self._decide(buy_threshold, sell_threshold, float(rsi[rows - 1]))

        return signal_after

    @staticmethod
    def _insufficient(rows: int) -> StrategySignalResult:
        return neutral_signal("Insufficient history for a 14-period RSI.", {"required_rows": 15, "rows": rows})

    @staticmethod
    def _decide(buy_threshold: float, sell_threshold: float, latest_rsi: float) -> StrategySignalResult:
        if latest_rsi <= buy_threshold:
            action = "BUY"
            confidence = clamp((buy_threshold - latest_rsi) / buy_threshold + 0.55)
        elif latest_rsi >= sell_threshold:
            action = "SELL"
            confidence = clamp((latest_rsi - sell_threshold) / (100 - sell_threshold) + 0.55)
        else:
            action = "HOLD"
            confidence = 0.5
        probability_up = clamp((50 - latest_rsi) / 100 + 0.5)
        return StrategySignalResult(
            action=action,
            probability_up=probability_up,
            probability_down=1 - probability_up,
            confidence=confidence,
            reason=f"RSI is {latest_rsi:.1f}; thresholds are buy <= {buy_threshold:.0f}, sell >= {sell_threshold:.0f}.",
            features={"rsi": latest_rsi, "buy_threshold": buy_threshold, "sell_threshold": sell_threshold},
        )


class MACDMomentumStrategy(BaseStrategy):
    name = "MACD Momentum"
    slug = "macd_momentum"
    default_exit_policy = BACKTESTED_BRACKET_EXIT_POLICY
    reads_daily_bars_only = True

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        fast_span = int(self.parameters.get("fast_span", 12))
        slow_span = int(self.parameters.get("slow_span", 26))
        signal_span = int(self.parameters.get("signal_span", 9))
        required_rows = slow_span + signal_span
        if not has_valid_history(data, required_rows):
            return self._insufficient(fast_span, slow_span, signal_span, len(data))
        close = data["close"]
        macd, signal = self._lines(close, fast_span, slow_span, signal_span)
        return self._decide(fast_span, slow_span, signal_span, float(macd.iloc[-1]), float(signal.iloc[-1]),
                            float((macd - signal).iloc[-1]), float(close.iloc[-1]))

    @prepares(generate_signal)
    def prepare_signals(self, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
        fast_span = int(self.parameters.get("fast_span", 12))
        slow_span = int(self.parameters.get("slow_span", 26))
        signal_span = int(self.parameters.get("signal_span", 9))
        close = float_closes(prices)
        if close is None:
            return None
        valid = valid_history_by_rows(close, slow_span + signal_span)
        macd_line, signal_line = self._lines(close, fast_span, slow_span, signal_span)
        histogram = (macd_line - signal_line).to_numpy()
        macd, signal, closes = macd_line.to_numpy(), signal_line.to_numpy(), close.to_numpy()

        def signal_after(rows: int) -> StrategySignalResult:
            if not valid[rows]:
                return self._insufficient(fast_span, slow_span, signal_span, rows)
            last = rows - 1
            return self._decide(fast_span, slow_span, signal_span, float(macd[last]), float(signal[last]),
                                float(histogram[last]), float(closes[last]))

        return signal_after

    @staticmethod
    def _insufficient(fast_span: int, slow_span: int, signal_span: int, rows: int) -> StrategySignalResult:
        return neutral_signal(
            f"Insufficient history to warm up MACD {fast_span}/{slow_span}/{signal_span}.",
            {"required_rows": slow_span + signal_span, "rows": rows},
        )

    @staticmethod
    def _lines(close: pd.Series, fast_span: int, slow_span: int, signal_span: int) -> tuple[pd.Series, pd.Series]:
        macd = close.ewm(span=fast_span, adjust=False).mean() - close.ewm(span=slow_span, adjust=False).mean()
        return macd, macd.ewm(span=signal_span, adjust=False).mean()

    @staticmethod
    def _decide(fast_span: int, slow_span: int, signal_span: int, macd: float, signal: float,
                histogram: float, close: float) -> StrategySignalResult:
        action = "BUY" if histogram > 0 else "SELL" if histogram < 0 else "HOLD"
        # Confidence starts at the neutral 0.5 and grows with the histogram's
        # size relative to price.  A 0.55 floor made every non-zero histogram
        # clear the 0.55 entry gate, so confidence carried no information.
        confidence = clamp(0.5 + abs(histogram) / max(close, 1) * 20)
        probability_up = clamp(0.5 + histogram / max(close, 1) * 15)
        return StrategySignalResult(
            action=action,
            probability_up=probability_up,
            probability_down=1 - probability_up,
            confidence=confidence,
            reason=f"MACD {fast_span}/{slow_span}/{signal_span} histogram is {'positive' if histogram > 0 else 'negative'} at {histogram:.3f}.",
            features={
                "fast_span": fast_span,
                "slow_span": slow_span,
                "signal_span": signal_span,
                "macd": macd,
                "signal": signal,
                "histogram": histogram,
            },
        )


class EnsembleStrategy(BaseStrategy):
    name = "Ensemble Strategy"
    slug = "ensemble"
    default_exit_policy = BACKTESTED_BRACKET_EXIT_POLICY
    reads_daily_bars_only = True

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        return self._decide([strategy.generate_signal(symbol, data) for strategy in self._members()])

    @prepares(generate_signal)
    def prepare_signals(self, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
        members = [prepared_signals(strategy, symbol, prices) for strategy in self._members()]
        if any(member is None for member in members):
            return None
        return lambda rows: self._decide([member(rows) for member in members])

    @staticmethod
    def _members() -> list[BaseStrategy]:
        return [MovingAverageCrossoverStrategy(), RSIMeanReversionStrategy(), MACDMomentumStrategy()]

    @staticmethod
    def _decide(signals: list[StrategySignalResult]) -> StrategySignalResult:
        weighted_up = sum(signal.probability_up * signal.confidence for signal in signals)
        confidence_sum = sum(signal.confidence for signal in signals) or 1
        probability_up = clamp(weighted_up / confidence_sum)
        confidence = clamp(sum(signal.confidence for signal in signals) / len(signals))
        action = "BUY" if probability_up >= 0.57 else "SELL" if probability_up <= 0.43 else "HOLD"
        return StrategySignalResult(
            action=action,
            probability_up=probability_up,
            probability_down=1 - probability_up,
            confidence=confidence,
            reason="Weighted vote across moving average, RSI, and MACD strategies.",
            features={"member_signals": [signal.__dict__ for signal in signals]},
        )


_PREDICT_PROBABILITIES = predict_probabilities


class ModelPredictiveLongStrategy(BaseStrategy):
    name = "Model Predictive Long"
    slug = "model_predictive_long"
    default_exit_policy = BACKTESTED_BRACKET_EXIT_POLICY
    reads_daily_bars_only = True
    forest_estimators = 40

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        min_probability, min_expected_return = self._thresholds()
        # Backtest signals must remain causal, but walk-forward validation is a
        # separate research artifact and should not be recomputed at every bar.
        model = predict_probabilities(
            symbol,
            data,
            "strategy_price_history",
            include_walk_forward=False,
            forest_estimators=self.forest_estimators,
        )
        return self._decide(min_probability, min_expected_return, model)

    def _thresholds(self) -> tuple[float, float]:
        return (float(self.parameters.get("min_probability_up", 0.56)),
                float(self.parameters.get("min_expected_return", 0.003)))

    @prepares(generate_signal)
    def prepare_signals(self, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
        if predict_probabilities is not _PREDICT_PROBABILITIES:
            return None  # a replaced model is never answered from the cache
        min_probability, min_expected_return = self._thresholds()
        model_after = cached_predictions(prices, self.forest_estimators, lambda rows: predict_probabilities(
            symbol, prices.iloc[:rows], "strategy_price_history", include_walk_forward=False,
            forest_estimators=self.forest_estimators,
        ))
        if model_after is None:
            return None
        return lambda rows: self._decide(min_probability, min_expected_return, model_after(rows))

    @prepares(generate_signal)
    def prepare_entries(self, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
        if predict_probabilities is not _PREDICT_PROBABILITIES:
            return None
        min_probability, min_expected_return = self._thresholds()
        model = HistoryModel.of(prices, self.forest_estimators)
        if model is None:
            return None

        # One fit per cache entry. The sign and the last two digits keep them
        # apart from the whole predictions, which are stored under ``rows``.
        def fit(field: int) -> dict:
            rows, horizon = divmod(-field, 100)
            return {"predictions": [{"probability_up": model.probability_up(rows, horizon)}], "warnings": []}

        stored = cached_predictions(prices, self.forest_estimators, fit)
        if stored is None:
            return None

        def probability(rows: int, horizon: int) -> float:
            return float(stored(-(rows * 100 + horizon))["predictions"][0]["probability_up"])

        def entry(rows: int) -> StrategySignalResult:
            best = model.best_entry(rows, min_probability, min_expected_return, probability)
            return self._decide(min_probability, min_expected_return, {"predictions": [best] if best else []})

        return entry

    def _decide(self, min_probability: float, min_expected_return: float, model: dict) -> StrategySignalResult:
        predictions = model.get("predictions", [])
        candidates = [
            prediction
            for prediction in predictions
            if float(prediction.get("probability_up", 0)) >= min_probability
            and float(prediction.get("expected_return", 0)) >= min_expected_return
        ]
        best = max(candidates, key=lambda item: (float(item.get("expected_return", 0)), float(item.get("probability_up", 0))), default=None)
        if not best:
            best = max(predictions, key=lambda item: float(item.get("probability_up", 0)), default={})
            probability_up = float(best.get("probability_up", 0.5))
            expected_return = float(best.get("expected_return", 0))
            return StrategySignalResult(
                action="HOLD",
                probability_up=clamp(probability_up),
                probability_down=clamp(1 - probability_up),
                confidence=0.5,
                reason="Predictive model does not meet positive expected-return entry thresholds.",
                features={
                    "best_horizon": best,
                    "thresholds": {"min_probability_up": min_probability, "min_expected_return": min_expected_return},
                    "model_warnings": model.get("warnings", []),
                    "expected_return": expected_return,
                },
            )

        probability_up = float(best.get("probability_up", 0.5))
        expected_return = float(best.get("expected_return", 0))
        confidence = clamp((probability_up * 0.75) + min(max(expected_return, 0), 0.05) * 3)
        return StrategySignalResult(
            action="BUY",
            probability_up=clamp(probability_up),
            probability_down=clamp(1 - probability_up),
            confidence=confidence,
            reason=(
                f"Predictive model finds {probability_up:.1%} up probability and "
                f"{expected_return:.2%} expected return over {best.get('horizon_days')} trading days."
            ),
            features={
                "best_horizon": best,
                "thresholds": {"min_probability_up": min_probability, "min_expected_return": min_expected_return},
                "model_warnings": model.get("warnings", []),
                "expected_return": expected_return,
            },
        )


class BollingerMeanReversionStrategy(BaseStrategy):
    name = "Bollinger Mean Reversion"
    slug = "bollinger_mean_reversion"
    default_exit_policy = BACKTESTED_BRACKET_EXIT_POLICY
    reads_daily_bars_only = True

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        window = int(self.parameters.get("window", 20))
        std_dev = float(self.parameters.get("std_dev", 2.0))
        rsi_buy = float(self.parameters.get("rsi_buy", 35))
        required_rows = max(window, 15)
        if not has_valid_history(data, required_rows):
            return neutral_signal("Insufficient history for Bollinger bands and RSI.", {"required_rows": required_rows, "rows": len(data)})
        frame = data.copy()
        close = frame["close"].astype(float)
        middle = close.rolling(window).mean()
        std = close.rolling(window).std()
        if not float(std.iloc[-1]) > 0:
            return neutral_signal("Bollinger band width is zero; price is flat or stale.", {"window": window, "std_dev": std_dev})
        lower = middle - std_dev * std
        upper = middle + std_dev * std
        rsi = compute_rsi(close, 14)
        latest_close = float(close.iloc[-1])
        latest_lower = float(lower.iloc[-1])
        latest_upper = float(upper.iloc[-1])
        latest_middle = float(middle.iloc[-1])
        latest_rsi = float(rsi.iloc[-1])
        band_width = max(latest_upper - latest_lower, 1e-9)
        position_in_band = (latest_close - latest_lower) / band_width
        action = "BUY" if latest_close <= latest_lower and latest_rsi <= rsi_buy else "HOLD"
        reversion_room = max((latest_middle / latest_close - 1) if latest_close else 0, 0)
        confidence = clamp(0.52 + (1 - position_in_band) * 0.18 + max(rsi_buy - latest_rsi, 0) / 100)
        probability_up = clamp(0.5 + reversion_room * 4 + max(rsi_buy - latest_rsi, 0) / 250)
        return StrategySignalResult(
            action=action,
            probability_up=probability_up,
            probability_down=1 - probability_up,
            confidence=confidence if action == "BUY" else 0.5,
            reason=f"Price is {position_in_band:.2f} through the Bollinger band with RSI {latest_rsi:.1f}.",
            features={
                "window": window,
                "std_dev": std_dev,
                "lower_band": latest_lower,
                "middle_band": latest_middle,
                "upper_band": latest_upper,
                "rsi": latest_rsi,
                "position_in_band": position_in_band,
            },
        )


class ChannelBreakoutStrategy(BaseStrategy):
    name = "Channel Breakout"
    slug = "channel_breakout"
    default_exit_policy = BACKTESTED_BRACKET_EXIT_POLICY
    reads_daily_bars_only = True

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        lookback = int(self.parameters.get("lookback", 55))
        volume_window = int(self.parameters.get("volume_window", 20))
        required_rows = max(lookback + 1, volume_window)
        if not has_valid_history(data, required_rows):
            return neutral_signal(
                f"Insufficient history for a {lookback}-day prior channel.",
                {"required_rows": required_rows, "rows": len(data)},
            )
        frame = data.copy()
        close = frame["close"]
        volume = frame["volume"]
        prior_high = float(close.rolling(lookback).max().shift(1).iloc[-1])
        latest_close = float(close.iloc[-1])
        avg_volume = float(volume.rolling(volume_window).mean().iloc[-1])
        latest_volume = float(volume.iloc[-1])
        if not (math.isfinite(avg_volume) and math.isfinite(latest_volume) and avg_volume > 0):
            # Missing volume cannot confirm a breakout; never treat it as 1x.
            return neutral_signal("Volume is missing or zero; breakout cannot be confirmed.", {"lookback": lookback, "prior_high": prior_high})
        breakout = latest_close > prior_high
        volume_ratio = latest_volume / avg_volume
        breakout_strength = latest_close / prior_high - 1 if prior_high else 0
        action = "BUY" if breakout and volume_ratio >= 1.05 else "HOLD"
        confidence = clamp(0.55 + breakout_strength * 10 + max(volume_ratio - 1, 0) * 0.10)
        probability_up = clamp(0.5 + breakout_strength * 8 + max(volume_ratio - 1, 0) * 0.06)
        return StrategySignalResult(
            action=action,
            probability_up=probability_up,
            probability_down=1 - probability_up,
            confidence=confidence if action == "BUY" else 0.5,
            reason=f"Close is {'above' if breakout else 'below'} the {lookback}-day channel high; volume ratio {volume_ratio:.2f}.",
            features={
                "lookback": lookback,
                "prior_high": prior_high,
                "breakout_strength": breakout_strength,
                "volume_ratio": volume_ratio,
            },
        )


class TrendPullbackStrategy(BaseStrategy):
    name = "Trend Pullback"
    slug = "trend_pullback"
    default_exit_policy = BACKTESTED_BRACKET_EXIT_POLICY
    reads_daily_bars_only = True

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        fast = int(self.parameters.get("fast_ema", 20))
        slow = int(self.parameters.get("slow_ema", 100))
        rsi_pullback = float(self.parameters.get("rsi_pullback", 58))
        # An adjust=False EMA has a value from the first bar, but it is
        # dominated by the seed price until roughly ``span`` bars have passed.
        required_rows = max(fast, slow, 15)
        if not has_valid_history(data, required_rows):
            return neutral_signal(
                f"Insufficient history to warm up the {slow}-EMA trend filter.",
                {"required_rows": required_rows, "rows": len(data)},
            )
        frame = data.copy()
        close = frame["close"].astype(float)
        fast_ema = close.ewm(span=fast, adjust=False).mean()
        slow_ema = close.ewm(span=slow, adjust=False).mean()
        rsi = compute_rsi(close, 14)
        latest_close = float(close.iloc[-1])
        latest_fast = float(fast_ema.iloc[-1])
        latest_slow = float(slow_ema.iloc[-1])
        latest_rsi = float(rsi.iloc[-1])
        trend_strength = latest_fast / latest_slow - 1 if latest_slow else 0
        pullback = latest_close / latest_fast - 1 if latest_fast else 0
        action = "BUY" if trend_strength > 0 and -0.035 <= pullback <= 0.005 and 38 <= latest_rsi <= rsi_pullback else "HOLD"
        confidence = clamp(0.54 + trend_strength * 4 + max(-pullback, 0) * 3)
        probability_up = clamp(0.5 + trend_strength * 3 + max(-pullback, 0) * 2)
        return StrategySignalResult(
            action=action,
            probability_up=probability_up,
            probability_down=1 - probability_up,
            confidence=confidence if action == "BUY" else 0.5,
            reason=f"{fast}-EMA is {'above' if trend_strength > 0 else 'below'} {slow}-EMA; pullback {pullback:.2%}, RSI {latest_rsi:.1f}.",
            features={
                "fast_ema": latest_fast,
                "slow_ema": latest_slow,
                "trend_strength": trend_strength,
                "pullback": pullback,
                "rsi": latest_rsi,
                "rsi_pullback": rsi_pullback,
            },
        )
