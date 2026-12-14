import { test } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createServer } from "node:http";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

const run = promisify(execFile);

test("pending events survive failure and are sent once after recovery", async () => {
  const data = mkdtempSync(join(tmpdir(), "agentcenter-demo-"));
  const event = { id: "turn-1:usage_reported", type: "usage_reported", payload: {
    client_name: "codex", usage: { input_tokens: 10, output_tokens: 2 },
  } };
  writeFileSync(join(data, "state.json"), JSON.stringify({
    pending: [{ turn_id: "turn-1", events: [event] }], sent: [], next_probe_at: 0,
  }));
  let fail = true;
  let accepted = 0;
  const server = createServer((request, response) => {
    response.setHeader("Content-Type", "application/json");
    if (request.url === "/api/v1/events/batch" && fail) {
      response.writeHead(503).end("{}");
      return;
    }
    if (request.url === "/api/v1/events/batch") {
      accepted += 1;
      response.end(JSON.stringify({ results: [{ status: "accepted" }] }));
      return;
    }
    response.end("{}");
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const config = join(data, "config.json");
    writeFileSync(config, JSON.stringify({
      base_url: `http://127.0.0.1:${server.address().port}`,
      credential: "test", data_dir: data, model: "test",
      interval_minutes: 1440, model_probe_consent: false,
    }));
    const worker = join(import.meta.dirname, "..", "..", "scripts", "windows_demo_collector.mjs");
    await run(process.execPath, [worker, config, "--once"]);
    assert.equal(JSON.parse(readFileSync(join(data, "state.json"))).pending.length, 1);
    fail = false;
    await run(process.execPath, [worker, config, "--once"]);
    await run(process.execPath, [worker, config, "--once"]);
    const state = JSON.parse(readFileSync(join(data, "state.json")));
    assert.equal(state.pending.length, 0);
    assert.deepEqual(state.sent, ["turn-1"]);
    assert.equal(accepted, 1);
  } finally {
    server.close();
  }
});
