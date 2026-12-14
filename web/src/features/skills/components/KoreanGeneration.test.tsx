import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { generationNeeded, generationPending, KoreanGeneration, ConsentHostLine } from "./KoreanGeneration";
import { KoreanContent } from "./KoreanContent";
import { apiPost } from "../../../api/client";
vi.mock("../../../api/hooks", () => ({ useApi: () => ({error:false, data:{current_org_id:"org", organizations:[{id:"org", role:"viewer"}]}}) }));
vi.mock("../../../api/client", async original => ({...await original<typeof import("../../../api/client")>(), apiPost:vi.fn()}));
it("keeps collector reads and active requests pending without an empty usage claim", () => {
  for (const status of ["reading","queued","running"]) {
    expect(generationPending({request:{status}})).toBe(true);
    expect(generationNeeded({request:{status}})).toBe(false);
    const html = renderToStaticMarkup(<KoreanContent content={{content_state:status, summary_ko:["summary"]}} loading={false} error={false} />);
    expect(html).toContain("summary");
    expect(html).not.toContain("저장된 사용 안내가 아직 없습니다");
  }
});
it("offers explicit retry for failure and stale content only", () => {
  expect(generationNeeded({content_state:"failed"})).toBe(true);
  expect(generationNeeded({content_state:"stale",description_ko:"old",usage_ko:"old"})).toBe(true);
  expect(generationNeeded({description_ko:"description",usage_ko:"usage"})).toBe(false);
  expect(generationNeeded(null)).toBe(false);
});
it("hides generation from viewers and sends no POST on render", () => {
  const html = renderToStaticMarkup(<KoreanGeneration repo="org/repo" content={{content_state:"missing"}} onRefresh={() => {}} />);
  expect(html).not.toContain("한국어 설명·사용법 생성");
  expect(apiPost).not.toHaveBeenCalled();
});

it("shows the destination host in the consent dialog and the unavailable note only when missing", () => {
  const withHost = renderToStaticMarkup(<ConsentHostLine host="api.openai.com" />);
  expect(withHost).toContain("api.openai.com");
  expect(withHost).toContain("전송 모델 호스트");
  expect(withHost).not.toContain("제공되지 않아");
  for (const missing of [null, undefined, ""]) {
    const html = renderToStaticMarkup(<ConsentHostLine host={missing} />);
    expect(html).toContain("제공되지 않아");
    expect(html).not.toContain("전송 모델 호스트");
  }
});
