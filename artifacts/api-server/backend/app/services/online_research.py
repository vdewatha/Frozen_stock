"""Delayed test-then-train research. No broker, registry promotion or orders."""
from datetime import datetime, timedelta, timezone
from math import isfinite, log
from types import SimpleNamespace
from weakref import WeakKeyDictionary

import numpy as np
from sklearn.linear_model import SGDClassifier
from sqlalchemy import func, select, union_all
from sqlalchemy.orm import Session

from app.models import IntradayBar, OnlineResearchForecast
from app.services.intraday_data import ALLOWED_SYMBOLS, NY, _aware_utc, session_bounds
from app.services import online_shadow_returns as shadow
from app.services import online_return_challenger as returns
from app.services import return_evaluation_cohort as return_cohort

VERSION = "iex-sgd-v1"
WINDOW = 1000
UTC = timezone.utc
COMPARISON_VERSION = "iex-direction-comparison-v1"
COMPARATORS = ("online_sgd", "momentum_5m", "reversal_5m", "historical", "neutral")


def _comparators(features, probability, baseline):
    # Fixed weak forecasts, not calibrated probabilities or executable signals.
    momentum = 0.6 if features[2] > 0.05 else 0.4 if features[2] < -0.05 else 0.5
    return {"version": COMPARISON_VERSION, "threshold_percent": 0.05,
            "probabilities": dict(zip(COMPARATORS, (probability, momentum, 1-momentum, baseline, 0.5)))}


def _comparison_scores(prediction, label):
    declared = prediction.get("comparators")
    if not isinstance(declared, dict) or declared.get("version") != COMPARISON_VERSION:
        return None
    if declared != _comparators(prediction["features"], prediction["probability_up"], prediction["baseline_up"]):
        return None
    return {"version": COMPARISON_VERSION,
            "scores": {name: _loss(p, label) for name, p in declared["probabilities"].items()}}


def _bars(db, symbol):
    return db.query(IntradayBar).filter_by(symbol=symbol, provider="alpaca_iex", feed_class="iex", timeframe="1m")


def _forecasts(db, symbol):
    return db.query(OnlineResearchForecast).filter_by(symbol=symbol, version=VERSION)


def _model(examples):
    """Test-then-train model over ``(features, label)`` pairs, oldest first.

    One pass in the given order with a constant step is the same sequence of
    updates as one ``partial_fit`` call an example, without the per-call
    validation that made 1,000 examples cost 0.14 s instead of 0.3 ms.
    """
    model = SGDClassifier(loss="log_loss", learning_rate="constant", eta0=0.01, random_state=42, shuffle=False)
    if examples:
        model.partial_fit([features for features, _ in examples], [label for _, label in examples],
                          classes=np.array([0, 1]))
    return model


# What each scored forecast contributes to training, by database and symbol:
# {engine: {symbol: {(id, issued_at): _evidence(row)}}}. A scored forecast is
# never written again, but every minute re-read and re-verified the newest
# 1,000 of them for each symbol: about 9 MB from the database a run. This
# process only; a restart reads and verifies them all again.
_EVIDENCE: WeakKeyDictionary = WeakKeyDictionary()
_ALWAYS = datetime.max.replace(tzinfo=UTC)


def _evidence(row):
    """A scored forecast's verified contribution; ``observed`` still has to be compared with the clock."""
    try:
        observed = datetime.fromisoformat(row.outcome["observed_at"])
        observed = observed if observed.tzinfo is not None else None
    except (KeyError, TypeError, ValueError):
        observed = None
    known = observed is not None and _known_outcome(row, _ALWAYS)
    return SimpleNamespace(
        id=row.id, issued_at=_aware_utc(row.issued_at), observed=observed,
        example=(row.prediction["features"], row.outcome["label"]) if known else None,
        sample=returns.sample(row, symbol=row.symbol, now=_ALWAYS) if known else None,
    )


def _histories(db, symbols, now):
    """Each symbol's newest ``WINDOW`` scored forecasts whose outcome was known at ``now``, oldest first."""
    if not symbols:
        return {}
    newest = [
        select(OnlineResearchForecast.id, OnlineResearchForecast.issued_at, OnlineResearchForecast.symbol)
        .where(OnlineResearchForecast.symbol == symbol, OnlineResearchForecast.version == VERSION,
               OnlineResearchForecast.status == "scored")
        .order_by(OnlineResearchForecast.id.desc()).limit(WINDOW).subquery()
        for symbol in symbols
    ]
    keys = {symbol: [] for symbol in symbols}
    for row_id, issued_at, symbol in db.execute(union_all(*(select(part) for part in newest))).all():
        keys[symbol].append((row_id, _aware_utc(issued_at)))
    cached = _EVIDENCE.setdefault(db.get_bind().engine, {})
    fresh = {}
    absent = [key[0] for symbol in symbols for key in keys[symbol] if key not in cached.get(symbol, {})]
    if absent:
        for row in db.query(OnlineResearchForecast).filter(OnlineResearchForecast.id.in_(absent)):
            fresh[(row.id, _aware_utc(row.issued_at))] = _evidence(row)
    out = {}
    for symbol in symbols:
        known = {key: cached.get(symbol, {}).get(key) or fresh[key] for key in sorted(keys[symbol])}
        # A forecast scored by this very run is not kept yet: its transaction may still roll back.
        cached[symbol] = {key: value for key, value in known.items() if value.observed is None or value.observed < now}
        out[symbol] = [value for value in known.values() if value.example is not None and value.observed <= now]
    return out


def _loss(p, label):
    p = max(1e-12, min(1 - 1e-12, p))
    return {"brier": (p - label) ** 2, "log_loss": -log(p if label else 1 - p)}


def _valid_prediction(prediction):
    try:
        features = prediction["features"]
        probability, baseline = prediction["probability_up"], prediction["baseline_up"]
        source = prediction["source_close"]
        return (isinstance(features, list) and len(features) == 3
                and all(type(v) in (int, float) and isfinite(v) and -5 <= v <= 5 for v in features)
                and all(type(v) in (int, float) and isfinite(v) and 0 <= v <= 1 for v in (probability, baseline))
                and type(source) in (int, float) and isfinite(source) and source > 0)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _known_outcome(row, now):
    if not _valid_prediction(row.prediction):
        return False
    try:
        prediction, outcome = row.prediction, row.outcome
        label = outcome["label"]
        probability, baseline = prediction["probability_up"], prediction["baseline_up"]
        source, close = prediction["source_close"], outcome["close"]
        if (type(close) not in (int, float) or not isfinite(close) or close <= 0
                or type(label) is not int or label not in (0, 1)
                or label != int(close > source)
                or outcome["model"] != _loss(probability, label)
                or outcome["baseline"] != _loss(baseline, label)):
            return False
        observed = datetime.fromisoformat(row.outcome["observed_at"])
        return (observed.tzinfo is not None
                and _aware_utc(row.issued_at) < _aware_utc(row.target_at)
                and _aware_utc(row.target_at) + timedelta(minutes=1) <= observed <= now)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _bars_at(db, wanted):
    """The IEX minute bars at the given ``(symbol, minute)`` pairs, in one read."""
    if not wanted:
        return {}
    rows = db.query(IntradayBar).filter(
        IntradayBar.symbol.in_(sorted({symbol for symbol, _ in wanted})),
        IntradayBar.opened_at.in_(sorted({minute for _, minute in wanted})),
        IntradayBar.provider == "alpaca_iex", IntradayBar.feed_class == "iex", IntradayBar.timeframe == "1m",
    ).all()
    return {(row.symbol, _aware_utc(row.opened_at)): row for row in rows}


def _shadow_entry_at(row):
    """The entry minute a pending forecast declared, or None when its declaration does not verify."""
    declaration = row.prediction.get("shadow")
    comparators = row.prediction.get("comparators")
    if declaration is None or not isinstance(comparators, dict):
        return None
    if declaration != shadow.plan(row.issued_at, row.target_at, comparators["probabilities"]):
        return None
    return datetime.fromisoformat(declaration["entry_at"])


def _score_pending(db, symbols, now):
    """Score, expire or invalidate every pending forecast that is due; counts by symbol."""
    counts = {symbol: {"scored": 0, "expired": 0, "invalid": 0} for symbol in symbols}
    due = []
    for row in db.query(OnlineResearchForecast).filter(
        OnlineResearchForecast.symbol.in_(symbols), OnlineResearchForecast.version == VERSION,
        OnlineResearchForecast.status == "pending",
    ).order_by(OnlineResearchForecast.symbol, OnlineResearchForecast.target_at).all():
        if not _valid_prediction(row.prediction):
            row.status = "invalid"
            counts[row.symbol]["invalid"] += 1
        elif now >= _aware_utc(row.target_at) + timedelta(minutes=2):
            due.append(row)
    targets = _bars_at(db, {(row.symbol, _aware_utc(row.target_at)) for row in due})
    scored = []
    for row in due:
        target = _aware_utc(row.target_at)
        bar = targets.get((row.symbol, target))
        # A fixed observation deadline prevents a later backfill from turning
        # a missed outcome into selectively recovered forward evidence.
        deadline = target + timedelta(minutes=16)
        price = float(bar.close) if bar else None
        if (bar and price is not None and isfinite(price) and price > 0
                and target + timedelta(minutes=1) <= _aware_utc(bar.ingested_at) <= min(now, deadline)):
            label = int(price > row.prediction["source_close"])
            row.outcome = {
                "label": label, "close": price, "observed_at": now.isoformat(),
                "model": _loss(row.prediction["probability_up"], label),
                "baseline": _loss(row.prediction["baseline_up"], label),
            }
            comparison = _comparison_scores(row.prediction, label)
            if comparison is not None:
                row.outcome = {**row.outcome, "comparators": comparison}
                entry_at = _shadow_entry_at(row)
                if entry_at is not None:
                    scored.append((row, entry_at, price))
            row.status = "scored"
            counts[row.symbol]["scored"] += 1
        elif now >= deadline:
            row.status = "expired"
            counts[row.symbol]["expired"] += 1
    entries = _bars_at(db, {(row.symbol, entry_at) for row, entry_at, _ in scored})
    for row, entry_at, price in scored:
        row.outcome = {**row.outcome, "shadow": shadow.observe(
            row.prediction["shadow"], entries.get((row.symbol, entry_at)), price, now=now)}
    db.flush()
    return counts


def _prediction_sources(db, symbols, now):
    """``{symbol: its six fresh contiguous bars}`` for the symbols a forecast may be issued for now."""
    # A usable source bar is two to three minutes old and the five before it
    # are contiguous, so nothing older than eight minutes can take part.
    recent = {symbol: [] for symbol in symbols}
    for bar in db.query(IntradayBar).filter(
        IntradayBar.symbol.in_(symbols), IntradayBar.provider == "alpaca_iex",
        IntradayBar.feed_class == "iex", IntradayBar.timeframe == "1m",
        IntradayBar.opened_at >= now - timedelta(minutes=8),
        IntradayBar.opened_at <= now - timedelta(minutes=2),
        IntradayBar.ingested_at <= now,
    ).order_by(IntradayBar.opened_at).all():
        recent[bar.symbol].append(bar)
    usable = {}
    for symbol in symbols:
        bars = recent[symbol][-6:]
        if len(bars) != 6:
            continue
        source = _aware_utc(bars[-1].opened_at)
        target = source + timedelta(minutes=10)
        bounds = session_bounds(source.astimezone(NY).date())
        contiguous = all(_aware_utc(bar.opened_at) == source - timedelta(minutes=5-i) for i, bar in enumerate(bars))
        completed = all(_aware_utc(bar.ingested_at) >= _aware_utc(bar.opened_at) + timedelta(minutes=1) for bar in bars)
        if (contiguous and completed and bounds and bounds[0] <= _aware_utc(bars[0].opened_at)
                and target + timedelta(minutes=1) <= bounds[1]
                and timedelta(minutes=2) <= now-source <= timedelta(minutes=3)
                and now < target):
            usable[symbol] = bars
    return usable


def advance_online_research(db: Session, *, now=None):
    """Caller owns transaction and the collector's shared job lease."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("Research clock must be timezone aware")
    symbols = sorted(ALLOWED_SYMBOLS)
    counts = _score_pending(db, symbols, now)
    reasons = dict.fromkeys(symbols, "waiting_for_fresh_contiguous_bars")
    sources = _prediction_sources(db, symbols, now)
    if sources:
        recorded = {
            (symbol, _aware_utc(source_at)) for symbol, source_at in db.query(
                OnlineResearchForecast.symbol, OnlineResearchForecast.source_at,
            ).filter(
                OnlineResearchForecast.symbol.in_(sorted(sources)), OnlineResearchForecast.version == VERSION,
                OnlineResearchForecast.source_at.in_({_aware_utc(bars[-1].opened_at) for bars in sources.values()}),
            )
        }
        for symbol in list(sources):
            if (symbol, _aware_utc(sources[symbol][-1].opened_at)) in recorded:
                reasons[symbol] = "already_recorded"
                del sources[symbol]
    closes = {symbol: [float(bar.close) for bar in bars] for symbol, bars in sources.items()}
    closes = {symbol: values for symbol, values in closes.items() if all(isfinite(p) and p > 0 for p in values)}
    histories = _histories(db, sorted(closes), now)
    for symbol, values in closes.items():
        source_bar = sources[symbol][-1]
        source = _aware_utc(source_bar.opened_at)
        target = source + timedelta(minutes=10)
        # Fixed percent units avoid fitting a scaler on future data.
        features = [max(-5., min(5., 100*(values[-1]/values[-1-lag]-1))) for lag in (1, 3, 5)]
        history = histories[symbol]
        model = _model([row.example for row in history])
        probability = float(model.predict_proba([features])[0, 1]) if history else 0.5
        baseline = (1 + sum(row.example[1] for row in history))/(2+len(history))
        if not isfinite(probability):
            raise ValueError("Nonfinite online prediction")
        comparators = _comparators(features, probability, baseline)
        samples = [row.sample for row in sorted(history, key=lambda row: (row.issued_at, row.id))
                   if row.sample is not None]
        db.add(OnlineResearchForecast(
            symbol=symbol, version=VERSION, source_at=source, issued_at=now,
            target_at=target, status="pending", prediction={
                "features": features, "source_close": values[-1],
                "probability_up": probability, "baseline_up": baseline,
                "training_examples": len(history), "provider": "alpaca_iex",
                "feed_class": "iex", "horizon_minutes": 10,
                "source_ingested_at": _aware_utc(source_bar.ingested_at).isoformat(),
                "comparators": comparators,
                "shadow": shadow.plan(now, target, comparators["probabilities"]),
                "return_challenger": returns.predict_from_samples(samples, features, symbol=symbol, now=now),
                "return_evaluation_cohort": return_cohort.plan(now, target),
            },
        ))
        reasons[symbol] = "prediction_recorded"
    db.flush()
    return {"research_only": True, "execution_eligible": False,
            "results": [{"symbol": symbol, "status": reasons[symbol], **counts[symbol]} for symbol in symbols]}


def online_research_status(db: Session):
    symbols = []
    now = datetime.now(UTC)
    counts = {(symbol, status): count for symbol, status, count in db.query(
        OnlineResearchForecast.symbol, OnlineResearchForecast.status, func.count()).filter(
        OnlineResearchForecast.version == VERSION, OnlineResearchForecast.symbol.in_(sorted(ALLOWED_SYMBOLS)),
    ).group_by(OnlineResearchForecast.symbol, OnlineResearchForecast.status)}
    for symbol in sorted(ALLOWED_SYMBOLS):
        query = _forecasts(db, symbol)
        # The newest scored forecasts are the scored ones of the newest
        # forecasts, then older ones: each row (about 3 KB) is sent once.
        newest = query.order_by(OnlineResearchForecast.id.desc()).limit(WINDOW).all()
        rows = [row for row in newest if row.status == "scored"]
        if len(newest) == WINDOW and len(rows) < WINDOW:
            rows += query.filter_by(status="scored").filter(OnlineResearchForecast.id < newest[-1].id).order_by(
                OnlineResearchForecast.id.desc()).limit(WINDOW - len(rows)).all()
        valid_rows = [row for row in rows if _known_outcome(row, now)]
        invalid_scored = len(rows) - len(valid_rows)
        rows = valid_rows
        latest = newest[0] if newest else None
        brier = sum(row.outcome["model"]["brier"] for row in rows)/len(rows) if rows else None
        comparisons = []
        paired_rows = []
        for row in rows:
            expected = _comparison_scores(row.prediction, row.outcome["label"])
            if expected is not None and row.outcome.get("comparators") == expected:
                comparisons.append(expected["scores"])
                paired_rows.append(row)
        symbols.append({
            "symbol": symbol, "scored": counts.get((symbol, "scored"), 0),
            "pending": counts.get((symbol, "pending"), 0), "expired": counts.get((symbol, "expired"), 0),
            "invalid_forecasts": counts.get((symbol, "invalid"), 0),
            "metric_window": len(rows),
            "invalid_scored_observations": invalid_scored,
            "brier": brier,
            "neutral_brier": 0.25 if rows else None,
            "beats_neutral_baseline": brier < 0.25 if brier is not None else None,
            "baseline_brier": sum(row.outcome["baseline"]["brier"] for row in rows)/len(rows) if rows else None,
            "latest_prediction_at": _aware_utc(latest.issued_at).isoformat() if latest else None,
            "shadow_returns": shadow.summarize(paired_rows),
            "return_challenger": {**returns.summarize(rows, symbol=symbol, now=datetime.now(UTC)),
                "latest_prediction": latest.prediction.get("return_challenger") if latest and _valid_prediction(latest.prediction) else None,
                "nonoverlapping": return_cohort.report(newest, symbol=symbol, now=datetime.now(UTC))},
            "strategy_comparison": {
                "version": COMPARISON_VERSION, "paired_observations": len(comparisons),
                "execution_eligible": False, "profitability_proven": False,
                "strategies": [{"name": name,
                    "brier": sum(scores[name]["brier"] for scores in comparisons)/len(comparisons) if comparisons else None,
                    "log_loss": sum(scores[name]["log_loss"] for scores in comparisons)/len(comparisons) if comparisons else None,
                } for name in COMPARATORS],
            },
        })
    return {"version": VERSION, "research_only": True, "execution_eligible": False, "symbols": symbols}
