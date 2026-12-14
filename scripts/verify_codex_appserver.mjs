import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import { readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const outputPath = process.argv[2];
const requestedModel = process.argv[3] || "gpt-6.2-sol";
if (!outputPath) {
  throw new Error("usage: node verify_codex_appserver.mjs OUTPUT_JSON [MODEL]");
}

const command = process.platform === "win32" ? process.execPath : "codex";
const commandArgs = process.platform === "win32"
  ? [join(process.env.APPDATA, "npm", "node_modules", "@openai", "codex", "bin", "codex.js"), "app-server"]
  : ["app-server"];
const processHandle = spawn(command, commandArgs, {
  stdio: ["pipe", "pipe", "pipe"],
  windowsHide: true,
});
const lines = createInterface({ input: processHandle.stdout });
processHandle.stderr.on("data", (chunk) => process.stderr.write(chunk));
const evidence = {
  requested_model: requestedModel,
  observed_model: null,
  thread_id: null,
  turn_id: null,
  status: null,
  usage: null,
  source_at: null,
  observed_at: null,
  source: "Codex App Server",
};
let done = false;
const timeout = setTimeout(() => finish(new Error("App Server timeout")), 120000);

function send(method, id, params) {
  processHandle.stdin.write(`${JSON.stringify({ method, id, params })}\n`);
}

function finish(error) {
  if (done) return;
  done = true;
  clearTimeout(timeout);
  lines.close();
  processHandle.kill();
  if (error) {
    process.stderr.write(`${error.message}\n`);
    process.exitCode = 1;
    return;
  }
  if (process.platform === "win32" && evidence.thread_id) {
    const now = new Date();
    const day = join(process.env.USERPROFILE, ".codex", "sessions",
      String(now.getFullYear()), String(now.getMonth() + 1).padStart(2, "0"),
      String(now.getDate()).padStart(2, "0"));
    try {
      const rollout = readdirSync(day).find((name) => name.includes(evidence.thread_id));
      if (rollout) {
        for (const line of readFileSync(join(day, rollout), "utf8").split("\n")) {
          try {
            const entry = JSON.parse(line);
            if (entry.type === "turn_context" && entry.payload?.model && !evidence.observed_model) {
              evidence.observed_model = entry.payload.model;
            }
            if (entry.type === "event_msg" && entry.payload?.type === "task_complete") {
              evidence.source_at = entry.timestamp;
            }
          } catch { /* ignore a partial final line */ }
        }
      }
    } catch { /* keep model unknown when rollout is unavailable */ }
  }
  evidence.observed_at = new Date().toISOString();
  writeFileSync(outputPath, `${JSON.stringify(evidence, null, 2)}\n`);
  process.stdout.write(`${JSON.stringify(evidence)}\n`);
}

lines.on("line", (line) => {
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    return;
  }
  if (message.error) return finish(new Error(`App Server ${message.error.message}`));
  if (message.id === 0 && message.result) {
    send("initialized", undefined, {});
    send("thread/start", 1, { model: requestedModel });
  }
  if (message.id === 1 && message.result?.thread?.id) {
    evidence.thread_id = message.result.thread.id;
    send("turn/start", 2, {
      threadId: evidence.thread_id,
      input: [{ type: "text", text: "AgentCenter demo health check. Reply with OK." }],
    });
  }
  if (message.id === 2 && message.result?.turn?.id) {
    evidence.turn_id = message.result.turn.id;
  }
  if (message.method === "model/rerouted") {
    evidence.observed_model = message.params?.toModel ?? message.params?.to ?? null;
  }
  if (message.method === "thread/tokenUsage/updated") {
    evidence.usage = message.params?.tokenUsage ?? message.params ?? null;
  }
  if (message.method === "turn/completed") {
    evidence.turn_id = message.params?.turn?.id ?? evidence.turn_id;
    evidence.status = message.params?.turn?.status ?? null;
    finish();
  }
});

processHandle.on("error", finish);
processHandle.on("exit", (code) => {
  if (!done) finish(new Error(`App Server exited ${code}`));
});
send("initialize", 0, { clientInfo: { name: "agentcenter_verify", title: "Agent Center Verify", version: "0.1.0" } });
