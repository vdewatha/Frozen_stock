import { useCallback, useEffect, useState } from "react";
import { RotateCcw, ShieldAlert, ShieldCheck, Square, Waves } from "lucide-react";

import { RoleGate } from "@/components/access-control";
import { HoldingSettlement } from "@/components/holding-settlement";

import { AskFirst } from "./ask-first";
import { SafetyControlBar } from "@/components/safety-control-bar";
import {
  ApiError,
  acceptStockSplit,
  acknowledgeStockPaperAccountingReview,
  cancelStockPaperRecovery,
  getErrorMessage,
  getActiveRiskRule,
  getStockPaperRecovery,
  resumeStockPaperAccount,
  rollbackStockPaperToLastKnownGood,
  settleStockHolding,
  type StockAutoResumeStatus,
  type StockPaperRecoveryStatus,
  type StockRecoveryActionResult,
  type StockSplitReview,
} from "@/lib/api";
import { pollWhileVisible } from "@/lib/poll-while-visible";

function formatTime(value: string | null): string {
  if (!value) return "Unavailable";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

/**
 * Two separate locks stop paper trading: the recovery pause and the account's own halt.
 * Automatic resume only looks after the first, so with no pause it must still name the second.
 */
export function AutoResumeSection({ autoResume, accountStatus, accountHaltReason, cashDifference, needsYou }: {
  autoResume: StockAutoResumeStatus; accountStatus?: string | null; accountHaltReason?: string | null; cashDifference?: boolean; needsYou?: boolean;
}) {
  const current = autoResume.current;
  const accountHalted = !current.halted && accountStatus === "halted";
  const tone = accountHalted
    ? "border-red-200 bg-red-50 text-red-950"
    : !current.halted
    ? "border-line bg-slate-50 text-slate-700"
    : current.explained
      ? "border-emerald-200 bg-emerald-50 text-emerald-950"
      : "border-red-200 bg-red-50 text-red-950";
  return (
    <div className="grid gap-2 border-t border-line p-4 text-xs" data-testid="recovery-auto-resume">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold">Automatic resume</span>
        <span className="rounded border border-line bg-slate-50 px-2 py-0.5">{autoResume.enabled ? "enabled" : "disabled"}</span>
      </div>
      <div className={`rounded-md border p-3 ${tone}`} data-testid="recovery-auto-resume-current">
        {accountHalted
          ? `Paper trading is halted by the account, not by recovery: ${accountHaltReason ?? "no reason recorded"}. ${needsYou
            ? "Automatic resume does not act on this. It ends when you say what became of the shares, in the form above."
            : cashDifference
            ? "Automatic resume does not act on this. The halt ends by itself at the first broker check where cash and shares match again; the line-by-line check is under Portfolio, Account rebuild."
            : "Automatic resume does not act on this."}`
          : !current.halted
          ? "No halt is waiting for recovery."
          : current.explained
            ? `Explained technical halt (${(current.class ?? "unknown").replaceAll("_", " ")}): resumes automatically once cooldown, reconciliation, accounting, in-flight order and monitoring gates are clear.`
            : `Needs an operator: ${current.reason}`}
      </div>
      {autoResume.history.length ? (
        <ul className="grid gap-1" data-testid="recovery-auto-resume-history">
          {autoResume.history.slice(0, 8).map((event) => (
            <li key={event.id} className="flex flex-wrap gap-2 text-slate-600">
              <span className="font-semibold">{formatTime(event.created_at)}</span>
              <span className="rounded border border-line px-1.5 capitalize">{event.status.replaceAll("_", " ")}</span>
              <span>{event.reason}</span>
            </li>
          ))}
        </ul>
      ) : (
        <div className="text-slate-500">No automatic resume decisions recorded yet.</div>
      )}
    </div>
  );
}

const RESUME_WAITING_STATUSES = ["cooldown", "revalidation_required", "resumable"];

/**
 * What the Recovery tab says about the global kill switch. The backend's
 * resume_stock_paper_after_revalidation clears the kill switch itself when every
 * gate passes, so a separate Reset is only offered once recovery is already
 * armed/resumable but the kill switch is still on.
 */
export function recoveryKillSwitchGuidance(status: string | null | undefined, killSwitchEnabled: boolean | null) {
  const canResume = !!status && RESUME_WAITING_STATUSES.includes(status);
  const recoveryCleared = status === "armed" || status === "resumable";
  const offerReset = killSwitchEnabled === true && recoveryCleared;
  let hint: string;
  if (killSwitchEnabled === null) {
    hint = "Kill switch state is unavailable.";
  } else if (offerReset) {
    hint = status === "resumable"
      ? "The global kill switch is still on. Resume clears it once every gate passes, or reset it directly with a reason."
      : "Recovery is armed but the global kill switch is still on. Reset it with a reason to let strategies trade.";
  } else if (killSwitchEnabled && canResume) {
    hint = "Resume paper recovery also clears the global kill switch once every gate passes.";
  } else if (killSwitchEnabled && status === "paused") {
    hint = "Resume is not available: the last cancel or flatten did not finish. Press Cancel and flatten again to sell the rest, or Cancel orders to keep the positions.";
  } else if (killSwitchEnabled) {
    hint = "The global kill switch is on. Finish the recovery steps above; resume clears it once every gate passes.";
  } else {
    hint = "The global kill switch is off.";
  }
  return { canResume, offerReset, hint };
}

/** Shown beside the buttons, before the click: neither label says that the stop-losses go too. */
export function CancelOrdersWarning() {
  return (
    <p className="w-full rounded-md border border-amber-300 bg-amber-50 p-3 text-xs text-amber-950" data-testid="cancel-orders-warning">
      <strong>Both cancel buttons remove every stop-loss.</strong> Cancel orders keeps your positions with no stop-loss, and none is
      put back until paper trading resumes. To stop buying and keep the stop-losses, use Kill Switch instead.
    </p>
  );
}

/**
 * What a cancel left behind: unsold positions, or positions with no stop-loss. Stays until the next recovery action,
 * so it says when it was true: orders fill and stops come back afterwards.
 */
export function FlattenResult({ result }: { result: StockRecoveryActionResult | null }) {
  if (!result?.summary) return null;
  const flatten = result.positions !== undefined;
  const clean = result.status === "revalidation_required" && (flatten
    ? !(result.positions ?? []).some((row) => row.outcome !== "sold" && row.outcome !== "already_closed")
    : result.positions_without_stop?.length === 0);
  return (
    <div
      className={`border-t px-4 py-3 text-xs ${clean ? "border-emerald-200 bg-emerald-50 text-emerald-950" : "border-red-200 bg-red-50 text-red-950"}`}
      data-testid="recovery-flatten-result"
      role="status"
    >
      <strong>{flatten ? "Cancel and flatten:" : "Cancel orders:"}</strong> {result.summary}
      {result.at ? <span className="mt-1 block opacity-80">As it was at {formatTime(result.at)}. Portfolio shows what is held now.</span> : null}
    </div>
  );
}

/** No answer came back, which says nothing about the work: Safari stops waiting after a minute, a flatten can take two. */
export function answerWasLost(error: unknown): boolean {
  return !(error instanceof ApiError) || error.status === 502 || error.status === 504;
}

/** The result of a "Cancel and flatten" whose answer was lost, read from the record the server keeps of it. */
export function recordedFlatten(recovery: StockPaperRecoveryStatus | null, afterEventId: number): StockRecoveryActionResult | null {
  const event = (recovery?.events ?? []).filter((row) => row.action === "flatten" && row.id > afterEventId)
    .sort((a, b) => b.id - a.id)[0];
  if (!event) return null;
  return {
    status: event.status === "complete" ? "revalidation_required" : "failed",
    cancelled_order_ids: [], failures: [], flattened_order_ids: [], summary: event.reason, at: event.created_at,
    positions: (event.payload?.positions ?? []) as StockRecoveryActionResult["positions"],
  };
}

export function LostAnswerNotice() {
  return (
    <div className="border-t border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-950" data-testid="recovery-answer-lost" role="status">
      <strong>No answer came back. That does not mean it failed:</strong> once the press has arrived, the server finishes it, and
      selling everything can take two minutes. The result of Cancel and flatten then appears here by itself. If nothing appears
      within five minutes, press again: no share is sold twice. After any other button, read the state shown in this panel instead.
    </div>
  );
}

/** A holding whose share count changed at Alpaca: a person checks it and accepts it. Nothing is accepted without this. */
export function SplitReview({ row, busy, onAccept }: {
  row: StockSplitReview; busy: boolean; onAccept: (request: Parameters<typeof acceptStockSplit>[0]) => void;
}) {
  const [reason, setReason] = useState("");
  const [newShares, setNewShares] = useState("");
  const [oldShares, setOldShares] = useState("");
  const [day, setDay] = useState("");
  const typed = !row.explained && row.cash_matches;
  const ready = row.cash_matches && reason.trim().length >= 3 && (row.explained || (Number(newShares) > 0 && Number(oldShares) > 0 && day !== ""));
  const input = "focus-ring h-9 rounded-md border border-amber-300 bg-white px-2 text-sm";
  return (
    <div className="grid w-full gap-2 rounded-md border border-amber-300 bg-amber-50 p-3 text-xs text-amber-950" data-testid={`split-review-${row.symbol}`}>
      <div className="font-semibold">{row.symbol}: Alpaca shows {row.broker_shares} shares, the recorded trades give {row.expected_shares}</div>
      <p>
        {row.listed_split ? `Alpaca lists a ${row.listed_split} split on ${row.ex_date}. ` : ""}
        {row.cash_matches ? `${row.why[0].toUpperCase()}${row.why.slice(1)}.` : "Cash does not match either, so a split cannot be the whole reason. It cannot be accepted here."}
      </p>
      {row.cash_matches ? (
        <RoleGate requires="admin" className="flex flex-wrap items-end gap-2">
          {typed ? (
            <>
              <label className="grid gap-1">New shares<input className={`${input} w-20`} inputMode="decimal" onChange={(event) => setNewShares(event.target.value)} value={newShares} /></label>
              <label className="grid gap-1">for old shares<input className={`${input} w-20`} inputMode="decimal" onChange={(event) => setOldShares(event.target.value)} value={oldShares} /></label>
              <label className="grid gap-1">First day at the new price<input className={input} onChange={(event) => setDay(event.target.value)} type="date" value={day} /></label>
            </>
          ) : null}
          <label className="grid flex-1 gap-1">Why you accept it<input className={`${input} w-full`} maxLength={500} onChange={(event) => setReason(event.target.value)} value={reason} /></label>
          <button
            className="focus-ring h-9 rounded-md border border-amber-400 bg-white px-3 text-sm font-semibold disabled:opacity-60"
            disabled={busy || !ready}
            onClick={() => onAccept({
              symbol: row.symbol, broker_shares: row.broker_shares, reason: reason.trim(),
              ...(typed ? { new_shares: newShares, old_shares: oldShares, ex_date: day } : {}),
            })}
            type="button"
          >
            Accept {row.broker_shares} shares
          </button>
        </RoleGate>
      ) : null}
    </div>
  );
}

export function StockRecoveryPanel({ onKillSwitchChange }: { onKillSwitchChange?: () => void } = {}) {
  const [recovery, setRecovery] = useState<StockPaperRecoveryStatus | null>(null);
  const [killSwitchEnabled, setKillSwitchEnabled] = useState<boolean | null>(null);
  const [message, setMessage] = useState("Loading recovery state");
  const [busy, setBusy] = useState(false);
  const [asking, setAsking] = useState<"none" | "positions" | null>(null);
  const [actionResult, setActionResult] = useState<StockRecoveryActionResult | null>(null);
  const [lostAfter, setLostAfter] = useState<number | null>(null);

  const refreshKillSwitch = useCallback(async () => {
    try {
      const rule = await getActiveRiskRule();
      setKillSwitchEnabled(rule ? rule.value?.kill_switch_enabled === true : null);
    } catch {
      setKillSwitchEnabled(null);
    }
  }, []);

  const refresh = useCallback(async () => {
    void refreshKillSwitch();
    try {
      setRecovery(await getStockPaperRecovery());
      setMessage("Recovery state updated");
    } catch (error) {
      setMessage(getErrorMessage(error, "Recovery state is unavailable."));
    }
  }, [refreshKillSwitch]);

  useEffect(() => {
    void refresh();
    return pollWhileVisible(() => void refresh(), 30_000);
  }, [refresh]);

  useEffect(() => {
    if (lostAfter === null) return;
    const recorded = recordedFlatten(recovery, lostAfter);
    if (!recorded) return;
    setActionResult(recorded);
    setLostAfter(null);
  }, [recovery, lostAfter]);

  async function run(action: () => Promise<StockPaperRecoveryStatus>, pending: string) {
    setBusy(true);
    setMessage(pending);
    setActionResult(null);
    setLostAfter(null);
    try {
      const updated = await action();
      setRecovery(updated);
      setActionResult(updated.action_result ? { ...updated.action_result, at: new Date().toISOString() } : null);
      setMessage("Recovery action recorded. Reconciliation and cooldown gates still apply.");
    } catch (error) {
      if (answerWasLost(error)) {
        setLostAfter(recovery ? Math.max(0, ...recovery.events.map((row) => row.id)) : Number.MAX_SAFE_INTEGER);
        setMessage("No answer yet");
      } else {
        setMessage(getErrorMessage(error, "Recovery action failed."));
      }
    } finally {
      setBusy(false);
    }
  }

  async function resume() {
    setBusy(true);
    setMessage("Checking cooldown, reconciliation, monitoring, and order gates before resume");
    try {
      await resumeStockPaperAccount();
      setActionResult(null);
      await refresh();
      onKillSwitchChange?.();
      setMessage("Paper recovery resumed after all safety gates passed");
    } catch (error) {
      setMessage(getErrorMessage(error, "Paper recovery could not resume."));
    } finally {
      setBusy(false);
    }
  }

  const accountHalted = recovery?.account_status === "halted" || recovery?.accounting_residual || recovery?.account_reconciliation_required;
  const needsRecovery = recovery && (accountHalted || (recovery.status !== "armed" && recovery.status !== "resumable"));
  const displayedStatus = accountHalted ? "halted" : recovery?.status ?? "loading";
  const monitoringPreflight = recovery?.last_monitoring_preflight ?? null;
  const monitoringPreflightCheckedAt = monitoringPreflight?.payload.checked_at ?? monitoringPreflight?.created_at ?? null;
  const monitoringPreflightClear = monitoringPreflight?.status === "clear";
  const sharesNeedAnAnswer = Boolean(recovery?.split_review?.length || recovery?.settlement_review);
  const killSwitchGuidance = recoveryKillSwitchGuidance(recovery?.status, killSwitchEnabled);

  return (
    <section className="rounded-md border border-line bg-white" data-testid="panel-stock-recovery">
      <div className="flex flex-col gap-3 border-b border-line p-4 md:flex-row md:items-start md:justify-between">
        <div>
          <div className="flex items-center gap-2">
            {needsRecovery ? <ShieldAlert size={19} className="text-coral" /> : <ShieldCheck size={19} className="text-mint" />}
            <h2 className="text-base font-semibold">Rollback and Recovery</h2>
            <span className="rounded border border-line bg-slate-50 px-2 py-1 text-xs font-semibold capitalize">{displayedStatus}</span>
          </div>
          <p className="mt-1 text-sm text-slate-500">
            Cancel in-flight paper orders, optionally flatten positions, and restore the recorded last-known-good model only after fresh evidence passes.
          </p>
          <p className="mt-1 text-xs text-slate-500">{message}</p>
        </div>
        <button className="focus-ring inline-flex h-9 items-center gap-2 rounded-md border border-line px-3 text-sm font-medium" disabled={busy} onClick={() => void refresh()} type="button">
          <Waves size={15} /> Refresh
        </button>
      </div>
      <FlattenResult result={actionResult} />
      {lostAfter !== null ? <LostAnswerNotice /> : null}
      <div className="grid gap-3 p-4 md:grid-cols-3">
        <div className="rounded-md border border-line p-3 text-xs">
          <div className="font-semibold">Cooldown</div>
          <div className="mt-1 text-slate-600">{formatTime(recovery?.cooldown_until ?? null)}</div>
        </div>
        <div className="rounded-md border border-line p-3 text-xs">
          <div className="font-semibold">Monitor heartbeat</div>
          <div className="mt-1 text-slate-600">{formatTime(recovery?.last_monitor_heartbeat_at ?? null)}</div>
        </div>
        <div className="rounded-md border border-line p-3 text-xs">
          <div className="font-semibold">Watchdog heartbeat</div>
          <div className="mt-1 text-slate-600">{formatTime(recovery?.last_watchdog_heartbeat_at ?? null)}</div>
        </div>
      </div>
      {recovery ? (
        <div className="grid gap-3 border-t border-line p-4 text-xs md:grid-cols-3">
          <div className={`rounded-md border p-3 ${recovery.accounting_residual ? "border-red-200 bg-red-50 text-red-900" : "border-emerald-200 bg-emerald-50 text-emerald-900"}`}>
            <div className="font-semibold">Accounting residual</div>
            <div className="mt-1">{recovery.accounting_residual ? "Unexplained residual remains" : recovery.accounting_verified ? "Broker accounting verified" : "No unresolved residual recorded"}</div>
          </div>
          <div className="rounded-md border border-line p-3">
            <div className="font-semibold">Account state</div>
            <div className="mt-1 text-slate-600">{recovery.account_status}</div>
            <div className="mt-1 text-slate-500">{recovery.account_reconciliation_required ? "Fresh reconciliation required" : recovery.costs_known ? "Reported costs complete" : "Reported costs remain unknown"}</div>
          </div>
          <div className="rounded-md border border-line p-3">
            <div className="font-semibold">Broker halt reason</div>
            <div className="mt-1 text-slate-600">{recovery.account_halt_reason ?? "None recorded"}</div>
          </div>
        </div>
      ) : null}
      {recovery?.split_review?.length ? (
        <div className="grid gap-2 border-t border-line p-4">
          {recovery.split_review.map((row) => (
            <SplitReview
              busy={busy}
              key={`${row.symbol}-${row.broker_shares}`}
              onAccept={(request) => void run(() => acceptStockSplit(request), `Accepting ${row.broker_shares} shares of ${row.symbol}`)}
              row={row}
            />
          ))}
        </div>
      ) : null}
      {recovery?.settlement_review ? (
        <div className="grid gap-2 border-t border-line p-4">
          <HoldingSettlement
            busy={busy}
            key={JSON.stringify(recovery.settlement_review)}
            onSettle={(request) => void run(() => settleStockHolding(request), `Settling ${request.symbol}`)}
            review={recovery.settlement_review}
          />
        </div>
      ) : null}
      <RoleGate requires="operator" className="flex flex-wrap gap-2 border-t border-line p-4">
        {monitoringPreflight ? (
          <div
            className={`w-full rounded-md border p-3 text-xs ${monitoringPreflightClear ? "border-emerald-300 bg-emerald-50 text-emerald-950" : "border-red-300 bg-red-50 text-red-950"}`}
            data-testid={monitoringPreflightClear ? "monitoring-preflight-clear" : "monitoring-preflight-block"}
          >
            <div className="flex items-center gap-2 font-semibold">
              {monitoringPreflightClear ? <ShieldCheck size={15} /> : <ShieldAlert size={15} />}
              {monitoringPreflightClear ? "Fresh monitoring evidence cleared the recovery block" : "Monitoring preflight blocked recovery"}
            </div>
            <div className="mt-2 grid gap-1 sm:grid-cols-3">
              <div><span className="font-semibold">Status:</span> {monitoringPreflight.status}</div>
              <div><span className="font-semibold">Checked:</span> {formatTime(monitoringPreflightCheckedAt)}</div>
              <div className="sm:col-span-3"><span className="font-semibold">Reason:</span> {monitoringPreflight.reason || "No reason recorded"}</div>
            </div>
            {monitoringPreflightClear ? <p className="mt-2">The monitoring gate is clear; remaining recovery safety gates and the server decision still control resume.</p> : null}
          </div>
        ) : null}
        {recovery?.accounting_review_required ? (
          <div className="w-full rounded-md border border-amber-300 bg-amber-50 p-3 text-xs text-amber-950">
            <div className="font-semibold">Automatic accounting review is blocked</div>
            <p className="mt-1">Paper trading stays halted until the broker's records explain the residual: an exact replay of the account activity, or a later fill with a known commission. {sharesNeedAnAnswer ? "For the shares above it also ends when you say what became of them." : "Operator confirmation does not bypass this gate."}</p>
            {recovery.accounting_review_reason ? <p className="mt-2 text-amber-900">{recovery.accounting_review_reason}</p> : null}
          </div>
        ) : null}
        {!recovery?.accounting_review_required && recovery?.automatic_review_status === "complete" ? (
          <div className="w-full rounded-md border border-emerald-200 bg-emerald-50 p-3 text-xs text-emerald-950">
            <div className="font-semibold">Automatic accounting review completed</div>
            <p className="mt-1">The residual was resolved from broker-complete evidence. Cooldown, fresh monitoring, reconciliation, and in-flight-order gates still control resume.</p>
          </div>
        ) : null}
        <CancelOrdersWarning />
        <button
          className="focus-ring inline-flex h-9 items-center gap-2 rounded-md bg-coral px-3 text-sm font-semibold text-white disabled:opacity-60"
          disabled={busy}
          onClick={() => setAsking("none")}
          type="button"
        >
          <Square size={14} /> Cancel orders
        </button>
        <button
          className="focus-ring inline-flex h-9 items-center gap-2 rounded-md border border-coral/30 bg-red-50 px-3 text-sm font-semibold text-coral disabled:opacity-60"
          disabled={busy}
          onClick={() => setAsking("positions")}
          type="button"
        >
          <ShieldAlert size={14} /> Cancel and flatten
        </button>
        <button
          className="focus-ring inline-flex h-9 items-center gap-2 rounded-md border border-emerald-200 bg-emerald-50 px-3 text-sm font-semibold text-mint disabled:opacity-60"
          disabled={busy || !recovery?.last_known_good_model_run_id}
          onClick={() => void run(() => rollbackStockPaperToLastKnownGood("Operator requested last-known-good model rollback"), "Restoring the last-known-good model binding")}
          type="button"
        >
          <RotateCcw size={14} /> Roll back model
        </button>
        <AskFirst asking={asking} busy={busy} onNo={() => setAsking(null)} onYes={policy => {
          setAsking(null);
          void (policy === "positions"
            ? run(() => cancelStockPaperRecovery("positions", "Operator requested cancellation and position flattening"), "Cancelling orders and preparing position flattening")
            : run(() => cancelStockPaperRecovery("none", "Operator requested atomic cancellation of in-flight stock-paper orders"), "Cancelling every known in-flight paper order"));
        }} />
      </RoleGate>
      <div className="flex flex-wrap items-center gap-3 border-t border-line p-4">
        <RoleGate requires="admin" className="flex flex-wrap gap-2">
          {recovery && killSwitchGuidance.canResume ? (
            <button
              className="focus-ring inline-flex h-9 items-center gap-2 rounded-md border border-emerald-200 bg-emerald-50 px-3 text-sm font-semibold text-mint disabled:opacity-60"
              disabled={busy}
              onClick={() => void resume()}
              type="button"
            >
              <ShieldCheck size={14} /> Resume paper recovery
            </button>
          ) : null}
        </RoleGate>
        <div className="grid gap-1 text-xs" data-testid="recovery-kill-switch">
          <span
            className={`w-fit rounded border px-2 py-1 font-semibold ${killSwitchEnabled ? "border-red-200 bg-red-50 text-coral" : "border-line bg-slate-50 text-slate-600"}`}
            data-testid="recovery-kill-switch-state"
          >
            {killSwitchEnabled === null ? "Kill switch unknown" : killSwitchEnabled ? "Kill switch on" : "Kill switch off"}
          </span>
          <span className="text-slate-500">{killSwitchGuidance.hint}</span>
        </div>
        {killSwitchGuidance.offerReset ? (
          <div className="w-full">
            <SafetyControlBar
              actions={["reset"]}
              align="start"
              onAction={(response) => {
                setKillSwitchEnabled(response.kill_switch_enabled);
                void refresh();
                onKillSwitchChange?.();
              }}
            />
          </div>
        ) : null}
      </div>
      {recovery?.auto_resume ? <AutoResumeSection autoResume={recovery.auto_resume} accountStatus={recovery.account_status}
        accountHaltReason={recovery.account_halt_reason} cashDifference={recovery.accounting_residual}
        needsYou={sharesNeedAnAnswer} /> : null}
      {recovery?.pause_reason ? <div className="border-t border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900"><strong>Recovery reason:</strong> {recovery.pause_reason}</div> : null}
    </section>
  );
}