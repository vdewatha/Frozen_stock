import importlib.util
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "write_build_info.py"
spec = importlib.util.spec_from_file_location("write_build_info", SCRIPT)
write_build_info = importlib.util.module_from_spec(spec)
spec.loader.exec_module(write_build_info)

NOW = datetime(2026, 12, 21, 21, 30, tzinfo=timezone.utc)


def _git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root, check=True, capture_output=True)


def _commit(root, name):
    (root / name).write_text(name)
    _git(root, "add", name)
    _git(root, "commit", "-m", name)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def test_release_id_names_the_commit_shared_with_main_not_the_publish_commit(tmp_path):
    _git(tmp_path, "init", "-q")
    merged = _commit(tmp_path, "merged")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", merged)
    published = _commit(tmp_path, "published-your-app")
    info = write_build_info.build_info(str(tmp_path), NOW)
    assert info["commit"] == merged and info["head"] == published
    assert info["build_id"] == f"{merged[:7]}-20261221T2130Z"


def test_release_id_still_changes_with_every_build_without_git(tmp_path):
    info = write_build_info.build_info(str(tmp_path), NOW)
    assert info["commit"] is None
    assert info["build_id"] == "nocommit-20261221T2130Z"


def test_script_writes_the_file_and_never_fails_the_build(tmp_path):
    target = tmp_path / "dist" / "build-info.json"
    assert write_build_info.main(["write_build_info.py", str(target)]) == 0
    assert json.loads(target.read_text())["build_id"]
    assert write_build_info.main(["write_build_info.py", str(tmp_path / "dist")]) == 0
