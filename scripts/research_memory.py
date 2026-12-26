#!/usr/bin/env python3
"""Look up what this project already tried, before proposing it again.

Needs only Python 3.9 or later: no app, database, network or packages.

    python3 scripts/research_memory.py check "momentum on sector ETFs"

Commands
    check "idea"          prior attempts, verdicts, search count, closed families, what would justify another look
    show ID               one record with every cited source
    list                  records, filtered by --family --status --universe --symbol --state --text
    counts                how many configurations were searched, per family and in total
    data [SYMBOL]         which periods were used, unknown or untouched (--from --to --detail); no symbol: every group
    holdouts              recorded holdouts and their state (metadata only)
    duplicates            experiments that look the same, and why (--id, --variants, --reruns, --trials)
    trials ["idea"]       the individually recorded sweep trials (--family --universe --gate --id)
    abandoned             strategies and ideas that were dropped, paused or never adopted, and why
    uncertain             what the studies themselves say is still unresolved
    gaps                  what the records do not say, and written-up work nobody registered
    new ID                write a template to fill in (a hypothesis before its test, or --status failed ...)
    add FILE              check a filled-in record and store it (--dry-run to check only)
    validate              check every record, quote and count (--base REF: nothing recorded was changed or removed)

Add --json to any reading command for machine-readable output.
The rules are in artifacts/api-server/backend/docs/research-memory.md.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import textwrap
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "artifacts" / "api-server" / "backend"
sys.path.insert(0, str(BACKEND))
sys.dont_write_bytecode = True

from app.services import research_memory as memory  # noqa: E402

WIDTH = 110


def say(text: str = "", indent: int = 0) -> None:
    pad = " " * indent
    print(textwrap.fill(text, WIDTH, initial_indent=pad, subsequent_indent=pad + "  ", break_long_words=False,
                        break_on_hyphens=False) if text else "")


def span(low: int, high: int) -> str:
    return f"{low:,}" if low == high else f"{low:,} to {high:,}"


def amount(counted: dict) -> str:
    text = span(counted["at_least"], counted["at_most"])
    missing = len(counted["size_not_recorded"])
    return text + (f", plus {missing} search{'es' if missing != 1 else ''} of unrecorded size" if missing else "")


def pull(entry: dict) -> str:
    sources = entry.get("sources") or {}
    names = list(sources.get("reports") or [])
    if sources.get("pr"):
        names.append(f"pull request {sources['pr']}")
    return ", ".join(names) or "none"


def data_line(use: dict) -> str:
    symbols = use.get("symbols")
    who = use.get("universe") or (", ".join(symbols) if symbols else "symbols not recorded")
    if symbols and use.get("universe") and len(symbols) <= 6 and set(symbols) != {use["universe"]}:
        who += f" ({', '.join(symbols)})"
    return (f"{who}, {str(use['kind']).replace('_', ' ')}, {use.get('start') or 'start not recorded'} to "
            f"{use.get('end') or 'end not recorded'}")


def brief(entry: dict, indent: int = 2) -> None:
    research = entry.get("research") or {}
    flag = "" if entry.get("counts_toward_closure", True) else " [backfilled]" if entry.get("origin") == "backfill" else ""
    say(f"{entry['status'].upper()}  {entry['title']}  ({entry['id']}, {entry.get('decided_on') or 'date not recorded'})"
        f"{flag}", indent)
    say(f"Result: {entry['result']}", indent + 4)
    if entry["why"] != memory.NOT_RECORDED:
        say(f"Why: {entry['why']}", indent + 4)
    sizes = [f"{s['configurations']:,}" if s.get("configurations") else "size not recorded"
             for s in research.get("searches") or []]
    if sizes:
        say(f"Configurations searched: {' + '.join(sizes)}", indent + 4)
    for use in (research.get("data_used") or [])[:2]:
        say(f"Data: {data_line(use)}", indent + 4)
    say(f"Another look needs: {entry['revisit_if']}", indent + 4)
    say(f"Source: {pull(entry)}", indent + 4)


def trials_or_none():
    try:
        return memory.load_trials()
    except memory.RecordError as exc:
        print(f"warning: {exc}", file=sys.stderr)
        return []


def trial_lines(summary: dict, indent: int = 2) -> None:
    say(f"{summary['trials']:,} individually recorded sweep trials match ({summary['with_trades']:,} with trades): "
        f"{', '.join(summary['families'])} on {', '.join(summary['universes'])}.", indent)
    for cost, row in summary["costs"].items():
        say(f"At {cost} bps a side: median {row['median_net_bps']:+} bps a trade, {row['positive']:,} of {row['of']:,} "
            f"positive, {row['beat_holding_t2']} beat holding the same symbol at t 2 or more with 100+ trades.", indent + 2)
    say(f"Source: {', '.join(summary['sources'])}", indent + 2)


def clean(entry: dict) -> dict:
    return {key: value for key, value in entry.items() if not key.startswith("_")}


def cmd_check(args, register, reference) -> int:
    found = memory.lookup(args.idea, register, trials=trials_or_none(), limit=args.limit)
    if args.json:
        print(json.dumps(found, indent=1, ensure_ascii=False))
        return 0
    say(f"Question: {args.idea}")
    if found["ideas"] or found["data_groups"]:
        say(f"Read as: {', '.join(found['ideas'] + found['data_groups'])}")
    print()
    if not found["found"]:
        say("NO RECORD FOUND. That means nothing matching is recorded here, not that it was never tried. Try other "
            "words, or `list --text`.")
        if found["trials"] and found["trials"]["trials"]:
            trial_lines(found["trials"])
        return 0
    verdicts = ", ".join(f"{count} {status}" for status, count in found["verdicts"].items() if count)
    say(f"TRIED BEFORE: {found['direct_total']} direct and {found['related_total']} related record(s): {verdicts}.")
    if found["closed_families"]:
        own = [f"{family} (failed: {', '.join(ids)})" for family, ids in found["closed_families"].items()
               if family in found["idea_families"] or not found["idea_families"]]
        others = [family for family in found["closed_families"] if found["idea_families"] and family not in found["idea_families"]]
        if own:
            say(f"CLOSED: {'; '.join(own)}. A new experiment in a closed family must name new evidence.")
        if others:
            say(f"Also closed, among the families of the matches: {', '.join(others)}")
    if found["open_families"]:
        say(f"Not closed: {', '.join(found['open_families'])}")
    say(f"CONFIGURATIONS SEARCHED: {amount(found['searched_direct'])} in the direct matches; "
        f"{amount(found['searched'])} with the related ones.")
    if found["trials"] and found["trials"]["trials"]:
        print()
        trial_lines(found["trials"], 0)
    for title, key, total in (("DIRECT MATCHES", "direct", found["direct_total"]),
                              ("RELATED (same idea, other data or a wider study)", "related", found["related_total"])):
        if found[key]:
            print()
            say(f"{title}{f' (first {len(found[key])} of {total})' if total > len(found[key]) else ''}")
            for hit in found[key]:
                print()
                brief(hit["entry"])
    print()
    say("Before testing it anyway: `show ID` for the detail, `data SYMBOL` for what data is left, then `new` and `add` "
        "to register the hypothesis first.")
    return 0


def cmd_show(args, register, reference) -> int:
    entries = register["entries"]
    entry = next((item for item in entries if item["id"] == args.id), None)
    if entry is None:
        near = [item["id"] for item in entries if args.id in item["id"]]
        print(f"no record {args.id!r}" + (f"; did you mean {', '.join(near[:5])}?" if near else ""), file=sys.stderr)
        return 1
    earlier = memory.inherited(entries, entry)
    replaced = memory.superseded(entries).get(entry["id"])
    if args.json:
        print(json.dumps({"record": entry, "superseded_by": replaced, "inherited": earlier}, indent=1, ensure_ascii=False))
        return 0
    if replaced:
        say(f"SUPERSEDED by {replaced}. Kept for history.")
    brief(entry, 0)
    research = entry.get("research") or {}
    print()
    say(f"Tested: {entry['hypothesis']}")
    reason = research.get("tried_because")
    say(f"Tried because: {reason if isinstance(reason, str) or reason is None else reason['text']}")
    parameters = research.get("parameters")
    say("Settings: " + (json.dumps(parameters, ensure_ascii=False) if isinstance(parameters, dict) else str(parameters)))
    state = research.get("disposition") or {}
    say(f"What happened to it: {state.get('state', memory.NOT_RECORDED).replace('_', ' ')}"
        + (f". {state['text']}" if state.get("text") else ""))
    for item in research.get("uncertain") or []:
        say(f"Still uncertain: {item['text']}")
    if entry.get("caveat"):
        say(f"Caveat: {entry['caveat']}")
    print()
    say(f"Earlier searches on the same data: {amount(earlier['same_data'])} configurations in "
        f"{len(earlier['same_data']['records'])} record(s); same family {amount(earlier['same_family'])}. Possibly the "
        f"same data: {amount(earlier['possibly_same_data'])} in {len(earlier['possibly_same_data']['records'])}. Decided "
        f"the same day: {amount(earlier['decided_the_same_day'])} in {len(earlier['decided_the_same_day']['records'])}.")
    print()
    say("Sources")
    for where, fact in memory.cited_facts(entry):
        say(f"{where}: {fact['source']}: \"{' '.join(str(fact['quote']).split())}\"", 2)
    return 0


def cmd_list(args, register, reference) -> int:
    rows = register["entries"] if args.all else memory.current(register["entries"])
    if args.family:
        rows = [row for row in rows if row["family"] == args.family]
    if args.status:
        rows = [row for row in rows if row["status"] == args.status]
    if args.state:
        rows = [row for row in rows if ((row.get("research") or {}).get("disposition") or {}).get("state") == args.state]
    if args.universe:
        rows = [row for row in rows if any(args.universe.lower() in str(use.get("universe") or "").lower()
                                           for use in (row.get("research") or {}).get("data_used") or [])]
    if args.symbol:
        rows = [row for row in rows if any(memory._covers(use, args.symbol, reference) == "yes"
                                           for use in (row.get("research") or {}).get("data_used") or [])]
    if args.text:
        wanted = memory.words(args.text)
        rows = [row for row in rows if all(any(word in part for part in memory._document(row).values()) for word in wanted)]
    rows = sorted(rows, key=lambda row: (row.get("decided_on") or "", row["id"]))
    if args.json:
        print(json.dumps(rows, indent=1, ensure_ascii=False))
        return 0
    for row in rows:
        print(f"{row.get('decided_on') or '   no date'}  {row['status']:<12} {row['family']:<26} {row['id']}")
    print(f"{len(rows)} record(s)")
    return 0


def cmd_counts(args, register, reference) -> int:
    counted = memory.count_searches(register["entries"])
    if args.json:
        print(json.dumps(counted, indent=1, ensure_ascii=False))
        return 0
    say(f"Distinct configurations searched: {amount(counted)}.")
    say(f"The studies together looked at {counted['looks']:,}: the difference is rules a later study ran again, and "
        "unchanged baseline arms.")
    say("One configuration is one rule or model setting (rule, parameters, gate). Another cost level, metric or data set "
        "is not another one.")
    say(f"Not in the total: {counted['not_in_total']['symbol_cells']:,} readings of the same rules one symbol at a time, "
        f"and {counted['not_in_total']['method']:,} arms of statistics or data-handling checks.")
    print()
    print(f"{'family':<30} {'at least':>9} {'at most':>9}  searches of unrecorded size")
    for family, row in sorted(counted["families"].items(), key=lambda item: -item[1]["at_most"]):
        print(f"{family:<30} {row['at_least']:>9,} {row['at_most']:>9,}  {len(row['size_not_recorded']) or ''}")
    if args.searches:
        print()
        for name, search in sorted(memory.all_searches(register["entries"]).items(),
                                   key=lambda item: -(item[1].get("configurations") or 0)):
            size = f"{search['configurations']:,}" if search.get("configurations") else "?"
            print(f"{size:>7}  {name}  ({search['unit']})")
    return 0


def cmd_data(args, register, reference) -> int:
    end = args.end or date.today().isoformat()
    if args.symbol:
        args.symbol, asset = memory.market_symbol(args.symbol)
        args.asset = args.asset or asset
    if not args.symbol:
        rows = memory.data_overview(register["entries"], today=end, start=args.start, reference=reference)
        if args.json:
            print(json.dumps(rows, indent=1, ensure_ascii=False))
            return 0
        for row in rows:
            size = f", {row['symbols']:,} symbols, shown on {row['example']}" if row["symbols"] and row["symbols"] > 1 else ""
            say(f"{row['title']}{size}")
            for part in row["segments"]:
                say(f"{part['start']} to {part['end']}  {part['status']}", 4)
        say("Any overlap with a recorded study is used. Unknown: something that does not name its symbols or dates could "
            "have read it. `data SYMBOL` names the studies.")
        return 0
    found = memory.data_status(register["entries"], args.symbol, args.start, end, asset=args.asset)
    if args.json:
        print(json.dumps(found, indent=1, ensure_ascii=False))
        return 0
    say(f"{found['symbol']} {args.start} to {end}: {found['status'].upper()}"
        + {"used": " (any overlap with a recorded study counts as used)",
           "unknown": " (a study or live job that does not name its symbols or dates could have read it)",
           "untouched": " (no recorded study or live job could have read it)"}[found["status"]])
    parts = found["segments"] if args.detail else memory.joined(found["segments"])
    for part in parts:
        line = f"{part['start']} to {part['end']}  {part['status']:<9}"
        if part["used_by"]:
            line += f" {len(part['used_by'])} studies ({', '.join(part['kinds'])}): {', '.join(part['used_by'][:4])}"
            line += " ..." if len(part["used_by"]) > 4 else ""
        elif part["possibly_used_by"]:
            line += f" possibly {', '.join(part['possibly_used_by'][:4])}"
            line += f" and {len(part['possibly_used_by']) - 4} more" if len(part["possibly_used_by"]) > 4 else ""
        say(line, 2)
    for row in found["protected_holdouts"]:
        say(f"PROTECTED HOLDOUT, DO NOT READ ({row['state']}): {row['name']}, {row['start']} to {row['end']}. {row['note']}", 2)
    return 0


def cmd_holdouts(args, register, reference) -> int:
    rows = reference.get("holdouts") or []
    if args.json:
        print(json.dumps(rows, indent=1, ensure_ascii=False))
        return 0
    for row in rows:
        say(f"{row['state'].upper()}  {row['name']}: {row['scope']}, {row.get('start') or 'start not recorded'} to "
            f"{row.get('end') or 'end not recorded'}")
        say(row["note"], 4)
        say(f"Source: {row['source']}", 4)
    say("From metadata only. Nothing here opened a holdout.")
    return 0


def cmd_duplicates(args, register, reference) -> int:
    if args.trials:
        groups = memory.identical_trials(trials_or_none())
        if args.json:
            print(json.dumps(groups, indent=1))
            return 0
        extra = sum(len(group) - 1 for group in groups)
        say(f"{len(groups)} groups of sweep trials took the same trades with the same result: {extra} trials added nothing.")
        for group in groups[:args.limit]:
            say(" = ".join(group), 2)
        return 0
    if args.reruns:
        found = [item for item in memory.reruns(register["entries"]) if args.id in (None, *item["records"])]
        if args.json:
            print(json.dumps(found, indent=1))
            return 0
        say(f"{len(found)} searches ran only rules an earlier search had already counted:")
        for item in found:
            size = item["configurations"] or "unrecorded number of"
            say(f"{', '.join(item['records'])}: {size} rule(s) already in {', '.join(item['counted_in'])}", 2)
        return 0
    verdicts = ("duplicate", "possible duplicate", "variant") if args.variants else ("duplicate", "possible duplicate")
    found = memory.duplicates(register["entries"], only=args.id, register=register, verdicts=verdicts)
    if args.json:
        print(json.dumps(found, indent=1))
        return 0
    say(f"{len(found)} pair(s). Nothing is merged: read both records and decide.")
    for item in found[:args.limit]:
        say(f"{item['verdict'].upper()}: {item['a']}  and  {item['b']}", 2)
        same = f" ({', '.join(item['same_settings'])})" if item["same_settings"] else ""
        differs = f" ({', '.join(item['differing_settings'])})" if item["differing_settings"] else ""
        say(f"family {item['family']}; signal {item['signal']} ({', '.join(item['shared_tags'])}); settings "
            f"{item['parameters']}{same if item['parameters'] == 'same' else differs}; same data: {item['data']}", 6)
    if len(found) > args.limit:
        say(f"... {len(found) - args.limit} more (--limit)", 2)
    return 0


def cmd_trials(args, register, reference) -> int:
    rows = trials_or_none()
    if args.idea:
        named = memory.concepts_in(args.idea, reference)
        families = {f for item in named for f in item.get("trial_families") or []}
        universes = {u for item in named for u in item.get("trial_universes") or []}
        plain = [word for word in memory.words(args.idea)
                 if not any(word in memory.words(term) for item in named for term in item["terms"])]
        rows = [row for row in rows if (not families or row["family"] in families)
                and (not universes or row["universe"] in universes)
                and all(word in memory.words(f"{row['description']} {row['gate']} {row['family']}") for word in plain)]
    for key in ("family", "universe", "gate"):
        if getattr(args, key):
            rows = [row for row in rows if row[key] == getattr(args, key)]
    if args.id:
        rows = [row for row in rows if row["id"].startswith(args.id)]
    if args.json:
        print(json.dumps([clean(row) for row in rows], indent=1, ensure_ascii=False))
        return 0
    if not rows:
        print("no trial matches")
        return 0
    trial_lines(memory.summarize_trials(rows), 0)
    print()
    rows.sort(key=lambda row: -(row["net_bps"].get("25") or -1e9) if row["trades"] else 1e9)
    for row in rows[:args.limit]:
        nets = ", ".join(f"{value:+.0f} at {cost}" for cost, value in row["net_bps"].items() if value is not None)
        say(f"{row['id']}  {row['universe']}  {row['trades']} trades  net bps {nets or 'none'}  {row['description']}", 2)
    if len(rows) > args.limit:
        say(f"... {len(rows) - args.limit:,} more (--limit). Best first is hindsight: this is a search, not a shortlist.", 2)
    return 0


def cmd_abandoned(args, register, reference) -> int:
    rows = [row for row in memory.current(register["entries"])
            if ((row.get("research") or {}).get("disposition") or {}).get("state") in memory.ABANDONED]
    if args.json:
        print(json.dumps(rows, indent=1, ensure_ascii=False))
        return 0
    for row in sorted(rows, key=lambda row: (row["family"], row["id"])):
        state = row["research"]["disposition"]
        say(f"{state['state'].replace('_', ' ')}: {row['title']} ({row['id']}). {state['text']}")
    print(f"{len(rows)} record(s)")
    return 0


def cmd_uncertain(args, register, reference) -> int:
    rows = [(row, item) for row in memory.current(register["entries"])
            for item in (row.get("research") or {}).get("uncertain") or []]
    undecided = [row for row in memory.current(register["entries"]) if row["status"] in ("inconclusive", "collecting", "registered")]
    if args.json:
        print(json.dumps({"undecided": [row["id"] for row in undecided],
                          "open_points": [{"id": row["id"], **item} for row, item in rows]}, indent=1, ensure_ascii=False))
        return 0
    say(f"{len(undecided)} record(s) without a verdict:")
    for row in undecided:
        say(f"{row['status']}: {row['title']} ({row['id']}). {row['result']}", 2)
    print()
    say(f"{len(rows)} open points stated by the studies themselves:")
    for row, item in rows:
        say(f"{row['id']}: {item['text']}", 2)
    return 0


def cmd_gaps(args, register, reference) -> int:
    rows = memory.current(register["entries"])
    fields = {"why it was tried": lambda r: r.get("tried_because") == memory.NOT_RECORDED,
              "settings": lambda r: r.get("parameters") == memory.NOT_RECORDED,
              "how many configurations": lambda r: any(s.get("configurations") is None for s in r.get("searches") or []),
              "which symbols": lambda r: any(memory._symbols(u, reference) is None for u in r.get("data_used") or []),
              "which dates": lambda r: any(not (u.get("start") and u.get("end")) for u in r.get("data_used") or [])}
    out = {name: sorted(row["id"] for row in rows if row.get("research") and test(row["research"]))
           for name, test in fields.items()}
    out["what became of it"] = sorted(row["id"] for row in rows if row.get("research")
                                      and row["research"]["disposition"]["state"] == memory.NOT_RECORDED)
    out["what would justify another look"] = sorted(row["id"] for row in rows if row["revisit_if"] == memory.NOT_RECORDED)
    loose = memory.unregistered(register)
    if args.json:
        print(json.dumps({"not_recorded": out, "unregistered": loose}, indent=1))
        return 0
    say(f"Of {len(rows)} records, the sources do not say:")
    for name, ids in out.items():
        say(f"{name}: {len(ids)}" + (f" ({', '.join(ids[:args.limit])}{' ...' if len(ids) > args.limit else ''})" if ids else ""), 2)
    say(f"Written up but not registered: {', '.join(loose) or 'none'}")
    return 0


def cmd_new(args, register, reference) -> int:
    path = Path(args.out or f"{args.id}.json")
    if path.exists():
        print(f"{path} exists", file=sys.stderr)
        return 1
    record = memory.template(args.id, today=date.today().isoformat(), status=args.status)
    path.write_text(memory.dump(record), encoding="utf-8")
    print(f"wrote {path}. Fill it in, then: python3 scripts/research_memory.py add {path}")
    return 0


def cmd_add(args, register, reference) -> int:
    record = json.loads(Path(args.file).read_text(encoding="utf-8"))
    try:
        done = memory.add_record(record, register=register, write=not args.dry_run)
    except memory.RecordError as exc:
        print("NOT ADDED:", file=sys.stderr)
        for problem in exc.problems or [str(exc)]:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"{'added' if done['written'] else 'valid, not written'}: {done['path']}")
    for item in done["similar"]:
        other = item["b"] if item["a"] == record["id"] else item["a"]
        print(f"  {item['verdict']} of {other} (settings {item['parameters']}, same data: {item['data']})")
    if done["closure"] and done["closure"]["closed"]:
        print(f"  family {done['closure']['family']} is closed by {', '.join(done['closure']['entries'])}")
    earlier = memory.inherited([*register["entries"], record], record)
    print(f"  earlier searches on the same data: {amount(earlier['same_data'])} configurations")
    return 0


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def entries_at(ref: str) -> list:
    """Every entry as it was at a git commit."""
    folder = memory.DATA.relative_to(ROOT).as_posix()
    names = _git("ls-tree", "-r", "--name-only", ref, "--", f"{folder}/").splitlines()
    register = json.loads(_git("show", f"{ref}:{folder}/{memory.REGISTER_FILE.name}"))
    files = {Path(name).stem: json.loads(_git("show", f"{ref}:{name}")) for name in names
             if name.startswith(f"{folder}/{memory.RECORDS_DIR.name}/") and name.endswith(".json")}
    return memory.assemble(register.get("entries") or [], files)


def cmd_validate(args, register, reference) -> int:
    problems = memory.check_quotes(register["entries"])
    for entry in register["entries"]:
        if entry.get("research"):
            problems += [f"{entry['id']}: {item}" for item in memory.research_problems(entry["research"], status=entry["status"])]
        problems += [f"{entry['id']}: {item}" for item in (memory.closed_family_problems(entry, register)
                                                          if entry.get("recorded_on") else [])]
    try:
        memory.count_searches(register["entries"])
    except memory.RecordError as exc:
        problems.append(str(exc))
    problems += [f"{name} is written up but not registered" for name in memory.unregistered(register)]
    if args.base:
        try:
            base = _git("merge-base", args.base, "HEAD").strip()
            problems += memory.history_problems(entries_at(base), register["entries"])
        except subprocess.CalledProcessError as exc:
            problems.append(f"cannot read {args.base}: {exc.stderr.strip()}")
    for problem in problems:
        print(f"  - {problem}")
    print(f"{len(register['entries'])} records, {len(problems)} problem(s)")
    return 1 if problems else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, run, *, reads=True, limit=None):
        sub = commands.add_parser(name)
        sub.set_defaults(run=run)
        if reads:
            sub.add_argument("--json", action="store_true")
        if limit:
            sub.add_argument("--limit", type=int, default=limit)
        return sub

    command("check", cmd_check, limit=8).add_argument("idea")
    command("show", cmd_show).add_argument("id")
    sub = command("list", cmd_list)
    for name in ("--family", "--universe", "--symbol", "--text"):
        sub.add_argument(name)
    sub.add_argument("--status", choices=memory.STATUSES)
    sub.add_argument("--state", choices=memory.DISPOSITIONS)
    sub.add_argument("--all", action="store_true", help="include superseded records")
    command("counts", cmd_counts).add_argument("--searches", action="store_true")
    sub = command("data", cmd_data)
    sub.add_argument("symbol", nargs="?")
    sub.add_argument("--detail", action="store_true", help="one line per stretch of days read by the same studies")
    sub.add_argument("--from", dest="start", default="1990-01-01")
    sub.add_argument("--to", dest="end")
    sub.add_argument("--asset", choices=("us_equity", "crypto", "other"), help="read from the symbol when left out")
    command("holdouts", cmd_holdouts)
    sub = command("duplicates", cmd_duplicates, limit=40)
    sub.add_argument("--id")
    sub.add_argument("--variants", action="store_true")
    sub.add_argument("--reruns", action="store_true", help="studies that only ran rules counted before, by their own account")
    sub.add_argument("--trials", action="store_true")
    sub = command("trials", cmd_trials, limit=20)
    sub.add_argument("idea", nargs="?")
    for name in ("--family", "--universe", "--gate", "--id"):
        sub.add_argument(name)
    command("abandoned", cmd_abandoned)
    command("uncertain", cmd_uncertain)
    command("gaps", cmd_gaps, limit=6)
    sub = command("new", cmd_new, reads=False)
    sub.add_argument("id")
    sub.add_argument("--status", choices=memory.STATUSES, default="registered")
    sub.add_argument("--out")
    sub = command("add", cmd_add, reads=False)
    sub.add_argument("file")
    sub.add_argument("--dry-run", action="store_true")
    command("validate", cmd_validate, reads=False).add_argument("--base")
    args = parser.parse_args(argv)
    try:
        return args.run(args, memory.load_register(), memory.load_reference())
    except (memory.RecordError, FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"research memory: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"research memory: {' '.join(exc.cmd)} failed: {exc.stderr.strip()}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    try:
        code = main()
        sys.stdout.flush()
    except BrokenPipeError:  # the reader (head, less) closed first
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        code = 0
    sys.exit(code)
