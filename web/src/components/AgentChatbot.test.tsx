import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { t } from "../i18n";
import { errorKey } from "../features/assistant/model";
import AgentChatbot from "./AgentChatbot";

const mockUseApi = vi.fn();

vi.mock("../api/hooks", () => ({
  useApi: (...args: unknown[]) => mockUseApi(...args),
}));

vi.mock("../features/assistant/useRunStream", () => ({
  useRunStream: () => ({ label: "", done: null, error: "" }),
}));

describe("AgentChatbot", () => {
  beforeEach(() => {
    mockUseApi.mockReset();
  });

  it("renders floating trigger button in initial closed state", () => {
    mockUseApi.mockReturnValue({
      data: { user: { display_name: "Alice", role: "viewer" } },
      loading: false,
      error: null,
    });

    const html = renderToStaticMarkup(<AgentChatbot />);
    expect(html).toContain("chatbot-trigger");
    expect(html).toContain('aria-expanded="false"');
    expect(html).toContain('id="chatbot-popover"');
    expect(html).toContain('hidden=""');
  });

  it("requests /api/v1/me without auto-polling", () => {
    mockUseApi.mockReturnValue({
      data: { user: { display_name: "Admin", role: "operator" } },
      loading: false,
      error: null,
    });

    renderToStaticMarkup(<AgentChatbot />);
    expect(mockUseApi).toHaveBeenCalledWith("/api/v1/me", false);
  });

  it("provides distinct welcome messages for operator and viewer roles", () => {
    const adminMsg = t("chatbot.welcomeAdmin", { name: "Admin" });
    const viewerMsg = t("chatbot.welcome", { name: "Alice" });
    expect(adminMsg).toContain("Admin");
    expect(viewerMsg).toContain("Alice");
    expect(adminMsg).not.toBe(viewerMsg);
  });

  it("provides quick prompt labels and maps error codes cleanly", () => {
    expect(t("chatbot.quickCost").length).toBeGreaterThan(0);
    expect(t("chatbot.quickErrors").length).toBeGreaterThan(0);
    expect(errorKey("generic")).toBe("assistant.err.generic");
  });
});
