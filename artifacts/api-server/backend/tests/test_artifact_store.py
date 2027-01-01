"""Stored copies of model and snapshot files: what is rebuilt, and what never is."""
import hashlib
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import StockArtifactBlob
from app.db.session import SessionLocal
from app.services import artifact_store
from app.services import stock_training_jobs as jobs


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _model(tmp_path, files):
    location = tmp_path / "models" / "run-1"
    location.mkdir(parents=True)
    for name, content in files.items():
        (location / name).write_bytes(content)
    digests = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    manifest = digests.pop("manifest.json")
    return SimpleNamespace(run_id="run-1", artifact_path=str(location), manifest_sha256=manifest,
                           training_metadata={"files": digests})


FILES = {"manifest.json": b"{}", "selected_model.joblib": b"model", "dataset.csv": b"a,b\n1,2\n"}


def test_a_missing_directory_is_rebuilt_and_an_existing_one_is_left_alone(db, tmp_path):
    model = _model(tmp_path, FILES)
    location = tmp_path / "models" / "run-1"
    assert artifact_store.keep_model_files(db, location, model.manifest_sha256, model.training_metadata) == 3
    db.flush()
    # Present on disk: nothing is rebuilt, even when a file is missing or altered.
    (location / "dataset.csv").write_bytes(b"tampered")
    assert artifact_store.restore_model_files(db, model) is False
    assert (location / "dataset.csv").read_bytes() == b"tampered"
    (location / "dataset.csv").unlink()
    (location / "selected_model.joblib").unlink()
    (location / "manifest.json").unlink()
    assert artifact_store.restore_model_files(db, model) is False and not list(location.iterdir())
    # Gone entirely, as after a publish: rebuilt byte for byte.
    location.rmdir()
    assert artifact_store.restore_model_files(db, model) is True
    assert {path.name: path.read_bytes() for path in location.iterdir()} == FILES
    assert artifact_store.restore_model_files(db, model) is False


def test_a_model_and_its_snapshot_share_their_dataset_file(tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    snapshot = tmp_path / "snapshots" / "s1"
    snapshot.mkdir(parents=True)
    (snapshot / "dataset.csv").write_bytes(FILES["dataset.csv"])
    (snapshot / "snapshot.json").write_bytes(b"[]")
    metadata = {"artifact_path": str(snapshot), "artifact_sha256": hashlib.sha256(FILES["dataset.csv"]).hexdigest(),
                "snapshot_manifest_sha256": hashlib.sha256(b"[]").hexdigest()}
    with Session(engine, autoflush=SessionLocal.kw["autoflush"]) as db:  # as in production: no flush before a query
        assert jobs._keep_trial_files(db, _model(tmp_path, FILES), metadata) is True
        assert db.query(StockArtifactBlob).count() == 4


def test_nothing_is_kept_or_rebuilt_from_an_incomplete_or_mismatched_set(db, tmp_path):
    model = _model(tmp_path, FILES)
    location = tmp_path / "models" / "run-1"
    wrong = dict(model.training_metadata["files"], **{"dataset.csv": "0" * 64})
    with pytest.raises(ValueError, match="does not match"):
        artifact_store.keep_model_files(db, location, model.manifest_sha256, {"files": wrong})
    db.rollback()
    artifact_store.keep_model_files(db, location, model.manifest_sha256, model.training_metadata)
    db.delete(db.get(StockArtifactBlob, model.training_metadata["files"]["dataset.csv"]))
    db.flush()
    for path in location.iterdir():
        path.unlink()
    location.rmdir()
    assert artifact_store.restore_model_files(db, model) is False and not location.exists()
    # A file name that would leave the directory is never written.
    model.training_metadata["files"] = {"../escape": model.manifest_sha256}
    assert artifact_store.restore_model_files(db, model) is False
    assert not (tmp_path / "models" / "escape").exists()


def test_a_failed_copy_is_logged_and_never_stops_the_caller(db, tmp_path, caplog):
    """Registration and binding call this best effort: a missing directory must not raise."""

    model = SimpleNamespace(run_id="run-9", artifact_path=str(tmp_path / "gone"), manifest_sha256="0" * 64,
                            training_metadata={"files": {}})
    with caplog.at_level("WARNING"):
        assert jobs._keep_trial_files(db, model, {}) is False
    assert "could not be kept" in caplog.text and db.query(StockArtifactBlob).count() == 0
