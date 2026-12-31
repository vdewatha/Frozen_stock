// Resource recorder and memory guard for the whole deployment VM.
//
// The deployment froze three times in two days (2026-11-08 10:17 ET,
// 11-09 11:08 ET, 11-09 19:18 ET): every process stopped logging at once, no
// crash, no OOM kill, no restart, and even the gateway's stall watchdog never
// fired. Each freeze came ~17 minutes into a heavy backtest (Sunday 10:00
// strategy discovery, the 19:00 nightly backtest, learning backtests under a
// QA sweep) on a 2 vCPU / 8 GiB VM running about ten Python processes: the
// signature of memory thrashing rather than an application deadlock. Nothing
// recorded memory, so no freeze left evidence.
//
// Every SAMPLE_SECONDS the gateway reads the VM's memory (cgroup v2 when
// present, else /proc/meminfo), memory/CPU pressure (PSI), load and each
// child's RSS. It logs a compact line each minute and at once when memory is
// tight; Replit keeps logs off the VM, so the record survives a freeze. When
// available memory stays critically low the guard SIGKILLs research before the
// whole VM locks up. Trading, broker, monitor, watchdog, beat and API
// processes are never killed.
//
// Research has a worker of its own, "paper-research": a prefork pool whose one
// task process runs a single learning job and exits. That task process is the
// first victim: stopping it frees the job's memory at once, the worker stays
// up and starts a fresh process, and no other queue loses its consumer. Until
// 2026-11 research ran inside "paper-core", so freeing research memory meant
// killing the worker that also serves market data and the default queue (it
// took 10 to 12 seconds to come back and dropped every task it held). The
// other research-capable workers, paper-core included, remain a last resort
// for when the research task process holds nothing worth freeing.
import { readdirSync, readFileSync } from "node:fs";

export type MemoryReading = {
  totalBytes: number;
  usedBytes: number;
  availableBytes: number;
  source: "cgroup" | "meminfo";
  swapTotalBytes: number | null;
  swapFreeBytes: number | null;
};

export type Pressure = { some10: number | null; full10: number | null };

export type ProcessUsage = { pid: number; rssBytes: number };

// A supervised child. taskProcesses are its own descendants: the pool
// processes of a prefork Celery worker, which hold the memory of its tasks.
export type ChildUsage = { label: string; pid: number; rssBytes: number; taskProcesses?: ProcessUsage[] };

// What the guard stops: a worker's task process when it has one, else the worker.
export type Victim = { label: string; pid: number; rssBytes: number; taskProcess: boolean };

export type Sample = {
  at: string;
  memory: MemoryReading | null;
  memoryPressure: Pressure;
  cpuPressure: Pressure;
  load1: number | null;
  children: ChildUsage[];
  kernel?: string[];
};

export type GuardConfig = {
  minAvailableFraction: number;
  emergencyAvailableFraction: number;
  maxFullPressure10: number;
  consecutiveSamples: number;
  cooldownMs: number;
  killableLabels: RegExp;
  // Stopped before any other killable worker, when it holds at least preferredMinBytes.
  preferredLabels: RegExp;
  preferredMinBytes: number;
};

export const defaultGuardConfig = (env: NodeJS.ProcessEnv = process.env): GuardConfig => ({
  // About 650 MiB on the 8 GiB VM.
  minAvailableFraction: Number(env.MEMORY_GUARD_MIN_AVAILABLE_FRACTION ?? 0.08),
  // About 560 MiB: below this the guard acts on the first sample. On
  // 2026-11-11 the VM froze three times; memory fell from 1.3 GiB available to
  // nothing inside one sample interval, and the readings just before two of
  // the freezes (529 MiB and 184 MiB) were each "sample 1/2", so the guard
  // was still waiting for its second sample when the VM stalled.
  emergencyAvailableFraction: Number(env.MEMORY_GUARD_EMERGENCY_FRACTION ?? 0.07),
  // Share of the last 10 s in which every task was stalled on memory.
  maxFullPressure10: Number(env.MEMORY_GUARD_MAX_FULL_PRESSURE ?? 25),
  consecutiveSamples: Math.max(1, Number(env.MEMORY_GUARD_CONSECUTIVE_SAMPLES ?? 2)),
  cooldownMs: Math.max(60_000, Number(env.MEMORY_GUARD_COOLDOWN_SECONDS ?? 300) * 1000),
  // Research and learning lanes only: compact "paper-research" and
  // "paper-core", and the non-compact learning-N / research / scalp-research
  // workers.
  killableLabels: /^(paper-research|paper-core|learning-\d+|research|scalp-research-\d+)$/,
  preferredLabels: /^paper-research$/,
  // An idle task process measured 159 MiB resident on Linux, nearly all of it
  // pages shared with its worker; stopping one frees nothing and would only
  // start the cooldown. Below this the guard looks at the other research
  // workers.
  preferredMinBytes: Math.max(0, Number(env.MEMORY_GUARD_RESEARCH_MIN_MB ?? 512)) * 1024 * 1024,
});

// ------------------------------------------------------------ parsing

function kib(text: string, field: string): number | null {
  const match = new RegExp(`^${field}:\\s+(\\d+)\\s+kB`, "m").exec(text);
  return match ? Number(match[1]) * 1024 : null;
}

export function parseMeminfo(text: string): MemoryReading | null {
  const total = kib(text, "MemTotal");
  const available = kib(text, "MemAvailable");
  if (total === null || available === null) return null;
  return {
    totalBytes: total,
    availableBytes: available,
    usedBytes: total - available,
    source: "meminfo",
    swapTotalBytes: kib(text, "SwapTotal"),
    swapFreeBytes: kib(text, "SwapFree"),
  };
}

// cgroup v2: memory.current counts page cache too, so reclaimable file pages
// (inactive_file) are subtracted, as the kernel's own OOM accounting does.
export function parseCgroup(current: string, max: string, stat: string): MemoryReading | null {
  const used = Number(current.trim());
  const limitText = max.trim();
  if (!Number.isFinite(used) || limitText === "" || limitText === "max") return null;
  const limit = Number(limitText);
  if (!Number.isFinite(limit) || limit <= 0) return null;
  const inactive = /^inactive_file (\d+)$/m.exec(stat);
  const reclaimable = inactive ? Number(inactive[1]) : 0;
  const working = Math.max(0, used - reclaimable);
  return {
    totalBytes: limit,
    usedBytes: working,
    availableBytes: Math.max(0, limit - working),
    source: "cgroup",
    swapTotalBytes: null,
    swapFreeBytes: null,
  };
}

export function parsePressure(text: string): Pressure {
  const pick = (kind: string): number | null => {
    const match = new RegExp(`^${kind} avg10=([\\d.]+)`, "m").exec(text);
    return match ? Number(match[1]) : null;
  };
  return { some10: pick("some"), full10: pick("full") };
}

export function parseRss(status: string): number | null {
  return kib(status, "VmRSS");
}

// Parent pid from /proc/<pid>/stat: "pid (comm) state ppid ...". The command
// name may itself contain spaces and parentheses, so read after the last ")".
export function parseParentPid(stat: string): number | null {
  const fields = stat.slice(stat.lastIndexOf(")") + 1).trim().split(/\s+/);
  const parent = Number(fields[1]);
  return Number.isInteger(parent) && parent >= 0 && fields.length > 1 ? parent : null;
}

// Every descendant of root, given each process's parent.
export function descendantsOf(parents: Map<number, number>, root: number): number[] {
  const found: number[] = [];
  const queue = [root];
  while (queue.length > 0) {
    const current = queue.shift() as number;
    for (const [pid, parent] of parents) {
      if (parent === current && pid !== root && !found.includes(pid)) {
        found.push(pid);
        queue.push(pid);
      }
    }
  }
  return found;
}

// A child's own memory plus its task processes'.
export function treeBytes(child: ChildUsage): number {
  return child.rssBytes + (child.taskProcesses ?? []).reduce((sum, task) => sum + task.rssBytes, 0);
}

// The process to stop for a worker: its largest task process when it has one
// (the worker stays up and replaces it), else the worker itself.
export function victimOf(child: ChildUsage): Victim {
  const largest = [...(child.taskProcesses ?? [])].sort((left, right) => right.rssBytes - left.rssBytes)[0];
  return largest
    ? { label: child.label, pid: largest.pid, rssBytes: largest.rssBytes, taskProcess: true }
    : { label: child.label, pid: child.pid, rssBytes: child.rssBytes, taskProcess: false };
}

// The tighter of the cgroup limit and the VM's own view.
export function tighter(a: MemoryReading | null, b: MemoryReading | null): MemoryReading | null {
  if (!a) return b;
  if (!b) return a;
  return a.availableBytes <= b.availableBytes ? { ...a, swapTotalBytes: b.swapTotalBytes, swapFreeBytes: b.swapFreeBytes } : b;
}

// ------------------------------------------------------------ decision

export type GuardState = { strikes: number; lastKillAt: number | null };

export type GuardDecision =
  | { action: "none"; critical: boolean; reason: string }
  | { action: "kill"; critical: true; reason: string; victim: Victim };

export function assess(sample: Sample, state: GuardState, config: GuardConfig, nowMs: number): GuardDecision {
  const memory = sample.memory;
  const lowMemory = memory !== null && memory.totalBytes > 0
    && memory.availableBytes / memory.totalBytes < config.minAvailableFraction;
  const emergency = memory !== null && memory.totalBytes > 0
    && memory.availableBytes / memory.totalBytes < config.emergencyAvailableFraction;
  const full = sample.memoryPressure.full10;
  const thrashing = full !== null && full >= config.maxFullPressure10;
  if (!lowMemory && !thrashing) {
    state.strikes = 0;
    return { action: "none", critical: false, reason: "ok" };
  }
  state.strikes += 1;
  const reason = [
    lowMemory && memory ? `available ${mib(memory.availableBytes)} of ${mib(memory.totalBytes)}` : null,
    thrashing ? `memory full pressure ${full}%` : null,
    emergency ? "below the emergency floor" : null,
  ].filter(Boolean).join(", ");
  // Below the emergency floor there is no time for a second sample.
  if (!emergency && state.strikes < config.consecutiveSamples) {
    return { action: "none", critical: true, reason: `${reason} (sample ${state.strikes}/${config.consecutiveSamples})` };
  }
  if (state.lastKillAt !== null && nowMs - state.lastKillAt < config.cooldownMs) {
    return { action: "none", critical: true, reason: `${reason}; in cooldown after the last kill` };
  }
  const candidates = sample.children
    .filter((child) => config.killableLabels.test(child.label))
    .map(victimOf)
    .sort((left, right) => right.rssBytes - left.rssBytes);
  // The research worker's task process first; any other research-capable
  // worker only when that process holds too little to matter.
  const victim = candidates.find((candidate) =>
    config.preferredLabels.test(candidate.label) && candidate.rssBytes >= config.preferredMinBytes) ?? candidates[0];
  if (!victim) {
    return { action: "none", critical: true, reason: `${reason}; no research worker to stop` };
  }
  state.strikes = 0;
  state.lastKillAt = nowMs;
  return { action: "kill", critical: true, reason, victim };
}

// ------------------------------------------------------------ formatting

export function mib(bytes: number): string {
  return `${Math.round(bytes / (1024 * 1024))}MiB`;
}

export function formatSample(sample: Sample): string {
  const memory = sample.memory;
  const parts = [
    memory
      ? `mem_used=${mib(memory.usedBytes)}/${mib(memory.totalBytes)} avail=${mib(memory.availableBytes)} src=${memory.source}`
      : "mem=unknown",
    memory && memory.swapTotalBytes !== null
      ? `swap=${mib((memory.swapTotalBytes ?? 0) - (memory.swapFreeBytes ?? 0))}/${mib(memory.swapTotalBytes ?? 0)}`
      : null,
    `psi_mem_some10=${sample.memoryPressure.some10 ?? "na"} full10=${sample.memoryPressure.full10 ?? "na"}`,
    `psi_cpu_some10=${sample.cpuPressure.some10 ?? "na"}`,
    `load1=${sample.load1 ?? "na"}`,
    `top=${[...sample.children].sort((a, b) => treeBytes(b) - treeBytes(a)).slice(0, 6)
      .map((child) => `${child.label}:${mib(treeBytes(child))}`).join(",") || "-"}`,
  ];
  return `[resources] ${parts.filter(Boolean).join(" ")}`;
}

// ------------------------------------------------------------ live sampler

function read(path: string): string | null {
  try {
    return readFileSync(path, "utf8");
  } catch {
    return null;
  }
}

// pid -> parent pid for every process in /proc; empty where /proc is absent.
function readParents(): Map<number, number> {
  const parents = new Map<number, number>();
  let entries: string[];
  try {
    entries = readdirSync("/proc");
  } catch {
    return parents;
  }
  for (const entry of entries) {
    if (!/^\d+$/.test(entry)) continue;
    const stat = read(`/proc/${entry}/stat`);
    const parent = stat ? parseParentPid(stat) : null;
    if (parent !== null) parents.set(Number(entry), parent);
  }
  return parents;
}

// The kernel text one sample was built from. It stays out of the sample itself,
// which /api/startup publishes whole.
export type RawKernelText = { meminfo: string | null; vmstat: string | null };

export function readSample(children: Map<number, string>, now: Date = new Date(), raw?: RawKernelText): Sample {
  const meminfo = read("/proc/meminfo");
  if (raw) {
    raw.meminfo = meminfo;
    raw.vmstat = read("/proc/vmstat");
  }
  const current = read("/sys/fs/cgroup/memory.current");
  const max = read("/sys/fs/cgroup/memory.max");
  const stat = read("/sys/fs/cgroup/memory.stat");
  const memory = tighter(
    current !== null && max !== null ? parseCgroup(current, max, stat ?? "") : null,
    meminfo !== null ? parseMeminfo(meminfo) : null,
  );
  const memoryPressure = parsePressure(read("/sys/fs/cgroup/memory.pressure") ?? read("/proc/pressure/memory") ?? "");
  const cpuPressure = parsePressure(read("/sys/fs/cgroup/cpu.pressure") ?? read("/proc/pressure/cpu") ?? "");
  const loadText = read("/proc/loadavg");
  const load1 = loadText ? Number(loadText.split(" ")[0]) : null;
  const usage: ChildUsage[] = [];
  const parents = readParents();
  const rssOf = (pid: number): number | null => {
    const status = read(`/proc/${pid}/status`);
    return status ? parseRss(status) : null;
  };
  for (const [pid, label] of children) {
    const rss = rssOf(pid);
    if (rss === null) continue;
    const taskProcesses: ProcessUsage[] = [];
    for (const descendant of descendantsOf(parents, pid)) {
      const descendantRss = rssOf(descendant);
      if (descendantRss !== null) taskProcesses.push({ pid: descendant, rssBytes: descendantRss });
    }
    usage.push(taskProcesses.length > 0 ? { label, pid, rssBytes: rss, taskProcesses } : { label, pid, rssBytes: rss });
  }
  return {
    at: now.toISOString(), memory, memoryPressure, cpuPressure, load1: Number.isFinite(load1) ? load1 : null, children: usage,
    kernel: meminfo !== null ? kernelBreakdown(meminfo) : [],
  };
}

// The kernel's own split of used memory, from the same read as the total. The
// processes are listed a moment later, so one that has just exited is missing
// from them: on 2026-12-26 two spikes held about 3 GiB no listed process had.
// "programs" is that process's memory; "unaccounted" is held by neither a
// program, a tmpfs file nor the kernel (a VM host reclaiming memory, say).
export function kernelBreakdown(meminfo: string): string[] {
  const parts = ([["programs", "AnonPages"], ["shared-memory", "Shmem"], ["kernel-slab", "SUnreclaim"], ["page-tables", "PageTables"]] as const)
    .map(([name, key]) => [name, kib(meminfo, key)] as const);
  const rows = parts.flatMap(([name, bytes]) => (bytes === null ? [] : [`${name}:${mib(bytes)}`]));
  const rest = unaccountedBytes(meminfo);
  return rest === null ? rows : [...rows, `unaccounted:${mib(rest)}`];
}

const NAMED_PARTS = ["AnonPages", "Shmem", "SUnreclaim", "PageTables"] as const;

// Used memory that is neither a program's, a tmpfs file's nor the kernel's own
// tables; null when a part is missing, since the rest cannot then be told apart.
export function unaccountedBytes(meminfo: string): number | null {
  const [total, available] = [kib(meminfo, "MemTotal"), kib(meminfo, "MemAvailable")];
  const parts = NAMED_PARTS.map((key) => kib(meminfo, key));
  if (total === null || available === null || parts.some((bytes) => bytes === null)) return null;
  return Math.max(0, total - available - parts.reduce<number>((sum, bytes) => sum + (bytes ?? 0), 0));
}

// ------------------------------------------------------------ spikes
//
// 2026-12-30: the hourly peaks of 4.7, 5.9 and 6.8 GiB were each one spike of
// under a minute. The per-minute lines stayed at 2.6-3.0 GiB all evening, the
// programs held their usual 2.1-2.4 GiB throughout, memory pressure was zero
// and no job was running that could explain it; the extra was "unaccounted".
// The same spikes show at any hour of the day back to 12-23. Four figures a
// sample cannot say what held it, so a spike now keeps the kernel's whole
// memory table, set against the last calm sample: the fields that moved name
// the holder (free memory taken with nothing else rising points outside the
// VM; file cache, locked or huge pages point inside it).

// Every "Name: N kB" line of /proc/meminfo, in bytes.
export function memoryTable(meminfo: string): Map<string, number> {
  const table = new Map<string, number>();
  for (const match of meminfo.matchAll(/^([A-Za-z_()0-9]+):\s+(\d+)\s+kB\s*$/gm)) table.set(match[1], Number(match[2]) * 1024);
  return table;
}

function signedMib(bytes: number): string {
  return `${bytes >= 0 ? "+" : "-"}${mib(Math.abs(bytes))}`;
}

// "Field:+123MiB" for every field that moved by at least minBytes, largest move first.
export function tableChanges(before: Map<string, number>, during: Map<string, number>, minBytes = 64 * 1024 * 1024): string[] {
  const rows: [string, number][] = [];
  for (const [name, bytes] of during) {
    const delta = bytes - (before.get(name) ?? 0);
    if (Math.abs(delta) >= minBytes) rows.push([name, delta]);
  }
  return rows.sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])).map(([name, delta]) => `${name}:${signedMib(delta)}`);
}

// Counters that only move when memory leaves the page allocator without going
// to a program: a balloon driver handing pages to the VM host, pages set aside
// while memory is compacted, huge pages being reserved.
const SPIKE_COUNTERS = /^(balloon_\w+|nr_isolated_\w+|nr_free_cma|nr_unevictable|compact_isolated|compact_stall|htlb_buddy_alloc_success)\s+(\d+)$/gm;

export function counterChanges(before: string | null, during: string | null): string[] {
  if (!before || !during) return [];
  const parse = (text: string) => new Map([...text.matchAll(SPIKE_COUNTERS)].map((match) => [match[1], Number(match[2])] as const));
  const was = parse(before);
  return [...parse(during)].map(([name, value]) => [name, value - (was.get(name) ?? 0)] as const)
    .filter(([, delta]) => delta !== 0).map(([name, delta]) => `${name}:${delta > 0 ? "+" : ""}${delta}`);
}

export type Spike = {
  started_at: string;
  // The worst sample of the spike; every figure below is read at that moment.
  at: string;
  ended_at: string | null;
  seconds: number | null;
  samples: number;
  used: string; available: string; unaccounted: string; unaccounted_bytes: number;
  pressure_full10: number | null;
  // The last sample before the spike, which "changed" and "counters" are set against.
  calm_at: string | null;
  changed: string[];
  counters: string[];
  table: string[];
};

export type SpikeTracker = { calm: { at: string; meminfo: string; vmstat: string | null } | null; open: Spike | null };

export const SPIKES_KEPT = 24;

// One record per spike, however many samples it lasts. Returns the spike that
// started or ended on this sample, for the log.
export function trackSpike(
  tracker: SpikeTracker, spikes: Spike[], sample: Sample, raw: RawKernelText, minBytes: number,
): { spikes: Spike[]; started?: Spike; ended?: Spike } {
  const rest = raw.meminfo === null ? null : unaccountedBytes(raw.meminfo);
  if (raw.meminfo === null || rest === null || !sample.memory) return { spikes };
  if (rest < minBytes) {
    tracker.calm = { at: sample.at, meminfo: raw.meminfo, vmstat: raw.vmstat };
    if (!tracker.open) return { spikes };
    const ended: Spike = {
      ...tracker.open, ended_at: sample.at,
      seconds: Math.round((Date.parse(sample.at) - Date.parse(tracker.open.started_at)) / 1000),
    };
    tracker.open = null;
    return { spikes: [...spikes.slice(0, -1), ended], ended };
  }
  const calm = tracker.calm;
  const during = memoryTable(raw.meminfo);
  const worst = (): Omit<Spike, "started_at" | "samples" | "ended_at" | "seconds"> => ({
    at: sample.at,
    used: mib(sample.memory!.usedBytes), available: mib(sample.memory!.availableBytes),
    unaccounted: mib(rest), unaccounted_bytes: rest,
    pressure_full10: sample.memoryPressure.full10,
    calm_at: calm?.at ?? null,
    changed: calm ? tableChanges(memoryTable(calm.meminfo), during) : [],
    counters: calm ? counterChanges(calm.vmstat, raw.vmstat) : [],
    // Fields under 16 MiB cannot hold a spike and would only pad /api/startup.
    table: [...during].filter(([, bytes]) => bytes >= 16 * 1024 * 1024).map(([name, bytes]) => `${name}:${mib(bytes)}`),
  });
  if (!tracker.open) {
    tracker.open = { started_at: sample.at, ended_at: null, seconds: null, samples: 1, ...worst() };
    return { spikes: [...spikes, tracker.open].slice(-SPIKES_KEPT), started: tracker.open };
  }
  tracker.open = rest > tracker.open.unaccounted_bytes
    ? { ...tracker.open, ...worst(), samples: tracker.open.samples + 1 }
    : { ...tracker.open, samples: tracker.open.samples + 1 };
  return { spikes: [...spikes.slice(0, -1), tracker.open] };
}

export function formatSpike(spike: Spike): string {
  const length = spike.seconds === null ? "started" : `ended after ${spike.seconds}s (${spike.samples} samples)`;
  return `[resources] spike ${length}: unaccounted=${spike.unaccounted} used=${spike.used} avail=${spike.available} `
    + `psi_mem_full10=${spike.pressure_full10 ?? "na"} changed=${spike.changed.join(",") || "-"} counters=${spike.counters.join(",") || "-"}`;
}

// One row per clock hour: that hour's highest memory use and who held it.
// The single all-time peak said when memory was highest but not what used it
// (2026-12-18: 6.6 GB at 16:30 ET, cause unreadable without the day's logs).
//
// The first two days of rows (2026-12-19 to 12-21) showed four spikes to
// 5.6-7.0 GiB in which the five largest workers together held under 3 GiB, so
// a row now lists every supervised process, their sum, and what holds memory
// outside them: the largest other processes on the VM and shared memory
// (tmpfs files count as used memory but belong to no process).
export type HourlyPeak = {
  hour: string; at: string; used_bytes: number; used: string; available: string;
  top: string[]; supervised: string; outside: string[]; kernel: string[];
};

export const HOURLY_PEAKS_KEPT = 72;

export function topConsumers(sample: Sample, count = 5): string[] {
  return [...sample.children].sort((a, b) => treeBytes(b) - treeBytes(a)).slice(0, count)
    .map((child) => `${child.label}:${mib(treeBytes(child))}`);
}

export function recordHourlyPeak(
  peaks: HourlyPeak[], sample: Sample, keep = HOURLY_PEAKS_KEPT, outside: () => string[] = () => [],
): HourlyPeak[] {
  if (!sample.memory) return peaks;
  const hour = sample.at.slice(0, 13);
  const last = peaks[peaks.length - 1];
  const row = (): HourlyPeak => ({
    hour, at: sample.at, used_bytes: sample.memory!.usedBytes, used: mib(sample.memory!.usedBytes), available: mib(sample.memory!.availableBytes),
    top: topConsumers(sample, sample.children.length),
    supervised: mib(sample.children.reduce((sum, child) => sum + treeBytes(child), 0)),
    outside: outside(),
    kernel: sample.kernel ?? [],
  });
  if (!last || last.hour !== hour) return [...peaks, row()].slice(-keep);
  if (sample.memory.usedBytes <= last.used_bytes) return peaks;
  return [...peaks.slice(0, -1), row()];
}

// "name:size" for the largest processes that are not a supervised child or
// one of its descendants, then shared memory. names maps pid -> [name, rss].
export function outsideConsumers(
  processes: Map<number, { name: string; rssBytes: number }>, supervised: Set<number>, shmemBytes: number | null, count = 5,
): string[] {
  const rows = [...processes].filter(([pid]) => !supervised.has(pid)).map(([, process]) => process)
    .sort((a, b) => b.rssBytes - a.rssBytes).slice(0, count)
    .map((process) => `${process.name}:${mib(process.rssBytes)}`);
  return shmemBytes === null ? rows : [...rows, `shared-memory:${mib(shmemBytes)}`];
}

// Read only when an hourly row is written, not on every 5 s sample.
function readOutside(sample: Sample): string[] {
  const supervised = new Set<number>();
  for (const child of sample.children) {
    supervised.add(child.pid);
    for (const task of child.taskProcesses ?? []) supervised.add(task.pid);
  }
  const processes = new Map<number, { name: string; rssBytes: number }>();
  for (const pid of readParents().keys()) {
    const status = read(`/proc/${pid}/status`);
    const rss = status ? parseRss(status) : null;
    if (rss === null) continue;
    // Never put command arguments in public health responses.
    const name = pid === process.pid ? "gateway" : (/^Name:\s+(.+)$/m.exec(status ?? "")?.[1] ?? "other");
    processes.set(pid, { name, rssBytes: rss });
  }
  const meminfo = read("/proc/meminfo");
  return outsideConsumers(processes, supervised, meminfo ? kib(meminfo, "Shmem") : null);
}

export type ResourceGuardStats = {
  enabled: boolean;
  last_sample: Sample | null;
  peak_used_bytes: number | null;
  peak_at: string | null;
  peak_top: string[];
  hourly_peaks: HourlyPeak[];
  spikes: Spike[];
  kills: { at: string; label: string; pid: number; rss: string; reason: string; scope: "task process" | "worker" }[];
};

export function startResourceGuard(options: {
  children: Map<number, string>;
  log?: (line: string) => void;
  warn?: (line: string) => void;
  kill?: (pid: number) => void;
  env?: NodeJS.ProcessEnv;
}): ResourceGuardStats {
  const env = options.env ?? process.env;
  const stats: ResourceGuardStats = { enabled: env.MEMORY_GUARD !== "false", last_sample: null, peak_used_bytes: null, peak_at: null, peak_top: [], hourly_peaks: [], spikes: [], kills: [] };
  if (env.RESOURCE_SAMPLER === "false") return stats;
  const log = options.log ?? ((line) => console.log(line));
  const warn = options.warn ?? ((line) => console.error(line));
  const kill = options.kill ?? ((pid) => process.kill(pid, "SIGKILL"));
  const config = defaultGuardConfig(env);
  // Every 5 s: on 2026-11-11 a 10 s interval missed the whole fall before the 11:40 ET freeze.
  const sampleMs = Math.max(5_000, Number(env.RESOURCE_SAMPLE_SECONDS ?? 5) * 1000);
  const logEvery = Math.max(1, Math.round(60_000 / sampleMs));
  const state: GuardState = { strikes: 0, lastKillAt: null };
  // About an eighth of the 8 GiB VM; calm samples show 0.4-0.5 GiB unaccounted.
  const spikeBytes = Math.max(64, Number(env.RESOURCE_SPIKE_MIN_MB ?? 1024)) * 1024 * 1024;
  const tracker: SpikeTracker = { calm: null, open: null };
  let tick = 0;
  const timer = setInterval(() => {
    try {
      const raw: RawKernelText = { meminfo: null, vmstat: null };
      const sample = readSample(options.children, new Date(), raw);
      stats.last_sample = sample;
      const spike = trackSpike(tracker, stats.spikes, sample, raw, spikeBytes);
      stats.spikes = spike.spikes;
      // Logged as well: the record above is lost at the next boot.
      if (spike.started) log(formatSpike(spike.started));
      if (spike.ended) log(formatSpike(spike.ended));
      if (sample.memory && (stats.peak_used_bytes === null || sample.memory.usedBytes > stats.peak_used_bytes)) {
        stats.peak_used_bytes = sample.memory.usedBytes;
        stats.peak_at = sample.at;
        stats.peak_top = topConsumers(sample);
      }
      stats.hourly_peaks = recordHourlyPeak(stats.hourly_peaks, sample, HOURLY_PEAKS_KEPT, () => readOutside(sample));
      const decision = stats.enabled
        ? assess(sample, state, config, Date.now())
        : { action: "none" as const, critical: false, reason: "guard disabled" };
      tick += 1;
      if (decision.critical) warn(`${formatSample(sample)} critical: ${decision.reason}`);
      else if (tick % logEvery === 0) log(formatSample(sample));
      if (decision.action === "kill") {
        const { victim } = decision;
        const scope: "task process" | "worker" = victim.taskProcess ? "task process" : "worker";
        warn(`[memory-guard] stopping ${victim.label} ${scope} (pid ${victim.pid}, ${mib(victim.rssBytes)}) before the VM runs out of memory: ${decision.reason}; ${
          victim.taskProcess ? "its worker replaces the process and records the job as lost" : "its supervisor restarts it"}`);
        stats.kills = [...stats.kills, { at: sample.at, label: victim.label, pid: victim.pid, rss: mib(victim.rssBytes), reason: decision.reason, scope }].slice(-10);
        try {
          kill(victim.pid);
        } catch (error) {
          warn(`[memory-guard] could not stop ${victim.label}: ${(error as Error).message}`);
        }
      }
    } catch (error) {
      warn(`[resources] sample failed: ${(error as Error).message}`);
    }
  }, sampleMs);
  timer.unref();
  return stats;
}
