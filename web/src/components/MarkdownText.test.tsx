import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { MarkdownText } from "./MarkdownText";

describe("MarkdownText", () => {
  it("renders bold, inline code, headings, and lists safely", () => {
    const md = [
      "### 요약",
      "오늘 예상 비용은 **$60.98**이며 `monitoring_org` 경로를 사용했습니다.",
      "",
      "- 항목 1",
      "- 항목 2",
    ].join("\n");

    const html = renderToStaticMarkup(<MarkdownText text={md} />);
    expect(html).toContain('<h5 class="md-heading">요약</h5>');
    expect(html).toContain("<strong>$60.98</strong>");
    expect(html).toContain('<code class="md-inline-code">monitoring_org</code>');
    expect(html).toContain('<ul class="md-list"><li>항목 1</li><li>항목 2</li></ul>');
  });

  it("escapes raw HTML tags instead of executing them", () => {
    const html = renderToStaticMarkup(<MarkdownText text="<script>alert(1)</script>" />);
    expect(html).not.toContain("<script>");
    expect(html).toContain("&lt;script&gt;");
  });
});
