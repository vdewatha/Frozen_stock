import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import type { StockMonitoringCheck } from "@/lib/api";
import { ModelPerformanceEvidence } from "./model-performance-evidence";

const window = { hit_rate: 0.412, brier: 0.281, periods: 10, sessions: 10, predictions: 380,
  first_session: "2026-12-10", last_session: "2026-12-23" };
const check: StockMonitoringCheck = {
  key: "model.realized_performance", category: "model", metric: "calibration_and_realized_performance", status: "breach",
  message: "", value: {}, action_scope: "model",
  threshold: { breach_hit_rate_drop: -0.15, breach_brier_degradation: 0.1, confidence: "97.5% one-sided" },
  details: { horizons: [
    { horizon_days: 1, status: "breach", tripped: ["hit_rate"], comparable_stocks: 38, evidence_through: "2026-12-23",
      recent: window, baseline: { ...window, hit_rate: 0.581, brier: 0.24, periods: 30, sessions: 30, predictions: 1140,
        first_session: "2026-10-27", last_session: "2026-12-08" },
      hit_rate_delta: -0.169, brier_degradation: 0.041, hit_rate_noise: 0.121, brier_noise: 0.035 },
    { horizon_days: 20, status: "unknown", evidence_through: "2026-11-27",
      reason: "Needs 220 sessions of predictions under one set of models; 52 so far." },
  ] },
};

test("the figures behind the model-performance status are shown, per horizon", () => {
  const html = renderToStaticMarkup(<ModelPerformanceEvidence check={check} counted={2} />);
  assert.match(html, /hit rate down\s*(<!-- -->)?\s*15 points or Brier up\s*(<!-- -->)?\s*0\.10/);
  assert.match(html, /counted once for each newly matured session(<!-- -->)?: 2 in a row so far/);
  assert.match(html, /41\.2% hit rate, Brier 0\.281; 10 sessions \(2026-12-10 to 2026-12-23\), 10 periods, 380 predictions/);
  assert.match(html, /58\.1% hit rate, Brier 0\.240; 30 sessions \(2026-10-27 to 2026-12-08\)/);
  assert.match(html, /-16\.9 pts, Brier \+0\.041/);
  assert.match(html, /12\.1 pts, Brier 0\.035; 38 stocks/);
  assert.match(html, /breach \(hit rate\)/);
  assert.match(html, /not enough evidence/);
  assert.match(html, /Needs 220 sessions of predictions under one set of models; 52 so far\. Matured through 2026-11-27\./);
});

test("an older snapshot without the per-horizon readings shows nothing extra", () => {
  assert.equal(renderToStaticMarkup(<ModelPerformanceEvidence check={{ ...check, details: {} }} />), "");
});
