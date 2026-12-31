import { useEffect, useState, useCallback } from "react";
import { Beaker, ChevronDown, ChevronRight, CircleOff, Download, Pause, Play, Square, ShieldCheck, ShieldAlert } from "lucide-react";
import { RoleGate } from "@/components/access-control";
import { StatusPill } from "@/components/status-pill";
import {
  getForwardTrials,
  getForwardTrialsEligibleBindings,
  createForwardTrial,
  getForwardTrialDecisions,
  getForwardTrialMetrics,
  getForwardTrialPromotionReadiness,
  getForwardTrialPreflight,
  getForwardTrialReportHistory,
  getForwardTrialSessionEvidence,
  downloadForwardTrialReport,
  getPaperGraduationPackages,
  reviewPaperGraduation,
  downloadPaperGraduationPackage,
  forwardTrialEvidenceFromReadiness,
  forwardTrialEvidenceFromSessionPage,
  startForwardTrial,
  pauseForwardTrial,
  resumeForwardTrial,
  stopForwardTrial,
  type ForwardTrial,
  type ForwardTrialBindingEligible,
  type ForwardTrialDecision,
  type ForwardTrialMetricHistoryItem,
  type PromotionReadinessReport,
  type ForwardTrialPreflight,
  type ForwardTrialEvidence,
  type ForwardTrialEvidenceSession,
  type ForwardTrialEvidenceSymbol,
  type ForwardTrialEvidenceSource,
  type ForwardTrialReport,
  type PaperGraduationPackage,
} from "@/lib/api";
import { pollWhileVisible } from "@/lib/poll-while-visible";

const percent = new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 1 });
const decimal = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const currency = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const easternDateTime = new Intl.DateTimeFormat("en-US", {
  weekday: "long",
  month: "short",
  day: "numeric",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
  timeZone: "America/New_York",
  timeZoneName: "short",
});

function formatNull(val: number | string | null | undefined, formatter: Intl.NumberFormat): string {
  if (val === null || val === undefined || val === "") return "Unavailable";
  const numeric = typeof val === "number" ? val : Number(val);
  return Number.isFinite(numeric) ? formatter.format(numeric) : "Unavailable";
}

function formatNextSessionOpen(value: string | null | undefined): string {
  if (!value) return "Unavailable";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Unavailable" : easternDateTime.format(date);
}

function formatEvidenceNumber(value: number | null | undefined): string {
  return value === null || value === undefined ? "Unknown" : String(value);
}

function sourceLabel(source: ForwardTrialEvidenceSource): string {
  return source.label || source.source_id || source.identifier || "Evidence source";
}

function reasonItems(reasons: string[]): string {
  return reasons.length > 0 ? reasons.join(", ") : "None recorded";
}

function classificationClasses(classification: string): string {
  if (classification === "passing" || classification === "sufficient" || classification === "stable") return "border-emerald-200 bg-emerald-50 text-emerald-700";
  if (classification === "failing") return "border-red-200 bg-red-50 text-red-700";
  if (classification === "insufficient" || classification === "unknown") return "border-amber-200 bg-amber-50 text-amber-700";
  return "border-slate-200 bg-slate-50 text-slate-700";
}

const TRIAL_HISTORY_PAGE_SIZE = 20;

function EvidenceSymbolRow({ symbol, trialId }: { symbol: ForwardTrialEvidenceSymbol; trialId: string }) {
  const sources = symbol.execution_sources ?? [];
  return (
    <div className="rounded border border-line bg-white p-2" data-testid={`forward-evidence-symbol-${trialId}-${symbol.symbol}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-semibold text-slate-800" data-testid={`text-forward-evidence-symbol-${trialId}-${symbol.symbol}`}>{symbol.symbol}</span>
        <span className={`rounded border px-1.5 py-0.5 text-[11px] ${classificationClasses(symbol.status ?? "unknown")}`} data-testid={`status-forward-evidence-symbol-${trialId}-${symbol.symbol}`}>
          {symbol.status ?? "unknown"}
        </span>
      </div>
      <div className="mt-2 grid grid-cols-2 gap-1 text-[11px] text-slate-600 sm:grid-cols-6">
        <span data-testid={`text-forward-evidence-expected-${trialId}-${symbol.symbol}`}>Expected: {formatEvidenceNumber(symbol.expected_decisions)}</span>
        <span data-testid={`text-forward-evidence-observed-${trialId}-${symbol.symbol}`}>Observed: {formatEvidenceNumber(symbol.observed_decisions)}</span>
        <span data-testid={`text-forward-evidence-verified-${trialId}-${symbol.symbol}`}>Evidenced: {formatEvidenceNumber(symbol.verified_decisions)}</span>
        <span data-testid={`text-forward-evidence-rejected-${trialId}-${symbol.symbol}`}>Rejected: {formatEvidenceNumber(symbol.rejected_decisions)}</span>
        <span data-testid={`text-forward-evidence-missing-${trialId}-${symbol.symbol}`}>Missing: {formatEvidenceNumber(symbol.missing_decisions)}</span>
        <span data-testid={`text-forward-evidence-duplicates-${trialId}-${symbol.symbol}`}>Duplicates excluded: {formatEvidenceNumber(symbol.duplicate_exclusions)}</span>
      </div>
      {(symbol.missing_reasons.length > 0 || symbol.rejected_reasons.length > 0) && (
        <div className="mt-2 grid gap-1 text-[11px] text-slate-500">
          {symbol.missing_reasons.length > 0 && <span data-testid={`text-forward-evidence-missing-reasons-${trialId}-${symbol.symbol}`}>Missing reasons: {reasonItems(symbol.missing_reasons)}</span>}
          {symbol.rejected_reasons.length > 0 && <span data-testid={`text-forward-evidence-rejected-reasons-${trialId}-${symbol.symbol}`}>Rejected reasons: {reasonItems(symbol.rejected_reasons)}</span>}
        </div>
      )}
      <div className="mt-2 flex flex-wrap gap-2 text-[11px]">
        {sources.length === 0 ? (
          <span className="text-slate-500" data-testid={`text-forward-evidence-sources-empty-${trialId}-${symbol.symbol}`}>No trial-owned execution evidence linked</span>
        ) : (
          sources.map((source, index) => (
            <span key={`${source.source_id ?? source.identifier ?? "source"}-${index}`} className="text-slate-600" data-testid={`text-forward-evidence-source-${trialId}-${symbol.symbol}-${index}`}>
              {sourceLabel(source)}
            </span>
          ))
        )}
      </div>
    </div>
  );
}

function EvidenceSessionRow({ session, trialId }: { session: ForwardTrialEvidenceSession; trialId: string }) {
  return (
    <details className="rounded border border-line bg-panel" data-testid={`forward-evidence-session-${trialId}-${session.session_id}`}>
      <summary className="cursor-pointer list-none p-3 text-xs" data-testid={`button-forward-evidence-session-${trialId}-${session.session_id}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="font-semibold text-slate-800">
            {session.session_date || session.session_id}
          </span>
          <span className={`rounded border px-1.5 py-0.5 ${classificationClasses(session.status)}`} data-testid={`status-forward-evidence-session-${trialId}-${session.session_id}`}>
            {session.status}
          </span>
        </div>
        <div className="mt-1 grid grid-cols-2 gap-1 text-[11px] text-slate-500 sm:grid-cols-6">
          <span data-testid={`text-forward-evidence-session-expected-${trialId}-${session.session_id}`}>Expected: {formatEvidenceNumber(session.expected_decisions)}</span>
          <span data-testid={`text-forward-evidence-session-observed-${trialId}-${session.session_id}`}>Observed: {formatEvidenceNumber(session.observed_decisions)}</span>
          <span data-testid={`text-forward-evidence-session-verified-${trialId}-${session.session_id}`}>Evidenced: {formatEvidenceNumber(session.verified_decisions)}</span>
          <span data-testid={`text-forward-evidence-session-rejected-${trialId}-${session.session_id}`}>Rejected: {formatEvidenceNumber(session.rejected_decisions)}</span>
          <span data-testid={`text-forward-evidence-session-missing-${trialId}-${session.session_id}`}>Missing: {formatEvidenceNumber(session.missing_decisions)}</span>
          <span data-testid={`text-forward-evidence-session-duplicates-${trialId}-${session.session_id}`}>Duplicates excluded: {formatEvidenceNumber(session.duplicate_exclusions)}</span>
        </div>
      </summary>
      <div className="grid gap-2 border-t border-line p-3">
        {(session.missing_reasons.length > 0 || session.rejected_reasons.length > 0) && (
          <div className="grid gap-1 text-[11px] text-slate-500">
            {session.missing_reasons.length > 0 && <span data-testid={`text-forward-evidence-session-missing-reasons-${trialId}-${session.session_id}`}>Missing reasons: {reasonItems(session.missing_reasons)}</span>}
            {session.rejected_reasons.length > 0 && <span data-testid={`text-forward-evidence-session-rejected-reasons-${trialId}-${session.session_id}`}>Rejected reasons: {reasonItems(session.rejected_reasons)}</span>}
          </div>
        )}
        {session.symbols.length > 0 ? (
          <div className="grid gap-2 md:grid-cols-2">
            {session.symbols.map((symbol) => <EvidenceSymbolRow key={symbol.symbol} symbol={symbol} trialId={`${trialId}-${session.session_id}`} />)}
          </div>
        ) : (
          <span className="text-[11px] text-slate-500" data-testid={`text-forward-evidence-session-symbols-empty-${trialId}-${session.session_id}`}>No symbol evidence recorded.</span>
        )}
      </div>
    </details>
  );
}

function TrialDetailView({ trial, onActionComplete }: { trial: ForwardTrial; onActionComplete: () => void }) {
  const [latestMetric, setLatestMetric] = useState<ForwardTrialMetricHistoryItem | null>(null);
  const [metricHistory, setMetricHistory] = useState<ForwardTrialMetricHistoryItem[]>([]);
  const [metricHistoryTotal, setMetricHistoryTotal] = useState(0);
  const [metricHistoryHasMore, setMetricHistoryHasMore] = useState(false);
  const [loadingMoreMetrics, setLoadingMoreMetrics] = useState(false);
  const [decisions, setDecisions] = useState<ForwardTrialDecision[]>([]);
  const [decisionHistoryTotal, setDecisionHistoryTotal] = useState(0);
  const [decisionHistoryHasMore, setDecisionHistoryHasMore] = useState(false);
  const [loadingMoreDecisions, setLoadingMoreDecisions] = useState(false);
  const [readiness, setReadiness] = useState<PromotionReadinessReport | null>(null);
  const [preflight, setPreflight] = useState<ForwardTrialPreflight | null>(null);
  const [evidence, setEvidence] = useState<ForwardTrialEvidence | null>(null);
  const [evidenceTotal, setEvidenceTotal] = useState(0);
  const [evidenceHasMore, setEvidenceHasMore] = useState(false);
  const [loadingMoreEvidence, setLoadingMoreEvidence] = useState(false);
  const [reportHistory, setReportHistory] = useState<ForwardTrialReport[]>([]);
  const [reportHistoryTotal, setReportHistoryTotal] = useState(0);
  const [reportHistoryHasMore, setReportHistoryHasMore] = useState(false);
  const [loadingMoreReports, setLoadingMoreReports] = useState(false);
  const [reportError, setReportError] = useState("");
  const [downloadingReportId, setDownloadingReportId] = useState<string | number | null>(null);
  const [loading, setLoading] = useState(true);
  const [isBusy, setIsBusy] = useState(false);
  const [pauseReason, setPauseReason] = useState("");
  const [showPauseForm, setShowPauseForm] = useState(false);
  const [graduationPackages, setGraduationPackages] = useState<PaperGraduationPackage[]>([]);
  const [graduationDecision, setGraduationDecision] = useState<"approved" | "rejected">("rejected");
  const [graduationReason, setGraduationReason] = useState("");
  const [graduationError, setGraduationError] = useState("");
  const [reviewingGraduation, setReviewingGraduation] = useState(false);

  const fetchDetails = useCallback(async () => {
    try {
      setLoading(true);
      const [m, d, r, p, h, g] = await Promise.all([
        getForwardTrialMetrics(trial.id, { limit: TRIAL_HISTORY_PAGE_SIZE, offset: 0 }),
        getForwardTrialDecisions(trial.id, { limit: TRIAL_HISTORY_PAGE_SIZE, offset: 0 }),
        getForwardTrialPromotionReadiness(trial.id, { includeSessionEvidence: false }),
        getForwardTrialPreflight(trial.id),
        getForwardTrialReportHistory(trial.id, { limit: 10, offset: 0 }).catch(() => null),
        getPaperGraduationPackages(trial.id).catch(() => []),
      ]);
      const sessionPage = r.evidence?.session_evidence
        ? null
        : await getForwardTrialSessionEvidence(trial.id, r.id, { limit: 20, offset: 0 }).catch(() => null);
      const nextEvidence = r.evidence?.session_evidence
        ? forwardTrialEvidenceFromReadiness(r)
        : sessionPage
          ? forwardTrialEvidenceFromSessionPage(r, sessionPage)
          : null;
      setMetricHistory(m.items);
      setLatestMetric(m.items[0] ?? null);
      setMetricHistoryTotal(m.total);
      setMetricHistoryHasMore(m.has_more);
      setDecisions(d.items);
      setDecisionHistoryTotal(d.total);
      setDecisionHistoryHasMore(d.has_more);
      setReadiness(r);
      setPreflight(p);
      setEvidence(nextEvidence);
      setEvidenceTotal(sessionPage?.total ?? nextEvidence?.sessions.length ?? 0);
      setEvidenceHasMore(sessionPage?.has_more ?? false);
      setReportHistory(h?.items ?? []);
      setReportHistoryTotal(h?.total ?? h?.items.length ?? 0);
      setReportHistoryHasMore(h?.has_more ?? false);
      setReportError(h ? "" : "Evidence report history is unavailable.");
      setGraduationPackages(g);
    } catch (e) {
      console.error(e);
    } finally {
      setLoading(false);
    }
  }, [trial.id]);

  const handleGraduationReview = async () => {
    if (!readiness || graduationReason.trim().length < 3) return;
    try {
      setReviewingGraduation(true);
      setGraduationError("");
      const result = await reviewPaperGraduation(
        trial.id,
        readiness.id,
        graduationDecision,
        graduationReason,
      );
      setGraduationPackages(current => [result, ...current.filter(item => item.id !== result.id)]);
      setGraduationReason("");
    } catch (error) {
      console.error(error);
      setGraduationError(
        graduationDecision === "approved"
          ? "Approval is blocked until every archived evidence gate passes."
          : "The graduation disposition could not be archived.",
      );
    } finally {
      setReviewingGraduation(false);
    }
  };

  const handleGraduationDownload = async (item: PaperGraduationPackage) => {
    try {
      const result = await downloadPaperGraduationPackage(trial.id, item.id);
      const objectUrl = URL.createObjectURL(result.blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      anchor.download = result.filename;
      anchor.click();
      URL.revokeObjectURL(objectUrl);
    } catch (error) {
      console.error(error);
      setGraduationError("The immutable graduation package could not be downloaded.");
    }
  };

  const loadMoreMetrics = async () => {
    if (loadingMoreMetrics || !metricHistoryHasMore) return;
    try {
      setLoadingMoreMetrics(true);
      const page = await getForwardTrialMetrics(trial.id, {
        limit: TRIAL_HISTORY_PAGE_SIZE,
        offset: metricHistory.length,
      });
      setMetricHistory(current => [...current, ...page.items]);
      setMetricHistoryTotal(page.total);
      setMetricHistoryHasMore(page.has_more);
    } catch (error) {
      console.error(error);
    } finally {
      setLoadingMoreMetrics(false);
    }
  };

  const loadMoreDecisions = async () => {
    if (loadingMoreDecisions || !decisionHistoryHasMore) return;
    try {
      setLoadingMoreDecisions(true);
      const page = await getForwardTrialDecisions(trial.id, {
        limit: TRIAL_HISTORY_PAGE_SIZE,
        offset: decisions.length,
      });
      setDecisions(current => [...current, ...page.items]);
      setDecisionHistoryTotal(page.total);
      setDecisionHistoryHasMore(page.has_more);
    } catch (error) {
      console.error(error);
    } finally {
      setLoadingMoreDecisions(false);
    }
  };

  const loadMoreEvidence = async () => {
    if (!readiness || !evidence || loadingMoreEvidence || !evidenceHasMore) return;
    try {
      setLoadingMoreEvidence(true);
      const page = await getForwardTrialSessionEvidence(trial.id, readiness.id, {
        limit: 20,
        offset: evidence.sessions.length,
      });
      const nextPageEvidence = forwardTrialEvidenceFromSessionPage(readiness, page);
      if (nextPageEvidence) {
        setEvidence(current => current ? {
          ...current,
          sessions: [...current.sessions, ...nextPageEvidence.sessions],
          execution_sources: [
            ...(current.execution_sources ?? []),
            ...(nextPageEvidence.execution_sources ?? []),
          ],
        } : nextPageEvidence);
      }
      setEvidenceTotal(page.total);
      setEvidenceHasMore(page.has_more);
    } catch (error) {
      console.error(error);
    } finally {
      setLoadingMoreEvidence(false);
    }
  };

  const loadMoreReports = async () => {
    if (loadingMoreReports || !reportHistoryHasMore) return;
    try {
      setLoadingMoreReports(true);
      const page = await getForwardTrialReportHistory(trial.id, {
        limit: 10,
        offset: reportHistory.length,
      });
      setReportHistory(current => [...current, ...page.items]);
      setReportHistoryTotal(page.total);
      setReportHistoryHasMore(page.has_more);
    } catch (error) {
      console.error(error);
      setReportError("More evidence report history could not be loaded.");
    } finally {
      setLoadingMoreReports(false);
    }
  };

  const handleReportDownload = async (report: ForwardTrialReport) => {
    try {
      setDownloadingReportId(report.id);
      setReportError("");
      const result = await downloadForwardTrialReport(trial.id, report.id);
      const objectUrl = URL.createObjectURL(result.blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      anchor.download = result.filename;
      anchor.click();
      URL.revokeObjectURL(objectUrl);
    } catch (error) {
      console.error(error);
      setReportError("The selected report could not be downloaded. The immutable report remains unchanged.");
    } finally {
      setDownloadingReportId(null);
    }
  };

  useEffect(() => {
    void fetchDetails();
  }, [fetchDetails]);

  const handleAction = async (action: () => Promise<unknown>) => {
    try {
      setIsBusy(true);
      await action();
      onActionComplete();
    } catch (e) {
      console.error(e);
    } finally {
      setIsBusy(false);
      setShowPauseForm(false);
      setPauseReason("");
    }
  };

  const payload = latestMetric?.payload || {};
  const accuracy = payload.accuracy;
  
  // Extract fields from policy/lineage if they exist
  const lineage = trial.lineage || {};
  const policy = trial.policy || {};
  const modelHash = lineage.model_hash || "Unavailable";
  const modelCutoff = lineage.model_cutoff || lineage.cutoff_date || lineage.cutoff || "Unavailable";
  const universe = lineage.universe || "Unavailable";
  const paperOnly = policy.paper_only !== false;
  const liveDisabled = policy.live_disabled !== false && policy.live_authorized !== true;

  return (
    <div className="grid gap-4 border-t border-line bg-slate-50 p-4" data-testid={`forward-trial-detail-${trial.id}`}>
      <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
        <div className="rounded-md border border-line bg-white p-3 text-sm">
          <div className="font-semibold text-slate-800">Configuration</div>
          <div className="mt-2 grid gap-1 text-xs text-slate-600">
            <div>Binding ID: <span className="font-medium text-slate-800">{trial.binding_id}</span></div>
            <div>Policy: <span className="font-medium text-slate-800 break-words">{JSON.stringify(trial.policy)}</span></div>
            <div>Lineage: <span className="font-medium text-slate-800 break-words">{JSON.stringify(trial.lineage)}</span></div>
          </div>
        </div>

        <div className="rounded-md border border-line bg-white p-3 text-sm">
          <div className="font-semibold text-slate-800">Fixed Criteria</div>
          <div className="mt-2 grid gap-1 text-xs text-slate-600">
            <div>Model Hash: <span className="font-medium text-slate-800">{modelHash as string}</span></div>
            <div>Cutoff: <span className="font-medium text-slate-800">{modelCutoff as string}</span></div>
            <div>Universe: <span className="font-medium text-slate-800">{universe as string}</span></div>
            <div className="mt-1 flex gap-2">
              <span className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 ${paperOnly ? "border-emerald-200 bg-emerald-50 text-mint" : "border-slate-200 bg-slate-100"}`}>
                {paperOnly ? <ShieldCheck size={12} /> : <ShieldAlert size={12} />}
                Paper Only
              </span>
              <span className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 ${liveDisabled ? "border-emerald-200 bg-emerald-50 text-mint" : "border-slate-200 bg-slate-100"}`}>
                {liveDisabled ? <ShieldCheck size={12} /> : <ShieldAlert size={12} />}
                Live Disabled
              </span>
            </div>
          </div>
        </div>

        <div className="rounded-md border border-line bg-white p-3 text-sm">
          <div className="font-semibold text-slate-800">Lifecycle</div>
          <div className="mt-2 grid gap-1 text-xs text-slate-600">
            <div>Started: <span className="font-medium text-slate-800">{trial.started_at ? new Date(trial.started_at).toLocaleString() : "Not started"}</span></div>
            <div>Stopped: <span className="font-medium text-slate-800">{trial.stopped_at ? new Date(trial.stopped_at).toLocaleString() : "-"}</span></div>
            {trial.blocked_reason && <div>Blocked: <span className="font-medium text-coral" data-testid="forward-trial-blocked-reason">{trial.blocked_reason}</span></div>}
            {trial.pause_reason && <div>Pause Reason: <span className="font-medium text-amber-600" data-testid="forward-trial-pause-reason">{trial.pause_reason}</span></div>}
          </div>
        </div>
      </div>

      <div className="rounded-md border border-line bg-white p-3" data-testid={`forward-trial-preflight-${trial.id}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="font-semibold text-sm text-slate-800">Alpaca SIP Preflight</div>
            <div className="mt-0.5 text-xs text-slate-500">Fresh, complete one-minute evidence is required before an operator can resume.</div>
          </div>
          <span className={`rounded border px-2 py-1 text-xs font-semibold ${
            preflight?.ready ? "border-emerald-200 bg-emerald-50 text-emerald-700" : "border-amber-200 bg-amber-50 text-amber-700"
          }`}>
            {preflight?.status?.toUpperCase() || "UNAVAILABLE"}
          </span>
        </div>
        {preflight ? (
          <>
            <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
              {preflight.symbols.map((symbol) => (
                <div key={symbol.symbol} className="rounded border border-line bg-panel p-2 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-slate-700">{symbol.symbol}</span>
                    <span className={symbol.status === "ready" ? "text-emerald-700" : "text-amber-700"}>{symbol.status}</span>
                  </div>
                  <div className="mt-1 text-slate-500">
                    {symbol.latency_seconds == null ? "Latency unavailable" : `${Math.round(symbol.latency_seconds)}s latency`}
                  </div>
                  {symbol.unavailable_reason && <div className="mt-1 text-slate-500">{symbol.unavailable_reason}</div>}
                  {symbol.missing_intervals.length > 0 && <div className="mt-1 text-coral">{symbol.missing_intervals.length} missing interval(s)</div>}
                </div>
              ))}
            </div>
            <div className="mt-3 flex flex-wrap gap-3 text-[11px] text-slate-500">
              <span>Paper ledger: {preflight.paper_ledger.status}</span>
              <span>Regular session: {preflight.regular_session ? "yes" : "no"}</span>
              <span>Paper only: {preflight.paper_only ? "yes" : "no"}</span>
              <span>Live authorized: {preflight.live_authorized ? "yes" : "no"}</span>
            </div>
            {!preflight.regular_session && (
              <div className="mt-2 rounded border border-amber-200 bg-amber-50 px-2 py-1.5 text-xs text-amber-800" data-testid="forward-trial-next-session">
                NYSE regular session is closed. Next eligible open:{" "}
                <span className="font-semibold">{formatNextSessionOpen(preflight.next_regular_session_open)}</span>
              </div>
            )}
            {preflight.reason && <div className="mt-2 text-xs font-medium text-amber-700">{preflight.reason}</div>}
          </>
        ) : (
          <div className="mt-3 text-xs text-slate-500">Preflight evidence unavailable.</div>
        )}
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        <div className="rounded-md border border-line bg-white p-3">
          <div className="flex items-center justify-between mb-2">
            <div className="font-semibold text-sm text-slate-800">Performance Metrics</div>
            {latestMetric && <div className="text-xs text-slate-500">As of {new Date(latestMetric.as_of).toLocaleDateString()} • {latestMetric.classification}</div>}
          </div>
          
          {loading ? (
            <div className="mt-2 text-xs text-slate-500">Loading metrics...</div>
          ) : latestMetric ? (
            <>
              <div className="grid grid-cols-2 gap-2 text-xs xl:grid-cols-3">
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Closed Trades</div>
                <div className="mt-1 font-medium text-slate-800">{payload.closed_trades as number ?? "0"}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Win Rate</div>
                <div className="mt-1 font-medium text-slate-800">{formatNull(payload.win_rate == null ? null : Number(payload.win_rate), percent)}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Net PnL</div>
                <div className="mt-1 font-medium text-slate-800">{formatNull(payload.net_pnl, currency)}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Gross PnL (Prov)</div>
                <div className="mt-1 font-medium text-slate-800">{formatNull(payload.provisional_gross_pnl ?? payload.gross_pnl, currency)}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Expectancy</div>
                <div className="mt-1 font-medium text-slate-800">{formatNull(payload.expectancy, currency)}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Max Drawdown</div>
                <div className="mt-1 font-medium text-slate-800">{formatNull(payload.max_drawdown, percent)}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Bmk Buy & Hold</div>
                <div className="mt-1 font-medium text-slate-800">{formatNull(payload.benchmark_buy_hold, percent)}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Obs / Exp</div>
                <div className="mt-1 font-medium text-slate-800">{payload.observed_observations as number ?? 0} / {payload.expected_observations as number ?? 0}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Sessions</div>
                <div className="mt-1 font-medium text-slate-800">{payload.observed_sessions as number ?? 0}</div>
              </div>
              <div className="rounded bg-panel p-2">
                <div className="text-slate-500">Decision Coverage</div>
                <div className="mt-1 font-medium text-slate-800">{formatNull(payload.decision_coverage == null ? null : Number(payload.decision_coverage), percent)}</div>
              </div>
              {payload.costs_known === false && (
                <div className="col-span-2 xl:col-span-3 text-amber-600 text-[11px] bg-amber-50 border border-amber-200 p-1.5 rounded mt-1">
                  Costs are unknown; performance may be optimistic.
                </div>
              )}
              </div>
            {(metricHistoryHasMore || metricHistory.length > 0) && (
              <div className="mt-4 border-t border-line pt-3" data-testid={`forward-trial-metric-history-${trial.id}`}>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="text-xs font-semibold text-slate-700">Metric history</div>
                  <span className="text-[11px] text-slate-500" data-testid={`text-forward-trial-metric-history-loaded-${trial.id}`}>
                    Showing {metricHistory.length} of {metricHistoryTotal || metricHistory.length} snapshots
                  </span>
                </div>
                <div className="mt-2 grid gap-1.5">
                  {metricHistory.map((metric, index) => (
                    <div
                      key={`${metric.as_of}-${index}`}
                      className="flex flex-wrap items-center justify-between gap-2 rounded border border-line bg-panel px-2 py-1.5 text-[11px]"
                      data-testid={`row-forward-trial-metric-${trial.id}-${index}`}
                    >
                      <span className="text-slate-600">
                        {metric.as_of ? new Date(metric.as_of).toLocaleString() : "Unknown"}
                      </span>
                      <span className={`rounded border px-1.5 py-0.5 ${classificationClasses(metric.classification)}`}>
                        {metric.classification}
                      </span>
                    </div>
                  ))}
                </div>
                {metricHistoryHasMore && (
                  <button
                    type="button"
                    className="mt-2 rounded border border-line bg-white px-2 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    disabled={loadingMoreMetrics}
                    onClick={() => void loadMoreMetrics()}
                    data-testid={`button-load-more-forward-trial-metrics-${trial.id}`}
                  >
                    {loadingMoreMetrics ? "Loading…" : "Load more metrics"}
                  </button>
                )}
              </div>
            )}
            </>
          ) : (
            <div className="mt-2 text-xs text-slate-500">Metrics unavailable.</div>
          )}
        </div>

        <div className="rounded-md border border-line bg-white p-3">
          <div className="font-semibold text-sm text-slate-800">Recent Decisions</div>
          {loading ? (
            <div className="mt-2 text-xs text-slate-500">Loading decisions...</div>
          ) : decisions.length > 0 ? (
            <>
              <div className="mt-2 flex max-h-48 flex-col gap-2 overflow-y-auto pr-1">
                {decisions.map(d => (
                  <div key={d.id} className="rounded border border-line p-2 text-xs">
                    <div className="flex justify-between font-medium">
                      <span className={!d.qualifying ? "text-coral" : "text-slate-800"}>{d.action} {d.symbol}</span>
                      <span className="text-slate-500">{new Date(d.bar_timestamp).toLocaleString()}</span>
                    </div>
                    {d.rejection_reason && <div className="mt-0.5 text-slate-600">Rejection: {d.rejection_reason}</div>}
                    {d.order_id && <div className="mt-0.5 text-slate-500">Order: {d.order_id}</div>}
                  </div>
                ))}
              </div>
              <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-500" data-testid={`forward-trial-decision-history-${trial.id}`}>
                <span data-testid={`text-forward-trial-decision-history-loaded-${trial.id}`}>
                  Showing {decisions.length} of {decisionHistoryTotal || decisions.length} decisions
                </span>
                {decisionHistoryHasMore && (
                  <button
                    type="button"
                    className="rounded border border-line bg-white px-2 py-1 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    disabled={loadingMoreDecisions}
                    onClick={() => void loadMoreDecisions()}
                    data-testid={`button-load-more-forward-trial-decisions-${trial.id}`}
                  >
                    {loadingMoreDecisions ? "Loading…" : "Load more decisions"}
                  </button>
                )}
              </div>
              <div className="mt-3 rounded border border-line bg-panel p-3" data-testid={`forward-accuracy-evidence-${trial.id}`}>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="font-semibold text-slate-800">Point-in-time accuracy</div>
                  <span className={`rounded border px-1.5 py-0.5 text-[11px] ${classificationClasses(accuracy?.classification ?? "unknown")}`}>
                    {accuracy?.classification ?? "unknown"}
                  </span>
                </div>
                <div className="mt-2 grid grid-cols-2 gap-2 text-xs xl:grid-cols-4">
                  <div><div className="text-slate-500">Accuracy</div><div className="font-medium">{accuracy?.accuracy?.value == null ? "Unknown" : percent.format(accuracy.accuracy.value)}</div></div>
                  <div><div className="text-slate-500">Brier / ECE</div><div className="font-medium">{accuracy?.calibration?.brier_score == null ? "Unknown" : decimal.format(accuracy.calibration.brier_score)} / {accuracy?.calibration?.expected_calibration_error == null ? "Unknown" : decimal.format(accuracy.calibration.expected_calibration_error)}</div></div>
                  <div><div className="text-slate-500">Resolved coverage</div><div className="font-medium">{accuracy?.coverage?.value == null ? "Unknown" : percent.format(accuracy.coverage.value)} ({accuracy?.window?.sample_count ?? 0}/{accuracy?.window?.prediction_count ?? 0})</div></div>
                  <div><div className="text-slate-500">Drift</div><div className="font-medium">{accuracy?.drift?.status ?? "Unknown"}{accuracy?.drift?.score == null ? "" : ` · ${decimal.format(accuracy.drift.score)}`}</div></div>
                </div>
                <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-slate-500">
                  <span>95% accuracy CI: {accuracy?.accuracy?.confidence_interval ? `${percent.format(accuracy.accuracy.confidence_interval.lower)}–${percent.format(accuracy.accuracy.confidence_interval.upper)}` : "Unknown"}</span>
                  <span>Baseline Brier: {accuracy?.baseline?.brier_score == null ? "Unknown" : decimal.format(accuracy.baseline.brier_score)}</span>
                  <span>Cost-aware return: {accuracy?.cost_aware?.total_return == null ? "Unknown" : percent.format(accuracy.cost_aware.total_return)}</span>
                  <span>Label drawdown: {accuracy?.cost_aware?.max_drawdown == null ? "Unknown" : percent.format(accuracy.cost_aware.max_drawdown)}</span>
                </div>
                {(accuracy?.reason || accuracy?.data_health?.reasons?.length || accuracy?.limitations?.length) && (
                  <div className="mt-2 rounded border border-amber-200 bg-amber-50 p-2 text-[11px] text-amber-800">
                    {accuracy.reason ? <div>{accuracy.reason.replaceAll("_", " ")}</div> : null}
                    {accuracy.data_health?.reasons?.length ? <div>Data health: {accuracy.data_health.reasons.join(", ")}</div> : null}
                    {accuracy.limitations?.map((limitation) => <div key={limitation}>{limitation}</div>)}
                  </div>
                )}
              </div>
            </>
          ) : (
            <div className="mt-2 text-xs text-slate-500">No decisions recorded.</div>
          )}
        </div>
      </div>

      <div className="rounded-md border border-line bg-white p-3" data-testid={`forward-trial-evidence-${trial.id}`}>
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <div className="font-semibold text-sm text-slate-800">Session evidence breakdown</div>
            <div className="mt-0.5 max-w-2xl text-xs text-slate-500">
              Elapsed regular sessions are not the same as sessions with evidenced decisions. Missing or rejected evidence is a coverage failure, not a skipped session.
            </div>
          </div>
          {evidence?.summary && (
            <span className={`rounded border px-2 py-1 text-xs font-semibold ${classificationClasses(evidence.summary.classification)}`} data-testid={`status-forward-evidence-${trial.id}`}>
              {evidence.summary.classification}
            </span>
          )}
        </div>
        {evidence ? (
          <>
            <div className="mt-3 grid grid-cols-2 gap-2 text-xs sm:grid-cols-3 lg:grid-cols-8">
              {([
                ["elapsed-sessions", "Elapsed sessions", evidence.summary.elapsed_sessions],
                ["evidenced-sessions", "Evidenced sessions", evidence.summary.evidenced_sessions],
                ["expected-decisions", "Expected decisions", evidence.summary.expected_decisions],
                ["observed-decisions", "Observed decisions", evidence.summary.observed_decisions],
                ["evidenced-decisions", "Evidenced decisions", evidence.summary.verified_decisions ?? 0],
                ["rejected-decisions", "Rejected decisions", evidence.summary.rejected_decisions],
                ["missing-decisions", "Missing decisions", evidence.summary.missing_decisions],
                ["duplicate-exclusions", "Duplicates excluded", evidence.summary.duplicate_exclusions ?? 0],
              ] as const).map(([key, label, value]) => (
                <div key={key} className="rounded bg-panel p-2" data-testid={`metric-forward-evidence-${key}-${trial.id}`}>
                  <div className="text-slate-500">{label}</div>
                  <div className="mt-1 font-semibold text-slate-800">{formatEvidenceNumber(value)}</div>
                </div>
              ))}
            </div>
            <div className="mt-2 flex flex-wrap gap-3 text-[11px] text-slate-500">
              <span data-testid={`text-forward-evidence-coverage-${trial.id}`}>Decision coverage: {evidence.summary.decision_coverage ?? "Unknown"}</span>
              <span data-testid={`text-forward-evidence-as-of-${trial.id}`}>As of: {evidence.as_of ? new Date(evidence.as_of).toLocaleString() : "Unknown"}</span>
              <span data-testid={`text-forward-evidence-metric-classification-${trial.id}`}>Metric classification: {latestMetric?.classification ?? "unknown"}</span>
            </div>
            {evidence.summary.costs_known === false && (
              <div className="mt-2 rounded border border-amber-200 bg-amber-50 px-2 py-1.5 text-xs text-amber-800" data-testid={`notice-forward-evidence-costs-unknown-${trial.id}`}>
                Costs are unknown; net performance is unavailable and cannot be inferred from gross results.
              </div>
            )}
            {evidence.summary.historical_evidence_status && evidence.summary.historical_evidence_status !== "verified" && (
              <div className="mt-2 rounded border border-amber-200 bg-amber-50 px-2 py-1.5 text-xs text-amber-800" data-testid={`notice-forward-evidence-history-unknown-${trial.id}`}>
                Historical feed or health evidence is {evidence.summary.historical_evidence_status}; it was not reconstructed as verified.
                {evidence.summary.historical_evidence_reason ? ` ${evidence.summary.historical_evidence_reason}` : ""}
              </div>
            )}
            <div className="mt-3 grid gap-2" data-testid={`forward-evidence-sessions-${trial.id}`}>
              {evidence.sessions.length > 0 ? evidence.sessions.map((session) => (
                <EvidenceSessionRow key={session.session_id} session={session} trialId={trial.id} />
              )) : (
                <div className="rounded border border-amber-200 bg-amber-50 p-2 text-xs text-amber-800" data-testid={`text-forward-evidence-sessions-empty-${trial.id}`}>
                  No evidenced sessions are available. This is an explicit coverage failure, not an extended evaluation window.
                </div>
              )}
            </div>
            {(evidenceHasMore || evidence.sessions.length > 0) && (
              <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-500">
                <span data-testid={`text-forward-evidence-loaded-${trial.id}`}>
                  Showing {evidence.sessions.length} of {evidenceTotal || evidence.sessions.length} sessions
                </span>
                {evidenceHasMore && (
                  <button
                    type="button"
                    className="rounded border border-line bg-white px-2 py-1 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    disabled={loadingMoreEvidence}
                    onClick={() => void loadMoreEvidence()}
                    data-testid={`button-load-more-forward-evidence-${trial.id}`}
                  >
                    {loadingMoreEvidence ? "Loading…" : "Load more sessions"}
                  </button>
                )}
              </div>
            )}
            {(evidence.execution_sources?.length ?? 0) > 0 && (
              <div className="mt-3 flex flex-wrap gap-2 text-[11px]">
                <span className="font-semibold text-slate-600">Trial-owned execution evidence:</span>
                {evidence.execution_sources?.map((source, index) => (
                  <span key={`${source.source_id ?? source.identifier ?? "source"}-${index}`} className="text-slate-600" data-testid={`text-forward-evidence-execution-source-${trial.id}-${index}`}>
                    {sourceLabel(source)}
                  </span>
                ))}
              </div>
            )}
          </>
        ) : (
          <div className="mt-3 rounded border border-amber-200 bg-amber-50 p-2 text-xs text-amber-800" data-testid={`text-forward-evidence-unavailable-${trial.id}`}>
            Session evidence is unavailable; elapsed metrics must not be treated as evidenced decisions.
          </div>
        )}
      </div>

      <div className="rounded-md border border-line bg-white p-3" data-testid={`forward-trial-report-history-${trial.id}`}>
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <div className="font-semibold text-sm text-slate-800">Versioned report history</div>
            <div className="mt-0.5 text-xs text-slate-500">Reports are immutable snapshots with trial, model, policy, source, and as-of lineage. Retrieval never changes trading state.</div>
          </div>
          <span className="rounded border border-emerald-200 bg-emerald-50 px-2 py-1 text-[11px] font-semibold text-emerald-700" data-testid={`status-forward-trial-report-safety-${trial.id}`}>
            Read only · no promotion, resume, or live authorization
          </span>
        </div>
        {reportError && <div className="mt-2 text-xs text-amber-700" data-testid={`text-forward-trial-report-error-${trial.id}`}>{reportError}</div>}
        {reportHistory.length > 0 ? (
          <div className="mt-3 grid gap-2">
            {reportHistory.map((report) => (
              <details key={String(report.id)} className="rounded border border-line bg-panel p-2 text-xs" data-testid={`row-forward-trial-report-${trial.id}-${report.id}`}>
                <summary className="flex cursor-pointer list-none flex-wrap items-center justify-between gap-2">
                  <div className="grid gap-1">
                    <div className="font-semibold text-slate-800">
                      Version {report.version} · {report.classification}
                    </div>
                    <div className="text-slate-500">
                      As of {report.as_of ? new Date(report.as_of).toLocaleString() : "Unknown"} · {report.created_at ? new Date(report.created_at).toLocaleString() : "Unknown"}
                    </div>
                    <div className="break-all text-[11px] text-slate-500" data-testid={`text-forward-trial-report-digest-${trial.id}-${report.id}`}>
                      Stable digest: {report.report_hash || report.digest || "Unknown"}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="inline-flex items-center gap-1.5 rounded border border-line bg-white px-2 py-1.5 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    disabled={downloadingReportId === report.id}
                    onClick={(event) => {
                      event.preventDefault();
                      void handleReportDownload(report);
                    }}
                    data-testid={`button-download-forward-trial-report-${trial.id}-${report.id}`}
                  >
                    <Download size={13} />
                    {downloadingReportId === report.id ? "Preparing…" : "Download report"}
                  </button>
                </summary>
                <div className="mt-3 grid gap-2 border-t border-line pt-2 text-[11px] text-slate-600">
                  <div data-testid={`text-forward-trial-report-lineage-${trial.id}-${report.id}`}>
                    Trial: {report.trial_id} · Model: {String(report.reproducibility?.model_id ?? report.lineage.model_id ?? report.lineage.model_hash ?? "Unknown")} · Policy: {String(report.reproducibility?.policy_version ?? report.lineage.policy_version ?? "Unknown")}
                  </div>
                  <div data-testid={`text-forward-trial-report-sources-${trial.id}-${report.id}`}>
                    Source identifiers: {(report.source_ids ?? report.reproducibility?.source_ids ?? []).join(", ") || "Unknown"}
                  </div>
                  <div>
                    Readiness gates: {Object.entries(report.readiness_gates ?? {}).map(([name, gate]) => `${name}=${gate.status}`).join(" · ") || "Unknown"}
                  </div>
                  <div>
                    Session breakdown: {report.sessions.length} session(s) · {report.summary.expected_decisions} expected · {report.summary.observed_decisions} observed · {report.summary.verified_decisions ?? 0} evidenced · {report.summary.rejected_decisions} rejected · {report.summary.missing_decisions} missing · {report.summary.duplicate_exclusions ?? 0} duplicates excluded
                  </div>
                </div>
              </details>
            ))}
            {(reportHistoryHasMore || reportHistory.length > 0) && (
              <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-500">
                <span data-testid={`text-forward-trial-report-history-loaded-${trial.id}`}>
                  Showing {reportHistory.length} of {reportHistoryTotal || reportHistory.length} report versions
                </span>
                {reportHistoryHasMore && (
                  <button
                    type="button"
                    className="rounded border border-line bg-white px-2 py-1 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    disabled={loadingMoreReports}
                    onClick={() => void loadMoreReports()}
                    data-testid={`button-load-more-forward-trial-reports-${trial.id}`}
                  >
                    {loadingMoreReports ? "Loading…" : "Load more reports"}
                  </button>
                )}
              </div>
            )}
          </div>
        ) : (
          <div className="mt-3 text-xs text-slate-500" data-testid={`text-forward-trial-report-history-empty-${trial.id}`}>
            No previously generated report versions are available.
          </div>
        )}
      </div>

      <div className="rounded-md border border-line bg-white p-3" data-testid={`promotion-readiness-${trial.id}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="font-semibold text-sm text-slate-800">Promotion Readiness</div>
            <div className="mt-0.5 text-xs text-slate-500">Read-only evidence. This report never changes the model, binding, or trading authorization.</div>
          </div>
          {readiness && (
            <span className={`rounded border px-2 py-1 text-xs font-semibold ${
              readiness.decision === "pass" ? "border-emerald-200 bg-emerald-50 text-emerald-700" :
              readiness.decision === "fail" ? "border-red-200 bg-red-50 text-red-700" :
              "border-amber-200 bg-amber-50 text-amber-700"
            }`}>
              {readiness.decision === "unknown" ? "INSUFFICIENT EVIDENCE" : readiness.decision.toUpperCase()}
            </span>
          )}
        </div>
        {readiness ? (
          <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            {Object.entries(readiness.gates).map(([name, gate]) => (
              <div key={name} className="rounded border border-line bg-panel p-2 text-xs">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium text-slate-700">{name.replaceAll("_", " ")}</span>
                  <span className={gate.status === "pass" ? "text-emerald-700" : gate.status === "fail" ? "text-red-700" : "text-amber-700"}>
                    {gate.status}
                  </span>
                </div>
                {gate.value !== undefined && <div className="mt-1 text-slate-600">Observed: {String(gate.value)}{gate.required !== undefined ? ` · Required: ${String(gate.required)}` : ""}</div>}
                {gate.reason && <div className="mt-1 text-slate-500">{gate.reason}</div>}
              </div>
            ))}
          </div>
        ) : (
          <div className="mt-3 text-xs text-slate-500">Readiness report unavailable.</div>
        )}
        {readiness && (
          <div className="mt-3 flex flex-wrap gap-3 text-[11px] text-slate-500">
            <span>Paper only: {readiness.paper_only ? "yes" : "no"}</span>
            <span>Live authorized: {readiness.live_authorized ? "yes" : "no"}</span>
            <span>Promotion authorized: no</span>
            <span>Audit hash: {readiness.report_hash.slice(0, 12)}…</span>
          </div>
        )}
      </div>

      <RoleGate requires="operator">
        <div className="rounded-md border border-line bg-white p-3" data-testid={`paper-graduation-${trial.id}`}>
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <div className="font-semibold text-sm text-slate-800">Paper graduation review</div>
              <div className="mt-0.5 text-xs text-slate-500">
                Archive an immutable approval or rejection package. Approval never enables live trading and fails closed when evidence is missing.
              </div>
            </div>
            <span className="rounded border border-amber-200 bg-amber-50 px-2 py-1 text-[11px] font-semibold text-amber-800">
              Paper only · live disabled
            </span>
          </div>
          {graduationPackages.length > 0 && (
            <div className="mt-3 grid gap-2">
              {graduationPackages.map(item => (
                <div key={item.id} className="rounded border border-line bg-panel p-2 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <span className={item.decision === "approved" ? "font-semibold text-emerald-700" : "font-semibold text-red-700"}>
                        {item.decision.toUpperCase()}
                      </span>
                      <span className="ml-2 text-slate-500">{new Date(item.created_at).toLocaleString()} · {item.reviewer_actor}</span>
                    </div>
                    <button type="button" className="inline-flex items-center gap-1 text-slate-700" onClick={() => void handleGraduationDownload(item)}>
                      <Download size={13} /> Download
                    </button>
                  </div>
                  <div className="mt-1 text-slate-600">{item.reviewer_reason}</div>
                  <div className="mt-1 text-[11px] text-slate-500">{item.blockers.length} blocker{item.blockers.length === 1 ? "" : "s"} · hash {item.package_hash.slice(0, 12)}…</div>
                  {item.blockers.length > 0 && (
                    <ul className="mt-2 list-disc pl-4 text-[11px] text-amber-800">
                      {item.blockers.map(blocker => <li key={`${blocker.category}-${blocker.key}`}>{blocker.reason}</li>)}
                    </ul>
                  )}
                </div>
              ))}
            </div>
          )}
          <div className="mt-3 grid gap-2 sm:grid-cols-[10rem_1fr_auto]">
            <select className="h-9 rounded border border-line bg-white px-2 text-xs" value={graduationDecision} onChange={event => setGraduationDecision(event.target.value as "approved" | "rejected")}>
              <option value="rejected">Reject / block</option>
              <option value="approved">Approve paper graduation</option>
            </select>
            <input className="h-9 rounded border border-line px-3 text-xs" value={graduationReason} onChange={event => setGraduationReason(event.target.value)} placeholder="Reviewer reason (required)" />
            <button type="button" disabled={reviewingGraduation || graduationReason.trim().length < 3 || !readiness} onClick={() => void handleGraduationReview()} className="h-9 rounded bg-slate-900 px-3 text-xs font-semibold text-white disabled:opacity-50">
              {reviewingGraduation ? "Archiving…" : "Archive review"}
            </button>
          </div>
          {graduationError && <div className="mt-2 text-xs text-red-700">{graduationError}</div>}
        </div>
        <div className="flex flex-wrap gap-2 pt-2" data-testid="forward-trial-operator-controls">
          {trial.status === "approved" && (
            <button
              disabled={isBusy}
              onClick={() => handleAction(() => startForwardTrial(trial.id))}
              className="inline-flex items-center gap-1.5 rounded bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50"
            >
              <Play size={14} /> Start Trial
            </button>
          )}
          {trial.status === "running" && !showPauseForm && (
            <button
              disabled={isBusy}
              onClick={() => setShowPauseForm(true)}
              className="inline-flex items-center gap-1.5 rounded border border-amber-300 bg-amber-50 px-3 py-1.5 text-xs font-semibold text-amber-800 disabled:opacity-50"
            >
              <Pause size={14} /> Pause
            </button>
          )}
          {showPauseForm && trial.status === "running" && (
            <div className="flex items-center gap-2 rounded border border-amber-200 bg-amber-50 p-2">
              <input 
                type="text"
                placeholder="Reason for pause..."
                value={pauseReason}
                onChange={e => setPauseReason(e.target.value)}
                className="h-7 w-48 rounded border border-amber-200 px-2 text-xs text-amber-900 placeholder:text-amber-600/50"
              />
              <button
                disabled={isBusy || !pauseReason.trim()}
                onClick={() => handleAction(() => pauseForwardTrial(trial.id, pauseReason))}
                className="rounded bg-amber-600 px-2 py-1 text-xs font-semibold text-white disabled:opacity-50"
              >
                Confirm Pause
              </button>
              <button
                disabled={isBusy}
                onClick={() => { setShowPauseForm(false); setPauseReason(""); }}
                className="rounded border border-amber-300 px-2 py-1 text-xs font-medium text-amber-700 disabled:opacity-50"
              >
                Cancel
              </button>
            </div>
          )}
          {(trial.status === "paused" || trial.status === "blocked") && (
            <button
              data-testid="button-resume-forward-trial"
              disabled={isBusy}
              onClick={() => handleAction(() => resumeForwardTrial(trial.id))}
              className="inline-flex items-center gap-1.5 rounded border border-emerald-300 bg-emerald-50 px-3 py-1.5 text-xs font-semibold text-mint disabled:opacity-50"
            >
              <Play size={14} /> Resume
            </button>
          )}
          {(trial.status === "running" || trial.status === "paused" || trial.status === "approved" || trial.status === "blocked") && (
            <button
              data-testid="button-stop-forward-trial"
              disabled={isBusy}
              onClick={() => handleAction(() => stopForwardTrial(trial.id))}
              className="inline-flex items-center gap-1.5 rounded border border-red-200 bg-red-50 px-3 py-1.5 text-xs font-semibold text-coral disabled:opacity-50"
            >
              <Square size={14} /> Stop
            </button>
          )}
        </div>
      </RoleGate>
    </div>
  );
}


export function ForwardPaperEvaluationPanel() {
  const [trials, setTrials] = useState<ForwardTrial[]>([]);
  const [bindings, setBindings] = useState<ForwardTrialBindingEligible[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [expandedTrial, setExpandedTrial] = useState<string | null>(null);
  
  const [isCreating, setIsCreating] = useState(false);
  const [createBindingId, setCreateBindingId] = useState<number | "">("");

  const loadData = useCallback(async () => {
    try {
      const [tRes, bRes] = await Promise.all([
        getForwardTrials(),
        getForwardTrialsEligibleBindings().catch(() => []) // Viewer might not have access or it might be empty
      ]);
      setTrials(tRes);
      setBindings(bRes);
      setError("");
    } catch (e) {
      setError("Failed to load forward paper evaluation data.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadData();
    return pollWhileVisible(() => {
      // Poll if we have any running trials
      setTrials(current => {
        if (current.some(t => t.status === "running")) {
          void loadData();
        }
        return current;
      });
    }, 15000);
  }, [loadData]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!createBindingId) return;
    try {
      setIsCreating(true);
      await createForwardTrial(Number(createBindingId));
      setCreateBindingId("");
      await loadData();
    } catch (e) {
      console.error(e);
    } finally {
      setIsCreating(false);
    }
  };

  return (
    <section className="rounded-md border border-line bg-white" data-testid="panel-forward-paper-evaluation">
      <div className="flex items-center justify-between border-b border-line p-4">
        <div className="flex items-center gap-2">
          <Beaker size={19} className="text-mint" />
          <h2 className="text-base font-semibold">Forward Paper Evaluation</h2>
        </div>
        <RoleGate requires="admin">
          <div className="text-xs font-semibold text-mint bg-emerald-50 border border-emerald-200 px-2 py-1 rounded" data-testid="forward-trial-admin-surface">
            Admin Approved Surface
          </div>
        </RoleGate>
      </div>

      <div className="p-4 text-sm text-slate-600 border-b border-line bg-slate-50">
        Controlled environment for gathering verifiable forward evidence on strategy models.
        Trials execute isolated paper logic with fixed lineage criteria.
      </div>

      {error && <div className="p-4 text-sm text-coral bg-red-50">{error}</div>}

      <RoleGate requires="admin">
        {bindings.length > 0 && (
          <div className="border-b border-line p-4" data-testid="forward-trial-admin-controls">
            <h3 className="text-sm font-semibold text-slate-800 mb-3">Approve New Trial</h3>
            <form onSubmit={handleCreate} className="flex flex-wrap items-end gap-3">
              <label className="grid gap-1.5 text-xs font-semibold text-slate-700">
                Eligible Binding
                <select 
                  className="h-9 w-64 rounded-md border border-line bg-white px-3 text-sm focus-ring"
                  value={createBindingId}
                  onChange={e => setCreateBindingId(e.target.value ? Number(e.target.value) : "")}
                  disabled={isCreating}
                >
                  <option value="">Select a binding...</option>
                  {bindings.filter(b => b.eligible).map(b => (
                    <option key={b.binding_id} value={b.binding_id}>
                      Binding {b.binding_id} (Model {b.model_run_id || "?"})
                    </option>
                  ))}
                </select>
              </label>

              <button
                type="submit"
                disabled={!createBindingId || isCreating}
                className="h-9 rounded-md bg-mint px-4 text-sm font-semibold text-white disabled:opacity-50 focus-ring"
              >
                {isCreating ? "Approving..." : "Approve Trial"}
              </button>
            </form>
          </div>
        )}
      </RoleGate>

      <div className="divide-y divide-line">
        {loading && trials.length === 0 ? (
          <div className="p-8 text-center text-sm text-slate-500">Loading trials...</div>
        ) : trials.length === 0 && error ? (
          <div className="p-8 text-center text-sm text-slate-600">Trials not loaded; whether one is active is unknown.</div>
        ) : trials.length === 0 ? (
          <div className="p-8 text-center">
            <CircleOff className="mx-auto mb-2 text-slate-400" size={24} />
            <div className="text-sm font-medium text-slate-600">No forward trials active</div>
            <div className="mt-1 text-xs text-slate-500">Admin must approve a binding to begin.</div>
          </div>
        ) : (
          trials.map(trial => {
            const isExpanded = expandedTrial === trial.id;
            return (
              <div key={trial.id} className="group flex flex-col">
                <button
                  data-testid={`forward-trial-row-${trial.id}`}
                  onClick={() => setExpandedTrial(isExpanded ? null : trial.id)}
                  className="flex items-center justify-between p-4 hover:bg-slate-50 transition-colors text-left"
                >
                  <div className="flex items-center gap-4">
                    {isExpanded ? <ChevronDown size={16} className="text-slate-400" /> : <ChevronRight size={16} className="text-slate-400" />}
                    <div className="flex flex-col gap-1">
                      <div className="flex items-center gap-2">
                        <span className="font-semibold text-sm text-slate-900">{trial.id}</span>
                        <span className="text-sm text-slate-500">
                          Binding {trial.binding_id}
                          {trial.source_cycle_id ? ` · cycle ${trial.source_cycle_id.slice(0, 12)}…` : ""}
                        </span>
                      </div>
                      <div className="flex gap-3 text-xs text-slate-500">
                        {trial.policy?.paper_only !== false && <span className="text-mint flex items-center gap-1"><ShieldCheck size={12}/> Paper</span>}
                      </div>
                    </div>
                  </div>
                  <div className="flex items-center gap-4">
                    <div className="text-xs text-right mr-2">
                      <div className="text-slate-500">Started</div>
                      <div className="font-medium text-slate-700">{trial.started_at ? new Date(trial.started_at).toLocaleDateString() : "-"}</div>
                    </div>
                    <StatusPill status={trial.status} />
                  </div>
                </button>
                {isExpanded && <TrialDetailView trial={trial} onActionComplete={loadData} />}
              </div>
            );
          })
        )}
      </div>
    </section>
  );
}
