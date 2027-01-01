

import { useEffect, useMemo, useState } from "react";
import { Bell, CheckCheck, ExternalLink, RefreshCw, ShieldAlert } from "lucide-react";

import { AlertDeliveryStatus, AlertTestResult, NotificationItem, acknowledgeNotification, getAlertDeliveryStatus, getNotifications, resolveNotification, retryStrategyLearningFailures, sendTestAlert } from "@/lib/api";
import { RoleGate } from "@/components/access-control";

function tone(severity: string): string {
  if (severity === "critical") {
    return "border-coral/30 bg-red-50 text-coral";
  }
  if (severity === "warning") {
    return "border-amber-200 bg-amber-50 text-amber-700";
  }
  return "border-emerald-200 bg-emerald-50 text-mint";
}

function categoryLabel(category: string): string {
  if (!category) {
    return "All";
  }
  return category.replaceAll("_", " ");
}

function governanceHref(item: NotificationItem): string {
  if (item.entity_type === "strategy" && typeof item.entity_id === "number") {
    return `#strategy-governance-row-${item.entity_id}`;
  }
  return "#strategy-governance";
}

const categoryFilters = [
  "",
  "strategy_governance",
  "memory_replay",
  "candidate_activation",
  "reactivation_review",
  "risk_alert",
  "decision_journal",
  "scanner_refresh",
  "scheduled_job",
];

export function NotificationCenter() {
  const [statusFilter, setStatusFilter] = useState("open");
  const [categoryFilter, setCategoryFilter] = useState("");
  // null until this filter has answered: an unanswered filter is not an empty one.
  const [loaded, setNotifications] = useState<NotificationItem[] | null>(null);
  const notifications = useMemo(() => loaded ?? [], [loaded]);
  const [status, setStatus] = useState("Loading notifications");
  const [isBusy, setIsBusy] = useState(true);
  const [delivery, setDelivery] = useState<AlertDeliveryStatus | null>(null);

  useEffect(() => {
    let active = true;
    getAlertDeliveryStatus().then((value) => { if (active) setDelivery(value); }).catch(() => { if (active) setDelivery(null); });
    return () => { active = false; };
  }, [notifications]);

  const counts = useMemo(() => {
    return notifications.reduce<Record<string, number>>((memo, item) => {
      memo[item.severity] = (memo[item.severity] ?? 0) + 1;
      return memo;
    }, {});
  }, [notifications]);

  function awaitFilter() {
    setIsBusy(true);
    setNotifications(null);
    setStatus("Loading notifications");
  }

  async function refresh(nextStatus = statusFilter, nextCategory = categoryFilter) {
    setIsBusy(true);
    try {
      const rows = await getNotifications(40, nextStatus, nextCategory);
      setNotifications(rows);
      const categoryText = nextCategory ? `${categoryLabel(nextCategory)} ` : "";
      setStatus(`${rows.length} ${nextStatus || "all"} ${categoryText}notifications`);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "Notification refresh failed");
    } finally {
      setIsBusy(false);
    }
  }

  useEffect(() => {
    let active = true;
    getNotifications(40, statusFilter, categoryFilter).then((rows) => {
      if (!active) return;
      setNotifications(rows);
      const categoryText = categoryFilter ? `${categoryLabel(categoryFilter)} ` : "";
      setStatus(`${rows.length} ${statusFilter || "all"} ${categoryText}notifications`);
    }).catch(error => { if (active) setStatus(error instanceof Error ? error.message : "Notification refresh failed"); })
      .finally(() => { if (active) setIsBusy(false); });
    return () => { active = false; };
  }, [statusFilter, categoryFilter]);

  async function runAction(action: () => Promise<NotificationItem>) {
    setIsBusy(true);
    try {
      await action();
      await refresh();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "Notification action failed");
    } finally {
      setIsBusy(false);
    }
  }

  return (
    <section className="rounded-md border border-line bg-white">
      <div className="flex flex-col gap-3 border-b border-line p-4 lg:flex-row lg:items-end lg:justify-between">
        <div>
          <div className="flex items-center gap-2">
            <Bell size={19} className="text-mint" />
            <h2 className="text-base font-semibold">Notification Center</h2>
          </div>
          <div className="mt-1 text-sm text-slate-500">{status}</div>
        </div>
        <div className="flex flex-wrap gap-2">
          {["open", "acknowledged", "resolved", ""].map((value) => (
            <button
              className={statusFilter === value ? "focus-ring h-10 rounded-md bg-mint px-3 text-sm font-semibold text-white" : "focus-ring h-10 rounded-md border border-line px-3 text-sm font-medium"}
              key={value || "all"}
              onClick={() => { if (value !== statusFilter) awaitFilter(); setStatusFilter(value); }}
              type="button"
            >
              {value || "All"}
            </button>
          ))}
          <select
            aria-label="Notification category"
            className="focus-ring h-10 rounded-md border border-line bg-white px-3 text-sm font-medium"
            disabled={isBusy}
            onChange={(event) => { awaitFilter(); setCategoryFilter(event.target.value); }}
            value={categoryFilter}
          >
            {categoryFilters.map((value) => (
              <option key={value || "all"} value={value}>{categoryLabel(value)}</option>
            ))}
          </select>
          <button className="focus-ring inline-flex h-10 items-center gap-2 rounded-md border border-line px-3 text-sm font-medium" disabled={isBusy} onClick={() => refresh()} type="button">
            <RefreshCw size={16} />
            Refresh
          </button>
        </div>
      </div>

      <div className="grid gap-4 p-4 xl:grid-cols-[220px_1fr]">
        <div className="grid content-start gap-2 text-sm">
          <div className="rounded-md border border-line bg-panel p-3">
            <div className="flex items-center gap-2 font-semibold">
              <ShieldAlert size={16} className="text-mint" />
              Severity Mix
            </div>
            <div className="mt-2 grid gap-1 text-slate-600">
              <span>Critical {loaded ? counts.critical ?? 0 : "unknown"}</span>
              <span>Warning {loaded ? counts.warning ?? 0 : "unknown"}</span>
              <span>Info {loaded ? counts.info ?? 0 : "unknown"}</span>
            </div>
          </div>
        </div>

        <div>
        <p className="mb-2 text-xs text-slate-500">Acknowledge only marks an alert as seen. A critical alert about trading or risk keeps purchases blocked until Resolve.</p>
        <div className="max-h-[360px] overflow-auto rounded-md border border-line">
          {notifications.length ? notifications.map((item) => (
            <div className="grid gap-2 border-b border-line p-3 text-sm" key={item.id}>
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <div className="font-semibold">{item.title}</div>
                  <div className="text-xs text-slate-500">{item.category.replaceAll("_", " ")} | {item.source} | {new Date(item.created_at).toLocaleString()}</div>
                </div>
                <span className={`rounded-md border px-2 py-1 text-xs font-semibold ${tone(item.severity)}`}>{item.severity}</span>
              </div>
              {item.message ? <div className="text-slate-700">{item.message}</div> : null}
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs text-slate-500">{item.status}</span>
                <div className="flex flex-wrap gap-2">
                  {item.category === "strategy_governance" ? (
                    <a className="focus-ring inline-flex h-8 items-center gap-2 rounded-md border border-line px-2 text-xs font-medium" href={governanceHref(item)}>
                      <ExternalLink size={14} />
                      Governance
                    </a>
                  ) : null}
                  {item.status === "open" ? (
                    <RoleGate requires="admin"><button className="focus-ring inline-flex h-8 items-center gap-2 rounded-md border border-line px-2 text-xs font-medium" disabled={isBusy} onClick={() => runAction(() => acknowledgeNotification(item.id))} type="button">
                      <CheckCheck size={14} />
                      Acknowledge
                    </button></RoleGate>
                  ) : null}
                  {item.status !== "resolved" ? (
                    <RoleGate requires="admin"><button className="focus-ring inline-flex h-8 items-center gap-2 rounded-md bg-mint px-2 text-xs font-semibold text-white" disabled={isBusy} onClick={() => runAction(() => resolveNotification(item.id))} type="button">
                      Resolve
                    </button></RoleGate>
                  ) : null}
                  {item.status !== "resolved" && item.category === "scheduled_job" && item.source.startsWith("strategy_learning_scope_job:") ? (
                    <RoleGate requires="operator"><button className="focus-ring inline-flex h-8 items-center gap-2 rounded-md border border-line px-2 text-xs font-medium" disabled={isBusy} onClick={() => runAction(async () => { await retryStrategyLearningFailures(); return item; })} type="button">
                      Retry learning job
                    </button></RoleGate>
                  ) : null}
                </div>
              </div>
            </div>
          )) : (
            <div className="p-4 text-sm text-slate-600">{loaded ? "No notifications match this filter." : isBusy ? "Loading notifications" : "Notifications not loaded; there may be open alerts."}</div>
          )}
        </div>
        </div>
      </div>
      <ExternalDeliverySummary delivery={delivery} />
    </section>
  );
}

export function testAlertLines(result: AlertTestResult): string[] {
  return [...result.results.map((row) => `${row.channel}: ${row.sent ? "sent. Look at your phone or mailbox." : row.problem ?? "not sent."}`), ...result.missing];
}

export function ExternalDeliverySummary({ delivery }: { delivery: AlertDeliveryStatus | null }) {
  const [testing, setTesting] = useState(false);
  const [answer, setAnswer] = useState<string[]>([]);
  async function test() {
    setTesting(true);
    setAnswer([]);
    try {
      setAnswer(testAlertLines(await sendTestAlert()));
    } catch (caught) {
      setAnswer([caught instanceof Error ? caught.message : "The test could not be sent."]);
    } finally {
      setTesting(false);
    }
  }
  if (!delivery) return null;
  const configured = delivery.channels.length > 0;
  return (
    <div className="border-t border-line p-4 text-xs" data-testid="notification-external-delivery">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold">External alerts</span>
        <span className={configured ? "rounded border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-mint" : "rounded border border-amber-200 bg-amber-50 px-2 py-0.5 text-amber-700"}>
          {configured ? delivery.channels.join(", ") : "no channel configured"}
        </span>
        <span className="text-slate-500">{delivery.min_severity} and above · repeats suppressed for {delivery.dedupe_window_minutes} min</span>
        {configured ? (
          <RoleGate requires="admin"><button className="focus-ring inline-flex h-8 items-center rounded-md border border-line px-2 font-medium" disabled={testing} onClick={test} type="button">
            {testing ? "Sending" : "Send a test message"}
          </button></RoleGate>
        ) : null}
      </div>
      {delivery.missing?.length && !answer.length ? <p className="mt-1 text-amber-700">{delivery.missing.join(" ")}</p> : null}
      {answer.length ? <ul aria-live="polite" className="mt-1 grid gap-1 text-slate-700">{answer.map((line) => <li key={line}>{line}</li>)}</ul> : null}
      {!configured ? (
        <p className="mt-1 text-slate-600">Warnings and critical alerts are recorded here only. To get them on your phone, follow docs/owner-alerts-on-your-phone.md in the project.</p>
      ) : null}
      {delivery.recent.length ? (
        <ul className="mt-2 grid gap-1">
          {delivery.recent.slice(0, 6).map((row) => (
            <li key={row.id} className="flex flex-wrap gap-2 text-slate-600">
              <span className={`rounded border px-1.5 ${tone(row.severity)}`}>{row.severity}</span>
              <span className="font-medium">{row.title}</span>
              <span>· {row.channel} {row.status}{row.suppressed_count ? ` (+${row.suppressed_count} repeats)` : ""}</span>
              {row.last_error ? <span className="text-coral">· {row.last_error}</span> : null}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
