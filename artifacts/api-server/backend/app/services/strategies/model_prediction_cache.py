"""Model predictions already computed for the same price history, shared by research backtests.

``model_predictive_long`` fits a logistic regression and a random forest for
three horizons on every bar it is asked about, and its predictions do not
depend on the strategy's parameters.  Yet every parameter experiment, every
nightly candidate scan and every retry fitted them again on the same daily
history: 14 s of processor time a backtest, about 95% of the candidate scan
(measured 2026-12-26).

A prediction is kept in the local Redis under a fingerprint of everything that
decides it: every price value, the bar, the forest size, the model source code
and the library versions.  Any difference is a different key, so a cached
prediction is the one a fresh fit returns.  Redis only saves time here: when it
is empty, restarted or unreachable the prediction is computed as before.

Only ``run_backtest`` reaches this (through ``prepare_signals``).  The paper
decision path calls ``generate_signal`` and always computes its own.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import sys
from collections import OrderedDict
from functools import lru_cache
from typing import Callable, Optional

import pandas as pd

from app.core.config import settings

logger = logging.getLogger(__name__)
KEY_PREFIX = "trading:model-predictions:"
# Longer than a day, so the second learning pass of a day and the nightly scan
# find the first one's work; a new daily bar makes a new key anyway.
TTL_SECONDS = 36 * 60 * 60
# Frames kept in this process, for the parameter experiments of one task.
LOCAL_FRAMES = 4
_local: "OrderedDict[str, dict[int, str]]" = OrderedDict()


@lru_cache(maxsize=1)
def _code_version() -> str:
    """Changes whenever the model, its features or a numeric library changes."""
    import numpy
    import scipy
    import sklearn

    from app.services import feature_pipeline, probabilistic_model

    digest = hashlib.blake2b(digest_size=16)
    for part in (*(inspect.getsource(module) for module in (probabilistic_model, feature_pipeline)),
                 sys.version, numpy.__version__, scipy.__version__, pd.__version__, sklearn.__version__):
        digest.update(part.encode())
        digest.update(b"\0")
    return digest.hexdigest()


def fingerprint(prices: pd.DataFrame, forest_estimators: int) -> Optional[str]:
    """The key of one price history; None when it cannot be fingerprinted (then nothing is cached)."""
    try:
        rows = pd.util.hash_pandas_object(prices, index=True).to_numpy()
        digest = hashlib.blake2b(rows.tobytes(), digest_size=16)
        digest.update(json.dumps([[str(name), str(dtype)] for name, dtype in prices.dtypes.items()]).encode())
        digest.update(f"{len(prices)}:{forest_estimators}:{_code_version()}".encode())
        return digest.hexdigest()
    except Exception:
        return None


def _client():
    import redis

    return redis.Redis.from_url(settings.redis_url, socket_connect_timeout=0.5, socket_timeout=0.5)


def _valid(entry: str) -> Optional[dict]:
    try:
        value = json.loads(entry)
    except (TypeError, ValueError):
        return None
    if isinstance(value, dict) and isinstance(value.get("predictions"), list) and isinstance(value.get("warnings"), list):
        return value
    return None


def cached_predictions(
    prices: pd.DataFrame, forest_estimators: int, compute: Callable[[int], dict],
) -> Optional[Callable[[int], dict]]:
    """``compute(rows)``'s ``predictions`` and ``warnings``, remembered per history; None if it has no key.

    ``compute(rows)`` must depend on nothing but ``prices.iloc[:rows]`` and
    ``forest_estimators``.
    """
    digest = fingerprint(prices, forest_estimators)
    if digest is None:
        return None
    known = _local.setdefault(digest, {})
    _local.move_to_end(digest)
    while len(_local) > LOCAL_FRAMES:
        _local.popitem(last=False)
    key = KEY_PREFIX + digest
    store = None
    try:
        store = _client()
        for field, entry in store.hgetall(key).items():
            known.setdefault(int(field), entry.decode())
    except Exception as exc:
        logger.info("model prediction cache unavailable (%s); computing", exc.__class__.__name__)
        store = None

    def predictions(rows: int) -> dict:
        nonlocal store
        value = _valid(known[rows]) if rows in known else None
        if value is not None:
            return value
        result = compute(rows)
        entry = json.dumps({"predictions": result.get("predictions", []), "warnings": result.get("warnings", [])})
        known[rows] = entry
        if store is not None:
            try:
                with store.pipeline(transaction=False) as pipe:
                    pipe.hset(key, str(rows), entry)
                    pipe.expire(key, TTL_SECONDS)
                    pipe.execute()
            except Exception as exc:  # the backtest goes on without it
                logger.info("model prediction not cached (%s)", exc.__class__.__name__)
                store = None
        return json.loads(entry)

    return predictions
