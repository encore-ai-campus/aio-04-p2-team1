import { useState, useRef, useEffect, type FormEvent } from "react";
import { t } from "../i18n";
import { useApi } from "../api/hooks";
import { apiPost, ApiError, newIdempotencyKey } from "../api/client";
import { errorKey, splitEvidence } from "../features/assistant/model";
import { useRunStream } from "../features/assistant/useRunStream";
import { LogoMark } from "./icons";
import { MarkdownText } from "./MarkdownText";
import { AnswerSkillCards, skillCardsIntro } from "../features/assistant/AnswerSkillCards";

interface ChatMessage {
  id: string;
  sender: "assistant" | "user";
  text: string;
  isError?: boolean;
  /** 서버가 받은 run — 있으면 이 run의 진행 안내·답변을 스트림으로 보여 준다. */
  runId?: string;
}

const SHORT_CARD_ANSWER_LIMITS = { lines: 2, characters: 160 } as const;
// Exact server notices only; these strings are displayed only when present in the answer.
const SERVER_NOTICES = [
  "검색은 키워드 일치이며 의미 검색은 아닙니다.",
  "함께 조회한 다른 결과도 아래 카드에 있습니다.",
  "함께 물으신 다른 내용은 따로 다시 질문해 주세요.",
  "설치 상태를 지금 확인할 수 없습니다. 잠시 후 다시 조회해 주세요.",
  "요청한 설치 요청을 본인 요청에서 찾지 못했습니다.",
  "동의한 개인 설치 요청이 없습니다.",
  "확인된 검색과 비교 결과만 표시합니다. 다른 요청은 별도로 확인해 주세요.",
  "검토할 Skill 후보 목록입니다. 설치 가능 여부가 확인된 목록은 아닙니다.",
  "설치할 수 있다고 확인된 목록이 아닙니다.",
  "스킬레이더 조회는 아직 이 챗봇에 연결되지 않았습니다.",
  "이 챗봇은 AI 에이전트 사용 기록과 스킬레이더 조회용이라 일반 질문에는 답하지 않습니다.",
  "챗봇은 조회만 합니다.",
  "내부 설정은 공개할 수 없습니다.",
  "조직 전체와 다른 사용자의 기록은 관리자(operator)만 조회할 수 있습니다.",
] as const;

function isShortCardAnswer(body: string): boolean {
  const lines = body.split(/\r?\n/).filter(line => line.trim());
  return lines.length <= SHORT_CARD_ANSWER_LIMITS.lines
    && body.length <= SHORT_CARD_ANSWER_LIMITS.characters
    && !lines.some(line => /^\s*(?:[-*]\s+|\d+[.)]\s+)/.test(line));
}

/** 한 번의 답변 — GET /runtime/runs/{id}/stream으로 진행 안내를 보이고 완료되면 답변을 표시한다. */
export function Reply({ runId, onSettled }: { runId: string; onSettled: () => void }) {
  const stream = useRunStream(runId);
  const failed =
    stream.error ||
    (stream.done && stream.done.status !== "completed" ? stream.done.errorCode || "generic" : "");
  const finished = Boolean(stream.done || stream.error);
  useEffect(() => {
    if (finished) onSettled();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [finished]);

  if (failed) {
    return <p className="chatbot-bubble-text">{t(errorKey(failed))}</p>;
  }
  if (!stream.done) {
    return (
      <p className="chatbot-bubble-text as-progress" role="status" aria-live="polite">
        <span className="as-spin" aria-hidden="true" />
        {stream.label || t("assistant.queued")}…
      </p>
    );
  }
  const { body, evidence } = splitEvidence(stream.done.answer || t("assistant.empty"));
  const bundle = stream.done.skillCards;
  const cardAnswer =
    !!bundle && bundle.run_id === runId && bundle.status === "attached" && bundle.cards.length > 0;
  const evidenceMatch = body.match(/\n((?:#{1,3}\s*|\*\*)?근거(?:\*\*)?\s*\n[\s\S]*)$/);
  const mainBody = evidenceMatch ? body.slice(0, evidenceMatch.index).trimEnd() : body;
  const evidenceBlock = evidenceMatch ? evidenceMatch[1].trim() : "";
  const showBody = !cardAnswer || isShortCardAnswer(mainBody);
  // Older servers lack structured lines; keep their historical fixed-notice fallback.
  const notices = !showBody
    ? bundle?.answer_notices?.filter(notice =>
        mainBody.split(/\r?\n/).some(line => line.trim() === notice))
      ?? SERVER_NOTICES.filter(notice => mainBody.includes(notice))
    : [];

  return (
    <>
      <div className="chatbot-bubble-text">
        {showBody ? <MarkdownText text={mainBody} /> : <><p>{skillCardsIntro(bundle!)}</p>{notices.map((notice, i) => <MarkdownText key={`${i}:${notice}`} text={notice} />)}</>}
      </div>
      <AnswerSkillCards runId={runId} bundle={stream.done.skillCards} />
      {showBody && evidenceBlock && (
        <details className="chatbot-evidence-details">
          <summary style={{ cursor: "pointer", fontSize: 12, opacity: 0.85 }}>
            {t("assistant.evidence")}
          </summary>
          <div className="chatbot-evidence" aria-label={t("assistant.evidence")}>
            <MarkdownText text={evidenceBlock} />
          </div>
        </details>
      )}
      {showBody && evidence.length > 0 && (
        <ul className="chatbot-evidence" aria-label={t("assistant.evidence")}>
          {evidence.map((e, i) => (
            <li key={i}>
              <code>{e.sessionId}</code> · {t("assistant.turn", { n: e.turn })}
              {e.owner ? ` · ${e.owner}` : ""}
              {e.quote ? <q>{e.quote}</q> : null}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

const QUICK_PROMPTS = ["chatbot.quickCost", "chatbot.quickErrors"] as const;

// 새로고침해도 대화가 남도록 탭 저장소에 둔다(탭을 닫으면 사라짐, 계정이 바뀌면 비움).
const CHAT_STORE = "agentcenter.chat";
function loadChat(): { accountKey: string; sessionId: string; messages: ChatMessage[] } | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(CHAT_STORE) ?? "null");
    return saved && Array.isArray(saved.messages) && saved.messages.length ? saved : null;
  } catch {
    return null;
  }
}

export default function AgentChatbot() {
  const [open, setOpen] = useState(false);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const account = useApi<{
    user?: { display_name?: string; email?: string; role?: string };
    current_org_id?: string;
    organizations?: { id: string; role: string }[];
  }>("/api/v1/me", false);
  const userName =
    account.data?.user?.display_name ||
    account.data?.user?.email ||
    t("chatbot.defaultUser");
  // App.tsx와 같은 판정 — 조직 멤버십 operator 또는 전역 admin.
  const orgRole = account.data?.organizations?.find(
    (o) => o.id === account.data?.current_org_id,
  )?.role;
  const isAdmin = orgRole === "operator" || account.data?.user?.role === "admin";
  const welcomeText = isAdmin
    ? t("chatbot.welcomeAdmin", { name: userName })
    : t("chatbot.welcome", { name: userName });

  const [saved] = useState(loadChat);
  const [messages, setMessages] = useState<ChatMessage[]>(
    () => saved?.messages ?? [{ id: "welcome", sender: "assistant", text: welcomeText }],
  );

  // 같은 대화로 이어 묻기 위한 서버 세션. 새 대화를 시작하면 비운다.
  const [sessionId, setSessionId] = useState(saved?.sessionId ?? "");

  const accountKey = account.data?.user
    ? `${account.data.user.email ?? account.data.user.display_name ?? ""}:${account.data.current_org_id ?? ""}:${orgRole ?? ""}`
    : "";
  const prevAccountKeyRef = useRef(saved?.accountKey ?? accountKey);

  useEffect(() => {
    const prev = prevAccountKeyRef.current;
    if (accountKey) prevAccountKeyRef.current = accountKey;
    if (prev && accountKey && prev !== accountKey) {
      setSessionId("");
      setInput("");
      setSending(false);
      setMessages([{ id: "welcome", sender: "assistant", text: welcomeText }]);
      return;
    }
    setMessages((prevMsgs) =>
      prevMsgs.map((m) => (m.id === "welcome" ? { ...m, text: welcomeText } : m)),
    );
  }, [accountKey, welcomeText]);

  useEffect(() => {
    if (!accountKey) return;
    try {
      sessionStorage.setItem(CHAT_STORE, JSON.stringify({ accountKey, sessionId, messages }));
    } catch {
      /* 저장할 수 없으면 새로고침 때 비워질 뿐이다 */
    }
  }, [accountKey, sessionId, messages]);

  const listRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (open && listRef.current) {
      listRef.current.scrollTop = listRef.current.scrollHeight;
    }
  }, [open, messages.length]);

  async function sendMessage(rawText: string) {
    const text = rawText.trim();
    if (!text || sending) return;

    const userMsg: ChatMessage = {
      id: `user-${Date.now()}`,
      sender: "user",
      text,
    };
    setMessages((prev) => [...prev, userMsg]);
    setInput("");
    setSending(true);

    try {
      // agent_id "auto" — 서버가 호출자 권한 안에서 담당 에이전트를 고른다(SV08-3).
      const res = await apiPost<{ run_id: string; session_id: string }>(
        "/api/v1/runtime/runs",
        { agent_id: "auto", task: text, ...(sessionId ? { session_id: sessionId } : {}) },
        { idempotencyKey: newIdempotencyKey() },
      );
      setSessionId(res.session_id || sessionId);
      setMessages((prev) => [
        ...prev,
        { id: `bot-${res.run_id}`, sender: "assistant", text: "", runId: res.run_id },
      ]);
      return; // sending은 답변이 끝나면(Reply.onSettled) 해제한다.
    } catch (err) {
      const known = err instanceof ApiError ? err : null;
      const key =
        known?.code === "no_routable_agent"
          ? "chatbot.noAgent"
          : known?.status === 401
            ? "assistant.err.auth"
            : known && (known.status === 403 || known.status === 404)
              ? "chatbot.forbidden"
              : "chatbot.error";
      setMessages((prev) => [
        ...prev,
        {
          id: `err-${Date.now()}`,
          sender: "assistant",
          // 원인을 알 수 있도록 상태 코드·서버 오류 코드를 덧붙인다(권한/CSRF/설정 구분).
          text: known
            ? `${t(key)} (${known.status}${known.code ? ` ${known.code}` : ""})`
            : t(key),
          isError: true,
        },
      ]);
      setSending(false);
    }
  }

  function startNewChat() {
    setSessionId("");
    setSending(false);
    setMessages([{ id: "welcome", sender: "assistant", text: welcomeText }]);
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    void sendMessage(input);
  }

  return (
    <div className="chatbot-dock">
      <section
        id="chatbot-popover"
        className="chatbot-popover"
        aria-label={t("chatbot.aria")}
        hidden={!open}
        style={{ display: open ? undefined : "none" }}
      >
          <header className="chatbot-header">
            <div className="chatbot-header-info">
              <div className="chatbot-avatar" aria-hidden="true">
                <LogoMark />
              </div>
              <div className="chatbot-header-text">
                <span className="chatbot-title">{t("chatbot.title")}</span>
              </div>
              <button
                type="button"
                className="chatbot-close"
                style={{ marginLeft: 8 }}
                aria-label={t("chatbot.new")}
                title={t("chatbot.new")}
                onClick={startNewChat}
                disabled={sending}
              >
                ↺
              </button>
            </div>
            <button
              type="button"
              className="chatbot-close"
              aria-label={t("chatbot.close")}
              onClick={() => setOpen(false)}
            >
              ×
            </button>
          </header>

          <div className="chatbot-messages" ref={listRef}>
            {messages.map((msg) => (
              <div
                key={msg.id}
                className={`chatbot-bubble ${
                  msg.sender === "user"
                    ? "chatbot-bubble-user"
                    : msg.isError
                      ? "chatbot-bubble-error"
                      : "chatbot-bubble-assistant"
                }`}
              >
                {msg.sender === "assistant" && (
                  <span className="chatbot-bubble-sender">AgentCenter</span>
                )}
                {msg.runId ? (
                  <Reply runId={msg.runId} onSettled={() => setSending(false)} />
                ) : (
                  <p className="chatbot-bubble-text">{msg.text}</p>
                )}
              </div>
            ))}

            <div className="chatbot-quick-list">
              {QUICK_PROMPTS.map((key) => {
                const label = t(key);
                return (
                  <button
                    key={key}
                    type="button"
                    className="chatbot-quick-chip"
                    disabled={sending}
                    onClick={() => void sendMessage(label)}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
          </div>

          <form className="chatbot-footer" onSubmit={handleSubmit}>
            <textarea
              rows={1}
              className="chatbot-input"
              placeholder={t("chatbot.placeholder")}
              aria-label={t("chatbot.inputAria")}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void sendMessage(input);
                }
              }}
              style={{ resize: "none", overflowY: "auto", maxHeight: 120 }}
            />
            <button
              type="submit"
              className="chatbot-send"
              aria-label={t("chatbot.send")}
              disabled={sending || !input.trim()}
            >
              <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" aria-hidden="true">
                <path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z" />
              </svg>
            </button>
          </form>
        </section>

      <button
        type="button"
        className="chatbot-trigger"
        aria-label={open ? t("chatbot.close") : t("chatbot.open")}
        aria-expanded={open}
        aria-controls="chatbot-popover"
        onClick={() => setOpen((v) => !v)}
      >
        <LogoMark />
        <span>{t("chatbot.trigger")}</span>
      </button>
    </div>
  );
}
