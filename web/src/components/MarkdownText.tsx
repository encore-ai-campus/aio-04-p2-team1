import type { ReactNode } from "react";

/** 인라인 마크다운(**굵게**, `코드`)을 안전한 React 노드로 변환한다. */
function renderInline(text: string): ReactNode[] {
  const parts: ReactNode[] = [];
  const pattern = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let last = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = pattern.exec(text)) !== null) {
    if (match.index > last) {
      parts.push(text.slice(last, match.index));
    }
    const token = match[0];
    if (token.startsWith("**") && token.endsWith("**")) {
      parts.push(<strong key={`b-${idx++}`}>{token.slice(2, -2)}</strong>);
    } else if (token.startsWith("`") && token.endsWith("`")) {
      parts.push(
        <code key={`c-${idx++}`} className="md-inline-code">
          {token.slice(1, -1)}
        </code>,
      );
    }
    last = pattern.lastIndex;
  }
  if (last < text.length) {
    parts.push(text.slice(last));
  }
  return parts;
}

/** 챗봇 응답용 경량 마크다운 렌더러 — 제목·목록·굵게·인라인 코드를 안전하게 렌더링한다. */
export function MarkdownText({ text }: { text: string }) {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let listItems: { ordered: boolean; items: string[] } | null = null;
  let key = 0;

  const flushList = () => {
    if (!listItems) return;
    const Tag = listItems.ordered ? "ol" : "ul";
    blocks.push(
      <Tag key={`list-${key++}`} className="md-list">
        {listItems.items.map((item, i) => (
          <li key={i}>{renderInline(item)}</li>
        ))}
      </Tag>,
    );
    listItems = null;
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) {
      flushList();
      continue;
    }

    const headingMatch = /^(#{1,3})\s+(.+)$/.exec(trimmed);
    if (headingMatch) {
      flushList();
      const level = headingMatch[1].length;
      const Tag = level === 1 ? "h3" : level === 2 ? "h4" : "h5";
      blocks.push(
        <Tag key={`h-${key++}`} className="md-heading">
          {renderInline(headingMatch[2])}
        </Tag>,
      );
      continue;
    }

    const ulMatch = /^[-*]\s+(.+)$/.exec(trimmed);
    if (ulMatch) {
      if (listItems && listItems.ordered) flushList();
      if (!listItems) listItems = { ordered: false, items: [] };
      listItems.items.push(ulMatch[1]);
      continue;
    }

    const olMatch = /^\d+\.\s+(.+)$/.exec(trimmed);
    if (olMatch) {
      if (listItems && !listItems.ordered) flushList();
      if (!listItems) listItems = { ordered: true, items: [] };
      listItems.items.push(olMatch[1]);
      continue;
    }

    flushList();
    // 줄바꿈 없이 긴 단일 문단이 내려오면 2문장 단위로 문단을 나눠 가독성을 높인다.
    const sentences = trimmed.length > 120 ? trimmed.match(/[^.!?]+[.!?]+(?:\s+|$)/g) : null;
    if (sentences && sentences.length >= 3) {
      for (let i = 0; i < sentences.length; i += 2) {
        const chunk = sentences.slice(i, i + 2).join("").trim();
        if (chunk) {
          blocks.push(
            <p key={`p-${key++}`} className="md-para">
              {renderInline(chunk)}
            </p>,
          );
        }
      }
    } else {
      blocks.push(
        <p key={`p-${key++}`} className="md-para">
          {renderInline(trimmed)}
        </p>,
      );
    }
  }
  flushList();

  return <div className="md-body">{blocks}</div>;
}
