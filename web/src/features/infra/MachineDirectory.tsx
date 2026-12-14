import { createContext, useContext, useMemo, type ReactNode } from "react";
import { useCursorPages } from "../../api/hooks";
import { dash } from "../../components/common";
import { infraApi, type Machine } from "./api";

interface MachineDirectory {
  byId: Map<string, Machine>;
  items: Machine[];
  /** 디렉터리 최초 로드 완료 — false면 items는 아직 부분 상태. */
  ready: boolean;
}

const Ctx = createContext<MachineDirectory>({ byId: new Map(), items: [], ready: false });

/** /api/v1/machines를 커서 페이지네이션으로 전부 읽어 machine_id →
 *  Machine 해석을 앱 전체에 제공 — 첫 페이지만 읽으면 최신 머신이
 *  필터·이름 해석에서 빠진다. */
export function MachineDirectoryProvider({ children }: { children: ReactNode }) {
  const { items, ready } = useCursorPages<Machine>(
    infraApi.machines({ refresh: 0, limit: 200 }),
    60000,
  );
  const value = useMemo<MachineDirectory>(
    () => ({ byId: new Map(items.map((m) => [m.id, m])), items, ready }),
    [items, ready],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useMachineDirectory(): MachineDirectory {
  return useContext(Ctx);
}

export function useMachine(id: string | null | undefined): Machine | undefined {
  return useContext(Ctx).byId.get(id ?? "");
}

export function osKey(os: string): string {
  const v = os.toLowerCase();
  if (v.includes("mac")) return "macos";
  if (v.includes("win")) return "windows";
  if (v.includes("linux")) return "linux";
  return "";
}

export function osLabel(os: string): string {
  switch (osKey(os)) {
    case "macos": return "macOS";
    case "windows": return "Windows";
    case "linux": return "Linux";
    default: return os || "–";
  }
}

/** OS 열 표시 — 정규화 라벨 + 버전. os_version이 계열 이름만 반복하면
 숨긴다(os='macos' + os_version='macOS' → 'macOS macOS' 중복 방지).
 버전 숫자가 있으면 유지('macOS 14.2'는 정보다). */
export function osDisplay(os: string, osVersion: string): string {
  const dup =
    osVersion !== "" &&
    osKey(osVersion) !== "" &&
    osKey(osVersion) === osKey(os) &&
    !/\d/.test(osVersion);
  return [osLabel(os), dup ? "" : osVersion].filter(Boolean).join(" ");
}

/** machine_id → 머신명 + OS 배지. 미해석 시 id 그대로 폴백. */
export function MachineTag({ id }: { id?: string | null }) {
  const machine = useMachine(id);
  if (!id) return <>{dash(id)}</>;
  if (!machine) return <>{dash(id)}</>;
  return (
    <span className="machine-tag" title={`${machine.name} · ${osLabel(machine.os)}`}>
      {machine.name}
      {machine.os ? <i className={`os-badge ${osKey(machine.os)}`}>{osLabel(machine.os)}</i> : null}
    </span>
  );
}

/** FieldTable 등 문자열 셀용 — '이름 · OS' 텍스트. */
export function MachineField({ id }: { id?: string | null }) {
  const machine = useMachine(id);
  if (!id) return <>{dash(id)}</>;
  if (!machine) return <>{dash(id)}</>;
  return <>{machine.os ? `${machine.name} · ${osLabel(machine.os)}` : machine.name}</>;
}
