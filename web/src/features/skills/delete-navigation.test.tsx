import { isValidElement, type ComponentProps, type ReactElement, type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { apiPost } from "../../api/client";
import type { ApiState } from "../../api/hooks";
import type { SkillsResponse, SkillOpRecord } from "./api";
import { useApi } from "../../api/hooks";
import { EnabledSwitch } from "./components/EnabledSwitch";
import { SkillOperationStatus } from "./components/SkillOperationStatus";
import { t } from "../../i18n";
import SkillManager from "./SkillManager";
import { SkillDetail } from "./components/SkillDetail";
import { deleteConfirmationHref } from "./installConflict";

// Node-only hook driver: preserve state across renders and commit effects in declaration order.
// Unlike static markup tests, this exercises Manager's loading -> loaded selection effects.
// Native dialog opening/focus remains a Freebuff browser check; no DOM dependency is added.
const polling = vi.hoisted(() => ({ wait: vi.fn() }));
vi.mock("./api", async original => ({ ...await original<typeof import("./api")>(), waitSkillOp: polling.wait }));

const driver = vi.hoisted(() => ({
  cursor: 0,
  slots: [] as unknown[],
  effects: [] as (() => unknown)[],
  dirty: false,
  inventory: { data: null, loading: true, error: false } as ApiState<SkillsResponse>,
  machineOwner: "u1",
}));

vi.mock("react", async (original) => ({
  ...await original<typeof import("react")>(),
  useState: <T,>(initial: T | (() => T)) => {
    const index = driver.cursor++;
    if (!(index in driver.slots)) driver.slots[index] = typeof initial === "function" ? (initial as () => T)() : initial;
    return [driver.slots[index] as T, (next: T | ((value: T) => T)) => {
      const value = typeof next === "function" ? (next as (value: T) => T)(driver.slots[index] as T) : next;
      if (!Object.is(value, driver.slots[index])) { driver.slots[index] = value; driver.dirty = true; }
    }] as const;
  },
  useRef: <T,>(initial: T) => {
    const index = driver.cursor++;
    if (!(index in driver.slots)) driver.slots[index] = { current: initial };
    return driver.slots[index] as { current: T };
  },
  useMemo: <T,>(factory: () => T) => factory(),
  useEffect: (effect: () => unknown, dependencies?: readonly unknown[]) => {
    const index = driver.cursor++;
    const previous = driver.slots[index] as readonly unknown[] | undefined;
    if (!dependencies || !previous || dependencies.length !== previous.length || dependencies.some((value, i) => !Object.is(value, previous[i]))) {
      driver.effects.push(effect);
      driver.slots[index] = dependencies;
    }
  },
}));
vi.mock("../../api/hooks", () => ({
  useApi: vi.fn((path: string | null) => {
    if (path === "/api/v1/me") {
      return { data: {
        user: { id: "u1", role: "member" },
        current_org_id: "org",
        organizations: [{ id: "org", role: "viewer" }],
      }, loading: false, error: false };
    }
    if (path?.startsWith("/api/v1/machines")) {
      return { data: { items: [{ id: "pc-1", name: "PC", owner_user_id: driver.machineOwner }] }, loading: false, error: false };
    }
    if (path === "/api/v1/org/members") return { data: { items: [] }, loading: false, error: false };
    return driver.inventory;
  }),
}));
vi.mock("../../api/client", async (original) => ({
  ...await original<typeof import("../../api/client")>(), apiPost: vi.fn(),
}));
vi.mock("../../components/common", async (original) => ({
  ...await original<typeof import("../../components/common")>(), useDialogFocus: () => ({ current: null }),
}));

function settleManager() {
  for (let render = 0; render < 20; render++) {
    driver.cursor = 0; driver.effects = []; driver.dirty = false;
    const tree = SkillManager();
    driver.effects.forEach((effect) => effect());
    if (!driver.dirty) return tree;
  }
  throw new Error("Manager did not settle");
}

function findDetail(node: ReactNode): ReactElement<ComponentProps<typeof SkillDetail>> | null {
  if (Array.isArray(node)) {
    for (const child of node) { const detail = findDetail(child); if (detail) return detail; }
    return null;
  }
  if (!isValidElement<{ children?: ReactNode }>(node)) return null;
  if (node.type === SkillDetail) return node as ReactElement<ComponentProps<typeof SkillDetail>>;
  return findDetail(node.props.children);
}

beforeEach(() => {
  driver.cursor = 0; driver.slots = []; driver.effects = []; driver.dirty = false;
  driver.inventory = { data: null, loading: true, error: false };
  driver.machineOwner = "u1";
  vi.clearAllMocks();
  polling.wait.mockReset();
  const location = { hash: deleteConfirmationHref({ machineId: "pc-1", sourceId: "claude", name: "demo" }) };
  vi.stubGlobal("window", {
    location, addEventListener: vi.fn(), removeEventListener: vi.fn(),
    history: { state: null, replaceState: vi.fn((_state: unknown, _unused: string, hash: string) => { location.hash = hash; }) },
  });
  vi.stubGlobal("fetch", vi.fn(() => { throw new Error("Unexpected network request"); }));
});
afterEach(() => vi.unstubAllGlobals());

it("keeps deletion confirmation open after delayed inventory settles without posting an operation", () => {
  expect(findDetail(settleManager())).toBeNull();
  expect(apiPost).not.toHaveBeenCalled();
  const item = { machine_id: "pc-1", source_id: "claude", name: "demo", enabled: false };
  driver.inventory = { data: { items: [item], sources: [{ id: "claude", machine_id: "pc-1", reachable: true }] }, loading: false, error: false };
  const detail = findDetail(settleManager());
  expect(detail).not.toBeNull();
  expect(detail?.props.item).toBe(item);
  expect(detail?.props.initialConfirmDelete).toBe(true);
  // A further render must retain the selection; opening confirmation is not uninstall/retry/restore.
  expect(findDetail(settleManager())?.props.initialConfirmDelete).toBe(true);
  expect(window.location.hash).toBe("#skills");
  expect(apiPost).not.toHaveBeenCalled();
  expect(fetch).not.toHaveBeenCalled();
});


// Walk the Manager element tree without evaluating child components or their hooks.
type TreeProps = {children?:ReactNode;className?:string;disabled?:boolean;onClick?:()=>void;operation?:SkillOpRecord};
function findElements(node:ReactNode,predicate:(node:ReactElement<TreeProps>)=>boolean):ReactElement<TreeProps>[] {
 if(Array.isArray(node))return node.flatMap(child=>findElements(child,predicate));
 if(!isValidElement<TreeProps>(node))return [];
 return [...(predicate(node)?[node]:[]),...findElements(node.props.children,predicate)];
}
const cards=(tree:ReactNode)=>findElements(tree,node=>node.type==="article" && node.props.className==="skills-card");
const confirmation=(tree:ReactNode)=>findElements(tree,node=>node.type==="dialog" && node.props.className==="skill-confirm-modal");
const deleteButton=(node:ReactNode)=>findElements(node,node=>node.type==="button" && node.props.className==="skill-danger")[0];
const status=(node:ReactNode)=>findElements(node,element=>element.type===SkillOperationStatus)[0]?.props.operation;
function text(node:ReactNode):string {
 if(Array.isArray(node))return node.map(text).join("");
 if(isValidElement<TreeProps>(node))return text(node.props.children);
 return typeof node==="string" || typeof node==="number"?String(node):"";
}
async function flushAsync(){for(let n=0;n<8;n++)await Promise.resolve();}
function loadTwoCards(){
 window.location.hash="#skills";
 driver.inventory={data:{items:[
  {machine_id:"pc-1",source_id:"claude",name:"first",enabled:true},
  {machine_id:"pc-1",source_id:"claude",name:"second",enabled:true},
 ],sources:[{id:"claude",machine_id:"pc-1",reachable:true}]},loading:false,error:false};
 return settleManager();
}
function deferred<T>(){
 let resolve!:(value:T)=>void;
 const promise=new Promise<T>(done=>{resolve=done;});
 return {promise,resolve};
}

it("closes the card confirmation only after acceptance and tracks deletion without locking other cards",async()=>{
 const accepted=deferred<{op:SkillOpRecord}>();const completed=deferred<SkillOpRecord>();
 vi.mocked(apiPost).mockReturnValueOnce(accepted.promise);
 polling.wait.mockReturnValueOnce(completed.promise);
 let tree=loadTwoCards();deleteButton(cards(tree)[0]).props.onClick?.();
 tree=settleManager();expect(confirmation(tree)).toHaveLength(1);
 deleteButton(confirmation(tree)[0]).props.onClick?.();
 tree=settleManager();expect(confirmation(tree)).toHaveLength(1);
 expect(deleteButton(confirmation(tree)[0]).props.disabled).toBe(true);
 accepted.resolve({op:{id:"delete-first",op:"uninstall",status:"queued"}});await flushAsync();
 tree=settleManager();expect(confirmation(tree)).toHaveLength(0);
 expect(status(cards(tree)[0])).toMatchObject({id:"delete-first",status:"queued"});
 expect(deleteButton(cards(tree)[0]).props.disabled).toBe(true);
 expect(deleteButton(cards(tree)[1]).props.disabled).toBe(false);
 const switches=findElements(tree,node=>node.type===EnabledSwitch);
 expect(switches[0].props.disabled).toBe(true);expect(switches[1].props.disabled).toBe(false);
 expect(text(tree)).not.toContain(t("skills.delete.completed", {name:"first"}));
 expect(polling.wait).toHaveBeenCalledWith("delete-first",expect.any(AbortSignal),expect.any(Function));
 const onUpdate=polling.wait.mock.calls[0][2] as (record:SkillOpRecord)=>void;
 onUpdate({id:"delete-first",op:"uninstall",status:"done",completed:false});
 tree=settleManager();expect(deleteButton(cards(tree)[0]).props.disabled).toBe(true);
 expect(text(tree)).not.toContain(t("skills.delete.completed", {name:"first"}));
 completed.resolve({id:"delete-first",op:"uninstall",status:"done",completed:true});await flushAsync();
 tree=settleManager();expect(text(tree)).toContain(t("skills.delete.completed", {name:"first"}));
 expect(vi.mocked(useApi).mock.calls.some(([path])=>path?.includes("_r=1"))).toBe(true);
 expect(apiPost).toHaveBeenCalledTimes(1);
});

it("shows a background deletion failure on its card without reopening the confirmation",async()=>{
 const completed=deferred<SkillOpRecord>();
 vi.mocked(apiPost).mockResolvedValueOnce({op:{id:"delete-failed",op:"uninstall",status:"queued"}});
 polling.wait.mockReturnValueOnce(completed.promise);
 let tree=loadTwoCards();deleteButton(cards(tree)[0]).props.onClick?.();
 tree=settleManager();deleteButton(confirmation(tree)[0]).props.onClick?.();await flushAsync();
 tree=settleManager();expect(confirmation(tree)).toHaveLength(0);
 completed.resolve({id:"delete-failed",op:"uninstall",status:"failed",error:"collector rejected deletion"});await flushAsync();
 tree=settleManager();expect(confirmation(tree)).toHaveLength(0);
 expect(status(cards(tree)[0])).toMatchObject({status:"failed",error:"collector rejected deletion"});
 expect(deleteButton(cards(tree)[1]).props.disabled).toBe(false);
 expect(text(tree)).not.toContain(t("skills.delete.completed", {name:"first"}));
 expect(apiPost).toHaveBeenCalledTimes(1);
});

it("closes the detail confirmation after uninstall acceptance while Manager retains its operation",async()=>{
 const completed=deferred<SkillOpRecord>();
 vi.mocked(apiPost).mockResolvedValueOnce({op:{id:"detail-delete",op:"uninstall",status:"queued"}});
 polling.wait.mockReturnValueOnce(completed.promise);
 window.location.hash=deleteConfirmationHref({machineId:"pc-1",sourceId:"claude",name:"first"});
 driver.inventory={data:{items:[{machine_id:"pc-1",source_id:"claude",name:"first",enabled:true}],sources:[{id:"claude",machine_id:"pc-1",reachable:true}]},loading:false,error:false};
 const detail=findDetail(settleManager());expect(detail).not.toBeNull();
 const result=detail!.props.onOp("uninstall",{machine_id:"pc-1",source_id:"claude",name:"first"});await flushAsync();
 let tree=settleManager();expect(findDetail(tree)).toBeNull();
 expect(status(cards(tree)[0])).toMatchObject({id:"detail-delete",status:"queued"});
 completed.resolve({id:"detail-delete",op:"uninstall",status:"done",completed:true});
 await result;await flushAsync();tree=settleManager();expect(text(tree)).toContain(t("skills.delete.completed", {name:"first"}));
});

it("posts a deep-linked delete even when the viewer does not own the machine (authz-v2)",async()=>{
 driver.machineOwner="u2";
 const completed=deferred<SkillOpRecord>();
 vi.mocked(apiPost).mockResolvedValueOnce({op:{id:"deep-delete",op:"uninstall",status:"queued"}});
 polling.wait.mockReturnValueOnce(completed.promise);
 window.location.hash=deleteConfirmationHref({machineId:"pc-1",sourceId:"claude",name:"first"});
 driver.inventory={data:{items:[{machine_id:"pc-1",source_id:"claude",name:"first",enabled:true}],sources:[{id:"claude",machine_id:"pc-1",reachable:true}]},loading:false,error:false};
 const detail=findDetail(settleManager());expect(detail).not.toBeNull();
 // skill-ops-authz-v2 — 멤버십만 있으면 소유권 무관하게 삭제를 진행할 수 있다.
 expect(detail?.props.disabledReason).toBeUndefined();
 const result=detail!.props.onOp("uninstall",{machine_id:"pc-1",source_id:"claude",name:"first"});
 await flushAsync();
 expect(apiPost).toHaveBeenCalled();
 completed.resolve({id:"deep-delete",op:"uninstall",status:"done",completed:true});
 await result;await flushAsync();
 expect(text(settleManager())).toContain(t("skills.delete.completed", {name:"first"}));
});
