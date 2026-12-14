import { describe, expect, it } from "vitest";
import { ApiError } from "../../api/client";
import type { Machine, MachineDraft } from "./api";
import {
  collectorSourceRows,
  DEVICE_TYPES,
  hasCollectorStatus,
  PROJECT_STATUS_LABELS,
  sourceStatePillClass,
  stalenessPillClass,
  deviceTypeOptions,
  editDraftFor,
  projectPillClass,
  scopeLabel,
  writeMessage,
} from "./model";

const machine = (over: Partial<Machine> = {}): Machine => ({
  id: "m1",
  organization_id: "org",
  name: "mac-mini",
  os: "macos",
  os_version: "15.0",
  device_type: "desktop",
  project_scope: ["p1", "p2"],
  version: 3,
  created_at: "2024-01-01T00:00:00Z",
  updated_at: "2024-01-02T00:00:00Z",
  ...over,
});

const draftOf = (m: Machine, ids: Set<string> | null): MachineDraft => editDraftFor(m, ids).draft;

describe("writeMessage", () => {
  const fallback = "저장에 실패했습니다";

  it("maps 409 to the conflict message", () => {
    const msg = writeMessage(new ApiError(409, "conflict"), fallback);
    expect(msg.status).toBe(409);
    expect(msg.text).toBe("다른 곳에서 먼저 수정되었습니다. 최신 목록을 다시 불러옵니다.");
  });

  it("maps 403 to the permission message", () => {
    const msg = writeMessage(new ApiError(403, "forbidden"), fallback);
    expect(msg.status).toBe(403);
    expect(msg.text).toBe("operator 권한이 필요합니다.");
  });

  it("maps 401 to the auth message", () => {
    const msg = writeMessage(new ApiError(401, "unauth"), fallback);
    expect(msg.status).toBe(401);
    expect(msg.text).toBe("로그인이 필요합니다.");
  });

  it("appends HTTP status for other ApiError statuses", () => {
    for (const status of [422, 404, 500]) {
      const msg = writeMessage(new ApiError(status, "err"), fallback);
      expect(msg.status).toBe(status);
      expect(msg.text).toBe(`${fallback} (HTTP ${status})`);
    }
  });

  it("returns status 0 with network hint for non-ApiError failures", () => {
    for (const err of [new Error("boom"), new TypeError("x"), "string error", undefined, null]) {
      const msg = writeMessage(err, fallback);
      expect(msg.status).toBe(0);
      expect(msg.text).toBe(`${fallback}. 네트워크 연결을 확인하세요.`);
    }
  });
});

describe("DEVICE_TYPES / PROJECT_STATUS_LABELS", () => {
  it("lists the documented device types", () => {
    expect(DEVICE_TYPES).toEqual(["desktop", "mobile", "server"]);
  });
  it("labels project statuses", () => {
    expect(PROJECT_STATUS_LABELS).toEqual({
      active: "활성",
      suspended: "중지",
      archived: "보관",
    });
  });
});

describe("projectPillClass", () => {
  it("maps known statuses to pill tones", () => {
    expect(projectPillClass("active")).toBe("running");
    expect(projectPillClass("suspended")).toBe("waiting");
    expect(projectPillClass("archived")).toBe("end");
  });
  it("falls back to 'start' for unknown statuses", () => {
    expect(projectPillClass("deleted")).toBe("start");
    expect(projectPillClass("")).toBe("start");
    expect(projectPillClass("ACTIVE")).toBe("start");
  });
});

describe("deviceTypeOptions", () => {
  it("returns the three defaults for empty or known current values", () => {
    expect(deviceTypeOptions("")).toEqual(["desktop", "mobile", "server"]);
    expect(deviceTypeOptions("desktop")).toEqual(["desktop", "mobile", "server"]);
    expect(deviceTypeOptions("server")).toEqual(["desktop", "mobile", "server"]);
  });
  it("appends a custom current value at the end", () => {
    expect(deviceTypeOptions("iot-gateway")).toEqual(["desktop", "mobile", "server", "iot-gateway"]);
  });
});

describe("scopeLabel", () => {
  const names = new Map([
    ["p1", "Alpha"],
    ["p2", "Beta"],
  ]);

  it("returns dash for empty scope", () => {
    expect(scopeLabel([], names)).toBe("–");
  });
  it("maps ids to names and joins with comma", () => {
    expect(scopeLabel(["p1", "p2"], names)).toBe("Alpha, Beta");
  });
  it("falls back to the raw id when name is missing", () => {
    expect(scopeLabel(["p1", "pX"], names)).toBe("Alpha, pX");
  });
});

describe("editDraftFor", () => {
  it("keeps all project ids when activeProjectIds is null", () => {
    const { draft, stripped } = editDraftFor(machine(), null);
    expect(draft.project_ids).toEqual(["p1", "p2"]);
    expect(stripped).toBe(0);
  });

  it("strips ids not in the active set", () => {
    const { draft, stripped } = editDraftFor(machine(), new Set(["p1"]));
    expect(draft.project_ids).toEqual(["p1"]);
    expect(stripped).toBe(1);
  });

  it("strips everything when the active set is empty", () => {
    const { draft, stripped } = editDraftFor(machine({ project_scope: ["p1", "p2"] }), new Set());
    expect(draft.project_ids).toEqual([]);
    expect(stripped).toBe(2);
  });

  it("copies machine fields into the draft and defaults device_type", () => {
    const m = machine({ name: "box", os: "linux", os_version: "6.1", device_type: "" });
    const draft = draftOf(m, null);
    expect(draft).toEqual({
      name: "box",
      os: "linux",
      os_version: "6.1",
      device_type: "desktop",
      project_ids: ["p1", "p2"],
    });
  });

  it("preserves a custom device_type", () => {
    expect(draftOf(machine({ device_type: "iot-gateway" }), null).device_type).toBe("iot-gateway");
  });

  it("handles empty project scope", () => {
    const { draft, stripped } = editDraftFor(machine({ project_scope: [] }), new Set(["p1"]));
    expect(draft.project_ids).toEqual([]);
    expect(stripped).toBe(0);
  });
});

describe("collector status helpers (spec 009 US3)", () => {
  it("stalenessPillClass maps fresh/stale/none to pill tones", () => {
    expect(stalenessPillClass("fresh")).toBe("running");
    expect(stalenessPillClass("stale")).toBe("stale");
    expect(stalenessPillClass("none")).toBe("danger");
    expect(stalenessPillClass(undefined)).toBe("danger");
    expect(stalenessPillClass(null)).toBe("danger");
  });

  it("sourceStatePillClass maps states to pill tones", () => {
    expect(sourceStatePillClass("active")).toBe("running");
    expect(sourceStatePillClass("error")).toBe("danger");
    expect(sourceStatePillClass("disabled")).toBe("end");
    expect(sourceStatePillClass("unknown")).toBe("start");
    expect(sourceStatePillClass("bogus")).toBe("start");
    expect(sourceStatePillClass(null)).toBe("start");
  });

  it("collectorSourceRows orders known sources first then alphabetical", () => {
    const rows = collectorSourceRows({
      zeta: { state: "active", sessions: 1, last_error: null },
      devin: { state: "unknown", sessions: null, last_error: null },
      claude: { state: "error", sessions: 4, last_error: "boom" },
    });
    expect(rows.map((r) => r.key)).toEqual(["claude", "devin", "zeta"]);
    expect(rows[0]).toEqual({ key: "claude", state: "error", sessions: 4, lastError: "boom" });
    expect(rows[1].sessions).toBeNull();
    expect(rows[2].lastError).toBeNull();
  });

  it("collectorSourceRows normalizes missing/invalid fields", () => {
    const rows = collectorSourceRows({
      codex: {},
      gemini: { state: 42 as unknown as string, sessions: "x" as unknown as number },
    });
    expect(rows[0].state).toBe("unknown");
    expect(rows[0].sessions).toBeNull();
    expect(rows[1].state).toBe("unknown");
    expect(rows[1].sessions).toBeNull();
  });

  it("collectorSourceRows returns [] for null/undefined sources", () => {
    expect(collectorSourceRows(null)).toEqual([]);
    expect(collectorSourceRows(undefined)).toEqual([]);
  });

  it("hasCollectorStatus distinguishes null snapshot from empty object", () => {
    expect(hasCollectorStatus(null)).toBe(false);
    expect(hasCollectorStatus(undefined)).toBe(false);
    expect(hasCollectorStatus({})).toBe(true);
  });
});

import { osDisplay, osKey, osLabel } from "./MachineDirectory";

describe("osDisplay", () => {
  it("OS 계열 이름만 반복하는 os_version은 숨긴다", () => {
    expect(osDisplay("macos", "macOS")).toBe("macOS");
    expect(osDisplay("windows", "Windows")).toBe("Windows");
  });

  it("버전 숫자가 있으면 유지한다", () => {
    expect(osDisplay("macos", "macOS 14.2")).toBe("macOS macOS 14.2");
    expect(osDisplay("macos", "14.2")).toBe("macOS 14.2");
  });

  it("os만 있으면 라벨만 표시한다", () => {
    expect(osDisplay("macos", "")).toBe("macOS");
  });

  it("다른 계열 문자열은 버전으로 본다", () => {
    expect(osDisplay("macos", "ubuntu")).toBe("macOS ubuntu");
  });
});

describe("osKey/osLabel 기존 동작", () => {
  it("정규화", () => {
    expect(osKey("macos")).toBe("macos");
    expect(osLabel("macos")).toBe("macOS");
  });
});
