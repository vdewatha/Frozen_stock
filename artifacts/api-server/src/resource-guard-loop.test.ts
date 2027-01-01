// The guard's own loop on a pretend VM: it reads /proc, decides, and really
// stops a process. Everything else about the guard is in resource-guard.test.ts.
import assert from "node:assert/strict";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import { test, type TestContext } from "node:test";

import { startResourceGuard } from "./resource-guard";

const TOTAL_MIB = 8192;
type Process = { parent: number; mib: number; name?: string };

// Labels as the gateway gives them; 21 is the process a research job runs in.
const LABELS = new Map([[10, "paper-fast"], [11, "paper-broker"], [12, "fastapi"], [13, "watchdog"], [20, "paper-research"], [30, "paper-core"]]);

function machine(t: TestContext) {
  const processes = new Map<number, Process>([
    [1, { parent: 0, mib: 50, name: "gateway" }], [10, { parent: 1, mib: 2500 }], [11, { parent: 1, mib: 900 }], [12, { parent: 1, mib: 900 }],
    [13, { parent: 1, mib: 300 }], [20, { parent: 1, mib: 300 }], [21, { parent: 20, mib: 1500 }], [30, { parent: 1, mib: 700 }], [99, { parent: 0, mib: 40, name: "postgres" }],
  ]);
  const vm = { availableMib: 3000, unaccountedMib: 300, pressure: 0, processes };
  const text = (path: string): string => {
    const used = TOTAL_MIB - vm.availableMib;
    if (path === "/proc/meminfo") return [["MemTotal", TOTAL_MIB], ["MemAvailable", vm.availableMib], ["AnonPages", used - vm.unaccountedMib], ["Shmem", 0], ["SUnreclaim", 0], ["PageTables", 0]]
      .map(([name, mib]) => `${name}: ${Number(mib) * 1024} kB\n`).join("");
    if (path === "/proc/pressure/memory") return `some avg10=${vm.pressure}\nfull avg10=${vm.pressure}\n`;
    if (path === "/proc/loadavg") return "1.50 1 1 1/1 1";
    const [, pid, file] = /^\/proc\/(\d+)\/(stat|status)$/.exec(path) ?? [];
    const process = processes.get(Number(pid));
    if (!process) throw new Error(`ENOENT ${path}`);
    return file === "stat" ? `${pid} (python3.11) S ${process.parent} 1` : `Name:\t${process.name ?? "python3.11"}\nVmRSS:\t${process.mib * 1024} kB\n`;
  };
  t.mock.method(fs, "readFileSync", ((path: string) => text(path)) as typeof fs.readFileSync);
  t.mock.method(fs, "readdirSync", (() => [...processes.keys()].map(String).concat("meminfo")) as unknown as typeof fs.readdirSync);
  syncBuiltinESMExports();
  t.after(() => { t.mock.restoreAll(); syncBuiltinESMExports(); });
  t.mock.timers.enable({ apis: ["setInterval", "Date"], now: Date.parse("2027-01-04T15:00:00Z") });
  return vm;
}

function guarded(t: TestContext, env: NodeJS.ProcessEnv = {}, kill?: (pid: number) => void) {
  const vm = machine(t);
  const killed: number[] = [], lines: string[] = [], warnings: string[] = [];
  const stats = startResourceGuard({
    children: LABELS, env, log: (line) => lines.push(line), warn: (line) => warnings.push(line),
    kill: kill ?? ((pid) => { killed.push(pid); vm.processes.delete(pid); }),
  });
  const seconds = (count: number) => { for (let second = 0; second < count; second += 1) t.mock.timers.tick(1000); };
  return { vm, stats, killed, lines, warnings, seconds };
}

test("memory short twice in a row ends the research job, and nothing that trades", (t) => {
  const { vm, stats, killed, warnings, seconds } = guarded(t);
  seconds(600);
  assert.deepEqual([killed, warnings], [[], []]);
  vm.availableMib = 660; // just above 8 %
  seconds(60);
  assert.deepEqual([killed, warnings], [[], []]);
  vm.availableMib = 600; // below 8 %, above the 7 % that cannot wait
  seconds(5);
  assert.deepEqual(killed, []);
  assert.match(warnings[0], /critical: available 600MiB of 8192MiB \(sample 1\/2\)/);
  seconds(5);
  assert.deepEqual(killed, [21]);
  assert.deepEqual(stats.kills.map(({ label, pid, rss, scope }) => [label, pid, rss, scope]), [["paper-research", 21, "1500MiB", "task process"]]);
  assert.match(warnings.at(-1)!, /\[memory-guard\] stopping paper-research task process \(pid 21, 1500MiB\)/);
});

test("after a stop it waits five minutes, then takes the next research worker, never one that trades", (t) => {
  const { vm, killed, seconds } = guarded(t);
  vm.availableMib = 300;
  seconds(5);
  assert.deepEqual(killed, [21]); // no time for a second look
  seconds(295);
  assert.deepEqual(killed, [21]);
  seconds(5);
  assert.deepEqual(killed, [21, 30]);
  seconds(300);
  assert.deepEqual(killed, [21, 30, 20]);
  seconds(1200);
  assert.deepEqual(killed, [21, 30, 20]); // research is gone: trading, the API and the watchdog stay, whatever it costs
});

test("one short reading between good ones ends nothing, and standing still counts like short memory", (t) => {
  const { vm, killed, seconds } = guarded(t);
  for (let round = 0; round < 5; round += 1) {
    vm.availableMib = 600; seconds(5);
    vm.availableMib = 3000; seconds(5);
  }
  assert.deepEqual(killed, []);
  vm.pressure = 24; seconds(60);
  assert.deepEqual(killed, []);
  vm.pressure = 25; seconds(10);
  assert.deepEqual(killed, [21]);
});

test("a process that is already gone, or a reading that fails, does not end the guard", (t) => {
  const tried: number[] = [];
  const { vm, warnings, seconds } = guarded(t, {}, (pid) => { tried.push(pid); throw new Error("ESRCH"); });
  Object.defineProperty(vm, "availableMib", { get: () => { throw new Error("unreadable"); }, configurable: true });
  seconds(5); // meminfo cannot be read at all
  assert.deepEqual(tried, []);
  Object.defineProperty(vm, "availableMib", { value: 300, writable: true });
  seconds(5);
  assert.deepEqual(tried, [21]);
  assert.match(warnings.at(-1)!, /could not stop paper-research: ESRCH/);
  seconds(300);
  assert.deepEqual(tried, [21, 21]);
});

test("the two switches: watch without stopping, or not at all", (t) => {
  const watching = guarded(t, { MEMORY_GUARD: "false" });
  watching.vm.availableMib = 300;
  watching.seconds(600);
  assert.deepEqual([watching.killed, watching.stats.enabled, watching.stats.last_sample?.memory?.availableBytes], [[], false, 300 * 1024 ** 2]);
  const off = startResourceGuard({ children: LABELS, env: { RESOURCE_SAMPLER: "false" }, kill: () => assert.fail("stopped something") });
  t.mock.timers.tick(600_000);
  assert.equal(off.last_sample, null);
});

test("the status page gets the newest reading, the peak with its holders, the hour and the spike", (t) => {
  const { vm, stats, lines, seconds } = guarded(t);
  seconds(60);
  assert.equal(lines.length, 1); // one line a minute while all is well
  assert.match(lines[0], /^\[resources\] mem_used=5192MiB\/8192MiB avail=3000MiB src=meminfo .*load1=1.5 top=paper-fast:2500MiB,paper-research:1800MiB/);
  vm.availableMib = 1500; vm.unaccountedMib = 1800;
  seconds(5);
  vm.availableMib = 3000; vm.unaccountedMib = 300;
  seconds(5);
  assert.deepEqual([stats.peak_used_bytes, stats.peak_at, stats.peak_top[0]], [6692 * 1024 ** 2, "2027-01-04T15:01:05.000Z", "paper-fast:2500MiB"]);
  assert.equal(stats.last_sample?.memory?.availableBytes, 3000 * 1024 ** 2);
  assert.deepEqual(stats.last_sample?.children.find((child) => child.label === "paper-research")?.taskProcesses, [{ pid: 21, rssBytes: 1500 * 1024 ** 2 }]);
  const [hour] = stats.hourly_peaks;
  assert.deepEqual([stats.hourly_peaks.length, hour.used, hour.supervised, hour.outside], [1, "6692MiB", "7100MiB", ["gateway:50MiB", "postgres:40MiB", "shared-memory:0MiB"]]);
  assert.deepEqual(stats.spikes.map(({ unaccounted, seconds: lasted, samples }) => [unaccounted, lasted, samples]), [["1800MiB", 5, 1]]);
  assert.match(lines[1], /spike started: unaccounted=1800MiB/);
  assert.match(lines[2], /spike ended after 5s \(1 samples\)/);
});
