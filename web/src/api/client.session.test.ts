import { afterEach, describe, expect, it, vi } from "vitest";
import { apiGet, apiPost, ApiError } from "./client";
import { skillsApi } from "../features/skills/api";
import { radarApi } from "../features/radar/api";

afterEach(() => vi.unstubAllGlobals());

describe("deployed same-origin session integration", () => {
  it("uses deployed API paths and the existing login cookie without a browser API key", async () => {
    const fetcher = vi.fn().mockImplementation(async () => new Response(JSON.stringify({ items: [] }), {
      status: 200, headers: { "Content-Type": "application/json" },
    }));
    vi.stubGlobal("fetch", fetcher);
    const paths = [skillsApi.list(), skillsApi.history(), radarApi.status(), radarApi.skillTargets(),
      radarApi.koreanContent("org/skill"), radarApi.repo("org/skill", "ko")];
    for (const path of paths) {
      await apiGet(path);
      const [url, options] = fetcher.mock.calls.at(-1)!;
      expect(url).toMatch(/^\/api\/v1\//);
      expect(options.credentials).toBe("same-origin");
      expect(new Headers(options.headers).has("Authorization")).toBe(false);
      expect(new Headers(options.headers).has("X-API-Key")).toBe(false);
    }
  });

  it("sends an explicit operation once with cookie authentication and does not retry POST", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response("{}", { status: 409 }));
    vi.stubGlobal("fetch", fetcher);
    await expect(apiPost(skillsApi.opsPath(), { op: "set_enabled", machine_id: "device", payload: {} }))
      .rejects.toBeInstanceOf(ApiError);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1].credentials).toBe("same-origin");
  });

  it("preserves session expiration and role-denial status for the UI", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status: 401 })));
    await expect(apiGet(skillsApi.list())).rejects.toMatchObject({ status: 401 });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status: 403 })));
    await expect(apiGet(skillsApi.history())).rejects.toMatchObject({ status: 403 });
  });
});
