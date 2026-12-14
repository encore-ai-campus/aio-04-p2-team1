import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import DeviceApprovalSection from "./DeviceApprovalSection";

const mocks = vi.hoisted(() => ({
  paths: [] as Array<string | null>,
  meLoading: false,
}));

vi.mock("../../api/hooks", () => ({
  useApi: vi.fn((path: string | null) => {
    mocks.paths.push(path);
    if (path === "/api/v1/me") {
      if (mocks.meLoading) return { data: null, loading: true, error: false };
      return {
        data: {
          current_org_id: "org-current",
          organizations: [
            { id: "org-current", name: "Personal", role: "operator" },
            { id: "org-shared", name: "Shared", role: "operator" },
          ],
        },
        loading: false,
        error: false,
      };
    }
    return {
      data: {
        user_code: "ABCD-2345",
        machine_name: "studio-mac",
        machine_os: "macOS 15",
        status: "pending",
        expires_at: "2026-01-01T00:15:00Z",
        requested_at: "2026-01-01T00:00:00Z",
        cross_org_matches: [
          { organization_id: "org-shared", organization_name: "Shared" },
        ],
      },
      loading: false,
      error: false,
    };
  }),
}));

afterEach(() => {
  mocks.paths.length = 0;
  mocks.meLoading = false;
  vi.unstubAllGlobals();
});

describe("DeviceApprovalSection organization selection", () => {
  it("uses the current organization as the explicit lookup target for multi-org operators", () => {
    vi.stubGlobal("location", { hash: "#infra?code=ABCD-2345" });
    const html = renderToStaticMarkup(<DeviceApprovalSection />);
    expect(mocks.paths[0]).toBe("/api/v1/me");
    expect(mocks.paths[1]).toBe(
      "/api/v1/collector/device/verify?code=ABCD-2345&organization_id=org-current",
    );
    expect(html).toContain('value="org-shared"');
    expect(html).toContain("Shared");
    expect(html).toContain("등록을 계속할 수 있지만 대상 조직을 확인하세요");
  });

  it("waits for the membership response before the first device lookup", () => {
    vi.stubGlobal("location", { hash: "#infra?code=ABCD-2345" });
    mocks.meLoading = true;
    renderToStaticMarkup(<DeviceApprovalSection />);
    expect(mocks.paths).toEqual(["/api/v1/me", null]);
  });
});
