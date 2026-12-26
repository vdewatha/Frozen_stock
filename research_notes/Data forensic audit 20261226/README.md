# Forensic audit of the whole-market price history (26 December 2026)

Research only. No dataset, study, strategy or stored result was changed. **This is part one:** the price cache itself
(`~/.paper-training/dip-rules-full-market-20261112`, 8,719 series) was not reachable, so this part uses the trade files and results
that the earlier studies committed. `forensic_audit.py` is ready to scan the cache.

## Summary

1. **No published verdict checked here depends on the defects found.** With every suspect trade left out, all six dip and breakout
   tests still fail all four of their criteria. The insider result barely moves when Yahoo's prices replace Alpaca's.
2. **Alpaca's "all adjustments" prices are wrong across at least two spin-offs.** Holding EQT from November 2018 to February 2019 reads -54% on Alpaca
   and +5% on Yahoo. Holding Alcoa from July 2016 to January 2017 reads -62% and +41%.
3. **Some series contain two companies.** 27 saved trades enter in one company and exit years later in another that took over its ticker.
   The study's identity check marked five of the seven series "verified".
4. **The suspicious return is narrowed down but not named.** It is one stock on one ranking day in 2017.

## The suspicious three-session return

The replay's "all eligible" three-session figures show the bottom tenth at +1.24% where the other universes show about +0.05%. From
`results.json`:

* **One day.** The excess adds up to the same total (about 30 times the bottom tenth's stake) over all 2,477 sessions as over the third of them
  used for the comparison. So it all comes from one ranking day.
* **2017.** Only that year is off: -3.66% a period, against -0.10% to +0.10% in every other year.
* **About 3,000 to 4,000 times.** One stock in a tenth of 100 to 140 names must have "returned" that much. No real stock did.
* **A jump between sessions.** The one-session figures are normal, so the bad price is not inside the entry day. The 5, 10 and 20-session
  figures for the bottom tenth are also raised (+0.79%, +1.24%, +1.36%), so the price level stayed wrong for weeks.
* **Not a large stock.** The 500 most traded stocks are unaffected.

That pattern fits a wrong adjustment factor better than a single mistyped price. The published test (100 most traded, 5 sessions) is not
touched by it. Naming the stock takes the cache: the `bars` stage prints it.

## What the saved trades show

`suspect_trades.csv` lists all 139 events.

| Check | Found | Meaning |
|---|---|---|
| Holds that skip 20 or more sessions | 27 trades, 7 series | Two companies under one ticker: HAWK, ITG, APC, MB, PS, LEGO, CAI. Example: buy MB in December 2018, "exit" in April 2025 at -89%. |
| Overnight falls beyond 35% | 104 events | A mix of real crashes and unadjusted corporate actions. |
| Gains above 60% in two sessions | 27 events | Mostly known real moves, such as GME in February 2021. |

Of the overnight falls, I recognise the dates of these as spin-offs, splits or share distributions, not news: BHVN, AAN, SITC, SRC, UHAL,
SW, CYH, TRN, AWI, ZWS, SNX, LQ, OSG, OPLN, SLGN and UA. That is from memory and **needs confirming against a corporate-action source**.
For several (SRC, SW, CYH, TRN) the fall is also far larger than such an event explains, which points to the adjustment.

### Does a verdict change?

| Test | Published: net bps (t) | Without two-company trades | Also without every crash | Criteria met |
|---|---|---|---|---|
| H2 | -18.8 (-1.88) | -18.8 (-1.88) | -17.2 (-1.73) | 0 of 4 in all three |
| H5 | +25.6 (+1.03) | +25.6 (+1.03) | +26.8 (+1.08) | 0 of 4 in all three |
| Breakout, no gate | +4.3 (+0.12) | +4.6 (+0.12) | +8.9 (+0.24) | 0 of 4 in all three |
| Breakout, ADX | +4.3 (+0.12) | +4.5 (+0.12) | +8.8 (+0.24) | 0 of 4 in all three |
| Breakout, SPY 10-day | +10.0 (+0.26) | +10.2 (+0.26) | +14.3 (+0.37) | 0 of 4 in all three |
| Breakout, SPY 50-day | +3.8 (+0.10) | +3.9 (+0.10) | +8.3 (+0.21) | 0 of 4 in all three |

The third column also drops real crashes, which flatters the rule. It is an upper bound for this kind of defect, not a better estimate. The
published figures reproduce exactly.

## Alpaca against Yahoo

The insider study priced the same events from both. Over 2,305 three-month holds with the same dates the median difference is 0.003 percentage points, 29
differ by more than 1 point and 11 by more than 5. `provider_disagreements.csv` lists the large ones. They come in three kinds:

* **Spin-offs** (EQT, AA): Yahoo's return allows for the shares handed out; Alpaca's does not.
* **Different company or share line** (B, CNR, DCOM, WTRE, AXON): the starting prices already differ.
* **Not explained yet** (IVR, MAC, GLPI, DFIN, TSLX, FSK and others): the starting price matches and the return does not. Most span
  spring 2020, when many of these paid or cut dividends.

## What this means for the bot

The app uses the same Alpaca setting (`adjustment=all` in `market_data.py`) when Yahoo is not available. A spin-off in a held or watched stock
would then look like a crash to every rule. I have not checked whether that has happened.

## Not covered yet

* The cache: impossible returns, prices never adjusted, stale or repeated bars, missing sessions, bars before a company's first filing.
* Delisting payouts: no free source has them, so they stay unknown.
* Historical index membership: covered by `reports/point-in-time-coverage-20261110.md`.
* The earnings, congress and 8-K studies on the same prices: not tested for sensitivity here.

## Run it on the computer that has the cache

It only reads the cache. It writes to the output folder.

    python "research_notes/Data forensic audit 20261226/forensic_audit.py" bars ~/.paper-training/dip-rules-full-market-20261112 ~/data-audit

    python "research_notes/Data forensic audit 20261226/forensic_audit.py" rerun ~/.paper-training/dip-rules-full-market-20261112 ~/data-audit

`bars` writes `flags.csv` (one row per defect) and `trace.csv` (the impossible returns and the prices behind them). `rerun` repeats the ranking replay without
the broken series. A flag is a reason to look, not a correction. A cleaned copy with a list of every change comes after the flags have been read.
