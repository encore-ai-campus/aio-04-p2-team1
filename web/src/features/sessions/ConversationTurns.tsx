import { useState } from "react";
import { useApi } from "../../api/hooks";
import { fmtTime } from "../../components/common";
import { t } from "../../i18n";
import { Pager } from "../../components/Pager";
import { conversationsApi, type ConversationTurnPage, type ConversationTurnView } from "./api";

/** 본문은 텍스트 노드로만 렌더한다(HTML 해석 없음) — 수집된 대화에 섞인 마크업이 실행되지 않는다. */
function Bubble({ role, text }: { role: "user" | "assistant" | "commentary"; text: string }) {
  return (
    <div className={`conv-bubble conv-${role}`}>
      <span className="conv-role">{t(`conv.role.${role}`)}</span>
      <p className="conv-text">{text}</p>
    </div>
  );
}

export function ConversationThreadView({
  page,
  loading,
  error,
}: {
  page: ConversationTurnPage | null;
  loading?: boolean;
  error?: boolean;
}) {
  if (loading && !page) return <p className="empty" role="status">{t("common.loading")}</p>;
  if (error && !page) return <p className="empty" role="status">{t("conv.loadFail")}</p>;
  if (page?.restricted) return <p className="empty">{t("conv.restricted")}</p>;
  const items = page?.items ?? [];
  if (items.length === 0) return <p className="empty">{t("conv.empty")}</p>;
  return (
    <>
      {/* 갱신 실패 시 이전 데이터를 새 데이터처럼 보여주지 않는다 — SessionsPage와 같은 관례. */}
      {error && <p className="notice" role="status">{t("common.staleList")}</p>}
      <ol className="conv-thread" aria-label={t("conv.title")}>
        {items.map((turn) => (
          <li key={turn.id} className="conv-turn">
            <div className="conv-meta">
              #{turn.turn_no} · {fmtTime(turn.occurred_at || turn.updated_at)}
              {turn.status !== "complete" && (
                <span className="pill"> {t(`conv.status.${turn.status}`)}</span>
              )}
            </div>
            {turn.user_text && <Bubble role="user" text={turn.user_text} />}
            {turn.commentary_text && <Bubble role="commentary" text={turn.commentary_text} />}
            {turn.final_answer_text && <Bubble role="assistant" text={turn.final_answer_text} />}
          </li>
        ))}
      </ol>
    </>
  );
}

/** 세션 상세의 대화 내용 섹션 — 커서 페이지로 50턴씩 넘긴다. */
export function SessionConversation({ sessionId }: { sessionId: string }) {
  const [stack, setStack] = useState<string[]>([]);
  const cursor = stack[stack.length - 1];
  const res = useApi<ConversationTurnPage>(conversationsApi.session(sessionId, cursor), 30000);
  const next = res.data?.next_cursor ?? null;
  return (
    <>
      <div style={{ display: "flex", alignItems: "baseline", justifyContent: "space-between", gap: 8, margin: "16px 0 6px" }}>
        <h3 style={{ fontSize: 14, margin: 0 }}>{t("conv.title")}</h3>
        {(stack.length > 0 || next) && (
          <Pager
            canPrev={stack.length > 0}
            canNext={Boolean(next)}
            loading={res.loading}
            onPrev={() => setStack((s) => s.slice(0, -1))}
            onNext={() => next && setStack((s) => [...s, next])}
          />
        )}
      </div>
      <ConversationThreadView page={res.data} loading={res.loading} error={res.error} />
    </>
  );
}

export function RecentConversationsView({
  items,
  loading,
  error,
}: {
  items: ConversationTurnView[] | null;
  loading?: boolean;
  error?: boolean;
}) {
  let body;
  if (loading && !items) body = <p className="empty" role="status">{t("common.loading")}</p>;
  else if (error && !items) body = <p className="empty" role="status">{t("conv.loadFail")}</p>;
  else if (!items || items.length === 0) body = <p className="empty">{t("conv.recentEmpty")}</p>;
  else
    body = (
      <ul className="conv-recent">
        {items.map((turn) => (
          <li key={turn.id}>
            <div className="conv-meta">
              <strong>{turn.session_title || t("conv.untitled")}</strong>
              {turn.client_name && <> · {turn.client_name}</>} · {fmtTime(turn.occurred_at || turn.updated_at)}
            </div>
            {turn.user_text && <Bubble role="user" text={turn.user_text} />}
            {turn.final_answer_text && <Bubble role="assistant" text={turn.final_answer_text} />}
          </li>
        ))}
      </ul>
    );
  return (
    <section className="panel" aria-label={t("conv.recentTitle")}>
      <header className="panel-head">
        <h2>{t("conv.recentTitle")} <small>{t("conv.recentSub")}</small></h2>
        <a className="panel-link" href="#sessions">{t("conv.recentMore")}</a>
      </header>
      <div className="panel-body">
        {error && items ? <p className="notice" role="status">{t("common.staleList")}</p> : null}
        {body}
      </div>
    </section>
  );
}

/** 관제센터의 최근 대화 패널 — 60초마다 갱신. */
export function RecentConversations() {
  const res = useApi<ConversationTurnPage>(conversationsApi.recent(10), 60000);
  if (res.status === 401 || res.status === 403) return null;
  return <RecentConversationsView items={res.data?.items ?? null} loading={res.loading} error={res.error} />;
}
