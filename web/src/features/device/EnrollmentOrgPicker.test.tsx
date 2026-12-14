import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import EnrollmentOrgPicker, { CrossOrgWarning } from "./EnrollmentOrgPicker";

const orgs = [
  { id: "org-current", name: "Personal", role: "operator" },
  { id: "org-shared", name: "Shared", role: "operator" },
  { id: "org-viewer", name: "Viewer only", role: "viewer" },
];

describe("EnrollmentOrgPicker", () => {
  it("renders nothing for zero or one organization", () => {
    expect(
      renderToStaticMarkup(
        <EnrollmentOrgPicker organizations={[]} value="" onChange={() => undefined} />,
      ),
    ).toBe("");
    expect(
      renderToStaticMarkup(
        <EnrollmentOrgPicker organizations={[orgs[0]]} value="org-current" onChange={() => undefined} />,
      ),
    ).toBe("");
  });

  it("renders all active memberships for multi-org users with every target selectable", () => {
    // device verify가 멤버 개방이므로 viewer 조직도 선택 가능해야 한다(v2 정합).
    const html = renderToStaticMarkup(
      <EnrollmentOrgPicker organizations={orgs} value="org-current" onChange={() => undefined} />,
    );
    expect(html).toContain("<select");
    expect(html).toContain('value="org-current"');
    expect(html).toContain("Personal");
    expect(html).toContain("Shared");
    expect(html).toContain("Viewer only");
    expect(html).not.toContain("disabled");
  });
});

describe("CrossOrgWarning", () => {
  it("renders nothing without matches", () => {
    expect(renderToStaticMarkup(<CrossOrgWarning matches={[]} />)).toBe("");
  });

  it("names the matching organizations without exposing fingerprints", () => {
    const html = renderToStaticMarkup(
      <CrossOrgWarning
        matches={[
          { organization_id: "org-shared", organization_name: "Shared" },
          { organization_id: "org-other", organization_name: "Other Org" },
        ]}
      />,
    );
    expect(html).toContain('role="status"');
    expect(html).toContain("Shared");
    expect(html).toContain("Other Org");
    expect(html).not.toContain("fingerprint");
  });
});
