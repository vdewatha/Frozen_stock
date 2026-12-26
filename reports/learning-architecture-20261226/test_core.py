"""Checks on the simulator itself. Run: python test_core.py"""
import numpy as np

from core import (BLOCK, FIRST_FIT, PURGE, START, TOTAL, Replicate, coefficients, crossing, market, policies, results,
                  sequential_path, sequential_verdict)


def test_vectorised_test_equals_production():
    rng = np.random.default_rng(1)
    for case in range(60):
        n = int(rng.integers(3, 310))
        rho = float(rng.uniform(-0.4, 0.7))
        noise = rng.standard_normal(n) * 0.03
        v = noise.copy()
        for i in range(1, n):
            v[i] = rho * v[i - 1] + noise[i]
        v += rng.uniform(-0.01, 0.01)
        ratio, effective, mean = sequential_path(v)
        for stop in {3, n, int(rng.integers(3, n + 1))}:
            want = sequential_verdict(v[:stop].tolist())
            assert np.isclose(ratio[stop - 1], want["evidence_ratio"], rtol=1e-6), (case, stop)
            assert np.isclose(effective[stop - 1], want["effective_count"], rtol=1e-6)
            said = effective[stop - 1] >= 30 and ratio[stop - 1] >= 20 and mean[stop - 1] > 0
            assert said == (want["verdict"] == "adds_value")


def test_models_never_see_unfinished_labels():
    x, y, _ = market(np.random.default_rng(2), 4, edge=100)
    beta = coefficients(x, y)
    j = 300
    y2 = y.copy()
    y2[j * BLOCK - PURGE + 1:] = 9.0        # everything not finished before the refit
    assert np.allclose(coefficients(x, y2)[:, j], beta[:, j])
    assert j * BLOCK - PURGE + 1 + BLOCK <= j * BLOCK    # last training label (entry next open, five sessions) is over


def test_truth_is_the_expected_result():
    rng = np.random.default_rng(3)
    gaps = []
    for _ in range(12):
        x, y, truth = market(rng, 4, edge=100)
        realised, true = results(x, y, truth, coefficients(x, y))
        gaps.append((realised[0, START:TOTAL].mean() - true[0, START:TOTAL].mean()) * 1e4)
    assert abs(np.mean(gaps)) < 4 * np.std(gaps) / np.sqrt(len(gaps)) + 2


def test_policies_use_only_the_past():
    rng = np.random.default_rng(4)
    x, y, truth = market(rng, 4, edge=100)
    realised, true = results(x, y, truth, coefficients(x, y))
    a = Replicate(realised, true)
    cut = 420
    changed = realised.copy()
    changed[:, :, cut:] = rng.standard_normal(changed[:, :, cut:].shape)
    b = Replicate(changed, true)
    assert a.best(cut) == b.best(cut)
    early = lambda rep: [p for p in rep.holdout_runs(lambda now: 25)]
    assert early(a) == early(b)


def test_holdouts_never_overlap():
    rep = Replicate(np.zeros((8, TOTAL, TOTAL)), np.zeros((8, TOTAL, TOTAL)))
    for size in (lambda now: 25, lambda now: int(0.2 * now)):
        runs = rep.holdout_runs(size)
        assert all(b[0] > a[1] for a, b in zip(runs, runs[1:])) and runs[0][0] > START


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
            print("ok", name)
