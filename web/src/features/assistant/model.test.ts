import { describe, expect, it } from "vitest";
import {
  agentFor,
  decodeFrame,
  errorKey,
  parseInline,
  parseMarkdown,
  splitEvidence,
  takeSseFrames,
  typedLength,
} from "./model";

describe("takeSseFrames / decodeFrame", () => {
  it("splits complete frames and keeps the partial rest", () => {
    const { frames, rest } = takeSseFrames(
      'id: 3\nevent: progress\ndata: {"code":"tool_call","label":"대화를 검색하는 중"}\n\n: keep-alive\n\nid: 4\nevent: pro',
    );
    expect(frames).toHaveLength(1);
    expect(rest).toBe("id: 4\nevent: pro");
    expect(decodeFrame(frames[0])).toEqual({
      kind: "progress", label: "대화를 검색하는 중", code: "tool_call", cursor: "3",
    });
  });

  it("decodes done and error, ignores unknown or broken frames", () => {
    const done = decodeFrame({
      id: "9", event: "done",
      data: JSON.stringify({ status: "completed", answer: "끝", error_code: "" }),
    });
    expect(done).toEqual({ kind: "done", status: "completed", answer: "끝", errorCode: "", cursor: "9" });
    expect(decodeFrame({ id: "", event: "error", data: '{"code":"stream_timeout"}' })).toEqual({
      kind: "error", code: "stream_timeout",
    });
    expect(decodeFrame({ id: "", event: "x", data: "{}" })).toBeNull();
    expect(decodeFrame({ id: "", event: "done", data: "not json" })).toBeNull();
  });

  it("handles CRLF streams", () => {
    const { frames } = takeSseFrames('event: error\r\ndata: {"code":"x"}\r\n\r\n');
    expect(frames[0].event).toBe("error");
  });
});

describe("splitEvidence", () => {
  const answer = [
    "원인은 `sslmode` 누락입니다.",
    "",
    "근거: 세션 abc123 · 턴 1 · 2026-12-10T05:58:42Z",
    '- "접속 문자열에 sslmode=require가 빠져 있어서"',
    "근거: 세션 def456 · 턴 4 · 2026-12-09 · 소유자 비",
    "> 포트를 587로 바꿨다",
  ].join("\n");

  it("separates body and evidence cards with quotes", () => {
    const { body, evidence } = splitEvidence(answer);
    expect(body).toBe("원인은 `sslmode` 누락입니다.");
    expect(evidence).toEqual([
      { sessionId: "abc123", turn: "1", at: "2026-12-10T05:58:42Z", owner: "", quote: "접속 문자열에 sslmode=require가 빠져 있어서" },
      { sessionId: "def456", turn: "4", at: "2026-12-09", owner: "비", quote: "포트를 587로 바꿨다" },
    ]);
  });

  it("keeps the whole answer when there is no evidence line", () => {
    expect(splitEvidence("관련 대화를 찾지 못했습니다.")).toEqual({
      body: "관련 대화를 찾지 못했습니다.", evidence: [],
    });
  });
});

describe("parseMarkdown is data-only (no HTML interpretation)", () => {
  it("keeps tags as plain text", () => {
    const [block] = parseMarkdown('<script>alert(1)</script> **굵게** `x<y`');
    expect(block).toEqual({
      t: "p",
      inline: [
        { t: "text", v: "<script>alert(1)</script> " },
        { t: "bold", v: "굵게" },
        { t: "text", v: " " },
        { t: "code", v: "x<y" },
      ],
    });
    expect(JSON.stringify(parseMarkdown("[x](javascript:alert(1))"))).not.toContain('"t":"link"');
  });

  it("parses code fences, lists, headings, quotes and tables", () => {
    const blocks = parseMarkdown(
      ["## 제목", "", "- 하나", "- 둘", "", "1. 첫째", "2. 둘째", "", "```ts", "const a = 1;", "```", "", "> 인용", "", "| 항목 | 값 |", "|---|---|", "| a | **b** |"].join("\n"),
    );
    expect(blocks.map((b) => b.t)).toEqual(["h", "list", "list", "code", "quote", "table"]);
    expect(blocks[1]).toMatchObject({ t: "list", ordered: false });
    expect(blocks[2]).toMatchObject({ t: "list", ordered: true });
    expect(blocks[3]).toEqual({ t: "code", lang: "ts", text: "const a = 1;" });
    const table = blocks[5];
    expect(table.t === "table" && table.rows[0][1]).toEqual([{ t: "bold", v: "b" }]);
  });

  it("tolerates an unclosed code fence", () => {
    expect(parseMarkdown("```\nabc")).toEqual([{ t: "code", lang: "", text: "abc" }]);
  });

  it("parseInline leaves unmatched markers alone", () => {
    expect(parseInline("a ** b")).toEqual([{ t: "text", v: "a ** b" }]);
  });
});

describe("typedLength", () => {
  it("grows with time and never splits a surrogate pair", () => {
    expect(typedLength("가나다라", 0)).toBe(0);
    expect(typedLength("가나다라", 50)).toBe(3);
    expect(typedLength("가나다라", 5000)).toBe(4);
    const text = "a😀b";
    for (let ms = 0; ms < 200; ms += 10) {
      const n = typedLength(text, ms, 20);
      expect(text.slice(0, n)).not.toMatch(/[\ud800-\udbff]$/);
    }
  });
});

describe("errorKey / agentFor", () => {
  it("maps codes to message keys with a generic fallback", () => {
    expect(errorKey("provider_error")).toBe("assistant.err.provider");
    expect(errorKey("stream_timeout")).toBe("assistant.err.timeout");
    expect(errorKey("???")).toBe("assistant.err.generic");
    expect(errorKey("")).toBe("assistant.err.generic");
  });

  it("selects the agent id by scope", () => {
    const agents = { own: { id: "o", name: "a" }, admin: null, can_prepare: false, personal_available: true };
    expect(agentFor(agents, "own")).toBe("o");
    expect(agentFor(agents, "admin")).toBe("");
  });
});
