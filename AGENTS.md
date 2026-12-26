# Instructions for coding agents

Project guidance is in [replit.md](replit.md); lasting decisions are in [.agents/memory/MEMORY.md](.agents/memory/MEMORY.md).

## Before you propose, test or build a trading idea

Ask what was already tried. This works offline, without the app, a database or any package:

```bash
python3 scripts/research_memory.py check "momentum on sector ETFs"
```

It names prior attempts with their verdicts, how many configurations were already searched, whether the family is closed, and what would justify another look.

1. Run `check` first. Say in your plan what it found. If the family is closed, say what is new.
2. Run `data SYMBOL --from ... --to ...` before you call any period out-of-sample. "Unknown" is not "untouched".
3. Write the hypothesis down **before** you test it: `new ID`, fill in the file, `add FILE`.
4. When it is decided, add a second record that `supersedes` the first. Never edit or delete a record.

A new report in `reports/` or folder in `research_notes/` without a record fails the backend tests.

Rules and field meanings: [artifacts/api-server/backend/docs/research-memory.md](artifacts/api-server/backend/docs/research-memory.md).
