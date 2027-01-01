"""Mistakes the forward experiments' own tests did not notice: what an existing row may differ in, and shared rows."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.models import AuditLog, Strategy
from app.services import forward_experiments as fx
from app.services.audit import write_audit_log
from tests.test_forward_experiments import NOW, _registered_rows, _spec
from tests.test_loss_feedback_loop import db  # noqa: F401  (fixture)


def _existing(db, number, **changes):  # noqa: F811
    """The candidate's own row as it was frozen, apart from ``changes`` (a value of None removes the key)."""
    candidate = _spec()["candidates"][number - 1]
    parameters = {**fx.rule_parameters(candidate), **changes}
    row = Strategy(name=f"c{number}", strategy_type=fx.candidate_slug(candidate), is_active=True,
                   current_status="paper_trading_candidate",
                   parameters={key: value for key, value in parameters.items() if value is not None})
    return row, candidate


@pytest.mark.parametrize(("number", "changes", "reason"), [
    (2, {}, None),
    (2, {"stop_loss_pct": 0.05}, "stop_loss_pct differs from the frozen exit plan"),
    (2, {"stop_loss_pct": None}, "stop_loss_pct differs from the frozen exit plan"),
    (2, {"max_holding_sessions": 9}, "max_holding_sessions differs from the frozen exit plan"),
    (2, {"symbol_scope": ["SPY"]}, "symbol scope differs from the frozen universe"),
    # A filter the frozen candidate does not have changes which trades it takes.
    (2, {"vix_gate": "below"}, "row carries a VIX gate the frozen candidate does not"),
    (2, {"market_gate_sma": 50}, "row carries a market gate the frozen candidate does not"),
    (2, {"market_gate_sma": 1}, "row carries a market gate the frozen candidate does not"),
    (2, {"market_gate_sma": 0}, None),
])
def test_an_existing_row_is_only_bound_when_it_is_the_frozen_candidate(db, number, changes, reason):  # noqa: F811
    row, candidate = _existing(db, number, **changes)
    assert candidate["gate"] not in ("vix_above_20", "spy_sma50")
    assert fx.row_mismatch(row, candidate, require_gate=True) == reason


def test_a_gated_candidates_row_must_carry_exactly_its_gate(db):  # noqa: F811
    gated = {c["gate"]: c["candidate"] for c in _spec()["candidates"][:5]}
    for gate, parameters in fx.GATE_PARAMETERS.items():
        if gate not in gated or not parameters:
            continue
        row, candidate = _existing(db, gated[gate])
        assert fx.row_mismatch(row, candidate, require_gate=True) is None
        for key, value in parameters.items():
            other = "below" if isinstance(value, str) else value + 5
            row, candidate = _existing(db, gated[gate], **{key: other})
            assert fx.row_mismatch(row, candidate, require_gate=True) == f"{key} differs from the frozen gate"


def _second_candidate_on(db, strategy_id):  # noqa: F811
    """Register another candidate on a row that already has one."""
    first = next(r for r in fx.registrations(db) if r["strategy_id"] == strategy_id)
    payload = {key: value for key, value in first.items() if key != "audit_id"}
    payload |= {"candidate": 7, "sweep_id": "another:none"}
    write_audit_log(db, event_type=fx.EVENT, entity_type="strategy", entity_id=strategy_id, action=fx.ACTION_REGISTER,
                    status="registered", message="a second candidate", payload=payload)
    db.flush()


def test_a_row_with_an_experiment_still_open_is_neither_marked_closed_nor_retired(db):  # noqa: F811
    row = _registered_rows(db)["rule_c8e129d06c"]
    _second_candidate_on(db, row.id)
    fx.close_candidate_by_number(db, 1, reason="closing only the first of the two",
                                 now=datetime(2027, 3, 1, tzinfo=UTC))
    assert "closed_at" not in row.parameters["forward_experiment"]
    assert fx.settle_closures(db, now=NOW)["retired"] == []
    assert row.current_status == "paper_trading_candidate" and fx.is_registered_row(row.parameters)

    fx.close_candidate_by_number(db, 7, reason="closing the second one as well",
                                 now=datetime(2027, 4, 1, tzinfo=UTC))
    assert row.parameters["forward_experiment"]["closed_at"] == "2027-04-01T00:00:00+00:00"  # the later of the two
    assert fx.settle_closures(db, now=NOW)["retired"] == ["rule_c8e129d06c"]
    assert row.current_status == "retired"
    retired = db.scalars(select(AuditLog).where(AuditLog.action == fx.RETIRE_ACTION)).all()
    assert len(retired) == 1  # once, though two closures name the row
