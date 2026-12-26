# Simulations behind the learning architecture design

The findings are in [docs/learning-architecture-design-20261226.md](../../docs/learning-architecture-design-20261226.md). All runs are seeded (20261226). Nothing here is imported by the app, reads production, or reserves a holdout.

| File | What it does | Time |
|---|---|---|
| `core.py` | Synthetic markets, learners and every learning policy; calls the app's own sequential test | |
| `test_core.py` | Checks: matches the app's test exactly, no label seen early, holdouts never overlap | 2 s |
| `run_synthetic.py --symbols 4 --reps 1500 --processes 2` and `--symbols 45 --reps 500 --processes 2` | Main comparison | about 9 min, both together |
| `run_gate.py --market flat_market --reps 150 --processes 2` and `--market rising_market ...` | The production trainer and comparison gate on unpredictable prices | about 4 min |
| `load_bars.py <cache.npz>` | Reads the permitted local bars, ending 2024-09-13 without AAPL, MSFT, QQQ or SPY | 1 min |
| `run_history.py <cache.npz> --symbols 4 --reps 600` and `--symbols 45 --reps 600` | The same policies on real returns with the feature link broken, or a planted edge | about 3 min |
| `run_calendar.py` | When each lane can train next, with the production forecast code | 2 s |
| `run_cost.py 4` / `45` | Time and peak memory of one production-style fit | 1 min |
| `make_tables.py`, `show.py` | Print the document's tables; print everything | 1 s |

Needs Python 3.12 with numpy, pandas, scipy, scikit-learn and the backend's requirements. Set `OPENBLAS_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1`. With 45 stocks, `run_history.py` runs half the requested histories.

**Gate results and the code version.** `results/gate-*.json` were produced at `f4a4848`, before the promotion gate fix in [vdewatha/Frozen_stock#150](https://github.com/vdewatha/Frozen_stock/pull/150). Once that is merged, `run_gate.py` gives lower pass rates: 15% in the flat market and 9% in the rising one, which match `pass_if_drawdown_corrected` in the saved files.
