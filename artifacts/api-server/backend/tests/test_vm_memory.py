from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import Notification, NotificationDelivery
from app.services import stock_monitoring, vm_memory
from app.services.notifications import trading_blocking_critical_filter

GIB = 1024 ** 3
NOW = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


def _meminfo(available_gib: float) -> str:
    return f"MemTotal:        {8 * 1024 * 1024} kB\nMemFree: 1 kB\nMemAvailable:    {int(available_gib * 1024 * 1024)} kB\n"


def _reading(used_fraction: float) -> dict:
    return vm_memory.parse_meminfo(_meminfo(8 * (1 - used_fraction)))


def test_meminfo_is_read_as_total_minus_available(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text(_meminfo(2))
    assert vm_memory.read_memory(str(path)) == {
        "total_bytes": 8 * GIB, "available_bytes": 2 * GIB, "used_bytes": 6 * GIB, "used_fraction": 0.75}
    assert vm_memory.read_memory(str(tmp_path / "absent")) is None
    assert vm_memory.parse_meminfo("MemTotal: 10 kB\n") is None


def test_check_warns_from_70_percent_and_can_never_pause():
    assert vm_memory.memory_check(None) is None
    assert vm_memory.memory_check(_reading(0.5))["status"] == "clear"
    high = vm_memory.memory_check(_reading(0.75))
    assert high["status"] == "warning" and "75%" in high["message"]
    assert high["action_scope"] == "none"


def test_one_warning_stays_open_and_tracks_the_peak():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            assert vm_memory.record_memory_warning(db, _reading(0.5), NOW) is None
            first = vm_memory.record_memory_warning(db, _reading(0.75), NOW)
            db.commit()
            assert first.severity == "warning" and first.title == "VM memory use reached 75%"
            vm_memory.record_memory_warning(db, _reading(0.875), NOW)
            vm_memory.record_memory_warning(db, _reading(0.75), NOW)
            db.commit()
            rows = db.query(Notification).all()
            assert len(rows) == 1
            assert rows[0].payload["observations"] == 3
            assert rows[0].payload["peak"]["used_fraction"] == 0.875
            assert rows[0].payload["latest"]["used_fraction"] == 0.75
            # A warning never blocks order admission, and is delivered once.
            assert db.query(Notification).filter(trading_blocking_critical_filter()).count() == 0
            assert db.query(NotificationDelivery).count() <= 1
            # Resolving it re-arms the warning.
            rows[0].status = "resolved"
            db.commit()
            vm_memory.record_memory_warning(db, _reading(0.75), NOW)
            db.commit()
            assert db.query(Notification).count() == 2
    finally:
        engine.dispose()


def test_high_memory_is_reported_by_monitoring_without_pausing(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text(_meminfo(1))
    clear = {"category": "x", "metric": "x", "status": "clear", "message": "clear", "value": {}, "threshold": {}, "details": {}}
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db, \
             patch.object(vm_memory, "MEMINFO_PATH", str(path)), \
             patch.object(stock_monitoring, "_distribution_drift", return_value=[]), \
             patch.object(stock_monitoring, "_performance_drift", return_value={**clear, "key": "model.performance", "action_scope": "model"}), \
             patch.object(stock_monitoring, "_freshness_and_provenance", return_value={**clear, "key": "data.freshness_provenance", "action_scope": "safety"}), \
             patch.object(stock_monitoring, "_execution_divergence", return_value={**clear, "key": "execution.divergence", "action_scope": "safety"}), \
             patch.object(stock_monitoring, "_stock_risk_metrics", return_value=[]), \
             patch.object(stock_monitoring, "_broker_reconciliation_health", return_value=[]), \
             patch.object(stock_monitoring, "_worker_scheduler_health", return_value=[]), \
             patch.object(stock_monitoring, "_pause_stock_path") as pause:
            stock_monitoring.run_stock_monitoring(db)
            result = stock_monitoring.run_stock_monitoring(db)   # persistent now: still no pause
            check = next(row for row in result["checks"] if row["key"] == "resources.memory")
            assert check["status"] == "warning" and check["value"]["used_fraction"] == 0.875
            assert result["actions"] == []
            from app.services.stock_recovery import _fresh_monitoring_is_clear
            assert _fresh_monitoring_is_clear(db, datetime.now(timezone.utc))[0]
            pause.assert_not_called()
            alert = db.query(Notification).filter_by(category="resources").one()
            assert alert.payload["observations"] == 2
    finally:
        engine.dispose()
