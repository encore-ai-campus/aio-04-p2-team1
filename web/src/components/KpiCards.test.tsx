import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import KpiCards from "./KpiCards";

describe("KpiCards", () => {
  it("renders five full-width dashboard cards without success rate", () => {
    const html = renderToStaticMarkup(<KpiCards agentCount="2" sessionCount="3" />);

    expect(html.match(/class="kpi-card/g) ?? []).toHaveLength(5);
    expect(html).not.toContain("성공률");
    expect(html).toContain("kpi-grid-5");
  });
});
