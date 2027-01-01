from datetime import datetime
from app.db.session import SessionLocal
from app.services.seed import seed_defaults
from app.services.stock_paper_ledger import initialize_stock_paper_account, reconcile_stock_paper_account
with SessionLocal() as db:
    seed_defaults(db); db.commit()
    print(initialize_stock_paper_account(db, activity_contract="alpaca-activities-v2")); db.commit()
    print(reconcile_stock_paper_account(db)); print(datetime.now())
from app.services.paper_venue_qualification import record_paper_venue_qualification, authorize_paper_venue_activation
from app.services.target_weight_book import set_exemption, engine_state, sleeve_rows
ok={"present":True,"matches_configured_binding":True,"complete":True,"precise_utc":True,"orders_complete":True,"activities_complete":True,"captured":True,"activities_preserved":True,"no_duplicates":True}
ev={k:dict(ok) for k in("account_identity","orders","executions","commissions","cash_activities","timestamps","pagination","delayed_events","restart_replay","credential_replay")}|{"report_period":{"start":"2026-12-01","end":"2026-12-31"},"provider_contract":{"name":"soak"}}
with SessionLocal() as db:
    q=record_paper_venue_qualification(db,provider="alpaca_paper",account_id="11111111-soak",evidence=ev,reviewer="soak-reviewer"); db.commit(); print(q.status,q.report["blockers"])
    authorize_paper_venue_activation(db,qualification_id=q.id,provider="alpaca_paper",authorizer="soak-authorizer",reason="local soak"); db.commit()
    print(set_exemption(db,active=True,reason="soak",actor="soak-authorizer")); db.commit()
    print("sleeves",[(r.id,r.current_status) for r in sleeve_rows(db)],engine_state(db))
    print(reconcile_stock_paper_account(db)["paper_execution"])
from app.services.stock_recovery import record_stock_monitor_heartbeat, record_stock_watchdog_heartbeat
with SessionLocal() as db:  # the live database always has these from the previous start
    record_stock_monitor_heartbeat(db); record_stock_watchdog_heartbeat(db, status="clear"); db.commit()
