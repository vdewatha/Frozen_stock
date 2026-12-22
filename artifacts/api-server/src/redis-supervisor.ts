import { spawn, type ChildProcess } from "node:child_process";

// Keep one Redis owner. Existing Celery workers reconnect and beat reacquires
// its lease. Never launch a second pool or grant trading permission here.
export function superviseRedis(port: number, observe: (child: ChildProcess) => void,
  onReady: () => void, launch = () => spawn("redis-server", [
    "--bind", "127.0.0.1", "--port", String(port), "--save", "",
    "--appendonly", "no", "--protected-mode", "yes", "--loglevel", "notice",
  ], { stdio: ["ignore", "pipe", "pipe"] }) as ChildProcess, retryMs = 2000) {
  let stopped = false;
  let child: ChildProcess;
  let retry: NodeJS.Timeout | undefined;
  let delay = retryMs;
  const state = {
    ready: false, restarts: 0,
    stop(signal: NodeJS.Signals) {
      stopped = true;
      clearTimeout(retry);
      if (child.exitCode === null && child.signalCode === null) child.kill(signal);
    },
  };
  function start() {
    child = launch();
    observe(child);
    let ended = false;
    let tail = "";
    const output = (chunk: Buffer) => {
      if (ended || stopped || state.ready) return;
      const line = tail + chunk.toString();
      tail = line.slice(-64);
      if (!line.includes("Ready to accept connections")) return;
      child.stdout?.off("data", output);
      state.ready = true;
      delay = retryMs;
      onReady();
    };
    child.stdout?.on("data", output);
    function failed() {
      if (ended || stopped) return;
      ended = true;
      state.ready = false;
      console.error(`Embedded Redis unavailable. Restarting in ${delay}ms`);
      retry = setTimeout(() => {
        state.restarts++;
        start();
      }, delay);
      delay = Math.min(delay * 2, 30000);
    }
    child.once("error", failed);
    child.once("exit", failed);
  }
  start();
  return state;
}
