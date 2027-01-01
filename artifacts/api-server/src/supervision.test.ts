import assert from "node:assert/strict";
import { spawn, type ChildProcess } from "node:child_process";
import { EventEmitter } from "node:events";
import { test } from "node:test";

import { restartDelayMs, stopAll, superviseWorker, whenEnded, type WorkerRestarts } from "./supervision";

class FakeChild extends EventEmitter {
  exitCode: number | null = null;
  signalCode: NodeJS.Signals | null = null;
  signals: string[] = [];
  constructor(public pid: number | undefined = 1, private obeys = true) { super(); }
  end(code: number) { this.exitCode = code; this.emit("exit", code, null); }
  kill(signal: NodeJS.Signals) {
    this.signals.push(signal);
    if (this.obeys) { this.signalCode = signal; this.emit("exit", null, signal); }
    return true;
  }
}
const asChild = (fake: FakeChild) => fake as unknown as ChildProcess;

test("a worker that keeps ending at once is started less and less often", () => {
  assert.deepEqual([1, 2, 3, 4, 5, 50].map(restartDelayMs), [2000, 4000, 8000, 16000, 30000, 30000]);
});

test("a worker comes back, a quick one later each time, and the restarts are reported", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  t.mock.method(console, "error", () => {});
  const started: FakeChild[] = [];
  const report: WorkerRestarts = {};
  let stopping = false;
  superviseWorker("beat", () => { const child = new FakeChild(); started.push(child); return asChild(child); }, () => stopping, report);
  assert.deepEqual([started.length, report], [1, {}]);
  started[0].end(1);
  t.mock.timers.tick(1999); assert.equal(started.length, 1);
  t.mock.timers.tick(1); assert.equal(started.length, 2);
  started[1].end(1);
  t.mock.timers.tick(3999); assert.equal(started.length, 2);
  t.mock.timers.tick(1); assert.equal(started.length, 3);
  assert.equal(report.beat.restarts, 2);
  assert.equal(report.beat.last_exit, "exit code=1 signal=null");
  t.mock.timers.tick(60_000); // it ran for a minute, so the next restart is quick again
  started[2].end(0);
  t.mock.timers.tick(2000); assert.equal(started.length, 4);
  started[3].end(1);
  stopping = true;
  t.mock.timers.tick(60_000); assert.equal(started.length, 4);
});

test("a process that could not be started counts as ended, once", async () => {
  const reasons: string[] = [];
  await new Promise<void>((resolve) => whenEnded(spawn("/no/such/program"), (reason) => { reasons.push(reason); resolve(); }));
  assert.match(reasons.join(), /^not started: .*ENOENT/);
  const running = new FakeChild();
  whenEnded(asChild(running), (reason) => reasons.push(reason));
  running.emit("error", new Error("kill EPERM")); // still alive
  assert.equal(reasons.length, 1);
  running.end(0);
  assert.equal(reasons.length, 2);
});

test("stopping waits for the last process and kills the ones that do not listen", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const good = new FakeChild(), deaf = new FakeChild(2, false), gone = new FakeChild();
  gone.end(0);
  let done = 0;
  stopAll([good, deaf, gone].map(asChild), "SIGTERM", 25_000, () => { done += 1; });
  assert.deepEqual([good.signals, deaf.signals, gone.signals, done], [["SIGTERM"], ["SIGTERM"], [], 0]);
  t.mock.timers.tick(25_000);
  assert.deepEqual([deaf.signals, done], [["SIGTERM", "SIGKILL"], 1]);
  stopAll([new FakeChild()].map(asChild), "SIGTERM", 25_000, () => { done += 1; });
  stopAll([], "SIGTERM", 25_000, () => { done += 1; });
  assert.equal(done, 3);
});
