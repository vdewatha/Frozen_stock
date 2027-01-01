import assert from "node:assert/strict";
import { spawn, type ChildProcess } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

// The watchdog ends its own process, so it runs in a small stand-in gateway. That one starts three programs: one it
// still runs, one it has let go (its number may belong to somebody else by now), and one it never named.
const WATCHDOG = join(dirname(fileURLToPath(import.meta.url)), "stall-watchdog.mjs");
const GATEWAY = `
const { startStallWatchdog, trackChildPid, untrackChildPid } = await import(process.env.WATCHDOG);
const { spawn } = await import("node:child_process");
const sleeper = () => spawn(process.execPath, ["-e", "setTimeout(() => {}, 60000)"], { stdio: "ignore" });
const [running, ended, other] = [sleeper(), sleeper(), sleeper()];
trackChildPid(ended.pid); trackChildPid(running.pid); untrackChildPid(ended.pid); trackChildPid(undefined);
// A loop that stands still stamps nothing: here it stamps a time that many seconds ago.
const real = Date.now; Date.now = () => real() - Number(process.env.LATE) * 1000;
startStallWatchdog();
console.log(JSON.stringify({ running: running.pid, ended: ended.pid, other: other.pid }));
setInterval(() => {}, 1000);
`;

const alive = (pid: number) => { try { process.kill(pid, 0); return true; } catch { return false; } };

async function gateway(t: { after(run: () => void): void }, late: number, env = {}) {
  const folder = mkdtempSync(join(tmpdir(), "stall-watchdog-"));
  writeFileSync(join(folder, "gateway.mjs"), GATEWAY);
  const child: ChildProcess = spawn(process.execPath, [join(folder, "gateway.mjs")],
    { env: { ...process.env, WATCHDOG, LATE: String(late), GATEWAY_STALL_SECONDS: "40", ...env }, stdio: ["ignore", "pipe", "pipe"] });
  let said = "";
  child.stderr!.on("data", (chunk) => { said += chunk; });
  const pids = JSON.parse(String((await once(child.stdout!, "data"))[0])) as Record<"running" | "ended" | "other", number>;
  t.after(() => { for (const pid of [child.pid!, ...Object.values(pids)]) if (alive(pid)) process.kill(pid, "SIGKILL"); rmSync(folder, { recursive: true }); });
  return { child, pids, said: () => said };
}

test("a gateway that stands still ends its own programs and itself, and no other program", { timeout: 20_000 }, async (t) => {
  const { child, pids, said } = await gateway(t, 60);
  const [, signal] = await once(child, "exit");
  assert.equal(signal, "SIGKILL");
  assert.match(said(), /event loop stalled for 6\ds; killing children and exiting/);
  assert.equal(alive(pids.ended), true, "a number that was let go may belong to another program");
  assert.equal(alive(pids.other), true);
  for (let wait = 0; alive(pids.running) && wait < 50; wait += 1) await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(alive(pids.running), false);
});

test("a gateway that is only slow, or has the watchdog off, runs on", { timeout: 20_000 }, async (t) => {
  const runs = await Promise.all([gateway(t, 20), gateway(t, 600, { GATEWAY_STALL_WATCHDOG: "false" })]);
  await new Promise((resolve) => setTimeout(resolve, 6_500)); // it looks every five seconds
  for (const { child, pids, said } of runs) {
    assert.equal(child.exitCode ?? child.signalCode, null);
    assert.equal(alive(pids.running), true);
    assert.equal(said(), "");
  }
});
