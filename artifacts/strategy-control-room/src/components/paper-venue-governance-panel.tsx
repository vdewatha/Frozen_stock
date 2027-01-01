import { useEffect, useState } from "react";
import { ClipboardCheck, ShieldCheck } from "lucide-react";

import { RoleGate } from "@/components/access-control";
import {
  activatePaperVenue,
  activatePaperResearchVenue,
  getErrorMessage,
  getPaperResearchVenue,
  getPaperVenueQualification,
  getStockPaperStatus,
  submitPaperResearchVenueQualification,
  submitPaperVenueQualification,
  type PaperResearchVenueStatus,
  type PaperVenueQualificationStatus,
  type StockPaperStatus,
} from "@/lib/api";

const evidenceTemplate = JSON.stringify({
  account_identity: { present: false, matches_configured_binding: false },
  orders: { complete: false },
  executions: { complete: false },
  commissions: {
    complete: false,
    policy_name: "alpaca_paper_commission_free_plus_regulatory_fees",
    policy_acknowledged: false,
    reported_per_fill: false,
    all_in_costs_verified: false,
    account_level_fees_recorded: false,
  },
  cash_activities: { complete: false },
  timestamps: { precise_utc: false },
  pagination: { orders_complete: false, activities_complete: false },
  delayed_events: { captured: false },
  restart_replay: { activities_preserved: false, no_duplicates: false },
  credential_replay: { activities_preserved: false, no_duplicates: false },
  report_period: { start: "", end: "" },
  provider_contract: { name: "alpaca-paper-api", read_paths: ["account", "orders", "activities"] },
}, null, 2);

/** The newest package is the one in force, passing or not: one press with the empty form stopped paper trading. */
export function QualificationSubmit({ untouched, inForce, replace, onReplace, onSubmit, disabled }: {
  untouched: boolean;
  inForce: boolean;
  replace: boolean;
  onReplace: (value: boolean) => void;
  onSubmit: () => void;
  disabled: boolean;
}) {
  return (
    <>
      {inForce ? (
        <label className="flex items-start gap-2 text-xs text-amber-900">
          <input type="checkbox" checked={replace} onChange={event => onReplace(event.target.checked)} />
          <span>Replace the qualification in force. Paper trading stops until the new package passes and is activated again.</span>
        </label>
      ) : null}
      {untouched ? <p className="text-xs text-slate-500">Fill in the evidence above first. Sent as it is, it cannot pass.</p> : null}
      <button className="primary-action w-fit" type="button" onClick={onSubmit} disabled={disabled || untouched || (inForce && !replace)}>Submit qualification</button>
    </>
  );
}

export function PaperVenueGovernancePanel() {
  const [paper, setPaper] = useState<StockPaperStatus | null>(null);
  const [qualification, setQualification] = useState<PaperVenueQualificationStatus | null>(null);
  const [researchVenue, setResearchVenue] = useState<PaperResearchVenueStatus | null>(null);
  const [evidence, setEvidence] = useState(evidenceTemplate);
  const [activationReason, setActivationReason] = useState("");
  const [message, setMessage] = useState("Loading venue evidence");
  const [busy, setBusy] = useState(false);
  const [replace, setReplace] = useState(false);

  async function refresh() {
    const [paperStatus, venueStatus, researchVenueStatus] = await Promise.all([
      getStockPaperStatus(),
      getPaperVenueQualification(),
      getPaperResearchVenue(),
    ]);
    setPaper(paperStatus);
    setQualification(venueStatus);
    setResearchVenue(researchVenueStatus);
    setMessage(venueStatus.reason);
  }

  useEffect(() => {
    let active = true;
    refresh().catch(error => { if (active) setMessage(getErrorMessage(error, "Venue evidence unavailable")); });
    return () => { active = false; };
  }, []);

  async function submitQualification() {
    setBusy(true);
    try {
      const parsed = JSON.parse(evidence) as Record<string, unknown>;
      const result = await submitPaperVenueQualification({
        provider: "alpaca_paper",
        account_id: paper?.account?.account_id ?? "",
        evidence: parsed,
      });
      setReplace(false);
      setMessage(`Qualification recorded as ${result.status}.`);
      await refresh();
    } catch (error) {
      setMessage(getErrorMessage(error, "Qualification could not be recorded"));
    } finally {
      setBusy(false);
    }
  }

  async function submitActivation() {
    if (!qualification?.qualification_id) return;
    setBusy(true);
    try {
      await activatePaperVenue({
        provider: "alpaca_paper",
        qualification_id: qualification.qualification_id,
        reason: activationReason.trim(),
      });
      setMessage("Separate paper activation recorded. Other readiness gates still apply.");
      await refresh();
    } catch (error) {
      setMessage(getErrorMessage(error, "Activation could not be recorded"));
    } finally {
      setBusy(false);
    }
  }

  async function submitResearchQualification() {
    setBusy(true);
    try {
      await submitPaperResearchVenueQualification();
      setMessage("Research-only venue qualification recorded.");
      await refresh();
    } catch (error) {
      setMessage(getErrorMessage(error, "Research qualification could not be recorded"));
    } finally {
      setBusy(false);
    }
  }

  async function submitResearchActivation() {
    if (!researchVenue?.qualification_id) return;
    setBusy(true);
    try {
      await activatePaperResearchVenue({
        qualification_id: researchVenue.qualification_id,
        reason: activationReason.trim(),
      });
      setMessage("Research-only venue activation recorded. Execution gates still apply.");
      await refresh();
    } catch (error) {
      setMessage(getErrorMessage(error, "Research activation could not be recorded"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="rounded-md border border-line bg-white">
      <div className="flex flex-col gap-3 border-b border-line p-4 lg:flex-row lg:items-end lg:justify-between">
        <div>
          <div className="flex items-center gap-2"><ClipboardCheck size={19} className="text-mint" /><h2 className="text-base font-semibold">Paper Venue Governance</h2></div>
          <div className="mt-1 text-sm text-slate-500">Account-specific qualification and separate paper activation.</div>
        </div>
        <button className="secondary-action" type="button" onClick={() => void refresh()} disabled={busy}>Refresh evidence</button>
      </div>
      <div className="grid gap-4 p-4">
        <div className="grid gap-2 text-sm md:grid-cols-3">
          <div><span className="text-slate-500">Provider</span><strong className="ml-2">{qualification?.provider ?? "alpaca_paper"}</strong></div>
          <div><span className="text-slate-500">Qualification</span><strong className="ml-2">{qualification?.qualification_status ?? "unknown"}</strong></div>
          <div><span className="text-slate-500">Activation</span><strong className="ml-2">{!qualification ? "unknown" : qualification.activation_authorized ? "authorized" : "missing"}</strong></div>
        </div>
        <p className="rounded-md border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">{message}. The server validates every field and never treats this record as live authorization.</p>
        <RoleGate requires="operator">
          <div className="grid gap-2">
            <label className="text-sm font-semibold" htmlFor="paper-venue-evidence">Redacted qualification evidence JSON</label>
            <textarea id="paper-venue-evidence" className="min-h-64 rounded-md border border-line bg-slate-50 p-3 font-mono text-xs" value={evidence} onChange={event => setEvidence(event.target.value)} spellCheck={false} />
            <QualificationSubmit
              untouched={evidence.trim() === evidenceTemplate}
              inForce={qualification?.activation_authorized === true}
              replace={replace}
              onReplace={setReplace}
              onSubmit={() => void submitQualification()}
              disabled={busy || !qualification || !paper?.account?.account_id}
            />
          </div>
        </RoleGate>
        <RoleGate requires="admin">
          <div className="grid gap-2 border-t border-line pt-4">
            <label className="text-sm font-semibold" htmlFor="paper-activation-reason">Separate activation reason</label>
            <input id="paper-activation-reason" className="rounded-md border border-line bg-slate-50 p-2 text-sm" value={activationReason} onChange={event => setActivationReason(event.target.value)} placeholder="Why this qualified paper venue may be activated" />
            <button className="secondary-action w-fit" type="button" onClick={() => void submitActivation()} disabled={busy || !qualification?.qualified || !qualification.qualification_id || !activationReason.trim()}><ShieldCheck size={15} />Submit separate activation</button>
          </div>
        </RoleGate>
        <div className="grid gap-3 border-t border-line pt-4">
          <div className="grid gap-2 text-sm md:grid-cols-3">
            <div><span className="text-slate-500">Research qualification</span><strong className="ml-2">{researchVenue?.qualification_status ?? "unknown"}</strong></div>
            <div><span className="text-slate-500">Research activation</span><strong className="ml-2">{!researchVenue ? "unknown" : researchVenue.activation_authorized ? "authorized" : "missing"}</strong></div>
            <div><span className="text-slate-500">Research start</span><strong className="ml-2">{!researchVenue ? "unknown" : researchVenue.venue_ready_for_research_start ? "ready" : "blocked"}</strong></div>
          </div>
          <p className="text-xs text-slate-500">This separate package covers observed paper-research accounting only. It never authorizes execution or live trading.</p>
          <RoleGate requires="operator">
            <button className="primary-action w-fit" type="button" onClick={() => void submitResearchQualification()} disabled={busy || researchVenue?.qualified_for_observed_start}>Record research qualification</button>
          </RoleGate>
          <RoleGate requires="admin">
            <button className="secondary-action w-fit" type="button" onClick={() => void submitResearchActivation()} disabled={busy || !researchVenue?.qualified_for_observed_start || !researchVenue.qualification_id || !activationReason.trim()}><ShieldCheck size={15} />Activate research-only package</button>
          </RoleGate>
        </div>
      </div>
    </section>
  );
}
