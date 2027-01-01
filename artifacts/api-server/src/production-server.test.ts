// Runs the real gateway with the switches of the published app (.replit) and
// with small stand-ins for python3.11 and redis-server. No database, broker,
// identity provider or trading code is started.
import assert from "node:assert/strict";
import { spawn, type ChildProcess } from "node:child_process";
import { createHmac, createSign, generateKeyPairSync } from "node:crypto";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { isDeepStrictEqual } from "node:util";

const WORKERS = ["short-pilot", "paper-core", "paper-research", "paper-fast", "paper-intraday", "paper-broker", "watchdog", "direct-monitor", "beat"];
const BUNDLE = "dist/production-server.js";
const room = mkdtempSync(join(tmpdir(), "gateway-"));
const journal = join(room, "journal");

type Start = { name: string; pid: number; args: string[]; env: Record<string, string> };
type Answer = { status: number; body: any };

const STAND_IN = `#!${process.execPath}
const fs = require("node:fs"), http = require("node:http");
const args = process.argv.slice(2), line = args.join(" "), room = ${JSON.stringify(room)};
const named = /--hostname=([a-z-]+)@/.exec(line)?.[1];
const name = process.argv[1].endsWith("redis-server") ? "redis" : line.includes("alembic") ? "migration" : line.includes("uvicorn") ? "api"
  : named ?? (line.includes("short_automation") ? "short-pilot" : line.includes("watchdog") ? "watchdog" : line.includes("monitor_loop") ? "direct-monitor" : line.includes("beat") ? "beat" : line);
const { REDIS_URL, AUTH_MODE, INTERNAL_AUTH_SECRET, ALLOW_LIVE_TRADING, PAPER_BOOT_ID, PAPER_WORKERS_STARTED_AT, PAPER_WORKER_QUEUE_MODE } = process.env;
// A program whose lines nobody reads stands still once the pipe is full.
if (name !== "redis") for (const pipe of [1, 2]) fs.writeSync(pipe, ("INFO " + "x".repeat(194) + "\\n").repeat(1000));
fs.appendFileSync(room + "/journal", JSON.stringify({ name, pid: process.pid, args, env: { REDIS_URL, AUTH_MODE, INTERNAL_AUTH_SECRET, ALLOW_LIVE_TRADING, PAPER_BOOT_ID, PAPER_WORKERS_STARTED_AT, PAPER_WORKER_QUEUE_MODE } }) + "\\n");
if (name === "migration") {
  const first = !fs.existsSync(room + "/migrated");
  fs.writeFileSync(room + "/migrated", "");
  process.exit(first ? 1 : 0); // the database is a moment late
}
// With the file "late" the queue is ready only after the API.
if (name === "redis") setTimeout(() => process.stdout.write("* Ready to accept connections tcp\\n"), fs.existsSync(room + "/late") ? 2500 : 0);
// As the real API: it answers before its pages are loaded. From then on every second health question fails, never two in a row.
// With the file "deaf" the next API never gets that far.
const deaf = name === "api" && fs.existsSync(room + "/deaf");
if (deaf) fs.rmSync(room + "/deaf");
// The file "sick" holds the number of the program that answers nothing but errors.
const sick = () => fs.existsSync(room + "/sick") && fs.readFileSync(room + "/sick", "utf8") === String(process.pid);
let asked = 0, beats = 0;
if (name === "api") http.createServer((request, response) => {
  if (request.url === "/api/health") {
    asked += 1;
    fs.writeFileSync(room + "/asked", String(asked));
    response.statusCode = (asked > 2 && asked % 2) || sick() ? 500 : 200;
    return response.end(JSON.stringify({ routes_ready: !deaf && asked > 1 }));
  }
  response.end(JSON.stringify(request.url === "/api/heartbeat" ? { worker_alive: ++beats > 1, beat_alive: true, generated_at: new Date().toISOString() }
    : { url: request.url, headers: request.headers }));
}).listen(Number(args[args.indexOf("--port") + 1]), "127.0.0.1");
// One worker needs a while to finish its job when it is asked to stop.
if (name === "paper-core") process.on("SIGTERM", () => setTimeout(() => process.exit(0), 3000));
setInterval(() => {}, 1000);
`;

const started = (): Start[] => (existsSync(journal) ? readFileSync(journal, "utf8").trim().split("\n").map((line) => JSON.parse(line)) : []);
const names = () => started().map((row) => row.name);
const latest = (name: string) => started().filter((row) => row.name === name).at(-1)!;
const alive = (pid: number) => { try { process.kill(pid, 0); return true; } catch { return false; } };

async function until(what: string, holds: () => boolean | Promise<boolean>, seconds = 20): Promise<void> {
  for (const end = Date.now() + seconds * 1000; Date.now() < end; await new Promise((resolve) => setTimeout(resolve, 50))) if (await holds()) return;
  assert.fail(`not within ${seconds} s: ${what}. Started: ${names().join(" ")}\n${output.slice(-1500)}`);
}

async function freePort(): Promise<number> {
  const server = createServer();
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as { port: number };
  await new Promise((resolve) => server.close(resolve));
  return port;
}

// The published app's own switches; the people and the symbols are left out.
function publishedSwitches(): Record<string, string> {
  const text = readFileSync("../../.replit", "utf8");
  const switches = Object.fromEntries([...text.matchAll(/^((?:PAPER|DEV_PAPER)_[A-Z_]+) = "(true|false|\d+)"$/gm)].map((match) => [match[1], match[2]]));
  assert.equal(switches.PAPER_WORKERS_ENABLED, "true");
  return switches;
}

const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
function signedIn(user: string): Record<string, string> {
  const part = (value: unknown) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const now = Math.floor(Date.now() / 1000);
  const text = `${part({ alg: "RS256", typ: "JWT", kid: "ins_fixture" })}.${part({ iss: "https://fixture.clerk.accounts.dev", sub: user, sid: "sess_fixture", iat: now - 5, nbf: now - 5, exp: now + 300 })}`;
  return { authorization: `Bearer ${text}.${createSign("RSA-SHA256").update(text).sign(privateKey, "base64url")}` };
}

let gateway: ChildProcess;
let publicPort = 0;
let output = "";
let early: Answer | undefined;
let earlyHealth: Answer | undefined;
const states = new Set<string>();

async function ask(path: string, headers: Record<string, string> = {}): Promise<Answer> {
  const response = await fetch(`http://127.0.0.1:${publicPort}${path}`, { headers });
  return { status: response.status, body: await response.json() };
}

// SIGUSR2 makes the gateway's own clock stand still, as a loop that hangs does for the watchdog. SIGHUP is a fault nobody caught.
const ACCIDENTS = `process.on("SIGUSR2", () => { const then = Date.now() - 600_000; Date.now = () => then; });
process.on("SIGHUP", () => { throw new Error("a fault in the gateway"); });`;

before(async () => {
  for (const name of ["python3.11", "redis-server"]) writeFileSync(join(room, name), STAND_IN, { mode: 0o755 });
  const [apiPort, redisPort] = [await freePort(), await freePort()];
  publicPort = await freePort();
  // Only the two fixed ports are changed, so that a running app is never touched, and the patience with an API that never gets ready.
  let code = readFileSync(BUNDLE, "utf8");
  for (const [name, fixed, free] of [["internalPort", 8090, apiPort], ["embeddedRedisPort", 6380, redisPort], ["backendHealthMaxAttempts", 1200, 15]] as const) {
    assert.equal(code.split(`${name} = ${fixed};`).length, 2, name);
    code = code.replace(`${name} = ${fixed};`, `${name} = ${free};`);
  }
  writeFileSync("dist/gateway-under-test.mjs", code);
  writeFileSync(join(room, "accidents.mjs"), ACCIDENTS);
  await startGateway();
});

async function startGateway(): Promise<void> {
  gateway?.kill("SIGKILL"); // one that a failed test left
  const earlier = started().length;
  gateway = spawn(process.execPath, ["--import", join(room, "accidents.mjs"), "dist/gateway-under-test.mjs"], {
    stdio: ["ignore", "pipe", "pipe"],
    env: {
      ...publishedSwitches(), PATH: room, TMPDIR: room, NODE_ENV: "production", PORT: String(publicPort),
      ALLOW_LIVE_TRADING: "true", // must not reach the programs
      CLERK_SECRET_KEY: "sk_test_fixture", CLERK_TELEMETRY_DISABLED: "1", NEXT_PUBLIC_CLERK_TELEMETRY_DISABLED: "1",
      CLERK_PUBLISHABLE_KEY: `pk_test_${Buffer.from("fixture.clerk.accounts.dev$").toString("base64")}`,
      CLERK_JWT_KEY: publicKey.export({ type: "spki", format: "pem" }) as string,
      CLERK_ROLE_MAPPINGS: '{"user_owner":"admin"}',
      GATEWAY_LIVENESS_INTERVAL_MS: "5000", GATEWAY_LIVENESS_TIMEOUT_MS: "2000", GATEWAY_LIVENESS_MAX_FAILURES: "2",
    },
  });
  gateway.stdout!.on("data", (chunk) => { output += chunk; });
  gateway.stderr!.on("data", (chunk) => { output += chunk; });
  await until("an answer before the database is ready", async () => {
    early = await ask("/api/stock-paper/status").catch(() => undefined);
    earlyHealth = early && (await ask("/api/health"));
    return early !== undefined;
  });
  await until("ready", async () => {
    const { status, body } = await ask("/api/startup");
    states.add(body.status);
    return status === 200;
  });
  await until("every worker", () => WORKERS.every((name) => started().slice(earlier).some((row) => row.name === name)));
}

after(() => {
  gateway?.kill("SIGKILL");
  for (const { pid } of started()) if (alive(pid)) process.kill(pid, "SIGKILL");
  rmSync(room, { recursive: true, force: true });
  rmSync("dist/gateway-under-test.mjs", { force: true });
});

test("the database comes first, then the API, then every worker once", () => {
  assert.equal(early!.status, 503); // and not a page that looks healthy
  assert.equal(earlyHealth!.status, 200); // or the host ends the app before it has started
  const order = names().filter((name) => name !== "redis");
  assert.deepEqual(order.slice(0, 3), ["migration", "migration", "api"]);
  assert.deepEqual(order.slice(3).sort(), [...WORKERS].sort());
  assert.equal(names().filter((name) => name === "redis").length, 1);
});

test("no program is told that live trading is allowed, and all share one secret and one queue", () => {
  const programs = started().filter((row) => row.name !== "redis");
  for (const { name, env } of programs) {
    assert.deepEqual([env.ALLOW_LIVE_TRADING, env.AUTH_MODE, env.PAPER_WORKER_QUEUE_MODE], ["false", "clerk_gateway", "compact"], name);
    assert.match(env.INTERNAL_AUTH_SECRET, /^[0-9a-f]{64}$/);
    assert.ok(env.PAPER_BOOT_ID && env.REDIS_URL.startsWith("redis://127.0.0.1:"), name);
  }
  for (const key of ["INTERNAL_AUTH_SECRET", "REDIS_URL", "PAPER_BOOT_ID"]) assert.equal(new Set(programs.map((row) => row.env[key])).size, 1, key);
  const warmUp = new Set(started().filter((row) => WORKERS.includes(row.name)).map((row) => row.env.PAPER_WORKERS_STARTED_AT));
  assert.equal(warmUp.size, 1);
  assert.ok(Date.parse([...warmUp][0]));
});

test("a stranger cannot name themselves, and a signed-in person gets the role of the setting", async () => {
  const forged = { "x-internal-auth-actor": "user_owner", "x-internal-auth-role": "admin", "x-internal-auth-timestamp": "1", "x-internal-auth-signature": "0", "x-internal-client-ip": "1.1.1.1" };
  const internal = (answer: Answer) => Object.fromEntries(Object.entries(answer.body.headers).filter(([name]) => name.startsWith("x-internal-")));
  const stranger = await ask("/api/anything?x=1", { ...forged, "x-forwarded-for": "203.0.113.9, 10.0.0.1" });
  assert.equal(stranger.body.url, "/api/anything?x=1");
  assert.deepEqual(internal(stranger), { "x-internal-client-ip": "203.0.113.9" });
  for (const [user, role] of [["user_owner", "admin"], ["user_other", "viewer"]]) {
    const seen = internal(await ask("/api/anything", { ...forged, ...signedIn(user) })) as Record<string, string>;
    assert.deepEqual([seen["x-internal-auth-actor"], seen["x-internal-auth-role"]], [user, role]);
    assert.ok(Math.abs(Number(seen["x-internal-auth-timestamp"]) - Date.now() / 1000) < 60);
    assert.equal(seen["x-internal-auth-signature"], createHmac("sha256", latest("api").env.INTERNAL_AUTH_SECRET)
      .update(`${seen["x-internal-auth-timestamp"]}\n${user}\n${role}`).digest("hex"));
  }
  const owner = signedIn("user_owner").authorization;
  const changed = `${owner.slice(0, owner.lastIndexOf(".") + 1)}${"A".repeat(342)}`;
  assert.deepEqual(Object.keys(internal(await ask("/api/anything", { authorization: changed }))), ["x-internal-client-ip"]);
});

test("an API that fails to answer now and then is left alone", async () => {
  const { pid } = latest("api");
  await until("two failed answers, each followed by a good one", () => Number(readFileSync(join(room, "asked"), "utf8")) >= 6, 40);
  assert.deepEqual([latest("api").pid, alive(pid), (await ask("/api/startup")).body.api_liveness.restarts], [pid, true, 0]);
});

test("an API that answers nothing but errors is replaced, and is not called ready meanwhile", async () => {
  const { pid } = latest("api");
  writeFileSync(join(room, "sick"), String(pid));
  await until("it is ended", () => !alive(pid), 40);
  await until("the app says so", async () => (await ask("/api/startup")).status === 503, 2);
  await until("another one is ready", async () => latest("api").pid !== pid && (await ask("/api/startup")).status === 200, 20);
});

test("a dead worker, a dead queue and an API that hangs each come back, and nothing runs twice", async () => {
  const first = Object.fromEntries(["paper-fast", "api", "redis"].map((name) => [name, latest(name).pid]));
  for (const [name, pid] of Object.entries(first)) process.kill(pid, name === "api" ? "SIGSTOP" : "SIGKILL");
  await until("the API is reported as gone", async () => (await ask("/api/startup")).status === 503);
  await until("all three are back", () => Object.entries(first).every(([name, pid]) => latest(name).pid !== pid));
  states.clear();
  await until("ready again", async () => {
    const { status, body } = await ask("/api/startup");
    states.add(body.status);
    return status === 200;
  });
  assert.ok(states.has("queue_recovering"), [...states].join()); // not before the workers have been heard again
  const { body } = await ask("/api/startup");
  assert.deepEqual([Object.keys(body.worker_restarts), body.redis_restarts, body.api_liveness.restarts], [["paper-fast"], 1, 2]);
  for (const name of [...WORKERS, "api", "redis"]) {
    const rows = started().filter((row) => row.name === name);
    assert.equal(rows.length, name === "api" ? 3 : name in first ? 2 : 1, name);
    assert.equal(rows.filter((row) => alive(row.pid)).length, 1, name);
  }
});

// The memory guard may only end research: it has to know which program is which. It reads /proc, so not on a Mac.
test("the memory guard knows every program by its name", { skip: process.platform !== "linux" }, async () => {
  const expected = Object.fromEntries([...WORKERS, "redis", "api"].map((name) => [name === "api" ? "fastapi" : name, latest(name).pid]));
  let seen = {};
  await until("the guard's next look", async () => {
    const { body } = await ask("/api/startup");
    seen = Object.fromEntries((body.resources.last_sample?.children ?? []).map((row: { label: string; pid: number }) => [row.label, row.pid]));
    return isDeepStrictEqual(seen, expected);
  }).catch(() => assert.deepEqual(seen, expected));
});

test("a stop waits for a job, keeps the queue until then, starts nothing again and leaves nothing behind", async () => {
  const ended = new Promise<number | null>((resolve) => gateway.once("exit", resolve));
  const before = started().length;
  gateway.kill("SIGTERM");
  await until("the others are gone", () => WORKERS.every((name) => alive(latest(name).pid) === (name === "paper-core")), 2);
  await new Promise((resolve) => setTimeout(resolve, 2_300)); // a worker that ends by accident is back after two seconds
  assert.deepEqual([alive(latest("paper-core").pid), alive(latest("redis").pid), started().length], [true, true, before]);
  assert.equal(await ended, 0);
  await until("no program is left", () => started().every((row) => !alive(row.pid)), 5);
});

// Workers left behind would trade beside the next gateway's. The queue is late here: the workers wait for it.
for (const [accident, signal, ending] of [["stands still", "SIGUSR2", "SIGKILL"], ["fails", "SIGHUP", null]] as const) {
  test(`a gateway that ${accident} takes its programs along`, async () => {
    writeFileSync(join(room, "late"), "");
    if (signal === "SIGHUP") writeFileSync(join(room, "deaf"), ""); // and the first API never gets ready: it is replaced
    states.clear();
    const apis = names().filter((name) => name === "api").length;
    await startGateway();
    assert.equal(names().filter((name) => name === "api").length - apis, signal === "SIGHUP" ? 2 : 1);
    if (signal !== "SIGHUP") assert.ok(states.has("redis_unavailable"), [...states].join()); // a start without the queue is not called ready
    const ended = new Promise<NodeJS.Signals | null>((resolve) => gateway.once("exit", (_code, by) => resolve(by)));
    gateway.kill(signal);
    assert.equal(await ended, ending);
    await until("no program is left", () => started().every((row) => !alive(row.pid)), 5);
  });
}
