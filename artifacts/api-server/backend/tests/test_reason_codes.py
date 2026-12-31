"""Every wording a paper-cycle result can carry maps to one stable code."""
import pytest

from app.services import gate_cost as gc
from app.services.exploration_budget import SKIP_REASON
from app.services.reason_codes import OTHER, reason_code, stamp


@pytest.mark.parametrize("reason,code", [
    ("entry protection market_gate: SPY 650.0 is at or below its 20-day average", "market_gate"),
    ("VIX gate below: VIX 27.0 >= 25 blocks entry. Breakout above the channel", "vix_gate"),
    ("Regime gate range: trend_up market (ADX 31.2) blocks entry", "regime_gate"),
    ("BUY withheld: signal bar 2026-12-01 is not the previous session (the rule fills at the open after its signal bar).",
     "stale_signal_bar"),
    ("BUY withheld: price check failed, a daily close of 100.00 does not fit the live price, 50.00.", "price_check"),
    ("BUY withheld: outside the daily-bar entry window 09:35-15:45 ET (backtest fills at the next open).", "entry_window"),
    ("earnings on 2026-11-12 fall within the 10-session hold window", "earnings_blackout"),
    ("Fed decision at 14:00 ET today; no new BUYs until 15:00 ET", "announcement_blackout"),
    ("one position per symbol: rsi2_pullback already holds or is buying AAPL", "one_position_per_symbol"),
    ("sector group tech already has 3 open or pending positions (cap 3)", "sector_cap"),
    ("strategy already holds or is buying this symbol; no pyramiding on a persistent signal", "no_pyramiding"),
    ("an exit for this symbol is pending; no same-cycle re-entry", "exit_pending"),
    ("held outside today's symbol list; the symbol stays in the cycle for exits only", "held_outside_symbol_list"),
    # These five all read "other" before the codes existed.
    (SKIP_REASON, "exploration_budget"),
    ("exploration-lane admission lapsed; the symbol stays in the cycle for exits only", "exploration_lane"),
    ("2 entries in AAPL already ended this session for this strategy (limit 2)", "reentry_limit"),
    ("the broker rejected the last entry in AAPL at 10:15 ET; retry after 30 minutes", "reject_retry_wait"),
    ("risk-sized quantity 0.4 is below one whole share; broker-side bracket exits require whole shares", "whole_share"),
    ("Exploration lane slots are full", "exploration_limit"),
    ("shadow strategy: signal recorded, no capital", "shadow"),
    ("research-only strategy; no order path", "research_only"),
    ("signal is not actionable", "not_actionable"),
    ("Stock paper exposure is blocked until reconciled", "account_not_reconciled"),
    ("something nobody has classified", OTHER),
])
def test_wording_maps_to_its_code(reason, code):
    assert reason_code(reason, "skipped") == code
    assert gc.gate_for_reason(reason, "skipped") == code


def test_sent_failed_and_empty_results_have_no_code():
    assert reason_code("filled", "submitted") is None
    assert reason_code("ValueError: boom", "failed") is None
    assert reason_code(None) is None and reason_code("  ") is None


def test_stamp_sets_the_code_once_and_keeps_one_already_set():
    results = [{"status": "skipped", "reason": SKIP_REASON}, {"status": "submitted", "reason": "sent"},
               {"status": "blocked", "reason": "new wording", "reason_code": "position_limit"}]
    stamp(results)
    assert [item.get("reason_code") for item in results] == ["exploration_budget", None, "position_limit"]


def test_gate_scoring_reads_the_stored_code_before_the_wording():
    # A reworded message keeps its group once the code is on the row.
    assert gc.outcome_gate({"status": "skipped", "reason": "learning budget spent", "reason_code": "exploration_budget"}) \
        == "exploration_budget"
    assert gc.outcome_gate({"status": "skipped", "reason": "VIX gate below: VIX 27 blocks entry"}) == "vix_gate"
    assert gc.outcome_gate({"status": "submitted", "reason": "x", "reason_code": "vix_gate"}) is None
