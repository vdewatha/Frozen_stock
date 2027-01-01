from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
import pandas as pd
from app.services.feature_pipeline import DEFAULT_FEATURES, generate_features
from app.services.strategies.base import rsi


FEATURE_COLUMNS = [spec.name for spec in DEFAULT_FEATURES]

HORIZONS = [1, 5, 20]


@dataclass
class TrainedModelResult:
    probability_up: float
    model_name: str


def build_feature_frame(prices: pd.DataFrame) -> pd.DataFrame:
    frame = generate_features(prices, DEFAULT_FEATURES)
    # Version 1 of the pipeline leaves RSI undefined when the window has no loss
    # (its config id is fixed, so it is not changed there).  Use the strategies'
    # rule: 100 after only gains, 50 after no change.
    for spec in DEFAULT_FEATURES:
        if spec.generator == "rsi":
            frame[spec.name] = frame[spec.name].fillna(rsi(frame["close"], spec.window))
    for horizon in HORIZONS:
        frame[f"future_return_{horizon}d"] = frame["close"].shift(-horizon) / frame["close"] - 1
        returns = frame[f"future_return_{horizon}d"]
        frame[f"target_up_{horizon}d"] = (returns > 0).astype(float).where(np.isfinite(returns))
        frame[f"label_end_{horizon}d"] = frame["date"].shift(-horizon)
    frame = frame.replace([np.inf, -np.inf], np.nan)
    frame[FEATURE_COLUMNS] = frame[FEATURE_COLUMNS].astype(float).clip(lower=-5, upper=5)
    return frame


class HistoryModel:
    """``predict_probabilities`` on every prefix of one history, one horizon at a time.

    A backtest asks on every bar and acts only on a BUY. The expected return
    costs almost nothing and no buy is possible without it, so the caller asks
    for it first and has a model fitted only where it could still matter. The
    features are causal, so one frame serves every prefix. Each number equals
    the one ``predict_probabilities(symbol, prices.iloc[:rows], ...)`` returns.
    """

    def __init__(self, prices: pd.DataFrame, forest_estimators: int):
        frame = build_feature_frame(prices)
        self._x = np.asfortranarray(frame[FEATURE_COLUMNS].to_numpy(dtype=float))
        self._complete = ~np.isnan(self._x).any(axis=1)
        self._returns = {h: frame[f"future_return_{h}d"].to_numpy(dtype=float) for h in HORIZONS}
        self._trees = forest_estimators

    @classmethod
    def of(cls, prices: pd.DataFrame, forest_estimators: int) -> Optional["HistoryModel"]:
        """None when a prefix could be read differently from the whole: unsorted dates or mixed types."""
        if any(name not in prices or prices[name].dtype != np.float64 for name in ("close", "volume")):
            return None
        dates = prices["date"]
        return cls(prices, forest_estimators) if dates.is_monotonic_increasing and dates.is_unique else None

    def _training(self, rows: int, horizon: int) -> Optional[np.ndarray]:
        complete = np.flatnonzero(self._complete[:rows])
        if len(complete) < 90 or complete[-1] != rows - 1:
            return None
        known = complete[complete + horizon < rows]  # the return is over by the last bar
        known = known[np.isfinite(self._returns[horizon][known])]
        ups = np.count_nonzero(self._returns[horizon][known] > 0)
        return known if len(known) >= 90 and 0 < ups < len(known) else None

    def expected_return(self, rows: int, horizon: int) -> Optional[float]:
        training = self._training(rows, horizon)
        if training is None:
            return None
        distance = np.zeros(len(training))
        for column in range(self._x.shape[1]):  # added up column by column, as pandas does
            distance += np.abs(self._x[training, column] - self._x[rows - 1, column])
        nearest = np.argsort(distance, kind="stable")[:40]
        return round(float(pd.Series(self._returns[horizon][training[nearest]]).mean()), 4)

    def probability_up(self, rows: int, horizon: int) -> float:
        training = self._training(rows, horizon)
        fitted = _fit_predict_probability(
            pd.DataFrame(self._x[training], columns=FEATURE_COLUMNS),
            pd.Series((self._returns[horizon][training] > 0).astype(float)),
            pd.DataFrame(self._x[[rows - 1]], columns=FEATURE_COLUMNS), forest_estimators=self._trees)
        return round(float(np.mean([result.probability_up for result in fitted])), 4)

    def best_entry(self, rows: int, min_probability: float, min_expected_return: float,
                   probability: Callable[[int, int], float]) -> Optional[dict]:
        """The horizon a BUY would rest on: the highest expected return, then probability, among those that pass both."""
        returns = {h: self.expected_return(rows, h) for h in HORIZONS}
        passing = [h for h in HORIZONS if returns[h] is not None and returns[h] >= min_expected_return]
        for level in sorted({returns[h] for h in passing}, reverse=True):
            tied = [{"horizon_days": h, "probability_up": probability(rows, h), "expected_return": level}
                    for h in passing if returns[h] == level]
            best = max((item for item in tied if item["probability_up"] >= min_probability),
                       key=lambda item: item["probability_up"], default=None)
            if best:
                return best
        return None


def _fit_predict_probability(
    train_x: pd.DataFrame,
    train_y: pd.Series,
    latest_x: pd.DataFrame,
    *,
    forest_estimators: int = 120,
) -> list[TrainedModelResult]:
    # scikit-learn is intentionally loaded only for research/model endpoints.
    # Importing it during API route registration makes hosted cold starts exceed
    # the gateway timeout even though ordinary health/readiness routes do not
    # need a fitted model.
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    results: list[TrainedModelResult] = []
    if train_y.nunique() < 2:
        return results

    logistic = make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000, random_state=42, solver="liblinear"))
    logistic.fit(train_x, train_y)
    results.append(TrainedModelResult(float(logistic.predict_proba(latest_x)[0][1]), "logistic_regression"))

    forest = RandomForestClassifier(
        n_estimators=max(10, min(int(forest_estimators), 120)),
        min_samples_leaf=5,
        random_state=42,
    )
    forest.fit(train_x, train_y)
    results.append(TrainedModelResult(float(forest.predict_proba(latest_x)[0][1]), "random_forest"))
    return results


def _walk_forward_for_horizon(model_frame: pd.DataFrame, horizon: int, train_window: int = 126, test_window: int = 21) -> list[dict]:
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import accuracy_score, brier_score_loss
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    target = f"target_up_{horizon}d"
    label_end = f"label_end_{horizon}d"
    if horizon not in HORIZONS or train_window < 1 or test_window < 1:
        raise ValueError("Invalid horizon or validation window")
    # End timestamps come from the original observations, before missing-feature
    # filtering. A positional gap alone is unsafe when observations are dropped.
    model_frame = model_frame.dropna(subset=FEATURE_COLUMNS + [target, label_end]).sort_values("date")
    folds: list[dict] = []
    fold_number = 1
    max_start = len(model_frame) - train_window - test_window
    for start in range(0, max_start + 1, test_window):
        train = model_frame.iloc[start : start + train_window]
        test = model_frame.iloc[start + train_window : start + train_window + test_window]
        train = train.loc[pd.to_datetime(train[label_end]) < pd.Timestamp(test.iloc[0]["date"])]
        if train[target].nunique() < 2 or test.empty:
            continue
        model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000, random_state=42, solver="liblinear"))
        model.fit(train[FEATURE_COLUMNS], train[target])
        probability = model.predict_proba(test[FEATURE_COLUMNS])[:, 1]
        prediction = (probability >= 0.5).astype(int)
        folds.append(
            {
                "horizon_days": horizon,
                "fold": fold_number,
                "train_start": str(train.iloc[0]["date"]),
                "train_end": str(train.iloc[-1]["date"]),
                "test_start": str(test.iloc[0]["date"]),
                "test_end": str(test.iloc[-1]["date"]),
                "sample_size": len(test),
                "train_sample_size": len(train),
                "purged_train_rows": train_window - len(train),
                "train_label_end": str(train[label_end].max()),
                "accuracy": round(float(accuracy_score(test[target], prediction)), 4),
                "brier_score": round(float(brier_score_loss(test[target], probability)), 4),
            }
        )
        fold_number += 1
    return folds


def predict_probabilities(
    symbol: str,
    prices: pd.DataFrame,
    source: str,
    *,
    include_walk_forward: bool = True,
    forest_estimators: int = 120,
) -> dict:
    warnings: list[str] = []
    feature_frame = build_feature_frame(prices)
    model_frame = feature_frame.dropna(subset=FEATURE_COLUMNS).copy()
    latest_candidates = feature_frame.dropna(subset=FEATURE_COLUMNS)

    if len(model_frame) < 90 or latest_candidates.empty:
        return {
            "symbol": symbol,
            "source": source,
            "rows_used": len(prices),
            "latest_features": {},
            "predictions": [],
            "walk_forward": [],
            "warnings": ["Not enough clean market history for probabilistic modeling."],
        }

    latest_row = latest_candidates.iloc[-1]
    if latest_row["date"] != feature_frame["date"].iloc[-1]:
        # Never score an older bar and call it the latest.
        return {
            "symbol": symbol,
            "source": source,
            "rows_used": len(prices),
            "latest_features": {},
            "predictions": [],
            "walk_forward": [],
            "warnings": ["The latest bar has an undefined model feature, so there is no current prediction."],
        }
    latest_x = latest_candidates.iloc[[-1]][FEATURE_COLUMNS]
    latest_features = {column: round(float(latest_x.iloc[0][column]), 6) for column in FEATURE_COLUMNS}
    predictions: list[dict] = []
    walk_forward: list[dict] = []

    for horizon in HORIZONS:
        target = f"target_up_{horizon}d"
        return_column = f"future_return_{horizon}d"
        training = model_frame.dropna(subset=[target, return_column]).copy()
        if len(training) < 90 or training[target].nunique() < 2:
            warnings.append(f"Horizon {horizon}d lacks enough positive and negative examples.")
            continue

        train_x = training[FEATURE_COLUMNS]
        train_y = training[target]
        model_results = _fit_predict_probability(
            train_x,
            train_y,
            latest_x,
            forest_estimators=forest_estimators,
        )
        if not model_results:
            warnings.append(f"Horizon {horizon}d could not train a two-class classifier.")
            continue

        probability_up = float(np.mean([result.probability_up for result in model_results]))
        comparable = training.assign(distance=(training[FEATURE_COLUMNS] - latest_x.iloc[0]).abs().sum(axis=1)).nsmallest(40, "distance")
        expected_return = float(comparable[return_column].mean()) if not comparable.empty else float(training[return_column].mean())
        predictions.append(
            {
                "horizon_days": horizon,
                "probability_up": round(probability_up, 4),
                "probability_down": round(1 - probability_up, 4),
                "expected_return": round(expected_return, 4),
                "probabilities_by_model": {result.model_name: round(result.probability_up, 4) for result in model_results},
            }
        )
        if include_walk_forward:
            walk_forward.extend(_walk_forward_for_horizon(training, horizon))

    if not walk_forward:
        warnings.append("Walk-forward validation did not produce folds; add more history before promotion decisions.")

    return {
        "symbol": symbol,
        "source": source,
        "rows_used": len(prices),
        "prediction_date": str(latest_row["date"]),
        "latest_close": round(float(latest_row["close"]), 6),
        "latest_features": latest_features,
        "predictions": predictions,
        "walk_forward": walk_forward,
        "warnings": warnings,
    }
