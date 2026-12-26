"""The research memory: cited records, search counts, used data, duplicates, and the offline lookup."""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.services import research_memory as rm

REPO = Path(__file__).resolve().parents[4]
CLI = REPO / "scripts" / "research_memory.py"
REFERENCE = {
    "universes": {"etfs": {"title": "two ETFs", "symbols": ["SPY", "XLK"]},
                  "index_members": {"members": {"file": "members.csv", "column": "ticker", "superset": True}}},
    "holdouts": [{"name": "kept back", "state": "not opened", "asset": "us_equity", "universe": None, "symbols": ["SPY"],
                  "start": "2024-01-01", "end": "2024-12-31", "note": "n", "source": "s", "quote": "q" * 9, "scope": "SPY"}],
    "ongoing_use": [], "concepts": [
        {"name": "momentum", "kind": "idea", "terms": ["momentum"], "families": ["trend"], "tags": ["momentum"], "trial_families": ["b"]},
        {"name": "sector ETFs", "kind": "data", "terms": ["sector etf"], "universes": ["etfs"], "trial_universes": ["sector_etfs"]}],
}


@pytest.fixture(scope="module")
def register():
    return rm.load_register()


def _use(**change):
    return {"asset": "us_equity", "universe": "etfs", "symbols": None, "start": "2010-01-01", "end": "2020-12-31",
            "kind": "daily_bars", "role": "in-sample", "source": "reports/a.md", "quote": "from 2010 to 2020", **change}


def _search(name, count, **change):
    return {"id": name, "configurations": count, "unit": "one rule", "basis": "stated" if count else rm.NOT_RECORDED,
            "derivation": None, "reuses": [], "source": "reports/a.md", "quote": "we tried the rules", **change}


def _record(name, *, family="trend", status="failed", searches=(), data=None, tags=("momentum", "sector"), parameters=None,
            decided="2026-01-02", **change):
    fact = {"text": "t", "source": "reports/a.md", "quote": "we tried the rules"}
    return {
        "id": name, "recorded_on": "2026-01-02", "origin": "session", "supersedes": None, "counts_toward_closure": True,
        "family": family, "title": f"Study {name}", "hypothesis": "It pays.", "data": "etfs", "status": status, "result": "No.",
        "why": "Costs.", "decided_on": decided, "next_decision": None, "strategy_types": [], "revisit_if": "New data.",
        "new_evidence": None, "sources": {"reports": ["reports/a.md"], "notes": None, "pr": None},
        "research": {"kind": "hypothesis_test", "tried_because": fact, "signal": {"tags": list(tags), "text": "buy the strongest"},
                     "parameters": parameters or {"lookback": 20, "hold": 5}, "searches": list(searches),
                     "data_used": [_use()] if data is None else data,
                     "disposition": {"state": "dropped", **fact}, "uncertain": [],
                     "evidence": {key: {"source": fact["source"], "quote": fact["quote"]} for key in ("result", "why", "revisit_if")}},
        **change}


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "a.md").write_text("Here we tried the rules\nfrom 2010 to 2020.\n")
    return tmp_path


# ------------------------------------------------------------ the packaged records

def test_every_packaged_record_is_complete_and_quotes_its_source_word_for_word(register):
    entries = register["entries"]
    assert len(entries) >= 230 and all(entry.get("research") for entry in entries)
    assert rm.check_quotes(entries) == []
    for entry in entries:
        assert rm.research_problems(entry["research"], status=entry["status"]) == [], entry["id"]
    reference = rm.load_reference()
    for row in [*reference["holdouts"], *reference["ongoing_use"], *reference["earliest_possible"]]:
        assert rm.check_quotes([{"id": row.get("name") or row["kind"], "research": {"uncertain": [row]}}]) == []


def test_backfilled_records_never_change_what_admission_allows(register):
    alone = json.loads(rm.REGISTER_FILE.read_text(encoding="utf-8"))
    originals = {entry["id"]: entry.get("supersedes") or entry["id"] for entry in register["entries"]}

    def answer(closure):
        """The decision and the studies behind it; a correcting record stands for the entry it replaces."""
        return closure and {**closure, "entries": sorted(originals[name] for name in closure["entries"])}

    closed = {family: sorted(originals[name] for name in ids) for family, ids in rm.closed_families(register).items()}
    assert closed == {family: sorted(ids) for family, ids in rm.closed_families(alone).items()}
    names = {entry["family"] for entry in register["entries"]} | set(register["family_aliases"])
    for family in names:
        now, before = (answer(rm.family_closure(family, register=each)) for each in (register, alone))
        assert now == before, family
    assert all(entry["counts_toward_closure"] is False for entry in register["entries"] if entry.get("origin") == "backfill")


def test_the_entries_that_contradicted_their_report_are_corrected_and_kept(register):
    entries = {entry["id"]: entry for entry in register["entries"]}
    corrected = [entry for entry in register["entries"] if entry["id"].endswith("-corrected-20261226")]
    assert len(corrected) == 11
    for entry in corrected:
        old = entries[entry["supersedes"]]
        # The verdict, the family and the searches stand; only the wording that the report contradicts changed.
        assert all(entry[key] == old[key] for key in ("status", "family", "title", "decided_on", "strategy_types", "sources"))
        assert entry["research"]["searches"] == old["research"]["searches"] and entry["counts_toward_closure"] is True
        assert entry["research"]["evidence"]["result"]["quote"] and entry["research"]["evidence"]["why"]["quote"]
    assert "4 index ETFs" in entries["trend-filter-200-corrected-20261226"]["data"]
    assert "45 paper symbols" in entries["trend-filter-200"]["data"]  # the old text is still readable


def test_the_packaged_counts_add_up_and_do_not_count_a_rule_twice(register):
    counted = rm.count_searches(register["entries"])
    families = counted["families"].values()
    assert sum(row["at_most"] for row in families) == counted["at_most"]
    assert sum(row["at_least"] for row in families) <= counted["at_least"] <= counted["at_most"] < counted["looks"]
    searches = rm.all_searches(register["entries"])
    for name, search in searches.items():
        for reuse in search["reuses"]:
            assert reuse["search"] in searches, name
    # The sweep's 3,104 trials already hold the library's 350 rules and the nine hand-written strategies.
    sweep = searches["local-sweep-20261110"]
    assert sweep["configurations"] == 3104 == sum(sweep["by_family"].values())
    assert rm._new_configurations(sweep, searches)[2] == 3104 - 264 - 24 - 54 - 8 - 9
    dip = rm.count_searches(register["entries"], only=["local-sweep-20261110", "dip-rules-full-market-20261112"])
    assert (dip["at_least"], dip["at_most"], dip["looks"]) == (3104, 3104, 3106)


def test_the_sweep_trials_are_individually_searchable():
    trials = rm.load_trials()
    assert len(trials) == 3104 == len({trial["id"] for trial in trials})
    one = next(trial for trial in trials if trial["id"] == "0772422b16:adx_trend_up")
    assert one["net_bps"] == pytest.approx({"11": 11.084, "25": -16.908}, abs=0.001)
    assert one["trades"] == 17 and one["universe"] == "index_etfs" and "rsi_2 < 5" in one["description"]
    # The sweep's own report counts 48 and 6 trials that beat holding; a t of 1.998 is not 2.
    costs = rm.summarize_trials(trials)["costs"]
    assert (costs["11"]["beat_holding_t2"], costs["25"]["beat_holding_t2"]) == (48, 6)
    same = rm.identical_trials(trials)
    assert len(same) == 74 and sum(len(group) - 1 for group in same) == 80
    broken = {"trial_files": [{**rm.load_reference()["trial_files"][0], "sha256": "0" * 64}]}
    with pytest.raises(rm.RecordError, match="is not the file"):
        rm.load_trials(broken)


# ------------------------------------------------------------------------ counting

def test_counting_subtracts_reuse_and_baselines_and_never_guesses_an_unknown_size():
    first = _record("first", searches=[_search("grid", 10)])
    again = _record("again", searches=[_search("grid-again", 4, reuses=[{"search": "grid", "all": True}])])
    wider = _record("wider", family="other", searches=[_search("wide", 30, baseline_arms=1, reuses=[
        {"search": "grid", "configurations": 10}])])
    counted = rm.count_searches([first, again, wider])
    assert (counted["at_least"], counted["at_most"], counted["looks"], counted["searches"]) == (29, 29, 44, 3)
    assert counted["families"]["other"]["at_most"] == 19 and counted["families"]["trend"]["at_most"] == 10
    # The same search cited by two records is one search; two different sizes for it are refused.
    assert rm.count_searches([first, _record("cites", searches=[_search("grid", 10)])])["at_most"] == 10
    with pytest.raises(rm.RecordError, match="two sizes"):
        rm.count_searches([first, _record("cites", searches=[_search("grid", 11)])])
    # An overlap of unknown size makes a range; a search of unknown size is listed and never added.
    vague = _record("vague", searches=[_search("maybe", 25, reuses=[{"search": "grid", "configurations": None}])])
    lost = _record("lost", searches=[_search("lost", None)])
    counted = rm.count_searches([first, vague, lost])
    assert (counted["at_least"], counted["at_most"], counted["size_not_recorded"]) == (25, 35, ["lost"])
    # Readings per symbol and arms of a method check are shown beside the total.
    aside = _record("aside", searches=[_search("cells", 500, tally="symbol_cells"), _search("judges", 4, tally="method")])
    counted = rm.count_searches([first, aside])
    assert counted["at_most"] == 10 and counted["not_in_total"] == {"symbol_cells": 500, "method": 4}


def test_a_later_study_on_the_same_data_shows_the_searches_it_inherits():
    first = _record("first", searches=[_search("grid", 10)], decided="2026-01-01")
    elsewhere = _record("elsewhere", searches=[_search("far", 7)], decided="2026-01-01", data=[_use(universe=None, symbols=["GLD"])])
    unnamed = _record("unnamed", searches=[_search("dim", 3)], decided="2026-01-01", data=[_use(universe="some stocks")])
    after = _record("after", searches=[_search("late", 5)], decided="2026-03-01")
    later = _record("later", searches=[_search("one", 1)], decided="2026-02-01")
    found = rm.inherited([first, elsewhere, unnamed, after, later], later, reference=REFERENCE)
    assert found["same_data"]["records"] == ["first"] and found["same_data"]["at_most"] == 10
    assert found["possibly_same_data"]["records"] == ["unnamed"] and found["same_family"]["at_most"] == 10


# ----------------------------------------------------------------------- used data

def test_any_overlap_is_used_and_anything_undocumented_is_unknown_never_untouched():
    entries = [_record("known"), _record("written-down", status="registered", decided=None, data=[_use(start="1990-01-01")])]

    def status(symbol, start, end, extra=()):
        return rm.data_status([*entries, *extra], symbol, start, end, reference=REFERENCE)["status"]

    assert status("spy", "2020-12-31", "2023-01-01") == "used"  # one shared day is enough
    assert status("SPY", "2021-01-01", "2023-01-01") == "untouched" == status("GLD", "2010-01-01", "2020-01-01")
    minutes = _record("minutes", data=[_use(kind="minute_bars", start="2021-01-01", end="2021-06-30")])
    assert status("SPY", "2021-01-01", "2021-12-31", [minutes]) == "used"  # another bar type is the same market data
    for vague in (_use(universe="some stocks", start="2021-01-01", end="2021-12-31"), _use(start=None, end="2021-12-31"),
                  _use(start="2021-01-01", end=None)):
        assert status("SPY", "2021-02-01", "2021-03-01", [_record("vague", data=[vague])]) == "unknown"
    # A use without an end reaches no further than the day the study was decided.
    open_ended = _record("open", data=[_use(universe="some stocks", start="2021-01-01", end=None)], decided="2021-06-01")
    assert status("GLD", "2021-06-02", "2021-12-31", [open_ended]) == "untouched"
    job = {**REFERENCE, "ongoing_use": [{"name": "job", "asset": "us_equity", "universe": "etfs", "start": "2022-01-01"}]}
    assert rm.data_status(entries, "SPY", "2030-01-01", "2030-02-01", reference=job)["status"] == "unknown"
    # A limited but unnamed use can only touch what it was limited to.
    limited = _record("limited", data=[_use(universe="active symbols", symbols_at_most=["AAPL"], start=None, end=None)])
    assert status("AAPL", "2009-01-01", "2009-02-01", [limited]) == "unknown"
    assert status("GLD", "2009-01-01", "2009-02-01", [limited]) == "untouched"
    # A study still collecting may read any later day.
    running = _record("running", status="collecting", decided=None, data=[_use(universe=None, symbols=["TLT"], start="2025-01-01", end=None)])
    assert status("TLT", "2030-01-01", "2030-02-01", [running]) == "unknown"
    assert status("TLT", "2024-01-01", "2024-12-31", [running]) == "untouched"
    # A superseded record still used its data.
    fixed = _record("fixed", supersedes="known", data=[_use(start="2015-01-01")])
    assert status("SPY", "2010-01-01", "2010-02-01", [fixed]) == "used"


def test_an_unopened_holdout_is_named_whatever_the_status_says():
    found = rm.data_status([], "SPY", "2024-06-01", "2024-07-01", reference=REFERENCE)
    assert found["status"] == "untouched" and [row["name"] for row in found["protected_holdouts"]] == ["kept back"]
    assert rm.data_status([], "GLD", "2024-06-01", "2024-07-01", reference=REFERENCE)["protected_holdouts"] == []
    assert rm.data_status([], "SPY", "2025-01-01", "2025-07-01", reference=REFERENCE)["protected_holdouts"] == []


def test_a_hypothesis_registered_before_its_test_is_compared_with_past_work():
    """Nothing is read yet, but the planned data decides what it duplicates and which searches it inherits."""
    done = _record("done", searches=[_search("grid", 10)])
    planned = _record("planned", status="registered", decided=None, recorded_on="2026-02-01")
    assert rm.compare(done, planned, reference=REFERENCE)["verdict"] == "duplicate"
    assert rm.inherited([done, planned], planned, reference=REFERENCE)["same_data"]["at_most"] == 10
    assert rm.data_status([planned], "SPY", "2015-01-01", "2015-02-01", reference=REFERENCE)["status"] == "untouched"


def test_the_packaged_data_answers(register):
    entries = register["entries"]
    assert rm.data_status(entries, "SPY", "2024-05-01", "2024-05-01")["status"] == "used"
    assert rm.data_status(entries, "AAPL", "2026-12-20", "2027-01-05")["status"] == "unknown"
    assert rm.data_status(entries, "SH", "2020-01-01", "2020-12-31")["status"] == "used"
    for text in ("BTC", "btc-usd", "BTCUSD", "BTC/USD"):  # a coin is never looked up as a stock
        assert rm.market_symbol(text) == ("BTC/USD", "crypto")
    assert rm.market_symbol("spy") == ("SPY", "us_equity") and rm.market_symbol("BRK-B") == ("BRK-B", "us_equity")
    names = {row["name"]: row["state"] for row in rm.load_reference()["holdouts"]}
    assert names["Company event filings (8-K)"] == "not opened" and names["SPY intraday momentum"] == "used"
    overview = {row["group"]: row["segments"] for row in rm.data_overview(entries, today="2026-12-26")}
    assert "untouched" not in {part["status"] for part in overview["paper_45"]}
    assert {part["status"] for part in overview["other_us"]} == {"untouched", "unknown"}


# ---------------------------------------------------------------------- duplicates

def test_a_duplicate_needs_family_signal_settings_and_data_and_says_why():
    base = _record("base")

    def verdict(**change):
        return rm.compare(base, _record("other", **change), reference=REFERENCE)

    same = verdict()
    assert same["verdict"] == "duplicate" and same["same_settings"] == ["hold", "lookback"] and same["data"] == "yes"
    assert verdict(parameters={"lookback": 20.0, "hold": 9})["verdict"] == "variant"
    assert verdict(parameters={"window": 3})["verdict"] == "possible duplicate"  # settings that cannot be compared
    assert verdict(data=[_use(universe="some stocks")])["verdict"] == "possible duplicate"  # data not named
    assert verdict(data=[_use(start="2021-01-01", end="2022-01-01")])["verdict"] == "different"
    assert verdict(family="news")["verdict"] == "different"
    assert verdict(tags=("news",))["verdict"] == "different"
    assert verdict(tags=("momentum",), parameters={"window": 3})["verdict"] == "different"  # similar only, nothing else known
    # One shared word, or only words about method, is not a match.
    one = _record("one", tags=("news",), parameters={"a": 1})
    assert rm.compare(one, _record("two", tags=("news",), parameters={"b": 1}), reference=REFERENCE)["verdict"] == "different"
    method = _record("m", tags=("evaluation_method", "costs"))
    assert rm.compare(method, _record("n", tags=("evaluation_method", "costs")), reference=REFERENCE)["signal"] == "unknown"


def test_packaged_duplicates_and_reruns_are_reported_and_nothing_is_merged(register):
    entries = register["entries"]
    pairs = {(item["a"], item["b"]): item for item in rm.duplicates(entries, register=register)}
    first = next((item for names, item in pairs.items() if set(names) == {
        "insider-cluster-buys-corrected-20261226", "insider-cluster-buys-yfinance-first-check"}), None)
    assert first and first["verdict"] == "possible duplicate" and first["signal"] == "same" and first["parameters"] == "same"
    again = {item["search"]: item for item in rm.reruns(entries)}
    assert again["dip-rules-full-market-20261112"]["counted_in"] == ["local-sweep-20261110"]
    assert "local-sweep" in again["dip-rules-full-market-20261112"]["first_records"]


# -------------------------------------------------------------------------- lookup

def test_lookup_reads_the_idea_and_the_data_and_says_when_nothing_is_recorded(register):
    found = rm.lookup("momentum on sector ETFs", register, trials=rm.load_trials())
    assert found["ideas"] == ["momentum and trend"] and found["data_groups"] == ["sector ETFs"]
    assert found["direct_total"] >= 5 and "trend_following_sleeve" in found["closed_families"]
    assert found["searched"]["at_most"] >= found["searched_direct"]["at_most"] > 0
    assert found["trials"]["trials"] == 120 and found["trials"]["universes"] == ["sector_etfs"]
    assert found["trials"]["costs"]["25"]["beat_holding_t2"] == 0
    related = [hit["entry"]["id"] for hit in rm.lookup("momentum on sector ETFs", register, limit=100)["related"]]
    assert "etf-top3-relative-momentum" in related
    nothing = rm.lookup("seasonal cocoa futures", register)
    assert nothing["found"] is False and nothing["searched"]["at_most"] == 0
    insider = rm.lookup("buy when insiders buy", register)
    assert insider["closed_families"] == {"insider_trades": ["insider-cluster-buys-corrected-20261226"]}
    assert insider["direct"][0]["entry"]["revisit_if"]


def test_lookup_shows_only_the_current_version_of_a_corrected_record():
    old, new = _record("old"), _record("new", supersedes="old", status="inconclusive")
    found = rm.lookup("momentum", {"entries": [old, new]}, reference=REFERENCE)
    assert [hit["entry"]["id"] for hit in found["direct"]] == ["new"] and found["closed_families"] == {}


# ------------------------------------------------------------- adding and correcting

def _add(record, entries, repo, **change):
    return rm.add_record(record, register={"entries": entries, **change}, records_dir=repo / "records", root=repo)


def test_add_writes_one_new_file_and_names_what_it_resembles(repo, monkeypatch):
    monkeypatch.setattr(rm, "load_reference", lambda path=None: REFERENCE)
    done = _add(_record("second", searches=[_search("s", 1)]), [_record("first")], repo)
    assert json.loads(Path(done["path"]).read_text())["id"] == "second"
    assert done["similar"][0]["verdict"] == "duplicate" and done["closure"]["closed"] is True
    with pytest.raises(FileExistsError):
        _add(_record("second", searches=[_search("s", 1)]), [_record("first")], repo)


def test_add_refuses_a_record_that_cannot_be_checked(repo, monkeypatch):
    monkeypatch.setattr(rm, "load_reference", lambda path=None: REFERENCE)
    first = _record("first", counts_toward_closure=True)

    def problems(record, entries=(first,), **change):
        with pytest.raises(rm.RecordError) as caught:
            _add(record, list(entries), repo, **change)
        return " | ".join(caught.value.problems)

    assert "already exists" in problems(_record("first"))
    misquoted = _record("new")
    misquoted["research"]["evidence"]["result"]["quote"] = "it made a fortune"
    assert "the quoted words are not in reports/a.md" in problems(misquoted)
    uncited = _record("new")
    uncited["research"]["tried_because"] = "because it looked good"
    assert "tried_because must be a cited fact" in problems(uncited)
    assert "null exactly when basis" in problems(_record("new", searches=[{**_search("s", 3), "configurations": None}]))
    assert "re-uses unknown search" in problems(_record("new", searches=[_search("s", 3, reuses=[{"search": "x", "all": True}])]))
    assert "counts_toward_closure must be true or false" in problems(_record("new", counts_toward_closure=None))
    assert "cannot count toward closure" in problems(_record("new", origin="backfill"))
    assert "does not exist" in problems(_record("new", sources={"reports": ["reports/none.md"], "notes": None, "pr": None}))
    # A correction may not quietly take a counted verdict out of the closed-family check.
    assert "set counts_toward_closure to true" in problems(_record("new", supersedes="first", counts_toward_closure=False))
    newer = _record("newer", supersedes="first")
    assert "already superseded by newer" in problems(_record("new", supersedes="first"), (first, newer))
    assert not (repo / "records").exists()


def test_a_hypothesis_is_registered_before_its_test_and_a_closed_family_asks_for_new_evidence(repo, monkeypatch):
    monkeypatch.setattr(rm, "load_reference", lambda path=None: REFERENCE)
    draft = rm.template("sector-momentum-2", today="2026-02-01")
    with pytest.raises(rm.RecordError):
        _add(draft, [_record("first")], repo)  # an empty template is not a record
    draft.update(family="trend", title="Sector momentum again", hypothesis="It pays after costs.", data="etfs")
    draft["sources"]["reports"] = ["reports/a.md"]
    draft["research"].update(
        tried_because={"text": "new spread data", "source": "reports/a.md", "quote": "we tried the rules"},
        signal={"tags": ["momentum"], "text": "buy the strongest"},
        searches=[_search("sector-momentum-2", 1)], data_used=[_use(start="2027-01-01", end=None)])
    with pytest.raises(rm.RecordError, match="family trend is closed by first: say in new_evidence"):
        _add(draft, [_record("first")], repo)
    draft["new_evidence"] = "measured spreads"
    assert _add(draft, [_record("first")], repo)["written"] is True
    assert rm.closed_families({"entries": [_record("first"), draft]}) == {"trend": ["first"]}
    # When it is decided, a second record supersedes it; the template asks whether that verdict counts.
    assert rm.template("x", today="2026-03-01", status="failed")["counts_toward_closure"] is None
    decided = _record("sector-momentum-2-result", supersedes="sector-momentum-2", searches=[_search("sector-momentum-2", 1)],
                      decided="2026-03-01")
    _add(decided, [_record("first"), draft], repo)
    assert rm.count_searches([_record("first"), draft, decided])["at_most"] == 1


def test_a_correction_supersedes_and_an_edited_record_is_reported():
    old = _record("old")
    fixed = _record("fixed", supersedes="old", status="inconclusive")
    assert [entry["id"] for entry in rm.current([old, fixed])] == ["fixed"]
    assert rm.closed_families({"entries": [old]}) == {"trend": ["old"]} and rm.closed_families({"entries": [old, fixed]}) == {}
    assert rm.history_problems([old], [old, fixed]) == []
    assert rm.history_problems([{key: value for key, value in old.items() if key != "research"}], [old]) == []  # details added later
    edited = copy.deepcopy(old)
    edited["research"]["disposition"]["state"] = "adopted"
    edited["result"] = "Yes."
    found = rm.history_problems([old, fixed], [edited])
    assert any(item.startswith("fixed was removed") for item in found)
    assert {item.split(";")[0] for item in found[:2]} == {"old.result was changed", "old.research.disposition.state was changed"}


def test_the_loader_refuses_a_misnamed_file_a_broken_record_and_two_corrections_of_one(tmp_path):
    path, folder = tmp_path / "register.json", tmp_path / "records"
    path.write_text(json.dumps({"entries": [_record("old")]}))
    folder.mkdir()

    def store(name, record):
        (folder / f"{name}.json").write_text(json.dumps(record))

    store("b", _record("a"))
    with pytest.raises(rm.RecordError, match="names must match"):
        rm.load_register(path, folder)
    store("b", {**_record("b"), "result": ""})
    with pytest.raises(rm.RecordError, match="b.json: result is empty"):
        rm.load_register(path, folder)
    store("b", _record("b", supersedes="old"))
    assert len(rm.load_register(path, folder)["entries"]) == 2
    store("c", _record("c", supersedes="old"))
    with pytest.raises(rm.RecordError, match="two records supersede the same record"):
        rm.load_register(path, folder)
    (folder / "c.json").unlink()
    store("ghost", {"details_of": "ghost", "research": _record("x")["research"]})
    with pytest.raises(rm.RecordError, match="an entry the register does not have"):
        rm.load_register(path, folder)


def test_work_written_up_without_a_record_is_named(tmp_path):
    for name in ("reports/a.md", "reports/new-study.md", "reports/listed.md"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("x")
    for folder in ("reports/a", "reports/loose-data", "research_notes/Private look"):
        (tmp_path / folder).mkdir(parents=True)
    register = {"entries": [_record("first")], "not_hypotheses": {"reports/listed.md": "audit"}}
    assert rm.unregistered(register, tmp_path) == ["reports/new-study.md", "reports/loose-data/", "research_notes/Private look/"]


# ---------------------------------------------------------------- the command itself

def _run(*args, cwd=REPO, python=sys.executable):
    return subprocess.run([python, str(CLI), *args], cwd=cwd, capture_output=True, text=True, timeout=120)


def test_the_command_answers_offline_without_the_app(tmp_path):
    """No app package, settings, database or network: only the standard library may be imported."""
    probe = ("import runpy, sys, socket\n"
             "socket.socket = None\n"
             "sys.modules.update({name: None for name in ('sqlalchemy', 'pydantic', 'fastapi', 'pandas', 'numpy')})\n"
             f"sys.argv = ['x', 'check', 'momentum on sector ETFs']\n"
             f"runpy.run_path({str(CLI)!r}, run_name='__main__')\n")
    done = subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, capture_output=True, text=True, timeout=120, env={})
    assert done.returncode == 0, done.stderr
    for words in ("TRIED BEFORE:", "CLOSED: trend_following_sleeve", "CONFIGURATIONS SEARCHED:", "Another look needs:", "Source:"):
        assert words in done.stdout, words


@pytest.mark.parametrize("args", [
    ("show", "local-sweep"), ("list", "--status", "failed"), ("counts", "--searches"), ("data",), ("data", "AAPL"), ("holdouts",),
    ("duplicates", "--variants"), ("duplicates", "--reruns"), ("duplicates", "--trials"), ("trials", "rsi on index ETFs"),
    ("abandoned",), ("uncertain",), ("gaps",)])
def test_every_reading_command_works_in_words_and_as_json(args):
    words, data = _run(*args), _run(*args, "--json")
    assert words.returncode == 0 and words.stdout.strip(), words.stderr
    assert data.returncode == 0 and json.loads(data.stdout), data.stderr


def test_new_then_add_registers_a_hypothesis_and_validate_passes(tmp_path):
    assert _run("validate").stdout.endswith("0 problem(s)\n")
    draft = tmp_path / "idea.json"
    assert _run("new", "a-new-idea", "--out", str(draft)).returncode == 0
    refused = _run("add", str(draft), "--dry-run")
    assert refused.returncode == 1 and "NOT ADDED" in refused.stderr and "title is empty" in refused.stderr
    assert _run("show", "no-such-record").returncode == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_validate_names_a_recorded_fact_that_was_changed(tmp_path):
    """The same check CI runs against main, on a small copy of the repo."""
    data = Path("artifacts/api-server/backend/app/services")
    copy_root = tmp_path / "repo"
    (copy_root / "scripts").mkdir(parents=True)
    shutil.copy(CLI, copy_root / "scripts")
    (copy_root / data).mkdir(parents=True)
    for package in (data.parent, data):
        (copy_root / package / "__init__.py").write_text("")
    shutil.copy(REPO / data / "research_memory.py", copy_root / data)
    (copy_root / data / "data" / "research-records").mkdir(parents=True)
    (copy_root / data / "data" / "research-reference.json").write_text("{}")
    (copy_root / data / "data" / "hypothesis-register.json").write_text(json.dumps({"entries": [_record("old")]}))
    (copy_root / "reports").mkdir()
    (copy_root / "reports" / "a.md").write_text("we tried the rules from 2010 to 2020")

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=copy_root, check=True,
                       capture_output=True)

    def validate():
        return subprocess.run([sys.executable, "scripts/research_memory.py", "validate", "--base", "main"], cwd=copy_root,
                              capture_output=True, text=True, timeout=60)

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "first")
    assert validate().returncode == 0, validate().stdout
    (copy_root / data / "data" / "hypothesis-register.json").write_text(json.dumps({"entries": [_record("old", result="Yes.")]}))
    changed = validate()
    assert changed.returncode == 1 and "old.result was changed; supersede the record instead" in changed.stdout
