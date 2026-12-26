# Research memory

The research memory lists every hypothesis, experiment, failure and conclusion in this repo, with the source of each fact. Ask it before you propose, test or build a trading idea.

It is the hypothesis register, extended. It places no order and changes no admission decision.

## Look something up

No app, database, network or package is needed. Python 3.9 or later is enough.

```bash
python3 scripts/research_memory.py check "momentum on sector ETFs"
```

| Question | Command |
|---|---|
| What have we tried, and why? | `check "idea"`, `list`, `show ID` |
| Which data was examined, for which dates and symbols? | `data SYMBOL`, `list --symbol SPY` |
| Which data is still untouched? | `data` (every group), `data SYMBOL --from 2006-01-01 --to 2010-12-31`, `holdouts` |
| Which hypotheses failed? | `list --status failed` |
| Which strategies were abandoned, and why? | `abandoned` |
| Which conclusions remain uncertain? | `uncertain` |
| Which experiments are effectively duplicates? | `duplicates`, `duplicates --reruns`, `duplicates --trials` |
| How many configurations were searched? | `counts`, `counts --searches` |
| What do our records not say? | `gaps` |

`trials "rsi on index ETFs"` searches the 3,104 trials of the 2026-11-10 sweep one by one. Add `--json` to any of these for machine-readable output. The dashboard shows the same records under Research, Hypothesis register, with search and filters.

"No record" means nothing is written down here. It does not mean nobody tried it.

## Add a study

Write the hypothesis down **before** you test it. Its report or pre-registration file must exist first, because every fact quotes it.

1. `python3 scripts/research_memory.py new my-idea` writes a template with status `registered`.
2. Fill it in. `python3 scripts/research_memory.py add my-idea.json --dry-run` lists every problem, past studies it resembles, and how many configurations were already searched on the same data.
3. `add my-idea.json` stores it as `artifacts/api-server/backend/app/services/data/research-records/my-idea.json`. Commit that file.
4. When it is decided, make a second record with `new my-idea-result --status failed` (or `passed`, `inconclusive`). Set `supersedes` to the first one's id and keep the same search id, so the search is counted once.

One study is one file, so two sessions adding studies do not conflict.

A Markdown file in `reports/`, or a folder in `reports/` or `research_notes/`, that no record cites fails `tests/test_hypothesis_register.py`. A page that is not research goes in `not_hypotheses` in `hypothesis-register.json`, with a word for what it is.

### Fields

| Field | Meaning |
|---|---|
| `status` | `registered`: written down, not tested. `collecting`: evidence is coming in. `passed`, `failed`, `inconclusive`: tested. `rejected`: turned down without a test of our own. |
| `family` | The idea's group, in snake_case. Use an existing one if it fits (`counts` lists them). |
| `counts_toward_closure` | Whether this verdict may close its family. A decided study must choose. |
| `new_evidence` | Required to register an idea in a closed family: what is known now that was not known then. |
| `research.tried_because` | Why it was tried. |
| `research.signal` | What it trades on: short `tags` for comparison and one sentence. |
| `research.parameters` | The settings, as names and values. |
| `research.searches` | How many configurations were looked at, and which of them an earlier search had already counted (`reuses`). |
| `research.data_used` | Asset, symbols or a named list, first and last day, kind of data, and role (for example in-sample or holdout). |
| `research.disposition` | What became of it: adopted, shadow, paused, dropped and so on. |
| `research.uncertain` | What the study itself says is unresolved. |

**Every fact carries `source` and `quote`:** a file in the repo and its exact words. `validate` looks for the words in the file. Where the source is silent, write `"not recorded"`. Never infer.

A source that is a pull request is written `PR 88`. Its text is not in the repo, so those quotes are not checked.

## Correct a record

Records are append-only. Add a new record whose `supersedes` names the old one. The old one stays readable, and the data and searches it used still count.

`python3 scripts/research_memory.py validate --base origin/main` names every recorded fact that was changed or removed. CI runs it on each pull request.

## The rules

**Counting.** One configuration is one distinct rule or model setting whose performance was looked at: the rule, its parameters and its gate. Where a search treats symbol groups as separate trials, the group counts too.

- Another cost level, metric or data set is not another configuration.
- Rules an earlier search had already counted are subtracted, and so are arms that change nothing.
- If the size of an overlap is not recorded, the total is a range. If the size of a search is not recorded, it is listed and not added.
- The same rules read one symbol at a time, and arms of a statistics check, are shown beside the total.
- `show ID` also gives the searches already run on the same data when that study was decided.

**Used data.** Any overlap of symbol and period is used, whatever the bar size. This is the rule in `.agents/memory/stock-holdout-governance.md`.

- **used**: a record names that symbol on a day in the period.
- **unknown**: a study that does not name its symbols or dates, or a live job, could have read it.
- **untouched**: neither is true. It is a statement about our records, not a proof.

Holdouts come from metadata only. A reserved or unopened holdout is named whatever the status says, and must not be read.

**Duplicates.** Two studies are compared on four things, and the answer to each is shown.

| Verdict | Family | Signal | Settings | Data |
|---|---|---|---|---|
| duplicate | same | same | same | overlaps |
| possible duplicate | same | same, or similar with the same settings | none known to differ | overlaps or may |
| variant (`--variants`) | same | same | at least one differs | overlaps or may |

The signal is the same when the tags match, and similar when they share at least half. Tags about method, such as costs, are ignored. Nothing is merged automatically.

**Closed families.** A family is closed when every counted study in it failed. `experiment_admission` reads this. Backfilled records never count, so adding old reports did not change what is allowed.

## Files

All under `artifacts/api-server/backend/app/services/`.

| File | Holds |
|---|---|
| `data/hypothesis-register.json` | The first 30 studies, family names, and `not_hypotheses` |
| `data/research-records/*.json` | One file per study. A file with `details_of` holds the research details of one of the 30. |
| `data/research-reference.json` | Named symbol lists, holdouts, live jobs that keep reading prices, and words that mean the same idea |
| `research_memory.py` | The rules, standard library only |
| `hypothesis_register.py` | Adds the app's live sources for the dashboard |

A new scheduled job that reads market history needs a line in `ongoing_use` in the reference file. Otherwise its data can wrongly read as untouched.
