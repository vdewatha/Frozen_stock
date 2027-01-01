"""Durable copy of the files a paper trial needs to keep running.

A running trial reloads its model, calibrator and dataset from the
deployment's own disk on every pass and re-checks each file's digest.  A
publish replaces that disk, so without a second copy a trial could not trade
again after any redeploy.

The files are kept here in the database, addressed by their SHA-256.  When a
model's or snapshot's directory is missing it is rebuilt from these rows,
every file checked against the digest the registry already records, and the
existing validation then runs on it unchanged.  A directory that exists is
never touched: incomplete or altered evidence stays conspicuous.

Only models trained on a binding-eligible snapshot are kept.  A research-only
model can never be bound to a trial, and its predictions are kept separately
(``prediction_store``).
"""
from __future__ import annotations

import gzip
import hashlib
import logging
import os
import shutil
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from app.models import StockArtifactBlob

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 256 * 1024 * 1024
MANIFEST = "manifest.json"
SNAPSHOT_FILES = ("dataset.csv", "snapshot.json")


def _is_digest(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _keep(db, directory: Path, files: dict[str, str]) -> int:
    """Store each named file of ``directory`` under its expected digest. All or nothing."""
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir() or not files or not all(map(_is_digest, files.values())):
        raise ValueError("Artifact directory or its digest inventory is unusable")
    known = set(db.scalars(select(StockArtifactBlob.sha256).where(StockArtifactBlob.sha256.in_(set(files.values())))))
    added = 0
    for name, digest in files.items():
        if digest in known:
            continue
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"Artifact file {name} is missing or too large to keep")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"Artifact file {name} does not match its recorded digest")
        db.add(StockArtifactBlob(sha256=digest, byte_count=len(raw), content_gzip=gzip.compress(raw, 6, mtime=0)))
        known.add(digest)
        added += 1
    # Sent now: a model folder holds its own copy of its snapshot's dataset.csv,
    # and the app's sessions do not send rows before a query. The next call then
    # added the same file again and the database refused the whole lot.
    db.flush()
    return added


def keep_model_files(db, location: Path, manifest_sha256: str, manifest: dict) -> int:
    """Keep a registered model's whole directory. Raises if any file cannot be kept."""
    return _keep(db, location, {MANIFEST: manifest_sha256, **dict(manifest.get("files") or {})})


def keep_snapshot_files(db, metadata: dict) -> int:
    """Keep a dataset snapshot's directory, from the metadata its registry row records."""
    return _keep(db, Path(metadata["artifact_path"]), {
        "dataset.csv": metadata["artifact_sha256"], "snapshot.json": metadata["snapshot_manifest_sha256"]})


def _restore(db, directory: Path, files: dict[str, str]) -> bool:
    """Rebuild a missing directory from stored files. True only if it was rebuilt."""
    directory = Path(directory)
    if db is None or not directory.is_absolute() or os.path.lexists(directory):
        return False
    if not files or not all(map(_is_digest, files.values())) or any(Path(name).name != name for name in files):
        return False
    wanted = set(files.values())
    if set(db.scalars(select(StockArtifactBlob.sha256).where(StockArtifactBlob.sha256.in_(wanted)))) != wanted:
        return False
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stage = directory.parent / f".restore-{uuid4().hex}"
    stage.mkdir(mode=0o700)
    try:
        for name, digest in files.items():
            # One file in memory at a time.
            raw = gzip.decompress(db.scalar(
                select(StockArtifactBlob.content_gzip).where(StockArtifactBlob.sha256 == digest)))
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError(f"Stored copy of {name} does not match its digest")
            (stage / name).write_bytes(raw)
        os.rename(stage, directory)  # atomic: a reader never sees a partial directory
    except FileExistsError:
        return False  # another worker rebuilt it first
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    logger.info("Rebuilt %s from the stored copy (%s files)", directory, len(files))
    return True


def restore_model_files(db, model) -> bool:
    """Rebuild a registered model's directory if a publish removed it. Never raises."""
    try:
        manifest = model.training_metadata or {}
        return _restore(db, Path(model.artifact_path),
                        {MANIFEST: model.manifest_sha256, **dict(manifest.get("files") or {})})
    except Exception:
        logger.warning("Model files for %s could not be rebuilt", getattr(model, "run_id", "?"), exc_info=True)
        return False


def restore_snapshot_files(db, snapshot) -> bool:
    """Rebuild a dataset snapshot's directory if a publish removed it. Never raises."""
    try:
        metadata = snapshot.metadata_json or {}
        return _restore(db, Path(snapshot.artifact_path), {
            "dataset.csv": snapshot.artifact_sha256, "snapshot.json": metadata.get("snapshot_manifest_sha256")})
    except Exception:
        logger.warning("Snapshot files for %s could not be rebuilt", getattr(snapshot, "snapshot_id", "?"), exc_info=True)
        return False


def files_kept(db, model, snapshot) -> bool:
    """Whether everything this model needs after a publish is stored."""
    try:
        wanted = {model.manifest_sha256, *dict((model.training_metadata or {}).get("files") or {}).values(),
                  snapshot.artifact_sha256, (snapshot.metadata_json or {}).get("snapshot_manifest_sha256")}
        if not all(map(_is_digest, wanted)):
            return False
        return set(db.scalars(select(StockArtifactBlob.sha256).where(StockArtifactBlob.sha256.in_(wanted)))) == wanted
    except Exception:
        return False
