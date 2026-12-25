"""Durable copy of a trained model's scored predictions.

Training writes ``walkforward_predictions.csv`` and
``final_holdout_predictions.csv`` beside the model, on the deployment's
own disk.  A publish replaces that disk, so the reports that re-read the
predictions (the decision diagnostic and what builds on it) lost their
input.  The same bytes are kept here in the database, checked against the
digest the manifest already records.  Nothing here feeds a trading or
promotion decision.
"""
from __future__ import annotations

import gzip
import hashlib
import io
from pathlib import Path

import pandas as pd

from app.models import StockModelPredictionFile

PREDICTION_FILES = ("final_holdout_predictions.csv", "walkforward_predictions.csv")
FEATURE_FILE = "final_holdout_features.csv"
MAX_STORED_BYTES = 16 * 1024 * 1024


def store_prediction_files(db, run_id: str, location: Path, manifest: dict) -> int:
    """Copy the prediction files of a newly registered model. Returns how many were kept."""
    kept = 0
    digests = manifest.get("files", {})
    for name in PREDICTION_FILES:
        path = Path(location) / name
        if not path.is_file() or db.get(StockModelPredictionFile, (run_id, name)) is not None:
            continue
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if name in digests and digests[name] != digest:
            continue
        packed = gzip.compress(raw, mtime=0)
        if len(packed) > MAX_STORED_BYTES:
            continue
        db.add(StockModelPredictionFile(
            run_id=run_id, name=name, sha256=digest,
            row_count=max(raw.count(b"\n") - 1, 0), content_gzip=packed,
        ))
        kept += 1
    return kept


def prediction_rows(db, run_id: str, artifact_path, name: str = PREDICTION_FILES[0], **read_csv) -> pd.DataFrame:
    """Stored predictions for one model: the database copy first, the disk file second."""
    row = None
    if db is not None and run_id:
        try:
            # A savepoint: if the table is missing, the caller's transaction must stay usable.
            with db.begin_nested():
                row = db.get(StockModelPredictionFile, (run_id, name))
        except Exception:
            row = None
    if row is not None:
        raw = gzip.decompress(row.content_gzip)
        if hashlib.sha256(raw).hexdigest() != row.sha256:
            raise ValueError("Stored prediction file does not match its digest")
        return pd.read_csv(io.BytesIO(raw), **read_csv)
    return pd.read_csv(Path(artifact_path) / name, **read_csv)


def store_holdout_features(db, run_id: str, dataset, manifest: dict) -> bool:
    """Keep the feature values the model saw on its holdout days, for attribution.

    Rebuilt from the same verified dataset with the trainer's own feature
    pipeline; it is not one of the artifact's files and is never read back
    by training.  Best effort: a failure here must not stop a registration.
    """
    try:
        if db.get(StockModelPredictionFile, (run_id, FEATURE_FILE)) is not None:
            return False
        from app.services.feature_pipeline import generate_features
        from app.services.stock_training import FEATURES

        start = pd.Timestamp(manifest["final_holdout_start"])
        start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
        frame = dataset.copy_observations()
        frame["date"] = pd.to_datetime(frame.date, utc=True, errors="raise")
        parts = []
        for symbol, raw in frame.groupby("symbol", sort=True):
            raw = raw.sort_values("date", kind="mergesort").reset_index(drop=True)
            featured = generate_features(raw[["date", "open", "close", "volume"]], version="1")
            featured["symbol"] = symbol
            parts.append(featured.loc[featured.date >= start, ["date", "symbol", *FEATURES]])
        rows = pd.concat(parts, ignore_index=True).dropna()
        if rows.empty:
            return False
        raw = rows.sort_values(["date", "symbol"], kind="mergesort").to_csv(index=False).encode()
        packed = gzip.compress(raw, mtime=0)
        if len(packed) > MAX_STORED_BYTES:
            return False
        db.add(StockModelPredictionFile(
            run_id=run_id, name=FEATURE_FILE, sha256=hashlib.sha256(raw).hexdigest(),
            row_count=len(rows), content_gzip=packed,
        ))
        return True
    except Exception:
        return False
