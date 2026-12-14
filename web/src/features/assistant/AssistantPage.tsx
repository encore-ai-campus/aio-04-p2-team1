import { useEffect, useRef, useState } from "react";
import { ApiError, apiPost, newIdempotencyKey } from "../../api/client";
import { useApi } from "../../api/hooks";
import { t } from "../../i18n";
import {
  agentFor,
  errorKey,
  parseMarkdown,
  splitEvidence,
  typedLength,
  type Block,
  type ConversationAgents,
  type Inline,
  type Scope,
} from "./model";
import { useRunStream } from "./useRunStream";

const AGENTS_URL = "/api/v1/runtime/conversation-agents";

interface Turn {
  id: number;
  question: string;
  runId: string;
}

function InlineView({ items }: { items: Inline[] }) {
  return (
    <>
      {items.map((it, i) =>
        it.t === "bold" ? <strong key={i}>{it.v}</strong> : it.t === "code" ? <code key={i}>{it.v}</code> : <span key={i}>{it.v}</span>,
      )}
    </>
  );
}

function BlockView({ block }: { block: Block }) {
  switch (block.t) {
    case "h":
      return <p className="as-h"><InlineView items={block.inline} /></p>;
    case "code":
      return <pre className="as-code"><code>{block.text}</code></pre>;
    case "list": {
      const Tag = block.ordered ? "ol" : "ul";
      return <Tag>{block.items.map((it, i) => <li key={i}><InlineView items={it} /></li>)}</Tag>;
    }
    case "quote":
      return <blockquote><InlineView items={block.inline} /></blockquote>;
    case "table":
      return (
        <div className="as-table">
          <table>
            <thead><tr>{block.head.map((c, i) => <th key={i}><InlineView items={c} /></th>)}</tr></thead>
            <tbody>
              {block.rows.map((r, i) => <tr key={i}>{r.map((c, j) => <td key={j}><InlineView items={c} /></td>)}</tr>)}
            </tbody>
          </table>
        </div>
      );
    default:
      return <p><InlineView items={block.inline} /></p>;
  }
}

function Answer({ text, animate }: { text: string; animate: boolean }) {
  const { body, evidence } = splitEvidence(text);
  const reduced = typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  const [shown, setShown] = useState(animate && !reduced ? 0 : body.length);
  const start = useRef(performance.now());

  useEffect(() => {
    if (shown >= body.length) return;
    const id = window.setInterval(() => {
      const n = typedLength(body, performance.now() - start.current);
      setShown(n);
      if (n >= body.length) window.clearInterval(id);
    }, 40);
    return () => window.clearInterval(id);
  }, [body, shown]);

  const typing = shown < body.length;
  return (
    <div className="as-answer" onClick={() => typing && setShown(body.length)}>
      {parseMarkdown(typing ? body.slice(0, shown) : body).map((b, i) => <BlockView key={i} block={b} />)}
      {!typing && evidence.length > 0 && (
        <div className="as-evidence">
          <p className="as-evidence-title">{t("assistant.evidence")}</p>
          {evidence.map((e, i) => (
            <div className="as-ev" key={i}>
              <code>{e.sessionId}</code> · {t("assistant.turn", { n: e.turn })}
              {e.at ? ` · ${e.at}` : ""}{e.owner ? ` · ${e.owner}` : ""}
              {e.quote && <q>{e.quote}</q>}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function TurnView({ turn, latest }: { turn: Turn; latest: boolean }) {
  const stream = useRunStream(turn.runId);
  const failed = stream.error || (stream.done && stream.done.status !== "completed" ? stream.done.errorCode || "generic" : "");
  return (
    <div className="as-turn">
      <div className="as-q">{turn.question}</div>
      {!stream.done && !stream.error && (
        <p className="as-progress" role="status" aria-live="polite">
          <span className="as-spin" aria-hidden="true" />{stream.label || t("assistant.queued")}
        </p>
      )}
      {failed ? (
        <p className="notice" role="alert">{t(errorKey(failed))}</p>
      ) : stream.done ? (
        <Answer text={stream.done.answer || t("assistant.empty")} animate={latest} />
      ) : null}
    </div>
  );
}

export default function AssistantPage() {
  const agents = useApi<ConversationAgents>(AGENTS_URL, false);
  const [prepared, setPrepared] = useState<ConversationAgents | null>(null);
  const [scope, setScope] = useState<Scope>("own");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [sessionId, setSessionId] = useState("");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const endRef = useRef<HTMLDivElement>(null);

  const info = prepared ?? agents.data;
  const agentId = info ? agentFor(info, scope) : "";

  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: "end" });
  }, [turns]);

  if (agents.status === 401 || agents.status === 403) {
    return (
      <div className="page-head">
        <h1>{t("assistant.titlePre")}<em>{t("assistant.titleEm")}</em></h1>
        <p className="notice" role="status">
          {t("assistant.loginPre")}<a href="/api/v1/auth/oidc/login">{t("common.login")}</a>{t("assistant.loginPost")}
        </p>
      </div>
    );
  }

  const prepare = async () => {
    setBusy(true);
    setError("");
    try {
      await apiPost(`${AGENTS_URL}/ensure`, {}, { idempotencyKey: newIdempotencyKey() });
      const res = await fetch(AGENTS_URL, { credentials: "same-origin" });
      setPrepared((await res.json()) as ConversationAgents);
    } catch (e) {
      setError(e instanceof ApiError && e.status === 409 ? "assistant.err.conflict" : "assistant.err.generic");
    } finally {
      setBusy(false);
    }
  };

  const send = async () => {
    const task = text.trim();
    if (!task || !agentId || busy) return;
    setBusy(true);
    setError("");
    try {
      const res = await apiPost<{ run_id: string; session_id: string }>(
        "/api/v1/runtime/runs",
        { agent_id: agentId, task, ...(sessionId ? { session_id: sessionId } : {}) },
        { idempotencyKey: newIdempotencyKey() },
      );
      setSessionId(res.session_id || sessionId);
      setTurns((prev) => [...prev, { id: prev.length + 1, question: task, runId: res.run_id }]);
      setText("");
    } catch (e) {
      setError(e instanceof ApiError && e.status === 403 ? "assistant.err.forbidden" : "assistant.err.generic");
    } finally {
      setBusy(false);
    }
  };

  const reset = () => {
    setTurns([]);
    setSessionId("");
    setError("");
  };

  return (
    <>
      <div className="page-head">
        <h1>{t("assistant.titlePre")}<em>{t("assistant.titleEm")}</em></h1>
        <p>{t("assistant.desc")}</p>
      </div>
      <section className="panel as-panel">
        <header className="panel-head">
          <h2>{t("assistant.chat")}</h2>
          <div className="as-tools">
            {info?.admin && (
              <select
                aria-label={t("assistant.scope")}
                value={scope}
                onChange={(e) => { setScope(e.target.value as Scope); reset(); }}
              >
                <option value="own">{t("assistant.scopeOwn")}</option>
                <option value="admin">{t("assistant.scopeAdmin")}</option>
              </select>
            )}
            <button className="panel-link" onClick={reset} disabled={!turns.length}>{t("assistant.new")}</button>
          </div>
        </header>
        {agents.loading && !info ? (
          <p className="empty" role="status">{t("common.loading")}</p>
        ) : info && !agentId ? (
          <div className="as-setup">
            {info.personal_available === false ? (
              <p className="empty">{t("assistant.noPersonal")}</p>
            ) : info.can_prepare ? (
              <>
                <p className="empty">{t("assistant.notReadyOp")}</p>
                <button className="btn" onClick={prepare} disabled={busy}>{t("assistant.prepare")}</button>
              </>
            ) : (
              <p className="empty">{t("assistant.notReady")}</p>
            )}
          </div>
        ) : !info ? (
          <p className="empty" role="status">{t("assistant.err.generic")}</p>
        ) : (
          <>
            <div className="as-log">
              {turns.length === 0 && <p className="empty">{t("assistant.hint")}</p>}
              {turns.map((turn, i) => <TurnView key={turn.id} turn={turn} latest={i === turns.length - 1} />)}
              <div ref={endRef} />
            </div>
            {error && <p className="notice" role="alert">{t(error)}</p>}
            <form
              className="as-form"
              onSubmit={(e) => { e.preventDefault(); void send(); }}
            >
              <textarea
                aria-label={t("assistant.input")}
                placeholder={t("assistant.placeholder")}
                value={text}
                rows={2}
                maxLength={4000}
                onChange={(e) => setText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    void send();
                  }
                }}
              />
              <button
                className="chatbot-send"
                type="submit"
                aria-label={t("assistant.send")}
                disabled={busy || !text.trim()}
              >
                <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" aria-hidden="true">
                  <path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z" />
                </svg>
              </button>
            </form>
          </>
        )}
        {agents.error && !info && <p className="notice" role="alert">{t("assistant.err.generic")}</p>}
      </section>
    </>
  );
}
