import assert from "node:assert/strict";
import { test } from "node:test";

import {
  assess,
  defaultGuardConfig,
  descendantsOf,
  formatSample,
  parseCgroup,
  parseMeminfo,
  parseParentPid,
  parsePressure,
  parseRss,
  readSample,
  counterChanges,
  formatSpike,
  kernelBreakdown,
  memoryTable,
  outsideConsumers,
  recordHourlyPeak,
  tableChanges,
  trackSpike,
  unaccountedBytes,
  type Spike,
  type SpikeTracker,
  tighter,
  treeBytes,
  victimOf,
  type ChildUsage,
  type GuardState,
  type Sample,
} from "./resource-guard";

const GiB = 1024 ** 3;
const MiB = 1024 ** 2;

test("meminfo, cgroup, pressure and RSS are parsed", () => {
  const meminfo = parseMeminfo("MemTotal:        8388608 kB\nMemFree:  100 kB\nMemAvailable:    1048576 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n");
  assert.equal(meminfo?.totalBytes, 8 * GiB);
  assert.equal(meminfo?.availableBytes, 1 * GiB);
  assert.equal(meminfo?.usedBytes, 7 * GiB);
  assert.equal(meminfo?.swapTotalBytes, 0);

  const cgroup = parseCgroup(String(6 * GiB), String(8 * GiB), `anon 123\ninactive_file ${1 * GiB}\nactive_file 5\n`);
  assert.equal(cgroup?.usedBytes, 5 * GiB);
  assert.equal(cgroup?.availableBytes, 3 * GiB);
  assert.equal(parseCgroup("100", "max", ""), null);

  assert.deepEqual(
    parsePressure("some avg10=12.50 avg60=3.00 avg300=1.00 total=1\nfull avg10=4.25 avg60=1.00 avg300=0.10 total=2\n"),
    { some10: 12.5, full10: 4.25 },
  );
  assert.deepEqual(parsePressure(""), { some10: null, full10: null });
  assert.equal(parseRss("Name:\tpython3.11\nVmRSS:\t  2048000 kB\n"), 2048000 * 1024);
});

test("the tighter of the cgroup and the VM view wins", () => {
  const vm = parseMeminfo("MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n");
  const cg = parseCgroup(String(7 * GiB), String(8 * GiB), "inactive_file 0\n");
  const result = tighter(cg, vm);
  assert.equal(result?.source, "cgroup");
  assert.equal(result?.availableBytes, 1 * GiB);
  assert.equal(result?.swapTotalBytes, 0);
  assert.equal(tighter(null, vm)?.source, "meminfo");
});

function sample(availableMiB: number, full10: number | null = 0): Sample {
  return {
    at: "2026-11-10T19:15:00Z",
    memory: {
      totalBytes: 8 * GiB, availableBytes: availableMiB * MiB, usedBytes: 8 * GiB - availableMiB * MiB,
      source: "meminfo", swapTotalBytes: 0, swapFreeBytes: 0,
    },
    memoryPressure: { some10: 50, full10 },
    cpuPressure: { some10: 80, full10: null },
    load1: 9.5,
    children: [
      { label: "fastapi", pid: 10, rssBytes: 3000 * MiB },
      { label: "paper-fast", pid: 11, rssBytes: 2500 * MiB },
      { label: "paper-core", pid: 12, rssBytes: 2200 * MiB },
      { label: "watchdog", pid: 13, rssBytes: 200 * MiB },
    ],
  };
}

test("the guard stops only the research worker, after consecutive low samples", () => {
  const config = defaultGuardConfig({});
  const state: GuardState = { strikes: 0, lastKillAt: null };
  // 600 MiB of 8 GiB is under the 8% line and above the 7% emergency floor.
  const first = assess(sample(600), state, config, 0);
  assert.equal(first.action, "none");
  assert.equal(first.critical, true);
  const second = assess(sample(600), state, config, 10_000);
  assert.equal(second.action, "kill");
  // The API and the trading lane are larger but never chosen.
  assert.equal(second.action === "kill" && second.victim.label, "paper-core");
  // Cooldown: no second stop within five minutes.
  assert.equal(assess(sample(600), state, config, 20_000).action, "none");
  const cooling = assess(sample(600), state, config, 30_000);
  assert.equal(cooling.action, "none");
  assert.match(cooling.reason, /cooldown/);
  // Still critical once the cooldown ends: it acts at once.
  assert.equal(assess(sample(600), state, config, 320_000).action, "kill");
});

test("below the emergency floor the guard acts on the first sample", () => {
  // 2026-11-11: 529 MiB and 184 MiB available were each "sample 1/2"; the VM froze before a second sample.
  const config = defaultGuardConfig({});
  for (const available of [529, 184]) {
    const state: GuardState = { strikes: 0, lastKillAt: null };
    const decision = assess(sample(available), state, config, 0);
    assert.equal(decision.action, "kill");
    assert.equal(decision.action === "kill" && decision.victim.label, "paper-core");
    assert.match(decision.reason, /emergency floor/);
    // The cooldown still applies afterwards.
    assert.equal(assess(sample(available), state, config, 5_000).action, "none");
  }
  // The floor can be moved or switched off by configuration.
  const relaxed = defaultGuardConfig({ MEMORY_GUARD_EMERGENCY_FRACTION: "0" });
  assert.equal(assess(sample(184), { strikes: 0, lastKillAt: null }, relaxed, 0).action, "none");
});

test("thrashing pressure alone also counts; healthy samples reset the count", () => {
  const config = defaultGuardConfig({});
  const state: GuardState = { strikes: 0, lastKillAt: null };
  assert.equal(assess(sample(3000, 40), state, config, 0).critical, true);
  assert.equal(assess(sample(3000, 1), state, config, 10_000).critical, false);
  assert.equal(state.strikes, 0);
  assert.equal(assess(sample(3000, 40), state, config, 20_000).action, "none");
  assert.equal(assess(sample(3000, 40), state, config, 30_000).action, "kill");
});

test("with no research worker running the guard only reports", () => {
  const config = defaultGuardConfig({});
  const state: GuardState = { strikes: 1, lastKillAt: null };
  const low = sample(300);
  low.children = low.children.filter((child) => child.label !== "paper-core");
  const decision = assess(low, state, config, 0);
  assert.equal(decision.action, "none");
  assert.match(decision.reason, /no research worker/);
});

test("non-compact research lanes are killable; trading lanes never are", () => {
  const { killableLabels } = defaultGuardConfig({});
  for (const label of ["paper-research", "paper-core", "learning-1", "learning-2", "research", "scalp-research-1"]) {
    assert.equal(killableLabels.test(label), true, label);
  }
  for (const label of ["paper-fast", "paper-broker", "paper-intraday", "watchdog", "direct-monitor", "beat",
    "fastapi", "redis", "short-pilot", "execution", "risk", "monitor", "market", "intraday"]) {
    assert.equal(killableLabels.test(label), false, label);
  }
});

test("the log line names memory, pressure, load and the largest processes", () => {
  const line = formatSample(sample(700));
  assert.match(line, /^\[resources\] mem_used=7492MiB\/8192MiB avail=700MiB src=meminfo/);
  assert.match(line, /psi_mem_some10=50 full10=0/);
  assert.match(line, /top=fastapi:3000MiB,paper-fast:2500MiB,paper-core:2200MiB,watchdog:200MiB/);
});

test("reading a live sample never throws, on Linux or elsewhere", () => {
  const live = readSample(new Map([[process.pid, "self"], [999_999_999, "gone"]]));
  assert.ok(live.at);
  assert.ok(live.children.every((child) => child.label !== "gone"));
});

// The hosted layout after the research split: the learning queue runs in
// paper-research (a prefork worker, pid 20) whose task process (pid 21) holds
// the job's memory.
function researchSample(availableMiB: number, taskMiB: number | null, coreMiB = 2200): Sample {
  const base = sample(availableMiB);
  const research: ChildUsage = { label: "paper-research", pid: 20, rssBytes: 200 * MiB };
  if (taskMiB !== null) research.taskProcesses = [{ pid: 21, rssBytes: taskMiB * MiB }];
  base.children = [
    ...base.children.map((child) => (child.label === "paper-core" ? { ...child, rssBytes: coreMiB * MiB } : child)),
    research,
  ];
  return base;
}

test("the research task process is stopped first, not paper-core", () => {
  const config = defaultGuardConfig({});
  // paper-core is larger, and it is still the research task process that goes.
  const decision = assess(researchSample(300, 1400, 2200), { strikes: 0, lastKillAt: null }, config, 0);
  assert.equal(decision.action, "kill");
  assert.deepEqual(decision.action === "kill" && decision.victim,
    { label: "paper-research", pid: 21, rssBytes: 1400 * MiB, taskProcess: true });
  // The worker itself (pid 20) is never the target while it has a task process.
  assert.notEqual(decision.action === "kill" && decision.victim.pid, 20);
});

test("an idle research worker frees nothing, so the guard falls back to paper-core", () => {
  const config = defaultGuardConfig({});
  // An idle task process: about 200 MiB, under the 512 MiB floor.
  const idle = assess(researchSample(300, 200), { strikes: 0, lastKillAt: null }, config, 0);
  assert.equal(idle.action === "kill" && idle.victim.label, "paper-core");
  assert.equal(idle.action === "kill" && idle.victim.taskProcess, false);
  // No task process at all (the worker is starting): the same.
  const starting = assess(researchSample(300, null), { strikes: 0, lastKillAt: null }, config, 0);
  assert.equal(starting.action === "kill" && starting.victim.label, "paper-core");
  // The floor is configurable; at 0 any research task process goes first.
  const eager = defaultGuardConfig({ MEMORY_GUARD_RESEARCH_MIN_MB: "0" });
  const first = assess(researchSample(300, 200), { strikes: 0, lastKillAt: null }, eager, 0);
  assert.equal(first.action === "kill" && first.victim.pid, 21);
});

test("after the research process is stopped, the cooldown holds and paper-core is next only if needed", () => {
  const config = defaultGuardConfig({});
  const state: GuardState = { strikes: 0, lastKillAt: null };
  assert.equal(assess(researchSample(300, 1400), state, config, 0).action, "kill");
  // Its replacement is idle; memory is still short, but the guard waits.
  assert.match(assess(researchSample(300, 200), state, config, 10_000).reason, /cooldown/);
  const later = assess(researchSample(300, 200), state, config, 320_000);
  assert.equal(later.action === "kill" && later.victim.label, "paper-core");
});

test("a prefork worker's largest task process is the target, and totals include task processes", () => {
  const worker: ChildUsage = {
    label: "learning-1", pid: 30, rssBytes: 180 * MiB,
    taskProcesses: [{ pid: 31, rssBytes: 300 * MiB }, { pid: 32, rssBytes: 900 * MiB }],
  };
  assert.deepEqual(victimOf(worker), { label: "learning-1", pid: 32, rssBytes: 900 * MiB, taskProcess: true });
  assert.deepEqual(victimOf({ label: "paper-core", pid: 12, rssBytes: 500 * MiB }),
    { label: "paper-core", pid: 12, rssBytes: 500 * MiB, taskProcess: false });
  assert.equal(treeBytes(worker), 1380 * MiB);
  const line = formatSample(researchSample(700, 1400, 400));
  // 200 MiB worker + 1,400 MiB task process, listed under the worker's label.
  assert.match(line, /top=fastapi:3000MiB,paper-fast:2500MiB,paper-research:1600MiB,paper-core:400MiB/);
});

test("the process tree is read from /proc stat lines", () => {
  assert.equal(parseParentPid("21 (python3.11) S 20 20 1 0 -1 4194304 100 0 0 0"), 20);
  // A command name with spaces and parentheses does not shift the fields.
  assert.equal(parseParentPid("22 (celery (pool) x) R 20 20 1 0"), 20);
  assert.equal(parseParentPid("garbage"), null);
  const parents = new Map([[20, 1], [21, 20], [22, 20], [23, 21], [40, 1]]);
  assert.deepEqual(descendantsOf(parents, 20).sort(), [21, 22, 23]);
  assert.deepEqual(descendantsOf(parents, 40), []);
});

test("each hour keeps its highest sample and who held the memory", () => {
  const at = (iso: string, usedGiB: number, coreMiB: number): Sample => ({
    at: iso,
    memory: { totalBytes: 8 * GiB, availableBytes: (8 - usedGiB) * GiB, usedBytes: usedGiB * GiB, source: "meminfo", swapTotalBytes: 0, swapFreeBytes: 0 },
    memoryPressure: { some10: 0, full10: 0 }, cpuPressure: { some10: 0, full10: 0 }, load1: 0,
    children: [
      { label: "paper-core", pid: 1, rssBytes: coreMiB * MiB },
      { label: "paper-research", pid: 2, rssBytes: 100 * MiB, taskProcesses: [{ pid: 3, rssBytes: 900 * MiB }] },
    ],
  });
  let peaks = recordHourlyPeak([], at("2026-12-18T21:10:00.000Z", 3, 400));
  peaks = recordHourlyPeak(peaks, at("2026-12-18T21:30:31.000Z", 6, 3000));
  peaks = recordHourlyPeak(peaks, at("2026-12-18T21:45:00.000Z", 4, 500));   // lower: the hour keeps 21:30
  let reads = 0;
  const outside = () => { reads += 1; return ["node build:2100MiB", "shared-memory:900MiB"]; };
  peaks = recordHourlyPeak(peaks, at("2026-12-18T22:00:05.000Z", 3, 400), 72, outside);
  peaks = recordHourlyPeak(peaks, at("2026-12-18T22:00:10.000Z", 2, 400), 72, outside);   // not a new peak: nothing read
  assert.equal(reads, 1);
  assert.deepEqual(peaks[1].outside, ["node build:2100MiB", "shared-memory:900MiB"]);
  assert.equal(peaks.length, 2);
  assert.deepEqual(peaks[0], {
    hour: "2026-12-18T21", at: "2026-12-18T21:30:31.000Z", used_bytes: 6 * GiB, used: "6144MiB", available: "2048MiB",
    top: ["paper-core:3000MiB", "paper-research:1000MiB"], supervised: "4000MiB", outside: [], kernel: [],
  });
  assert.equal(peaks[1].hour, "2026-12-18T22");
  // Bounded, oldest first out; a sample without a memory reading changes nothing.
  let many: ReturnType<typeof recordHourlyPeak> = [];
  for (let hour = 0; hour < 30; hour += 1) {
    many = recordHourlyPeak(many, at(`2026-12-${hour < 24 ? "18" : "19"}T${String(hour % 24).padStart(2, "0")}:00:00.000Z`, 3, 400), 24);
  }
  assert.equal(many.length, 24);
  assert.equal(many[0].hour, "2026-12-18T06");
  assert.equal(recordHourlyPeak(many, { ...at("2026-12-19T09:00:00.000Z", 3, 400), memory: null }), many);
});

test("memory outside the supervised workers is named, largest first, with shared memory", () => {
  const processes = new Map([
    [1, { name: "gateway", rssBytes: 150 * MiB }],
    [2, { name: "paper-core", rssBytes: 400 * MiB }],
    [3, { name: "task", rssBytes: 900 * MiB }],
    [9, { name: "pnpm store prune", rssBytes: 2100 * MiB }],
    [10, { name: "sh", rssBytes: 2 * MiB }],
  ]);
  assert.deepEqual(outsideConsumers(processes, new Set([2, 3]), 900 * MiB, 2),
    ["pnpm store prune:2100MiB", "gateway:150MiB", "shared-memory:900MiB"]);
  assert.deepEqual(outsideConsumers(processes, new Set([1, 2, 3, 9, 10]), null), []);
});

test("a peak says whether programs, files, the kernel or nobody held the memory", () => {
  const meminfo = (extra: string) => `MemTotal: 8388608 kB\nMemAvailable: 2097152 kB\n${extra}`;
  assert.deepEqual(
    kernelBreakdown(meminfo("AnonPages: 5242880 kB\nShmem: 4096 kB\nSUnreclaim: 102400 kB\nPageTables: 40960 kB\n")),
    ["programs:5120MiB", "shared-memory:4MiB", "kernel-slab:100MiB", "page-tables:40MiB", "unaccounted:880MiB"]);
  assert.deepEqual(
    kernelBreakdown(meminfo("AnonPages: 7340032 kB\nShmem: 0 kB\nSUnreclaim: 0 kB\nPageTables: 0 kB\n")).at(-1), "unaccounted:0MiB");
  // Without every part the rest cannot be told apart, so it is not claimed.
  assert.deepEqual(kernelBreakdown(meminfo("AnonPages: 1048576 kB\n")), ["programs:1024MiB"]);
  const sample: Sample = {
    at: "2026-12-26T14:02:02.437Z", memory: { totalBytes: 8 * GiB, availableBytes: 2 * GiB, usedBytes: 6 * GiB, source: "meminfo", swapTotalBytes: 0, swapFreeBytes: 0 },
    memoryPressure: { some10: 0, full10: 0 }, cpuPressure: { some10: 0, full10: 0 }, load1: 0, children: [], kernel: ["programs:5120MiB"],
  };
  assert.deepEqual(recordHourlyPeak([], sample)[0].kernel, ["programs:5120MiB"]);
});

// The shape seen on 2026-12-30: programs unchanged, free memory gone, nothing else risen.
const kernelText = (freeMiB: number, cachedMiB = 300) => [
  "MemTotal:        8128512 kB",
  `MemFree:         ${freeMiB * 1024} kB`,
  `MemAvailable:    ${(freeMiB + cachedMiB) * 1024} kB`,
  "Buffers:               0 kB",
  `Cached:          ${cachedMiB * 1024} kB`,
  "AnonPages:       2440192 kB",
  "Shmem:              4096 kB",
  "SUnreclaim:        56320 kB",
  "PageTables:        17408 kB",
  "HugePages_Total:       0",
  "Hugepagesize:       2048 kB",
].join("\n") + "\n";

const spikeSample = (at: string, meminfo: string): Sample => {
  const [total, available] = [memoryTable(meminfo).get("MemTotal")!, memoryTable(meminfo).get("MemAvailable")!];
  return {
    at, memory: { totalBytes: total, availableBytes: available, usedBytes: total - available, source: "meminfo", swapTotalBytes: 0, swapFreeBytes: 0 },
    memoryPressure: { some10: 0, full10: 0 }, cpuPressure: { some10: 0, full10: 0 }, load1: 0, children: [],
  };
};

test("the memory table reads every size line and says which fields moved", () => {
  const table = memoryTable(kernelText(4800));
  assert.equal(table.get("MemFree"), 4800 * MiB);
  assert.equal(table.get("Hugepagesize"), 2 * MiB);
  assert.equal(table.has("HugePages_Total"), false);   // a count, not a size
  assert.deepEqual(tableChanges(memoryTable(kernelText(4800)), memoryTable(kernelText(900))), ["MemFree:-3900MiB", "MemAvailable:-3900MiB"]);
  // Free memory that went to the file cache is a different story, and reads as one.
  assert.deepEqual(tableChanges(memoryTable(kernelText(4800, 300)), memoryTable(kernelText(2800, 2300))), ["MemFree:-2000MiB", "Cached:+2000MiB"]);
  assert.deepEqual(tableChanges(memoryTable(kernelText(4800)), memoryTable(kernelText(4790))), []);   // under 64 MiB
  assert.equal(unaccountedBytes(kernelText(900)), (7938 - 1200 - 2383 - 4 - 55 - 17) * MiB);
  assert.equal(unaccountedBytes("MemTotal: 8128512 kB\nMemAvailable: 1048576 kB\nAnonPages: 1048576 kB\n"), null);
});

test("only the counters that moved are listed, and none without a sample to set them against", () => {
  const before = "nr_free_pages 1200000\nballoon_inflate 10\nballoon_deflate 10\nnr_isolated_anon 0\ncompact_stall 4\n";
  const during = "nr_free_pages 200000\nballoon_inflate 1000010\nballoon_deflate 10\nnr_isolated_anon 0\ncompact_stall 4\n";
  assert.deepEqual(counterChanges(before, during), ["balloon_inflate:+1000000"]);
  assert.deepEqual(counterChanges(null, during), []);
  assert.deepEqual(counterChanges(before, null), []);
});

test("a spike is one record from its first sample to the calm one after it", () => {
  const tracker: SpikeTracker = { calm: null, open: null };
  const floor = 1024 * MiB;
  let spikes: Spike[] = [];
  const step = (at: string, freeMiB: number, vmstat: string | null = null) => {
    const meminfo = kernelText(freeMiB);
    const result = trackSpike(tracker, spikes, spikeSample(at, meminfo), { meminfo, vmstat }, floor);
    spikes = result.spikes;
    return result;
  };
  assert.deepEqual(step("2026-12-30T23:27:10.000Z", 4800, "balloon_inflate 10\n"), { spikes: [] });   // calm
  const first = step("2026-12-30T23:27:15.000Z", 2000, "balloon_inflate 500010\n");
  assert.equal(first.started?.started_at, "2026-12-30T23:27:15.000Z");
  assert.equal(first.started?.calm_at, "2026-12-30T23:27:10.000Z");
  assert.equal(spikes.length, 1);
  // A worse sample replaces the figures; a milder one only counts.
  assert.equal(step("2026-12-30T23:27:20.000Z", 900, "balloon_inflate 1000010\n").started, undefined);
  step("2026-12-30T23:27:25.000Z", 1500, "balloon_inflate 1000010\n");
  assert.equal(spikes.length, 1);
  assert.equal(spikes[0].at, "2026-12-30T23:27:20.000Z");
  assert.equal(spikes[0].samples, 3);
  assert.equal(spikes[0].unaccounted, "4279MiB");
  assert.deepEqual(spikes[0].changed, ["MemFree:-3900MiB", "MemAvailable:-3900MiB"]);
  assert.deepEqual(spikes[0].counters, ["balloon_inflate:+1000000"]);
  assert.ok(spikes[0].table.includes("AnonPages:2383MiB"));
  assert.equal(spikes[0].table.some((row) => /^(Buffers|Shmem|Hugepagesize):/.test(row)), false);   // small fields are left out
  assert.equal(spikes[0].ended_at, null);
  const last = step("2026-12-30T23:27:30.000Z", 4800, "balloon_inflate 1000010\n");
  assert.equal(last.ended?.seconds, 15);
  assert.equal(spikes[0].ended_at, "2026-12-30T23:27:30.000Z");
  assert.equal(tracker.open, null);
  assert.equal(
    formatSpike(spikes[0]),
    "[resources] spike ended after 15s (3 samples): unaccounted=4279MiB used=6738MiB avail=1200MiB psi_mem_full10=0 "
      + "changed=MemFree:-3900MiB,MemAvailable:-3900MiB counters=balloon_inflate:+1000000");
  // The next spike is a new record; a calm sample in between changes nothing.
  assert.deepEqual(step("2026-12-30T23:40:00.000Z", 4800), { spikes });
  step("2026-12-30T23:40:05.000Z", 900);
  assert.equal(spikes.length, 2);
  assert.match(formatSpike(spikes[1]), /^\[resources\] spike started: unaccounted=4279MiB .* counters=-$/);
});

test("spike records are capped, and a sample the kernel split cannot be read from is skipped", () => {
  const tracker: SpikeTracker = { calm: null, open: null };
  let spikes: Spike[] = [];
  for (let index = 0; index < 30; index += 1) {
    for (const free of [900, 4800]) {
      const meminfo = kernelText(free);
      const at = new Date(Date.UTC(2026, 11, 30, 0, index, free === 900 ? 0 : 5)).toISOString();
      spikes = trackSpike(tracker, spikes, spikeSample(at, meminfo), { meminfo, vmstat: null }, 1024 * MiB).spikes;
    }
  }
  assert.equal(spikes.length, 24);
  assert.equal(spikes.at(-1)?.started_at, "2026-12-30T00:29:00.000Z");
  assert.equal(spikes.every((spike) => spike.seconds === 5), true);
  const sample = spikeSample("2026-12-30T01:00:00.000Z", kernelText(900));
  assert.deepEqual(trackSpike(tracker, spikes, sample, { meminfo: null, vmstat: null }, 1024 * MiB), { spikes });
  assert.deepEqual(trackSpike(tracker, spikes, { ...sample, memory: null }, { meminfo: kernelText(900), vmstat: null }, 1024 * MiB), { spikes });
});
