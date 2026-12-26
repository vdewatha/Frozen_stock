"""Simulated decisions against the ones the paper account recorded.

One unit is a BUY signal: a session, a strategy and a symbol. On each side it
was entered (an order that filled), withheld (with the gates that refused it, or
``order_unfilled``) or absent. Every
difference gets exactly one class, the first that applies, so the counts add
up. Classes marked "possible" name a known difference that fits; they are not
proof of the cause.

Only decision columns of the recorded files are read, never their returns.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterable, Mapping

import pandas as pd

RECORDED_COLUMNS = ("symbol", "strategy", "session", "gate", "reason", "mode", "observed_at")
# Refusals that end by themselves within the session; they are the outcome
# only when nothing else happened to the signal.
PASSING_GATES = {"time_of_day", "exit_pending", "reject_retry_wait", "exit_cooldown"}
PORTFOLIO_GATES = {"no_pyramiding", "one_position_per_symbol", "sector_cap", "exploration_budget", "exploration_limit",
                   "exploration_date_cap", "stop_cooldown", "stoploss_guard", "position_limit", "exit_cooldown",
                   "exit_pending", "strategy_drawdown", "low_profit", "reentry_limit"}

CLASSES = {
    "same_outcome": "Same signal, same outcome, a shared gate where it was withheld.",
    "same_outcome_other_gate": "Withheld on both sides, but by different gates.",
    "not_simulated": "The strategy or symbol was not part of the simulated run.",
    "launch_outage": "Paper was stopped by its launch checks; the simulated run had no such outage.",
    "earnings_calendar": "Paper knew of an upcoming earnings date. No past calendar exists to replay.",
    "assumed_execution": "The simulated order was sent but rejected or never filled, under the execution assumptions.",
    "code_changed": "The rule for this refusal was changed on the paper app during the window.",
    "portfolio_state": "Holdings, cooldowns, caps or budget differed because the two accounts had different pasts.",
    "timing": "One side saw the signal only in a passing refusal, such as the first 15 minutes.",
    "gate_input": "A market or event gate read a different value on the two sides.",
    "recording_began_later": "Paper did not yet record this kind of refusal, so its absence says nothing.",
    "symbol_silent_on_paper": "The simulation signalled; paper recorded nothing for the symbol from any strategy that "
                              "day. Possible cause: a missing minute of price data, which silences a whole symbol.",
    "signal_only_simulated": "The simulation signalled; paper recorded the symbol that day but not this strategy. "
                             "Possible causes: a daily price that differed or arrived late, a missing minute, or a "
                             "paper order that never filled, which leaves no row in the recorded files.",
    "signal_only_paper": "Paper signalled and the simulation did not. Possible cause: a revised or different price.",
}
MATCHES = ("same_outcome", "same_outcome_other_gate")


@dataclass
class Outcome:
    entered: bool = False
    gates: set[str] = field(default_factory=set)

    @property
    def lasting(self) -> set[str]:
        return self.gates - PASSING_GATES or self.gates

    @property
    def label(self) -> str:
        return "entered" if self.entered else "withheld: " + ", ".join(sorted(self.lasting))


Key = tuple[str, str, str]


def recorded_outcomes(folder: Path, start: date, end: date) -> dict[Key, Outcome]:
    """BUY signals of the paper account from the rebuilt CSVs (decision columns only)."""
    withheld = pd.read_csv(folder / "withheld.csv.gz", usecols=list(RECORDED_COLUMNS), dtype=str)
    out: dict[Key, Outcome] = {}
    for row in withheld.itertuples():
        if start.isoformat() <= row.session <= end.isoformat():
            out.setdefault((row.session, row.strategy, row.symbol), Outcome()).gates.add(row.gate)
    trades = pd.read_csv(folder / "trades.csv", usecols=["symbol", "strategy", "opened", "book"], dtype=str)
    for row in trades[(trades.book == "active") & trades.strategy.notna()].itertuples():
        session = row.opened[:10]
        if start.isoformat() <= session <= end.isoformat():
            out.setdefault((session, row.strategy, row.symbol), Outcome()).entered = True
    return out


def simulated_outcomes(decisions: Iterable[Mapping], unfilled: Iterable[tuple[str, str]] = ()) -> dict[Key, Outcome]:
    """BUY signals of a run. ``unfilled``: (symbol, submission time) of orders that never traded."""
    unfilled = set(unfilled)
    out: dict[Key, Outcome] = {}
    for row in decisions:
        if not (row.get("signal_action") == "BUY" or row.get("gated_action") == "BUY"):
            continue
        outcome = out.setdefault((row["session"], row["strategy"], row["symbol"]), Outcome())
        if row["status"] == "submitted" and row.get("order_status") == "rejected":
            outcome.gates.add("broker_rejected")
        elif row["status"] == "submitted" and (row["symbol"], row["at"]) in unfilled:
            outcome.gates.add("order_unfilled")
        elif row["status"] == "submitted":
            outcome.entered = True
        else:
            outcome.gates.add(row.get("reason_code") or row["status"])
    return out


def classify(recorded: Outcome | None, simulated: Outcome | None, *, in_scope: bool,
             changed: Mapping[str, date], session: str, recording: Mapping[str, date] = {},
             symbol_recorded: bool = True) -> str:
    if not in_scope:
        return "not_simulated"
    if recorded is None:
        if simulated.lasting and not simulated.entered and all(
                gate in recording and session < recording[gate].isoformat() for gate in simulated.lasting):
            return "recording_began_later"
        return "signal_only_simulated" if symbol_recorded else "symbol_silent_on_paper"
    if simulated is None:
        return "signal_only_paper"
    if recorded.entered and simulated.entered:
        return "same_outcome"
    paper, ours = recorded.lasting, simulated.lasting
    if not recorded.entered and not simulated.entered and paper & ours:
        return "same_outcome"
    if "launch_admission" in recorded.gates and not recorded.entered:
        return "launch_outage"
    if not recorded.entered and not simulated.entered:
        return "same_outcome_other_gate"
    # Exactly one side entered.
    refused = paper if simulated.entered else ours
    if "earnings_blackout" in refused:
        return "earnings_calendar"
    if simulated.gates & {"broker_rejected", "order_unfilled"} and not simulated.entered:
        return "assumed_execution"
    if any(gate in changed and session < changed[gate].isoformat() for gate in refused):
        return "code_changed"
    if refused <= PASSING_GATES - {"exit_cooldown", "exit_pending"}:
        return "timing"
    if refused & PORTFOLIO_GATES:
        return "portfolio_state"
    return "gate_input"


# The learning budget was allotted before the gates, and was a fifth of today's
# number of lots, until 7 December. The lot was halved with a weekly cap on the 10th.
CHANGED_GATES = {"exploration_budget": date(2026, 12, 11)}
# First session whose refusals of each kind were written down: shadow signals
# from the publish of 11 November, a rule's own VIX gate from that of 8 December.
RECORDING_STARTS = {"shadow": date(2026, 11, 12), "vix_gate": date(2026, 12, 9)}


def compare(recorded: Mapping[Key, Outcome], simulated: Mapping[Key, Outcome], *, symbols: Iterable[str],
            strategies: Iterable[str], changed: Mapping[str, date] = CHANGED_GATES,
            recording: Mapping[str, date] = RECORDING_STARTS) -> dict:
    """Every signal of either side with its class, and the rates."""
    symbols, strategies = set(symbols), set(strategies)
    seen = {(session, symbol) for session, _strategy, symbol in recorded}
    rows = []
    for key in sorted(set(recorded) | set(simulated)):
        session, strategy, symbol = key
        paper, ours = recorded.get(key), simulated.get(key)
        rows.append({
            "session": session, "strategy": strategy, "symbol": symbol,
            "paper": paper.label if paper else "absent", "simulated": ours.label if ours else "absent",
            "class": classify(paper, ours, in_scope=symbol in symbols and strategy in strategies, changed=changed,
                              session=session, recording=recording, symbol_recorded=(session, symbol) in seen),
            "can_trade": strategy.startswith("rule_"),
        })
    return {"rows": rows, "all": rates(rows), "tradable": rates([row for row in rows if row["can_trade"]]),
            "recorded_only_strategies": sorted({key[1] for key in recorded} - strategies)}


def rates(rows: list[dict]) -> dict:
    """Agreement among signals in scope. The three rates answer different questions."""
    scope = [row for row in rows if row["class"] != "not_simulated"]
    both = [row for row in scope if "absent" not in (row["paper"], row["simulated"])]
    outcome = [row for row in both if (row["paper"] == "entered") == (row["simulated"] == "entered")]
    entered = [row for row in scope if "entered" in (row["paper"], row["simulated"])]
    share = lambda part, whole: round(100 * part / whole, 1) if whole else None  # noqa: E731
    return {
        "signals": len(scope), "out_of_scope": len(rows) - len(scope),
        "paper_signals": sum(row["paper"] != "absent" for row in scope),
        "simulated_signals": sum(row["simulated"] != "absent" for row in scope), "signals_on_both": len(both),
        # Of all signals either side had, how many did both have?
        "signal_match_pct": share(len(both), len(scope)),
        "paper_signals_reproduced_pct": share(len(both), sum(row["paper"] != "absent" for row in scope)),
        # Of the shared ones, how many ended the same way (entered or not)?
        "outcome_match_pct": share(len(outcome), len(both)),
        # Of all signals, how many match in signal, outcome and gate?
        "full_match_pct": share(sum(row["class"] == "same_outcome" for row in scope), len(scope)),
        "entries_paper": sum(row["paper"] == "entered" for row in scope),
        "entries_simulated": sum(row["simulated"] == "entered" for row in scope),
        "entries_both": sum(row["paper"] == row["simulated"] == "entered" for row in entered),
        "classes": dict(Counter(row["class"] for row in rows).most_common()),
    }
