import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useApi } from "../../api/hooks";
import { apiPost } from "../../api/client";
import type { SkillItem } from "./api";
import { deleteConfirmationHref, isTargetExists, parseDeleteConfirmation, reportedInstallName, resolveDeleteTarget, sameNameSkills } from "./installConflict";
import { InstallFailureNotice, InstallNameComparison, SameNameWarning } from "./components/InstallConflictNotice";
import { SkillOperationStatus } from "./components/SkillOperationStatus";
import { SkillDetail } from "./components/SkillDetail";
import { SkillHistory } from "./components/SkillHistory";

vi.mock("../../api/hooks", () => ({ useApi: vi.fn() }));
vi.mock("../../api/client", async (original) => ({ ...await original<typeof import("../../api/client")>(), apiPost: vi.fn() }));

const local: SkillItem = { machine_id: "pc-1", source_id: "claude", name: "docs & notes", enabled: false };
const failure = { reason: "target_exists", result_refs: [`skill:${local.name}`] };
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(useApi).mockReturnValue({ loading: false, error: false, data: { items: [local] } });
});

describe("target_exists guidance", () => {
  it("shows the refusal and links to the exact disabled local Skill without submitting writes", () => {
    const html = renderToStaticMarkup(<InstallFailureNotice result={failure} machineId="pc-1" />);
    expect(html).toContain("덮어쓰지 않았습니다");
    expect(html).toContain("삭제한 뒤 다시 설치");
    expect(html).toContain("삭제는 복구 불가능할 수 있습니다");
    expect(html).not.toContain("삭제(백업됨)");
    expect(html).toContain("delete_machine=pc-1&amp;delete_source=claude&amp;delete_name=docs+%26+notes");
    expect(html).toContain("자동 삭제·자동 재설치는 하지 않습니다");
    expect(html).not.toContain("<button");
    expect(apiPost).not.toHaveBeenCalled();
  });
  it("recognizes only explicit machine codes, including step errors", () => {
    expect(isTargetExists({ steps: [{ code: "target_exists" }] })).toBe(true);
    expect(isTargetExists({ error: { code: "target_exists" } })).toBe(true);
    expect(isTargetExists({ reason: "install_failed" })).toBe(false);
    expect(isTargetExists({ detail: "a Skill named demo is already installed; not overwritten" })).toBe(false);
    expect(renderToStaticMarkup(<InstallFailureNotice result={{ reason: "install_failed" }} />)).toBe("");
  });
  it("does not invent a deletion target when result identity is missing or the inventory failed", () => {
    expect(reportedInstallName({ result_refs: ["skill:one", "skill:two"] })).toBeUndefined();
    const missing = renderToStaticMarkup(<InstallFailureNotice result={{ code: "target_exists" }} machineId="pc-1" />);
    expect(missing).toContain("정확한 디바이스·설치 이름 정보가 부족");
    expect(missing).not.toContain("delete_name=");
    vi.mocked(useApi).mockReturnValue({ loading: false, error: true, status: 403, data: { items: [local] } });
    expect(renderToStaticMarkup(<InstallFailureNotice result={failure} machineId="pc-1" />)).not.toContain("delete_name=");
    expect(apiPost).not.toHaveBeenCalled();
  });
  it("renders install failure guidance in existing local operation status", () => {
    const html = renderToStaticMarkup(<SkillOperationStatus operation={{ op: "install", status: "failed", result: failure, machine_id: "pc-1" }} />);
    expect(html).toContain("덮어쓰지 않았습니다");
    expect(apiPost).not.toHaveBeenCalled();
  });
  it("retains an explicit error code even when an empty result object is present", () => {
    const html = renderToStaticMarkup(<SkillOperationStatus operation={{ op: "install", status: "failed", result: {}, error: "target_exists", machine_id: "pc-1", payload: { name: local.name } }} />);
    expect(html).toContain("덮어쓰지 않았습니다");
    expect(apiPost).not.toHaveBeenCalled();
  });
});

describe("name warning is separate from exact package identity", () => {
  it.each([true, false])("warns about an enabled=%s same-name Skill without claiming package identity", (enabled) => {
    const item = { ...local, enabled, package_sha256: "b".repeat(64), asset_matches: [{ asset_id: "unrelated", version_id: "other" }] };
    const html = renderToStaticMarkup(<SameNameWarning items={[item]} machineId="pc-1" name={local.name} />);
    expect(html).toContain("같은 이름의 Skill이 있어 설치가 거부됩니다(동일성 미확인)");
    expect(html).not.toContain("동일 패키지 근거 있음");
    expect(html).not.toContain("pill online");
  });
  it("only compares exact names on the selected device", () => {
    expect(sameNameSkills([local], "other-pc", local.name)).toEqual([]);
    expect(sameNameSkills([local], "pc-1", local.name.toUpperCase())).toEqual([]);
    expect(sameNameSkills([local], "pc-1", "")).toEqual([]);
  });
  it("does not claim installation is possible when no report match exists", () => {
    const html = renderToStaticMarkup(<SameNameWarning items={[]} machineId="pc-1" name="missing" />);
    expect(html).toContain("미설치나 설치 가능을 보장하지 않습니다");
  });
  it("uses an explicitly supplied planned name for comparison, without starting an operation", () => {
    const html = renderToStaticMarkup(<InstallNameComparison machineId="pc-1" plannedName={local.name} />);
    expect(html).toContain("동일성 미확인");
    expect(apiPost).not.toHaveBeenCalled();
  });
});

describe("delete-confirmation navigation and recovery remain explicit", () => {
  it("round-trips the complete target and rejects absent or unsafe identifiers", () => {
    const target = { machineId: "pc-1", sourceId: "claude", name: local.name };
    expect(parseDeleteConfirmation(deleteConfirmationHref(target))).toEqual(target);
    expect(parseDeleteConfirmation("#skills?delete_machine=pc-1&delete_name=demo")).toBeNull();
    expect(parseDeleteConfirmation("#skills?delete_machine=pc-1&delete_source=claude&delete_name=..%2Fdemo")).toBeNull();
    expect(resolveDeleteTarget([local], target)).toBe(local);
    expect(resolveDeleteTarget([{ ...local, source_id: "other" }], target)).toBeNull();
    expect(resolveDeleteTarget([local, local], target)).toBeNull();
  });
  it("opens the existing delete confirmation without uninstalling or retrying", () => {
    const onOp = vi.fn();
    const html = renderToStaticMarkup(<SkillDetail item={local} initialConfirmDelete onOp={onOp} onNotice={() => {}} onClose={() => {}} />);
    expect(html).toContain("skill-confirm");
    expect(onOp).not.toHaveBeenCalled();
    expect(apiPost).not.toHaveBeenCalled();
  });
  it("preserves backup evidence and the explicit recovery entry without queueing recovery", () => {
    vi.mocked(useApi).mockReturnValue({ loading: false, error: false, data: { items: [{ id: "deleted-op", op: "uninstall", status: "done", completed: true,
      machine_id: "pc-1", payload: { name: local.name, source_id: "claude" }, result: { backup_id: "backup-id" },
      recovery_status_request: { op: "recovery_status", machine_id: "pc-1", payload: { source_id: "claude", operation_id: "deleted-op" } } }] } });
    const html = renderToStaticMarkup(<SkillHistory machineId="pc-1" />);
    expect(html).toContain("backup-id");
    expect(html).toContain("복구 상태 · 확인");
    expect(apiPost).not.toHaveBeenCalled();
  });
});

