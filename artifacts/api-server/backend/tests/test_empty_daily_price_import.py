"""A daily price import that brought nothing back is not a finished run."""
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import Asset, Notification
from app.services import market_data
from app.services.notifications import create_notification
from app.tasks import catchup, jobs

FETCHERS = ("fetch_yfinance_prices", "fetch_yahoo_chart_prices", "fetch_alpaca_sip_daily_prices",
            "fetch_alpaca_iex_daily_prices")


@pytest.mark.parametrize("arrived,status,alert", [(0, "failed", "open"), (1, "complete", "resolved")])
def test_the_run_fails_when_no_provider_answered(tmp_path, arrived, status, alert):
    engine = create_engine("sqlite:///" + str(tmp_path / "import.sqlite"))
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Asset(symbol="AAA", name="A", is_active=True), Asset(symbol="BBB", name="B", is_active=True)])
        create_notification(db, category="scheduled_job", severity="critical", source="daily_market_data_import",
                            title="earlier failure", message="x")
        db.commit()
    learning = MagicMock()
    imported = iter([True] * arrived + [False] * 100)
    results = {"side_effect": lambda _db, symbol, _period: {"symbol": symbol, "trusted": next(imported)}} if arrived \
        else {"wraps": market_data.import_market_prices}
    with patch.object(jobs, "SessionLocal", lambda: Session(engine)), \
         patch.object(jobs, "_acquire_job_lock", return_value=None), \
         patch.multiple(market_data, **{name: (lambda *_a, **_k: pd.DataFrame()) for name in FETCHERS}), \
         patch.object(jobs, "import_market_prices", **results), \
         patch.object(jobs, "ingest_corporate_actions", return_value={}), \
         patch.object(jobs, "refresh_decision_journal_outcomes", return_value={}), \
         patch.object(jobs, "run_memory_replay_gate_monitor", return_value={}), \
         patch.object(jobs, "refresh_agent_research_evaluations", return_value=0), \
         patch.object(jobs.strategy_learning_batch_job, "apply_async", learning):
        result = jobs.daily_market_data_import.run()
    assert result["status"] == status and result["trusted_assets"] == arrived
    assert learning.called is bool(arrived)
    assert (status in catchup.NOT_A_RUN_STATUSES) is (not arrived)  # so the next start repeats a failed one
    with Session(engine) as db:
        assert db.query(Notification).filter_by(source="daily_market_data_import").one().status == alert
    engine.dispose()
