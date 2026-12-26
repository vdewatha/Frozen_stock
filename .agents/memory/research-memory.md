---
name: Research memory
description: Look up past experiments before proposing one; register before testing; corrections supersede.
---

Run `python3 scripts/research_memory.py check "the idea"` before proposing, testing or building any trading idea, feature or model. It needs no app or database.

**Why:** Thousands of configurations were already searched on the same few price histories. An idea that looks new is often a re-run, and a result only means something next to the number of attempts behind it.

**How to apply:** Name the prior attempts and the search count in the plan. Register the hypothesis (`new`, then `add`) before the test, and record the verdict as a new record that supersedes it. Read "unknown" data as possibly used. Backfilled records never close a family: only a session that decides so sets `counts_toward_closure`.
