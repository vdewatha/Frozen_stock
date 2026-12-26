"""Print the design document's tables from the result files.  python make_tables.py"""
import json


def read(name):
    return json.load(open(f"results/{name}.json"))["settings"]


S4, S45, H4, H45 = read("synthetic-4"), read("synthetic-45"), read("history-4"), read("history-45")


def cell(report, setting, policy, field):
    p, low, high = report[setting]["policies"][policy][field]
    return f"{100 * p:.1f}% ({100 * low:.1f}–{100 * high:.1f})"


ROWS = [
    ("Expanding window, last 20% held out (today's rule)", "current_budget"), ("Rolling three-year window, last 20% held out", "rolling_budget"),
    ("Fixed holdout, 126 sessions", "fixed126_budget"), ("Fixed holdout, 60 sessions", "fixed60_budget"),
    ("Purged walk-forward only", "walk_forward_only"), ("Prospective shadow of frozen models", "shadow_budget"),
    ("Prequential: one recipe, refitted weekly", "prequential"), ("Champion/challenger on recipe records", "challenger"),
    ("Online learning from finished outcomes", "online")]
print("| Approach | New models in 6 years | False promotion, no edge | ...with streaks | ...on real returns | Strong edge found | ...weak edge found | Sessions to find a strong edge (median) |")
print("|---|---|---|---|---|---|---|---|")
for label, p in ROWS:
    row = S4["no_edge/4"]["policies"][p]
    models = {"prequential": 302, "online": 302, "challenger": "302 per recipe"}.get(p, round(row["decisions"]))
    print(f"| {label} | {models} | {cell(S4, 'no_edge/4', p, 'any_wrong')} | {cell(S4, 'no_edge_correlated/4', p, 'any_wrong')} | "
          f"{cell(H4, 'no_edge/4', p, 'any_wrong')} | {cell(S4, 'edge_100/4', p, 'any_right')} | {cell(S4, 'edge_30/4', p, 'any_right')} | "
          f"{S4['edge_100/4']['policies'][p]['median_sessions_to_first']} |")

print("\n| Test used on the holdout | " + " | ".join(("20% (3 looks)", "126 sessions (11 looks)", "60 sessions (23 looks)")) + " |\n|---|---|---|---|")
for label, kind in (("Any positive result passes", "point"), ("5% test each time", "test"), ("One 5% budget for all looks", "budget")):
    print(f"| {label} | " + " | ".join(cell(S4, "no_edge/4", f"{h}_{kind}", "any_wrong") for h in ("current", "fixed126", "fixed60")) + " |")

print("\n| Method | Decaying edge | | Regime change | |\n|---|---|---|---|---|\n| | promoted / later worthless | bps served | promoted / later worthless | bps served |")
for label, p in ROWS:
    a, b = (S4[s]["policies"][p] for s in ("decay_100/4", "regime_100/4"))
    print(f"| {label} | " + " | ".join(f"{100 * q['any_promotion'][0]:.0f}% / {100 * q['any_wrong'][0]:.0f}% | {q['served_bps'][0]:.1f} ± {1.96 * q['served_bps'][1]:.1f}" for q in (a, b)) + " |")

print("\n| Learner | Refit | Stable, strong | Stable, weak | Decaying | Regime change |\n|---|---|---|---|---|---|")
for learner in ("expanding", "rolling_756", "online"):
    for when in ("weekly", "every_126_sessions", "every_15_months"):
        values = [S4[s]["cadence"][f"{learner}/{when}"] for s in ("edge_100/4", "edge_30/4", "decay_100/4", "regime_100/4")]
        print(f"| {learner} | {when} | " + " | ".join(f"{m:.1f} ± {1.96 * e:.1f}" for m, e in values) + " |")

print("\n| Setting | Today's holdout, budgeted | Fixed 126, budgeted | Recipe record |\n|---|---|---|---|")
for label, report, s, f in (("4 stocks, 30 bps per-stock skill, synthetic", S4, "edge_30/4", "any_right"), ("45 stocks, same skill, synthetic", S45, "edge_30/45", "any_right"),
                            ("4 stocks, same skill, real returns", H4, "edge_30/4", "any_right"), ("45 stocks, same skill, real returns", H45, "edge_30/45", "any_right"),
                            ("45 stocks, a third of the skill, synthetic", S45, "edge_10/45", "any_right"), ("45 stocks, a third of the skill, real returns", H45, "edge_10/45", "any_right"),
                            ("45 stocks, no edge, streaks, synthetic", S45, "no_edge_correlated/45", "any_wrong"), ("45 stocks, no edge, real returns", H45, "no_edge/45", "any_wrong")):
    print(f"| {label} | " + " | ".join(cell(report, s, p, f) for p in ("current_budget", "fixed126_budget", "prequential")) + " |")

print("\n| Lanes | Pass rate per run, no edge | with streaks | real returns |\n|---|---|---|---|")
for label, p in (("Recipe chosen on dates inside the qualified holdout", "lanes_overlap"), ("Recipe chosen only on earlier dates", "lanes_firewall")):
    print(f"| {label} | " + " | ".join(f"{100 * r[s]['policies'][p]['pass_rate_per_decision']:.1f}%" for r, s in ((S4, "no_edge/4"), (S4, "no_edge_correlated/4"), (H4, "no_edge/4"))) + " |")
print("\n| Recipe records | no edge | with streaks |\n|---|---|---|")
for label, p in (("Firewall and shared budget", "challenger"), ("Shared budget only", "challenger_no_firewall"), ("Firewall only", "challenger_no_budget"), ("Neither", "challenger_neither"), ("Firewall and budget, one-sided test", "challenger_one_sided")):
    print(f"| {label} | {cell(S4, 'no_edge/4', p, 'any_wrong')} | {cell(S4, 'no_edge_correlated/4', p, 'any_wrong')} |")
