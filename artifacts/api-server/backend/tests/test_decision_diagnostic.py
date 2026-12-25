"""The benchmark and differing-decisions diagnostic over stored holdout predictions."""
import pandas as pd
import pytest

from app.services.decision_diagnostic import MIN_PAIRS, decision_diagnostic, diagnostic_for_artifact
from app.services.stock_training import _strategy_metrics


def holdout(days=120, horizon=1, model_pick="CCC", returns=None):
    """Three stocks a day. The model always prefers ``model_pick``; the baseline is flat."""
    returns = returns or {"AAA": -0.01, "BBB": 0.00, "CCC": 0.02}
    dates = pd.bdate_range("2026-01-05", periods=days, tz="UTC")
    rows = []
    for index, day in enumerate(dates):
        for symbol, value in returns.items():
            rows.append({"date": day, "symbol": symbol,
                         "net_return": value + (0.001 if index % 2 else -0.001),
                         "probability": 0.9 if symbol == model_pick else 0.2, "baseline": 0.55})
    frame = pd.DataFrame(rows)
    frame["label_end"] = frame.groupby("symbol").date.shift(-(horizon + 1))
    return frame


def stored(frame, column):
    scored = frame.dropna(subset=["label_end"])
    return _strategy_metrics(scored, scored[column].to_numpy())


def test_reproduces_the_trainers_trades_and_measures_fair_alternatives():
    frame = holdout()
    # The trainer only scores rows whose exit exists; the stored file holds the same rows.
    rows = frame.dropna(subset=["label_end"]).drop(columns="label_end")
    result = decision_diagnostic(rows, horizon_days=1, expected_model=stored(frame, "probability"),
                                 expected_baseline=stored(frame, "baseline"))
    assert result["status"] == "ok"
    assert result["model_trades"] == result["baseline_trades"] == stored(frame, "probability")["sample_count"]
    assert result["universe_size"] == 3
    # CCC beats the three-stock average by 2% - 0.33% and the alphabetical pick (AAA) by 3%.
    assert result["vs_market"]["mean_pct"] == pytest.approx(100 * (0.02 - 0.01 / 3))
    assert result["differing"]["mean_pct"] == pytest.approx(3.0)
    assert result["differing"]["same_pick"] == 0
    assert result["differing"]["count"] == result["model_trades"] >= MIN_PAIRS
    assert result["vs_market"]["verdict"] == result["differing"]["verdict"] == "better"
    assert result["market"]["mean_pct"] == pytest.approx(100 * 0.01 / 3, abs=0.11)
    assert "does not change" in result["scope"]


def test_same_pick_days_carry_no_information_and_small_samples_get_no_verdict():
    frame = holdout(model_pick="AAA")
    rows = frame.dropna(subset=["label_end"]).drop(columns="label_end")
    same = decision_diagnostic(rows, horizon_days=1)
    assert same["differing"] == {"same_pick": same["model_trades"], "count": 0, "mean_pct": None,
                                 "low_pct": None, "high_pct": None, "verdict": "none"}
    assert same["vs_market"]["verdict"] == "worse"

    short = holdout(days=20).dropna(subset=["label_end"]).drop(columns="label_end")
    few = decision_diagnostic(short, horizon_days=1)
    assert 1 < few["differing"]["count"] < MIN_PAIRS
    assert few["differing"]["verdict"] == few["vs_market"]["verdict"] == "too_few"
    assert few["differing"]["mean_pct"] == pytest.approx(3.0)


def test_noise_is_not_called_a_difference():
    frame = holdout(returns={"AAA": 0.0, "BBB": 0.0, "CCC": 0.0})
    frame["net_return"] = [0.01 if (i * 7) % 5 < 2 else -0.0067 for i in range(len(frame))]
    rows = frame.dropna(subset=["label_end"]).drop(columns="label_end")
    result = decision_diagnostic(rows, horizon_days=1)
    assert result["differing"]["count"] >= MIN_PAIRS
    assert result["differing"]["low_pct"] < 0 < result["differing"]["high_pct"]
    assert result["differing"]["verdict"] == "no_difference"


def test_refuses_when_the_stored_figures_cannot_be_reproduced_or_read(tmp_path):
    frame = holdout()
    rows = frame.dropna(subset=["label_end"]).drop(columns="label_end")
    wrong = {**stored(frame, "probability"), "sample_count": 3}
    assert decision_diagnostic(rows, horizon_days=1, expected_model=wrong)["status"] == "unavailable"
    assert decision_diagnostic(rows.drop(columns="baseline"), horizon_days=1)["status"] == "unavailable"
    assert decision_diagnostic(pd.concat([rows, rows]), horizon_days=1)["status"] == "unavailable"
    missing = diagnostic_for_artifact(tmp_path / "gone", {"horizon_days": 1})
    assert missing["status"] == "unavailable" and "could not be read" in missing["reason"]

    rows.to_csv(tmp_path / "final_holdout_predictions.csv", index=False)
    manifest = {"horizon_days": 1,
                "final_holdout_metrics": {"cost_aware_nonoverlapping_returns": stored(frame, "probability")},
                "final_holdout_baseline": {"cost_aware_nonoverlapping_returns": stored(frame, "baseline")}}
    assert diagnostic_for_artifact(tmp_path, manifest)["status"] == "ok"
