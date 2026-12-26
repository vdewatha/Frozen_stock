"""When can each lane train next?  The production forecast walk, on the dates and reservations in its own test.

``tests/test_training_forecast.py`` holds the two reservations production had on 2026-12-24.  Three rules are
compared, with the qualified lane alone and with a research run going first whenever one fits (what happens
when the paper ledger is not eligible on that day).  Writes results/calendar.json.
"""
import json
import sys

import core

sys.path.insert(0, str(core.ROOT / "artifacts/api-server/backend/tests"))
from test_training_forecast import DECISIONS, HELD, RAW  # noqa: E402

from app.services import training_forecast as tf  # noqa: E402


def runs(rule, shared, wanted=4):
    """rule(size) -> position of the first holdout date."""
    raw, decisions, reservations, found, research_runs = list(RAW), list(DECISIONS), list(HELD), [], []
    production = tf.holdout_boundary
    try:
        for _ in range(tf.MAX_SESSIONS_AHEAD):
            for research in ((True, False) if shared else (False,)):
                tf.holdout_boundary = production if research else (lambda size, research_only: rule(size))
                window = tf._holdout(raw, decisions, research)
                if window and not tf._blocking(window, reservations):
                    reservations.append({"id": None, "_start": window[0], "_end": window[1]})
                    (research_runs if research else found).append(
                        {"run": tf._next_session(raw[-1]).isoformat(), "holdout_sessions": window[2]})
            if len(found) >= wanted:
                break
            raw.append(tf._next_session(raw[-1]))
            decisions.append(raw[-7])
    finally:
        tf.holdout_boundary = production
    return {"qualified": found, "research_runs": len(research_runs), "first_research": research_runs[:2]}


if __name__ == "__main__":
    out = {"reservations": [[str(row["_start"].date()), str(row["_end"].date())] for row in HELD],
           "usable_dates": len(DECISIONS), "last_session": str(RAW[-1]), "horizon_sessions": tf.MAX_SESSIONS_AHEAD}
    for name, rule in {"last 20% (today)": lambda n: int(n * .8), "fixed 126": lambda n: n - 126, "fixed 60": lambda n: n - 60}.items():
        for shared in (False, True):
            key = f"{name} / {'research shares the lane' if shared else 'qualified runs only'}"
            out[key] = runs(rule, shared)
            print(key, out[key], flush=True)
    json.dump(out, open("results/calendar.json", "w"), indent=1)
