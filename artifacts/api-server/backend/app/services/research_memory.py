"""The research memory: every hypothesis, experiment, failure and conclusion, readable without the app.

The hypothesis register (``data/hypothesis-register.json``) says what each
hand-run study concluded.  This module adds what a session needs before it
proposes another one: why something was tried, how many configurations were
searched, on which symbols and dates, what is still uncertain, and what was
already tried that looks the same.  It uses only the standard library, so
``scripts/research_memory.py`` answers offline, without a database, the
app's settings or its packages.

**Where records live.**  ``hypothesis-register.json`` keeps its entries.  A
new study is one file in ``data/research-records/<id>.json``, so two sessions
adding studies never edit the same lines; the research details of an entry of
the register file sit in the same folder under that entry's id
(``details_of``).  ``load_register`` returns everything as one list.  ``data/research-reference.json`` holds what records refer to:
named symbol lists, the files with row-level trials, recorded holdouts, the
live jobs that keep reading market history, and the words a lookup treats as
the same idea.

**Every fact cites its source.**  A record's ``research`` block carries a
file (or merged pull request) and the exact words for each fact;
``check_quotes`` finds those words in the file.  What a source does not say
is ``"not recorded"``, never a guess.

**Append-only.**  A record is never edited or deleted.  A correction is a new
record whose ``supersedes`` names the old one; the old one stays readable and
stops counting.  ``history_problems`` compares two versions and names every
recorded fact that was changed or removed.

**Counting rule** (``count_searches``).  One configuration is one distinct
rule or model setting whose performance was looked at: rule, parameters and
gate, and the symbol group where the search itself treats groups as separate
trials.  The same configuration at another cost level or metric is not another
one.  A search counts once however many records cite it.  Rules it took from
an earlier search (``reuses``) are subtracted: re-running a counted rule, also
on new data, is another look and not another rule.  So are the arms that
change nothing (``baseline_arms``).  Where the size of a re-use was not
recorded the total is a range; where the size of a search was not recorded it
is listed, never guessed.  ``looks`` is the plain sum, re-runs included.  Two things are kept out of the
total and shown beside it (``tally``): the same rules read one symbol at a
time (``symbol_cells``), and arms of a statistics or data-handling check that
judged no trading rule (``method``).

**Used data** (``data_status``).  The holdout rule of
``.agents/memory/stock-holdout-governance.md``: any overlap of symbol and
period counts as used, whatever kind of bars were read.  A record that does
not say which symbols or dates it read makes the data it could have read
``unknown``, never ``untouched``.

**Duplicates** (``compare``).  Two studies are compared on family, signal,
parameters and data window, and the four answers are shown.  Near matches are
called possible.  Nothing is merged.

Read-only apart from ``add_record``, which writes one new file.  Nothing here
changes what ``experiment_admission`` allows: only entries that count toward
closure (every entry of the register file, and a record that says so) can
close a family, and backfilled records say they do not.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import re
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

DATA = Path(__file__).with_name("data")
REGISTER_FILE = DATA / "hypothesis-register.json"
RECORDS_DIR = DATA / "research-records"
REFERENCE_FILE = DATA / "research-reference.json"
REPO = Path(__file__).resolve().parents[5]

# ``rejected`` is an idea turned down without a test of our own; ``failed`` means we tested it.
STATUSES = ("passed", "failed", "inconclusive", "collecting", "registered", "rejected")
KINDS = ("hypothesis_test", "parameter_search", "feature_test", "model_evaluation", "replay", "measurement",
         "strategy_disposition", "desk_rejection")
DISPOSITIONS = ("adopted", "adopted_opt_in", "shadow", "paused", "dropped", "never_adopted", "forward_test",
                "measurement_only", "not recorded")
ABANDONED = ("shadow", "paused", "dropped", "never_adopted")
# What a search's number counts.  Only ``configurations`` adds up to the total.
TALLIES = ("configurations", "symbol_cells", "method")
PROTECTED = ("reserved", "not opened")  # holdout states that forbid a read
BASES = ("stated", "enumerated", "not recorded")
REQUIRED = ("id", "family", "title", "hypothesis", "data", "status", "result", "why", "decided_on", "revisit_if",
            "sources", "strategy_types")
NOT_RECORDED = "not recorded"
ORIGINS = ("backfill", "session")
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
PULL = re.compile(r"PR (\d+)")
LAST_DAY = "9999-12-31"
FIRST_DAY = "0001-01-01"


class RecordError(ValueError):
    """A record that cannot be accepted as written; ``problems`` lists every reason."""

    def __init__(self, message: str, problems: Sequence[str] = ()):
        super().__init__(message)
        self.problems = list(problems)


# ------------------------------------------------------------------ loading

def load_register(path: Path = REGISTER_FILE, records_dir: Optional[Path] = None) -> dict:
    """The register file plus one entry per file in the records folder, checked.

    The folder is read only for the packaged register (or when given): a test
    or a caller with its own file sees that file alone.
    """
    path = Path(path)
    register = json.loads(path.read_text(encoding="utf-8"))
    if records_dir is None and path == REGISTER_FILE:
        records_dir = RECORDS_DIR
    files = {}
    if records_dir is not None and Path(records_dir).is_dir():
        files = {item.stem: json.loads(item.read_text(encoding="utf-8")) for item in sorted(Path(records_dir).glob("*.json"))}
    entries = assemble(register.get("entries") or [], files)
    for record in entries:
        problems = record_problems(record) if record["id"] in files and "details_of" not in files[record["id"]] else []
        if problems:
            raise RecordError(f"research record {record['id']}.json: {problems[0]}")
    seen: set = set()
    for entry in entries:
        _check_entry(entry, seen)
    for entry in entries:
        target = entry.get("supersedes")
        if target is not None and target not in seen:
            raise RecordError(f"hypothesis register entry {entry['id']!r} supersedes unknown {target!r}")
        if target is not None:
            problem = _closure_dropped(entry, next(item for item in entries if item["id"] == target))
            if problem:
                raise RecordError(problem)
    targets = [entry["supersedes"] for entry in entries if entry.get("supersedes")]
    if len(targets) != len(set(targets)):
        raise RecordError("two records supersede the same record; supersede the newer one instead")
    return {**register, "entries": entries}


def assemble(entries: Iterable[Mapping], files: Mapping[str, Mapping]) -> List[dict]:
    """The register's entries with their details, then the records that have a file of their own.

    ``files`` maps a file's name to its content.  A file with ``details_of``
    holds the research block of an entry of the register file.
    """
    out = [dict(entry) for entry in entries]
    known = {entry.get("id"): entry for entry in out}
    for name, record in sorted(files.items()):
        if record.get("details_of", record.get("id")) != name:
            raise RecordError(f"research record {name}.json holds id {record.get('details_of', record.get('id'))!r}; "
                              "the names must match")
        if "details_of" not in record:
            out.append(dict(record))
        elif name not in known:
            raise RecordError(f"research record {name}.json gives details of an entry the register does not have")
        else:
            problems = research_problems(record.get("research"), status=known[name].get("status") or "failed")
            if problems:
                raise RecordError(f"research record {name}.json: {problems[0]}")
            known[name]["research"] = record["research"]
    return out


def _closure_dropped(record: Mapping, target: Mapping) -> Optional[str]:
    """A correction must not quietly take a counted verdict out of the closed-family check."""
    if target.get("counts_toward_closure", True) and not record.get("counts_toward_closure", True):
        return (f"{record['id']} supersedes {target['id']}, whose verdict counts toward closure: "
                "set counts_toward_closure to true as well")
    return None


def _check_entry(entry: Mapping, seen: set) -> None:
    name = entry.get("id")
    missing = [key for key in REQUIRED if key not in entry]
    if missing:
        raise RecordError(f"hypothesis register entry {name!r} is missing {', '.join(missing)}")
    if entry["status"] not in STATUSES:
        raise RecordError(f"hypothesis register entry {name!r} has unknown status {entry['status']!r}")
    if name in seen:
        raise RecordError(f"hypothesis register id {name!r} is used twice")
    if not (entry["sources"] or {}).get("reports") and "recorded_on" not in entry:
        raise RecordError(f"hypothesis register entry {name!r} names no report")
    seen.add(name)


@lru_cache(maxsize=1)
def _packaged_reference() -> dict:
    return json.loads(REFERENCE_FILE.read_text(encoding="utf-8"))


def load_reference(path: Optional[Path] = None) -> dict:
    return _packaged_reference() if path is None else json.loads(Path(path).read_text(encoding="utf-8"))


def superseded(entries: Iterable[Mapping]) -> Dict[str, str]:
    """``{old id: id of the record that replaced it}``."""
    return {entry["supersedes"]: entry["id"] for entry in entries if entry.get("supersedes")}


def current(entries: Sequence[Mapping]) -> List[Mapping]:
    old = superseded(entries)
    return [entry for entry in entries if entry["id"] not in old]


# ----------------------------------------------------------------- families

def _closing(entries: Sequence[Mapping]) -> List[Mapping]:
    """The entries that decide whether a family is closed: current ones that say they count."""
    return [entry for entry in entries if entry.get("counts_toward_closure", True)
            and entry["id"] not in superseded(entries)]


def closed_families(register: Optional[Mapping] = None) -> Dict[str, List[str]]:
    """``{family: [entry ids]}`` for every family in which each registered study failed."""
    register = register or load_register()
    by_family: Dict[str, List[Mapping]] = {}
    for entry in _closing(register["entries"]):
        by_family.setdefault(entry["family"], []).append(entry)
    return {family: [entry["id"] for entry in entries] for family, entries in sorted(by_family.items())
            if all(entry["status"] == "failed" for entry in entries)}


def family_closure(family: Optional[str], *, register: Optional[Mapping] = None) -> Optional[dict]:
    """Whether a proposal's family is closed, and the new evidence recorded for it, if any.

    ``family`` may be a register family or a name another part of the app
    uses for it (``family_aliases``: the discovery library's names).  A closed
    family takes a new experiment only when ``admission_overrides`` records
    the evidence that justifies one.  None when the family is unknown to the
    register: nothing has been established about it.
    """
    if not family:
        return None
    register = register or load_register()
    resolved = (register.get("family_aliases") or {}).get(family, family)
    entries = [entry["id"] for entry in _closing(register["entries"]) if entry["family"] == resolved]
    if not entries:
        return None
    override = (register.get("admission_overrides") or {}).get(family) or (
        register.get("admission_overrides") or {}).get(resolved) or {}
    return {"family": resolved, "asked_as": family, "closed": resolved in closed_families(register), "entries": entries,
            "new_evidence": override.get("new_evidence")}


# --------------------------------------------------------------- validation

def _is_day(value: Any) -> bool:
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _fact_problems(fact: Any, where: str, *, text: bool = True) -> List[str]:
    if fact == NOT_RECORDED:
        return []
    if not isinstance(fact, Mapping):
        return [f"{where} must be a cited fact or \"not recorded\""]
    out = []
    if text and not str(fact.get("text") or "").strip():
        out.append(f"{where} has no text")
    if not str(fact.get("source") or "").strip():
        out.append(f"{where} names no source file")
    if len(str(fact.get("quote") or "").strip()) < 8:
        out.append(f"{where} needs the source's own words in quote")
    return out


def research_problems(research: Any, *, status: str = "failed") -> List[str]:
    """What is wrong with a ``research`` block; empty when it can be accepted."""
    if not isinstance(research, Mapping):
        return ["research block is missing"]
    out: List[str] = []
    if research.get("kind") not in KINDS:
        out.append(f"research.kind must be one of {', '.join(KINDS)}")
    out += _fact_problems(research.get("tried_because"), "research.tried_because")
    signal = research.get("signal")
    if not isinstance(signal, Mapping) or not signal.get("text") or not signal.get("tags"):
        out.append("research.signal needs text and tags")
    if research.get("parameters") != NOT_RECORDED and not isinstance(research.get("parameters"), Mapping):
        out.append("research.parameters must be an object or \"not recorded\"")
    searches, data = research.get("searches"), research.get("data_used")
    if not isinstance(searches, list):
        out.append("research.searches must be a list")
    for index, search in enumerate(searches or []):
        where = f"research.searches[{index}]"
        if not SLUG.fullmatch(str(search.get("id") or "")):
            out.append(f"{where}.id must be a kebab-case name")
        if not search.get("unit"):
            out.append(f"{where}.unit must say what one configuration is")
        if search.get("tally", "configurations") not in TALLIES:
            out.append(f"{where}.tally must be one of {', '.join(TALLIES)}")
        if search.get("basis") not in BASES:
            out.append(f"{where}.basis must be one of {', '.join(BASES)}")
        count = search.get("configurations")
        if (count is None) != (search.get("basis") == NOT_RECORDED):
            out.append(f"{where}: configurations is null exactly when basis is \"not recorded\"")
        if count is not None and (not isinstance(count, int) or isinstance(count, bool) or count < 1):
            out.append(f"{where}.configurations must be a positive whole number or null")
        if search.get("basis") == "enumerated" and not search.get("derivation"):
            out.append(f"{where}.derivation must show how the count was made")
        if search.get("basis") != NOT_RECORDED:
            out += _fact_problems(search, where, text=False)
        families = search.get("by_family")
        if families is not None and count is not None and sum(families.values()) != count:
            out.append(f"{where}.by_family does not add up to {count}")
        for reuse in search.get("reuses") or []:
            if not reuse.get("search") or not ("configurations" in reuse or reuse.get("all")):
                out.append(f"{where}.reuses needs search and configurations (null when not recorded), or all: true")
    if not isinstance(data, list):
        out.append("research.data_used must be a list")
    if not data and status not in ("registered",) and research.get("kind") != "desk_rejection" \
            and not research.get("no_data_reason"):
        out.append("research.data_used is empty: list the data, or say why there is none in no_data_reason")
    for index, use in enumerate(data or []):
        where = f"research.data_used[{index}]"
        for key in ("asset", "universe", "symbols", "start", "end", "kind", "role"):
            if key not in use:
                out.append(f"{where} is missing {key}")
        for key in ("start", "end"):
            if use.get(key) is not None and not _is_day(use[key]):
                out.append(f"{where}.{key} must be YYYY-MM-DD or null")
        if _is_day(use.get("start")) and _is_day(use.get("end")) and use["start"] > use["end"]:
            out.append(f"{where} ends before it starts")
        if status != "registered":
            out += _fact_problems(use, where, text=False)
    disposition = research.get("disposition") or {}
    if disposition.get("state") not in DISPOSITIONS:
        out.append(f"research.disposition.state must be one of {', '.join(DISPOSITIONS)}")
    elif disposition["state"] != NOT_RECORDED and status != "registered":
        out += _fact_problems(disposition, "research.disposition")
    for index, item in enumerate(research.get("uncertain") or []):
        out += _fact_problems(item, f"research.uncertain[{index}]")
    return out


def record_problems(record: Mapping) -> List[str]:
    """Everything wrong with a record file, in plain words; empty when it can be accepted."""
    out = [f"{key} is missing" for key in REQUIRED if key not in record]
    if out:
        return out
    if not SLUG.fullmatch(str(record["id"])):
        out.append("id must be kebab-case")
    if record["status"] not in STATUSES:
        out.append(f"status must be one of {', '.join(STATUSES)}")
    if not re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", str(record["family"])):
        out.append("family must be snake_case")
    if not _is_day(record.get("recorded_on")):
        out.append("recorded_on must be YYYY-MM-DD")
    if record.get("origin") not in ORIGINS:
        out.append(f"origin must be one of {', '.join(ORIGINS)}")
    if not isinstance(record.get("counts_toward_closure"), bool):
        out.append("counts_toward_closure must be true or false: say whether this verdict may close its family")
    if record.get("origin") == "backfill" and record.get("counts_toward_closure"):
        out.append("a backfilled record cannot count toward closure: that would change what admission allows")
    if record["decided_on"] is not None and not _is_day(record["decided_on"]):
        out.append("decided_on must be YYYY-MM-DD or null")
    if record["status"] == "registered":
        if record["decided_on"] is not None:
            out.append("a registered hypothesis has no decision date yet")
        if record.get("counts_toward_closure"):
            out.append("a registered hypothesis has no verdict, so it cannot count toward closure")
    elif record["status"] == "rejected" and record.get("counts_toward_closure"):
        out.append("a rejected idea was never tested here, so it cannot count toward closure")
    elif not (record["sources"] or {}).get("reports") and not (record["sources"] or {}).get("pr"):
        out.append("sources must name a report or a pull request")
    if record.get("origin") == "session" and record["status"] not in ("registered", "collecting") \
            and record["decided_on"] is None:
        out.append("a decided study needs decided_on")
    for key in ("title", "hypothesis", "result", "why", "revisit_if", "data"):
        if not str(record.get(key) or "").strip():
            out.append(f"{key} is empty (write \"not recorded\" when the source does not say)")
    out += research_problems(record.get("research"), status=record["status"])
    evidence = (record.get("research") or {}).get("evidence") or {}
    if record["status"] != "registered":
        for key in ("result", "why", "revisit_if"):
            if record.get(key) != NOT_RECORDED:
                out += _fact_problems(evidence.get(key), f"research.evidence.{key}", text=False)
    return out


def _normal(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\n\s*>\s?", "\n", text)).strip()


def cited_facts(entry: Mapping) -> Iterable[Tuple[str, Mapping]]:
    """``(where, fact)`` for every cited fact of an entry."""
    research = entry.get("research") or {}
    for key in ("tried_because", "disposition"):
        fact = research.get(key)
        if isinstance(fact, Mapping) and fact.get("quote"):
            yield key, fact
    for key in ("searches", "data_used", "uncertain"):
        for index, fact in enumerate(research.get(key) or []):
            if fact.get("quote"):
                yield f"{key}[{index}]", fact
            for reuse in fact.get("reuses") or []:
                if reuse.get("quote"):
                    yield f"{key}[{index}].reuses", reuse
    for key, fact in (research.get("evidence") or {}).items():
        if isinstance(fact, Mapping) and fact.get("quote"):
            yield f"evidence.{key}", fact


def check_quotes(entries: Iterable[Mapping], root: Path = REPO) -> List[str]:
    """Quotes that are not in the file they cite.  Pull request text is not in the repo and is skipped."""
    texts: Dict[str, Optional[str]] = {}
    out = []
    for entry in entries:
        for where, fact in cited_facts(entry):
            source = str(fact["source"])
            if PULL.fullmatch(source):
                continue
            if source not in texts:
                path = Path(root) / source
                texts[source] = _normal(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else None
            if texts[source] is None:
                out.append(f"{entry['id']} {where}: {source} does not exist")
            elif _normal(str(fact["quote"])) not in texts[source]:
                out.append(f"{entry['id']} {where}: the quoted words are not in {source}")
    return out


def _changed(old: Any, new: Any, where: str) -> List[str]:
    if isinstance(old, Mapping) and isinstance(new, Mapping):
        out = []
        for key in old:
            out += _changed(old[key], new[key], f"{where}.{key}") if key in new else [f"{where}.{key} was removed"]
        return out
    return [] if old == new else [f"{where} was changed"]


def history_problems(before: Iterable[Mapping], after: Iterable[Mapping]) -> List[str]:
    """Recorded facts that ``after`` changed or dropped.  Adding a field or a record is fine."""
    now = {entry["id"]: entry for entry in after}
    out = []
    for entry in before:
        if entry["id"] not in now:
            out.append(f"{entry['id']} was removed; supersede it with a new record instead")
        else:
            out += [f"{problem}; supersede the record instead"
                    for problem in _changed(entry, now[entry["id"]], entry["id"])]
    return out


# ----------------------------------------------------------------- counting

def all_searches(entries: Iterable[Mapping]) -> Dict[str, dict]:
    """Every search once, by id, with the records that cite it."""
    out: Dict[str, dict] = {}
    for entry in entries:
        for search in (entry.get("research") or {}).get("searches") or []:
            known = out.get(search["id"])
            if known is None:
                out[search["id"]] = {**search, "family": entry["family"], "records": [entry["id"]],
                                     "decided_on": entry.get("decided_on")}
                continue
            if known.get("configurations") != search.get("configurations"):
                raise RecordError(f"search {search['id']!r} has two sizes: {known.get('configurations')} in "
                                  f"{known['records'][0]} and {search.get('configurations')} in {entry['id']}")
            known["records"].append(entry["id"])
    return out


def _split(search: Mapping) -> Dict[str, int]:
    return dict(search.get("by_family") or {search["family"]: search["configurations"]})


def _contained(search: Mapping) -> bool:
    """True when every configuration of the search was already counted elsewhere."""
    return any(reuse.get("all") for reuse in search.get("reuses") or [])


def _new_configurations(search: Mapping, searches: Mapping[str, Mapping]) -> Tuple[Dict[str, Tuple[int, int]], int, int]:
    """``({family: (at least, at most)}, at least, at most)`` configurations this search added to the earlier ones."""
    high = _split(search)
    if _contained(search):
        return {family: (0, 0) for family in high}, 0, 0
    main = max(high, key=lambda family: high[family])
    high[main] = max(0, high[main] - int(search.get("baseline_arms") or 0))
    unsized = 0  # configurations that may or may not have been counted before
    for reuse in search.get("reuses") or []:
        other = searches.get(reuse["search"])
        count = reuse.get("configurations")
        if count is None:
            size = other.get("configurations") if other else None
            unsized += sum(high.values()) if size is None else size
            continue
        if reuse.get("by_family"):
            parts = dict(reuse["by_family"])
        elif len(high) == 1:
            parts = {main: count}
        elif other and other.get("configurations") == count:
            parts = _split(other)
        else:
            raise RecordError(f"search {search['id']!r}: say which families the {count} re-used configurations are in")
        for family, taken in parts.items():
            if family not in high:
                raise RecordError(f"search {search['id']!r} re-uses {family} rules but lists none")
            high[family] = max(0, high[family] - taken)
    total = sum(high.values())
    return ({family: (max(0, most - unsized), most) for family, most in high.items()}, max(0, total - unsized), total)


def count_searches(entries: Iterable[Mapping], *, only: Optional[Iterable[str]] = None) -> dict:
    """Distinct configurations searched, in total and per family, under the module's counting rule.

    ``only`` limits the total to some searches; what they re-used is then
    subtracted only when the re-used search is among them.
    """
    searches = all_searches(entries)
    chosen = searches if only is None else {key: searches[key] for key in only if key in searches}
    families: Dict[str, dict] = {}
    low = high = looks = 0
    unknown = []
    aside = {"symbol_cells": 0, "method": 0}
    for name, search in chosen.items():
        tally = search.get("tally", "configurations")
        if tally != "configurations":
            aside[tally] += search.get("configurations") or 0
            continue
        kept = {**search, "reuses": [r for r in search.get("reuses") or [] if r["search"] in chosen]}
        if search.get("configurations") is None:
            if _contained(kept):
                continue
            unknown.append(name)
            families.setdefault(search["family"], {"at_least": 0, "at_most": 0, "size_not_recorded": []})[
                "size_not_recorded"].append(name)
            continue
        looks += search["configurations"]
        parts, least_new, most_new = _new_configurations(kept, chosen)
        low, high = low + least_new, high + most_new
        for family, (least, most) in parts.items():
            row = families.setdefault(family, {"at_least": 0, "at_most": 0, "size_not_recorded": []})
            row["at_least"] += least
            row["at_most"] += most
    return {"at_least": low, "at_most": high, "looks": looks,
            "searches": sum(1 for search in chosen.values() if search.get("tally", "configurations") == "configurations"),
            "size_not_recorded": sorted(unknown), "not_in_total": aside, "families": dict(sorted(families.items()))}


# ---------------------------------------------------------------- data used

@lru_cache(maxsize=8)
def _members(path: str, column: str, kept: Optional[str]) -> Optional[frozenset]:
    """The tickers in a study's own symbol list; None when the file is not on this machine."""
    file = REPO / path
    if not file.is_file():
        return None
    handle = gzip.open(file, "rt", encoding="utf-8", newline="") if file.suffix == ".gz" else \
        file.open(encoding="utf-8", newline="")
    with handle:
        return frozenset(row[column].upper() for row in csv.DictReader(handle) if kept is None or row[kept] == "True")


def _symbols(use: Mapping, reference: Mapping) -> Optional[frozenset]:
    """Every symbol the use could have read; None when that was not recorded.

    ``symbols_at_most`` is for a source that does not name what it read but
    does limit it, for example to the symbols active that day.
    """
    named = (reference.get("universes") or {}).get(use.get("universe") or "") or {}
    listed = use.get("symbols") or named.get("symbols") or use.get("symbols_at_most")
    if listed:
        return frozenset(str(symbol).upper() for symbol in listed)
    members = named.get("members")
    return _members(members["file"], members["column"], members.get("kept")) if members else None


def _exact(use: Mapping, reference: Mapping) -> bool:
    """False when the list says which symbols could have been read, not which ones were."""
    named = (reference.get("universes") or {}).get(use.get("universe") or "") or {}
    if use.get("symbols") or named.get("symbols"):
        return True
    return not (use.get("symbols_at_most") or (named.get("members") or {}).get("superset", False))


def _covers(use: Mapping, symbol: str, reference: Mapping) -> str:
    """``yes``, ``no`` or ``possible``: whether a data use read this symbol."""
    known = _symbols(use, reference)
    if known is None:
        return "possible"
    if symbol.upper() not in known:
        return "no"
    return "yes" if _exact(use, reference) else "possible"


def uses(entries: Iterable[Mapping], reference: Optional[Mapping] = None, *, planned: bool = False) -> List[dict]:
    """Every recorded data use, with the record it belongs to.  Superseded records still used their data.

    A registered hypothesis has not read its data yet: its uses are left out
    unless ``planned`` asks for them.  A study still collecting evidence, or
    planned, and without an end date may read any later day.

    ``earliest_possible`` and ``latest_possible`` bound a use whose own dates
    were not recorded: the day the study was decided, and the first day such
    data existed at all (``earliest_possible`` in the reference file).
    """
    floors = {(row["asset"], row["kind"]): row["start"] for row in (reference or {}).get("earliest_possible") or []}
    out = []
    for entry in entries:
        if entry["status"] == "registered" and not planned:
            continue
        open_ended = entry["status"] in ("registered", "collecting")
        for use in (entry.get("research") or {}).get("data_used") or []:
            latest = LAST_DAY if open_ended else entry.get("decided_on") or entry.get("recorded_on") or LAST_DAY
            first = use.get("start") or floors.get((use.get("asset"), use.get("kind"))) or FIRST_DAY
            out.append({**use, "record": entry["id"], "earliest_possible": first,
                        "latest_possible": use.get("end") or max(latest, first)})
    return out


def _next_day(day: str) -> str:
    return LAST_DAY if day >= LAST_DAY else (date.fromisoformat(day) + timedelta(days=1)).isoformat()


def _previous_day(day: str) -> str:
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


COINS = frozenset({"BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "LTC", "BCH", "AVAX", "LINK", "DOT", "UNI", "AAVE", "SHIB"})


def market_symbol(symbol: str) -> Tuple[str, str]:
    """``(symbol, asset)`` as records write them: BTC, BTC-USD, BTCUSD and BTC/USD are all the coin BTC/USD."""
    text = symbol.strip().upper()
    coin = re.fullmatch(r"([A-Z]+)[/-](?:USDT?|USDC)", text)
    name = coin.group(1) if coin else text[:-3] if text.endswith("USD") and text[:-3] in COINS else text
    return (f"{name}/USD", "crypto") if coin or name in COINS else (text, "us_equity")


def data_status(entries: Sequence[Mapping], symbol: str, start: str, end: str, *, asset: str = "us_equity",
                reference: Optional[Mapping] = None) -> dict:
    """Which parts of ``start`` to ``end`` were used for ``symbol``, by which studies.

    ``status`` answers for the whole period, and any overlap counts: ``used``
    when a recorded study read part of it, ``unknown`` when a study that does
    not name its symbols or dates (or a live job that keeps no record here)
    could have, ``untouched`` only when neither is true.  ``protected_holdouts``
    names every reserved or unopened holdout the period touches (its metadata
    only): those must not be read, whatever the status says.
    """
    if not (_is_day(start) and _is_day(end) and start <= end):
        raise RecordError("give a period as two YYYY-MM-DD dates, earliest first")
    reference = load_reference() if reference is None else reference
    symbol = symbol.upper()
    spans = []  # (first day, last day, certain, record or job, kind)
    for use in uses(entries, reference):
        if use.get("asset") != asset:
            continue
        cover = _covers(use, symbol, reference)
        if cover == "no":
            continue
        first, last = use.get("start"), use.get("end")
        if cover == "yes" and first and last:
            spans.append((first, last, True, use["record"], use["kind"]))
        else:
            spans.append((use["earliest_possible"], use["latest_possible"], False, use["record"], use["kind"]))
    for job in reference.get("ongoing_use") or []:
        if job.get("asset") == asset and _covers(job, symbol, reference) != "no":
            spans.append((job.get("start") or FIRST_DAY, LAST_DAY, False, job["name"], job.get("kind")))
    cuts = {start, _next_day(end)}
    for first, last, *_ in spans:
        for edge in (first, _next_day(last)):
            if start < edge <= end:
                cuts.add(edge)
    days = sorted(cuts)
    segments: List[dict] = []
    for first, stop in zip(days, days[1:]):
        last = _previous_day(stop) if stop != LAST_DAY else end
        here = [span for span in spans if span[0] <= first and span[1] >= last]
        sure = sorted({span[3] for span in here if span[2]})
        maybe = sorted({span[3] for span in here if not span[2]} - set(sure))
        status = "used" if sure else ("unknown" if maybe else "untouched")
        segment = {"start": first, "end": last, "status": status, "used_by": sure, "possibly_used_by": maybe,
                   "kinds": sorted({str(span[4]) for span in here if span[2]})}
        previous = segments[-1] if segments else None
        if previous and all(previous[key] == segment[key] for key in ("status", "used_by", "possibly_used_by", "kinds")):
            previous["end"] = last
        else:
            segments.append(segment)
    found = {segment["status"] for segment in segments}
    status = "used" if "used" in found else ("unknown" if "unknown" in found else "untouched")
    protected = [{key: row.get(key) for key in ("name", "state", "start", "end", "note")}
                 for row in reference.get("holdouts") or []
                 if row["state"] in PROTECTED and row["asset"] == asset and _covers(row, symbol, reference) != "no"
                 and (row.get("start") or FIRST_DAY) <= end and (row.get("end") or LAST_DAY) >= start]
    return {"symbol": symbol, "asset": asset, "start": start, "end": end, "status": status, "segments": segments,
            "protected_holdouts": protected}


def data_overview(entries: Sequence[Mapping], *, today: str, start: str = "1990-01-01",
                  reference: Optional[Mapping] = None) -> List[dict]:
    """The used, unknown and untouched periods of each group of symbols, shown on one member of the group.

    A group is a named symbol list without the symbols of the lists before it;
    the last two rows stand for everything no list names.
    """
    reference = load_reference() if reference is None else reference
    rows, seen = [], set()
    for name, item in (reference.get("universes") or {}).items():
        found = _symbols({"universe": name}, reference)
        fresh = sorted((found or frozenset()) - seen)
        if fresh:
            rows.append((name, item.get("title") or name, "us_equity", fresh[0], len(fresh)))
        seen |= set(fresh)
    listed = {(use.get("asset"), symbol.upper()) for use in uses(entries, reference) for symbol in use.get("symbols") or []}
    for asset, symbol in sorted(listed):
        if asset == "crypto":
            rows.append((symbol, symbol, asset, symbol, 1))
    rows += [("other_us", "any US stock or ETF on none of these lists", "us_equity", "(OTHER)", None),
             ("other_crypto", "any other cryptocurrency", "crypto", "(OTHER)", None)]
    return [{"group": name, "title": title, "asset": asset, "example": symbol, "symbols": size,
             "segments": [{key: part[key] for key in ("start", "end", "status")} for part in
                          joined(data_status(entries, symbol, start, today, asset=asset, reference=reference)["segments"])]}
            for name, title, asset, symbol, size in rows]


def joined(segments: Sequence[Mapping]) -> List[dict]:
    """Neighbouring periods with the same status as one."""
    out: List[dict] = []
    for part in segments:
        if out and out[-1]["status"] == part["status"]:
            last = out[-1]
            last["end"] = part["end"]
            for key in ("used_by", "possibly_used_by", "kinds"):
                last[key] = sorted(set(last[key]) | set(part[key]))
        else:
            out.append(dict(part))
    return out


def _overlap(a: Mapping, b: Mapping, reference: Mapping) -> str:
    """``yes``, ``no`` or ``possible``: whether two data uses share a symbol and a day."""
    if a.get("asset") != b.get("asset"):
        return "no"
    first_a, first_b = a["earliest_possible"], b["earliest_possible"]
    last_a, last_b = a["latest_possible"], b["latest_possible"]
    if max(first_a, first_b) > min(last_a, last_b):
        return "no"
    dates_known = all(use.get("start") and use.get("end") for use in (a, b))
    left, right = _symbols(a, reference), _symbols(b, reference)
    if left is None or right is None:
        return "possible"
    if not left & right:
        return "no"
    return "yes" if dates_known and _exact(a, reference) and _exact(b, reference) else "possible"


_STRENGTH = {"no": 0, "possible": 1, "yes": 2}


def records_overlap(a: Mapping, b: Mapping, reference: Mapping) -> str:
    """Whether two studies read, or plan to read, the same symbol on the same day."""
    best = "no"
    for left in uses([a], reference, planned=True):
        for right in uses([b], reference, planned=True):
            found = _overlap(left, right, reference)
            if _STRENGTH[found] > _STRENGTH[best]:
                best = found
    return best


def inherited(entries: Sequence[Mapping], entry: Mapping, *, reference: Optional[Mapping] = None) -> dict:
    """The searches already run on this study's data when it was decided.

    A later study on the same data is one more look at it, so its result has
    to be read against every earlier look, not only its own trials.  Studies
    decided on the same day are listed apart: their order is not recorded.
    """
    reference = load_reference() if reference is None else reference
    when = entry.get("decided_on") or entry.get("recorded_on")
    groups: Dict[str, List[Mapping]] = {"sure": [], "possible": [], "same_day": []}
    for other in entries:
        if other["id"] == entry["id"] or not other.get("decided_on") or (when and other["decided_on"] > when):
            continue
        overlap = records_overlap(entry, other, reference)
        if overlap == "no":
            continue
        if other["decided_on"] == when:
            groups["same_day"].append(other)
        else:
            groups["sure" if overlap == "yes" else "possible"].append(other)
    own = {search["id"] for search in (entry.get("research") or {}).get("searches") or []}

    def total(chosen: List[Mapping]) -> dict:
        ids = {search["id"] for other in chosen for search in (other.get("research") or {}).get("searches") or []}
        counted = count_searches(entries, only=sorted(ids - own))
        return {"records": sorted(other["id"] for other in chosen), "at_least": counted["at_least"],
                "at_most": counted["at_most"], "size_not_recorded": counted["size_not_recorded"]}

    return {"same_data": total(groups["sure"]), "possibly_same_data": total(groups["possible"]),
            "decided_the_same_day": total(groups["same_day"]),
            "same_family": total([other for other in groups["sure"] if other["family"] == entry["family"]])}


# --------------------------------------------------------------- duplicates

# Tags that say how a study was done, not what it tested: sharing only these means nothing.
METHOD_TAGS = frozenset({"evaluation_method", "attribution", "universe", "costs", "execution", "retraining"})


def _parameter(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return sorted((json.dumps(_parameter(item), sort_keys=True) for item in value))
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return float(value)
    return str(value).strip().lower()


def compare(a: Mapping, b: Mapping, *, reference: Optional[Mapping] = None, aliases: Optional[Mapping] = None) -> dict:
    """Four answers and what they add up to.

    ``family``: same name after ``family_aliases``.  ``signal``: same when the
    tag sets are equal, similar when at least half of all their tags are
    shared; tags that name a method and not an idea (``METHOD_TAGS``) are left
    out, and with none left it is unknown.  ``parameters``: same when every
    setting both name has the same value and at least two do, different when
    any shared setting differs, unknown otherwise.  ``data``: whether they
    share a symbol and a day.

    ``duplicate`` needs all four.  ``possible duplicate`` needs the same
    family, data that overlaps or may overlap, no setting known to differ, and
    either the same settings or, when those are not comparable, the same signal
    with at least two tags (one shared word such as "news" is not a match).
    ``variant`` is the same family and signal on such data with a setting that
    differs.  Anything else is ``different``.
    """
    reference = load_reference() if reference is None else reference
    aliases = aliases or {}
    left, right = a.get("research") or {}, b.get("research") or {}
    family = "same" if aliases.get(a["family"], a["family"]) == aliases.get(b["family"], b["family"]) else "different"
    tags_a, tags_b = (set((side.get("signal") or {}).get("tags") or []) - METHOD_TAGS for side in (left, right))
    shared, union = tags_a & tags_b, tags_a | tags_b
    if not tags_a or not tags_b:
        signal = "unknown"
    else:
        signal = "same" if tags_a == tags_b else ("similar" if 2 * len(shared) >= len(union) else "different")
    settings_a, settings_b = left.get("parameters"), right.get("parameters")
    both: List[str] = []
    differing: List[str] = []
    if isinstance(settings_a, Mapping) and isinstance(settings_b, Mapping):
        both = sorted(set(settings_a) & set(settings_b))
        differing = [key for key in both if _parameter(settings_a[key]) != _parameter(settings_b[key])]
    parameters = "different" if differing else ("same" if len(both) >= 2 else "unknown")
    data = records_overlap(a, b, reference)
    if family == "same" and signal == "same" and parameters == "same" and data == "yes":
        verdict = "duplicate"
    elif family == "same" and data != "no" and parameters != "different" and (
            (signal == "same" and (parameters == "same" or len(shared) >= 2)) or (signal == "similar" and parameters == "same")):
        verdict = "possible duplicate"
    elif family == "same" and data != "no" and signal == "same" and parameters == "different":
        verdict = "variant"
    else:
        verdict = "different"
    return {"a": a["id"], "b": b["id"], "verdict": verdict, "family": family, "signal": signal,
            "shared_tags": sorted(shared), "parameters": parameters, "same_settings": [k for k in both if k not in differing],
            "differing_settings": differing, "data": data}


def duplicates(entries: Sequence[Mapping], *, only: Optional[str] = None, register: Optional[Mapping] = None,
               verdicts: Sequence[str] = ("duplicate", "possible duplicate")) -> List[dict]:
    aliases = (register or {}).get("family_aliases") or {}
    live = [entry for entry in current(entries) if entry.get("research")]
    out = []
    for index, a in enumerate(live):
        for b in live[index + 1:]:
            if only is not None and only not in (a["id"], b["id"]):
                continue
            found = compare(a, b, aliases=aliases)
            if found["verdict"] in verdicts:
                out.append(found)
    order = {"duplicate": 0, "possible duplicate": 1, "variant": 2}
    return sorted(out, key=lambda item: (order.get(item["verdict"], 3), item["a"], item["b"]))


def reruns(entries: Sequence[Mapping]) -> List[dict]:
    """Searches whose every rule an earlier search had already counted: the same rules, looked at again.

    This is what the studies' own sources say (``reuses`` with ``all``), not a
    similarity.  A re-run on new data can be worth doing; it is not a new idea.
    """
    searches = all_searches(entries)
    out = []
    for name, search in searches.items():
        earlier = [reuse["search"] for reuse in search.get("reuses") or [] if reuse.get("all")]
        if earlier:
            out.append({"search": name, "configurations": search.get("configurations"), "records": search["records"],
                        "counted_in": earlier,
                        "first_records": sorted({record for item in earlier if item in searches
                                                 for record in searches[item]["records"]})})
    return sorted(out, key=lambda item: item["search"])


# ----------------------------------------------------------- row-level trials

def load_trials(reference: Optional[Mapping] = None) -> List[dict]:
    """The individually recorded trials of the big sweeps, one row per configuration.

    Read from the sweep's own result file, whose hash is checked, so nothing
    is copied and an altered file is refused.  Empty when the file is not on
    this machine (the published app does not need it).
    """
    reference = load_reference() if reference is None else reference
    out: List[dict] = []
    for source in reference.get("trial_files") or []:
        path = REPO / source["file"]
        if not path.is_file():
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != source["sha256"]:
            raise RecordError(f"{source['file']} is not the file the memory was built from")
        rows: Dict[str, dict] = {}
        for row in csv.DictReader(gzip.decompress(raw).decode("utf-8").splitlines()):
            cost = f"{float(row['cost_bps']):g}"
            trial = rows.setdefault(row["id"], {
                "search": source["search"], "id": row["id"], "rule_id": row["base_id"], "family": row["family"],
                "universe": row["universe"], "gate": row["gate"], "description": row["description"],
                "trades": int(float(row["trades"] or 0)), "net_bps": {}, "excess_t": {}, "clustered_t": {},
                "source": source["file"], "_result": []})
            for name, column in (("net_bps", "mean_bps"), ("excess_t", "excess_t"), ("clustered_t", "clustered_t")):
                trial[name][cost] = round(float(row[column]), 4) if row[column] else None
            trial["_result"].append((row["trades"], row["net_sum"], row["mean_bps"], row["max_dd"]))
        out.extend(rows.values())
    return out


def identical_trials(trials: Sequence[Mapping]) -> List[List[str]]:
    """Trials of one symbol group whose trades and results are the same to the last digit: one test under several names."""
    groups: Dict[tuple, List[str]] = {}
    for trial in trials:
        if trial["trades"]:
            groups.setdefault((trial["search"], trial["universe"], tuple(trial["_result"])), []).append(trial["id"])
    return sorted(ids for ids in groups.values() if len(ids) > 1)


# ------------------------------------------------------------------- lookup

_STOP = frozenset("a an and any are as at be been buy buying by can do does for from has have if in into is it its more "
                  "not of on or our out over so some stock stocks than that the their them then this to try trade "
                  "trading use using we what when which will with would strategy strategies idea test testing".split())


def _stem(word: str) -> str:
    for ending, replacement in (("ies", "y"), ("sses", "ss"), ("s", "")):
        if len(word) > 3 and word.endswith(ending) and not word.endswith("ss"):
            return word[: -len(ending)] + replacement
    return word


def words(text: str) -> List[str]:
    return [_stem(word) for word in re.findall(r"[a-z0-9]+", str(text).lower().replace("_", " "))
            if word not in _STOP]


def concepts_in(text: str, reference: Mapping) -> List[dict]:
    """The named ideas (``research-reference.json`` concepts) a question mentions."""
    flat = f" {' '.join(words(text))} "
    out = []
    for concept in reference.get("concepts") or []:
        hits = [term for term in concept["terms"] if words(term) and f" {' '.join(words(term))} " in flat]
        if hits:
            out.append({**concept, "matched": hits})
    return out


def _document(entry: Mapping) -> Dict[str, List[str]]:
    research = entry.get("research") or {}
    signal = research.get("signal") or {}
    data = " ".join(" ".join([str(use.get("universe") or ""), " ".join(use.get("symbols") or [])])
                    for use in research.get("data_used") or [])
    return {"name": words(f"{entry['title']} {entry['family']} {entry['id']} {' '.join(signal.get('tags') or [])}"),
            "idea": words(f"{entry.get('hypothesis') or ''} {signal.get('text') or ''}"),
            "data": words(f"{entry.get('data') or ''} {data}"),
            "outcome": words(f"{entry.get('result') or ''} {entry.get('why') or ''}")}


_WEIGHTS = {"name": 4.0, "idea": 2.0, "data": 1.0, "outcome": 0.5}


def _has_concept(entry: Mapping, concept: Mapping, reference: Mapping) -> bool:
    research = entry.get("research") or {}
    if concept["kind"] == "data":
        for use in research.get("data_used") or []:
            if use.get("universe") in (concept.get("universes") or []):
                return True
            known = {str(symbol).upper() for symbol in use.get("symbols") or []}
            wanted = {symbol for name in concept.get("universes") or []
                      for symbol in ((reference.get("universes") or {}).get(name) or {}).get("symbols") or []}
            if known and wanted and len(known & wanted) * 2 >= len(wanted):
                return True
            # A study on a list that holds the whole group tested it too, inside a wider pool.
            named = ((reference.get("universes") or {}).get(use.get("universe") or "") or {}).get("symbols") or []
            if wanted and wanted <= set(named):
                return True
        text = f" {' '.join(_document(entry)['name'] + _document(entry)['data'])} "
        return any(f" {' '.join(words(term))} " in text for term in concept["terms"])
    if entry["family"] in (concept.get("families") or []):
        return True
    return bool(set((research.get("signal") or {}).get("tags") or []) & set(concept.get("tags") or []))


def _only(entry: Mapping, concept: Mapping) -> bool:
    return any(use.get("universe") in (concept.get("universes") or [])
               for use in (entry.get("research") or {}).get("data_used") or [])


def lookup(question: str, register: Optional[Mapping] = None, *, reference: Optional[Mapping] = None,
           trials: Optional[Sequence[Mapping]] = None, limit: int = 8) -> dict:
    """What is already known about an idea: prior attempts, verdicts, the search count and the closed families.

    A record is a direct match when it holds every idea and data group the
    question names, and related when it holds one of the ideas on other data.
    Without a named idea the words alone decide.
    """
    register = register or load_register()
    reference = load_reference() if reference is None else reference
    entries = register["entries"]
    live = current(entries)
    named = concepts_in(question, reference)
    ideas = [item for item in named if item["kind"] == "idea"]
    groups = [item for item in named if item["kind"] == "data"]
    asked = list(dict.fromkeys(words(question)))
    documents = {entry["id"]: _document(entry) for entry in live}
    spread = {word: sum(1 for doc in documents.values() if any(word in part for part in doc.values())) for word in asked}
    scored = []
    for entry in live:
        doc = documents[entry["id"]]
        score = 0.0
        matched = []
        for word in asked:
            best = max((_WEIGHTS[part] for part, tokens in doc.items() if word in tokens), default=0.0)
            if best:
                score += best * math.log(1 + len(live) / (1 + spread[word]))
                matched.append(word)
        idea_hits = [item["name"] for item in ideas if _has_concept(entry, item, reference)]
        data_hits = [item["name"] for item in groups if _has_concept(entry, item, reference)]
        score += 6.0 * len(idea_hits) + 3.0 * len(data_hits)
        score += 3.0 * sum(1 for item in groups if _only(entry, item))  # on exactly the data asked about
        if (entry.get("research") or {}).get("kind") in ("measurement", "strategy_disposition"):
            score /= 2.0  # not a test of the idea
        if not (entry.get("research") or {}).get("data_used"):
            score /= 2.0  # nothing was run
        if ideas:
            if not idea_hits:
                continue
            relation = "direct" if len(idea_hits) == len(ideas) and len(data_hits) == len(groups) else "related"
        elif groups and not [word for word in asked if word in matched and not any(
                word in words(term) for item in groups for term in item["terms"])]:
            if not data_hits:
                continue
            relation = "related"
        else:
            if not matched or len(matched) * 2 < len(asked):
                continue
            relation = "direct" if len(matched) == len(asked) else "related"
        scored.append((relation != "direct", -score, entry["id"], {
            "relation": relation, "score": round(score, 2), "matched_words": matched,
            "matched_ideas": idea_hits + data_hits, "entry": entry}))
    scored.sort(key=lambda item: item[:3])
    hits = [item[3] for item in scored]
    direct = [hit for hit in hits if hit["relation"] == "direct"]
    # The families the idea belongs to and those of its direct matches; a merely related record's family is not the answer.
    families = list(dict.fromkeys([family for item in ideas for family in item.get("families") or []]
                                  + [hit["entry"]["family"] for hit in (direct or hits)]))
    closed = closed_families(register)
    search_ids = {search["id"] for hit in hits for search in (hit["entry"].get("research") or {}).get("searches") or []}
    direct_ids = {search["id"] for hit in direct for search in (hit["entry"].get("research") or {}).get("searches") or []}
    rows = _trial_summary(trials or [], ideas, groups) if (ideas or groups) else None
    return {
        "question": question, "ideas": [item["name"] for item in ideas], "data_groups": [item["name"] for item in groups],
        "direct": direct[:limit], "related": [hit for hit in hits if hit["relation"] != "direct"][:limit],
        "direct_total": len(direct), "related_total": len(hits) - len(direct),
        "verdicts": {status: sum(1 for hit in hits if hit["entry"]["status"] == status) for status in STATUSES},
        "searched": count_searches(entries, only=sorted(search_ids)),
        "searched_direct": count_searches(entries, only=sorted(direct_ids)),
        "closed_families": {family: closed[family] for family in families if family in closed},
        "idea_families": [family for item in ideas for family in item.get("families") or []],
        "open_families": [family for family in families if family not in closed],
        "trials": rows, "found": bool(hits),
    }


def _trial_summary(trials: Sequence[Mapping], ideas: Sequence[Mapping], groups: Sequence[Mapping]) -> Optional[dict]:
    families = {family for item in ideas for family in item.get("trial_families") or []}
    universes = {name for item in groups for name in item.get("trial_universes") or []}
    if (ideas and not families) or (groups and not universes) or not trials:
        return None
    chosen = [trial for trial in trials if (not families or trial["family"] in families)
              and (not universes or trial["universe"] in universes)]
    return summarize_trials(chosen)


def summarize_trials(trials: Sequence[Mapping]) -> dict:
    out: dict = {"trials": len(trials), "with_trades": sum(1 for trial in trials if trial["trades"]), "costs": {},
                 "sources": sorted({trial["source"] for trial in trials}),
                 "families": sorted({trial["family"] for trial in trials}),
                 "universes": sorted({trial["universe"] for trial in trials})}
    for cost in sorted({cost for trial in trials for cost in trial["net_bps"]}, key=float):
        traded = [trial for trial in trials if trial["trades"]]
        net = sorted(trial["net_bps"][cost] for trial in traded if trial["net_bps"].get(cost) is not None)
        if not net:
            continue
        middle = len(net) // 2
        median = net[middle] if len(net) % 2 else (net[middle - 1] + net[middle]) / 2
        out["costs"][cost] = {
            "median_net_bps": round(median, 1), "positive": sum(1 for value in net if value > 0), "of": len(net),
            "beat_holding_t2": sum(1 for trial in traded if trial["trades"] >= 100
                                   and (trial["excess_t"].get(cost) or 0) >= 2.0)}
    return out


# ------------------------------------------------------------------- adding

def template(record_id: str, *, today: str, status: str = "registered") -> dict:
    """A record to fill in.  ``registered`` is a hypothesis written down before it is tested."""
    cited = {"text": "", "source": "reports/<file>.md", "quote": "<the source's exact words>"}
    return {
        "id": record_id, "recorded_on": today, "origin": "session", "supersedes": None,
        # A decided study must say so itself: null is refused until someone chooses.
        "counts_toward_closure": None if status in ("passed", "failed", "inconclusive") else False,
        "family": "", "title": "", "hypothesis": "", "data": "", "status": status,
        "result": "not tested yet", "why": "not tested yet", "decided_on": None, "next_decision": None,
        "strategy_types": [], "revisit_if": "not decided yet", "new_evidence": None,
        "sources": {"reports": [], "notes": None, "pr": None},
        "research": {
            "kind": "hypothesis_test", "tried_because": dict(cited), "signal": {"tags": [], "text": ""}, "parameters": {},
            "searches": [{"id": record_id, "configurations": 1, "unit": "one pre-registered rule", "basis": "stated",
                          "derivation": None, "reuses": [], "source": cited["source"], "quote": cited["quote"]}],
            "data_used": [{"asset": "us_equity", "universe": "", "symbols": None, "start": None, "end": None,
                           "kind": "daily_bars", "role": "in-sample", "source": cited["source"], "quote": cited["quote"]}],
            "disposition": {"state": NOT_RECORDED}, "uncertain": [],
            # A registered hypothesis has no result to cite yet.
            "evidence": {} if status == "registered" else {
                key: {"source": cited["source"], "quote": cited["quote"]} for key in ("result", "why", "revisit_if")},
        },
    }


def closed_family_problems(record: Mapping, register: Mapping) -> List[str]:
    """A hypothesis registered in a closed family has to say what is new since it closed."""
    if record["status"] != "registered" or str(record.get("new_evidence") or "").strip():
        return []
    earlier = {**register, "entries": [entry for entry in register["entries"] if entry["id"] != record["id"]
                                       and (entry.get("decided_on") or LAST_DAY) <= record["recorded_on"]]}
    closure = family_closure(record["family"], register=earlier)
    if not closure or not closure["closed"]:
        return []
    return [f"family {closure['family']} is closed by {', '.join(closure['entries'])}: "
            "say in new_evidence what is known now that was not known then"]


def add_record(record: Mapping, *, register: Optional[Mapping] = None, records_dir: Path = RECORDS_DIR,
               root: Path = REPO, write: bool = True) -> dict:
    """Check a new record and write it as its own file.  Refuses to overwrite; returns what it resembles."""
    register = register or load_register()
    problems = record_problems(record)
    known = {entry["id"] for entry in register["entries"]}
    if record.get("id") in known:
        problems.append(f"{record['id']} already exists; to correct it add a new record that supersedes it")
    if record.get("supersedes") and record["supersedes"] not in known:
        problems.append(f"supersedes names unknown record {record['supersedes']!r}")
    elif record.get("supersedes"):
        target = next(entry for entry in register["entries"] if entry["id"] == record["supersedes"])
        problems += [problem for problem in [_closure_dropped(record, target)] if problem]
    if record.get("supersedes") in superseded(register["entries"]):
        problems.append(f"{record['supersedes']} was already superseded by "
                        f"{superseded(register['entries'])[record['supersedes']]}; supersede that one")
    if not problems:
        problems += closed_family_problems(record, register)
        problems += check_quotes([record], root)
        for report in (record["sources"].get("reports") or []):
            if not (Path(root) / report).is_file():
                problems.append(f"{report} does not exist")
        entries = [*register["entries"], record]
        try:
            count_searches(entries)
        except RecordError as exc:
            problems.append(str(exc))
        searches = all_searches(register["entries"])
        for search in record["research"]["searches"]:
            for reuse in search.get("reuses") or []:
                if reuse["search"] not in searches:
                    problems.append(f"search {search['id']} re-uses unknown search {reuse['search']!r}")
    if problems:
        raise RecordError("; ".join(problems), problems)
    path = Path(records_dir) / f"{record['id']}.json"
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as handle:
            handle.write(dump(record))
    aliases = register.get("family_aliases") or {}
    similar = [compare(record, other, aliases=aliases) for other in current(register["entries"]) if other.get("research")]
    return {"path": str(path), "written": write,
            "similar": [item for item in similar if item["verdict"] in ("duplicate", "possible duplicate", "variant")],
            "closure": family_closure(record["family"], register=register)}


def dump(record: Mapping) -> str:
    return json.dumps(record, indent=1, ensure_ascii=False) + "\n"


# ---------------------------------------------------------- unregistered work

def unregistered(register: Mapping, root: Path = REPO) -> List[str]:
    """Written-up work that no entry cites and no list explains.

    Looks at every report, every folder of report data and every folder of
    research notes.  ``not_hypotheses`` lists the reports that are not studies.
    """
    root = Path(root)
    cited = set()
    for entry in register["entries"]:
        sources = entry.get("sources") or {}
        cited.update(sources.get("reports") or [])
        if sources.get("notes"):
            cited.add(sources["notes"].rstrip("/"))
        cited.update(str(fact["source"]) for _, fact in cited_facts(entry))
    listed = {key.rstrip("/") for key in register.get("not_hypotheses") or {}}
    out = []
    for path in sorted((root / "reports").glob("*.md")):
        name = path.relative_to(root).as_posix()
        if name not in cited and name not in listed:
            out.append(name)
    folders = [path for base in ("reports", "research_notes") if (root / base).is_dir()
               for path in sorted((root / base).iterdir()) if path.is_dir()]
    for path in folders:
        name = path.relative_to(root).as_posix()
        # A data folder named after a registered report belongs to that report.
        if name in listed or name in cited or f"{name}.md" in cited | listed \
                or any(item.startswith(f"{name}/") for item in cited):
            continue
        out.append(f"{name}/")
    return out
