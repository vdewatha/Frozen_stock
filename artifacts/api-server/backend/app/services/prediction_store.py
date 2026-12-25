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
    row = db.get(StockModelPredictionFile, (run_id, name)) if db is not None and run_id else None
    if row is not None:
        raw = gzip.decompress(row.content_gzip)
        if hashlib.sha256(raw).hexdigest() != row.sha256:
            raise ValueError("Stored prediction file does not match its digest")
        return pd.read_csv(io.BytesIO(raw), **read_csv)
    return pd.read_csv(Path(artifact_path) / name, **read_csv)
