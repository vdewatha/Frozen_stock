import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { spawn, type ChildProcess } from "node:child_process";
import { test } from "node:test";

import { superviseRedis } from "./redis-supervisor";

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function standIn() {
  const child = Object.assign(new EventEmitter(), {
    stdout: new EventEmitter(), exitCode: null as number | null, signalCode: null, got: [] as string[],
    kill(signal: string) { child.got.push(signal); return true; },
  });
  return child;
}

test("without the Redis program the gateway stays up and tries again", async () => {
  let launches = 0, ready = 0;
  const redis = superviseRedis(1, () => {}, () => { ready += 1; }, () => {
    launches += 1;
    return spawn("no-such-program-here") as ChildProcess;
  }, 10);
  await wait(200);
  redis.stop("SIGTERM");
  const until = launches;
  assert.ok(until >= 3, String(launches));
  assert.deepEqual([redis.ready, ready], [false, 0]);
  await wait(200);
  assert.equal(launches, until); // a stop also ends the waiting for the next try
});

test("the queue counts as ready only once it says so, and again after it was away", async () => {
  const children: ReturnType<typeof standIn>[] = [];
  let ready = 0;
  const redis = superviseRedis(1, () => {}, () => { ready += 1; }, () => {
    children.push(standIn());
    return children.at(-1) as unknown as ChildProcess;
  }, 10);
  children[0].stdout.emit("data", Buffer.from("Server initialized\nReady to acc"));
  assert.deepEqual([redis.ready, ready], [false, 0]);
  children[0].stdout.emit("data", Buffer.from("ept connections tcp\n")); // the line comes in two pieces
  assert.deepEqual([redis.ready, ready], [true, 1]);
  children[0].emit("exit", 1);
  assert.equal(redis.ready, false);
  await wait(50);
  assert.deepEqual([children.length, redis.restarts, redis.ready], [2, 1, false]);
  children[1].stdout.emit("data", Buffer.from("Ready to accept connections tcp\n"));
  assert.deepEqual([redis.ready, ready], [true, 2]);
  redis.stop("SIGTERM");
  children[1].emit("exit", 0);
  await wait(50);
  assert.deepEqual([children[1].got, children.length], [["SIGTERM"], 2]); // an asked-for end is no failure
});
