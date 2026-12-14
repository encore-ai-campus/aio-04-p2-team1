import { spawn } from "node:child_process";
import { closeSync, existsSync, mkdirSync, openSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const configPath = process.argv[2];
if (!configPath) throw new Error("usage: node windows_demo_collector.mjs CONFIG_JSON");
const config = JSON.parse(readFileSync(configPath, "utf8"));
const statePath = join(config.data_dir, "state.json");
const evidencePath = join(config.data_dir, "last_evidence.json");
const lockPath = join(config.data_dir, "collector.lock");
mkdirSync(config.data_dir, { recursive: true });

function save(state) {
  const temporary = join(config.data_dir, `state-${process.pid}.tmp`);
  writeFileSync(temporary, JSON.stringify(state));
  renameSync(temporary, statePath);
}

const state = existsSync(statePath)
  ? JSON.parse(readFileSync(statePath, "utf8"))
  : { pending: [], sent: [], next_probe_at: 0 };
state.pending ??= [];
state.sent ??= [];
function acquireLock() {
  try {
    const descriptor = openSync(lockPath, "wx");
    writeFileSync(descriptor, String(process.pid));
    return descriptor;
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
  }
  const previous = Number(readFileSync(lockPath, "utf8"));
  if (!Number.isInteger(previous) || previous <= 0) {
    unlinkSync(lockPath);
    return acquireLock();
  }
  try {
    process.kill(previous, 0);
    throw new Error("collector is already running");
  } catch (error) {
    if (error.code !== "ESRCH") throw error;
  }
  unlinkSync(lockPath);
  return acquireLock();
}
const lock = acquireLock();

function event(evidence, kind, sequence, payload) {
  return {
    id: `${evidence.turn_id}:${kind}`,
    occurred_at: evidence.source_at ?? evidence.observed_at,
    session_id: evidence.thread_id,
    run_id: evidence.turn_id,
    type: kind,
    source_epoch: evidence.thread_id,
    source_sequence: sequence,
    payload: { client_name: "codex", provider_family: "openai", surface: "cli", ...payload },
  };
}

function enqueue(evidence) {
  if (!evidence.turn_id || state.sent.includes(evidence.turn_id)) return;
  if (state.pending.some((item) => item.turn_id === evidence.turn_id)) return;
  const usage = evidence.usage?.last;
  const events = [event(evidence, "run_state_changed", 1, {
    status: evidence.status,
    requested_model: evidence.requested_model,
    response_model: evidence.observed_model,
    evidence: evidence.observed_model ? "observed" : "unknown",
  })];
  if (usage) {
    events.push(event(evidence, "usage_reported", 2, {
      usage: {
        input_tokens: usage.inputTokens ?? null,
        output_tokens: usage.outputTokens ?? null,
        cached_tokens: usage.cachedInputTokens ?? null,
      },
    }));
  }
  state.pending.push({ turn_id: evidence.turn_id, events });
  save(state);
}

async function post(path, body, idempotencyKey) {
  const response = await fetch(`${config.base_url.replace(/\/$/, "")}${path}`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${config.credential}`,
      "Content-Type": "application/json",
      ...(idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {}),
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(10000),
    redirect: "error",
  });
  if (!response.ok) throw new Error(`${path} HTTP ${response.status}`);
  return response.json();
}

async function flush() {
  while (state.pending.length) {
    const item = state.pending[0];
    const result = await post("/api/v1/events/batch", { events: item.events }, item.turn_id);
    if (!Array.isArray(result.results) || result.results.some((row) =>
      !["accepted", "duplicate"].includes(row.status))) {
      throw new Error("event batch was not fully accepted");
    }
    state.sent.push(item.turn_id);
    state.sent = state.sent.slice(-1000);
    state.pending.shift();
    save(state);
  }
}

function probe() {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [
      join(import.meta.dirname, "verify_codex_appserver.mjs"), evidencePath, config.model,
    ], { stdio: ["ignore", "ignore", "ignore"], windowsHide: true });
    child.on("error", reject);
    child.on("exit", (code) => {
      if (code !== 0) return reject(new Error(`model probe exited ${code}`));
      resolve(JSON.parse(readFileSync(evidencePath, "utf8")));
    });
  });
}

try {
  while (true) {
    try {
      await flush();
      await post("/api/v1/heartbeats", {});
      if (config.model_probe_consent && state.pending.length === 0
          && Date.now() >= (state.next_probe_at ?? 0)) {
        state.next_probe_at = Date.now() + config.interval_minutes * 60000;
        save(state);
        enqueue(await probe());
        await flush();
      }
    } catch (error) {
      process.stderr.write(`${new Date().toISOString()} ${error.message}\n`);
    }
    if (process.argv.includes("--once")) break;
    await new Promise((resolve) => setTimeout(resolve, 30000));
  }
} finally {
  closeSync(lock);
  unlinkSync(lockPath);
}
