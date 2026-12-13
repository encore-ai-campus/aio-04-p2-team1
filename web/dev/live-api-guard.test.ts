import { PassThrough } from "node:stream";
import type { ClientRequest, IncomingMessage, ServerResponse } from "node:http";
import { expect, it, vi } from "vitest";
import { createLocalApiGuard, isAllowedLocalSkillRequest } from "./live-api-guard";

const allowed = { op: "set_enabled", machine_id: "pc1", payload: { source_id: "claude", name: "demo", enabled: false } };
function request(body: string, options: { method?: string; url?: string; type?: string; encoding?: string; origin?: string | null } = {}) {
  const stream = new PassThrough();
  const incoming = Object.assign(stream, { method: options.method ?? "POST", url: options.url ?? "/api/v1/skills/ops",
    headers: { ...(options.origin === null ? {} : { origin: options.origin ?? "http://127.0.0.1:5173" }), "content-type": options.type ?? "application/json", ...(options.encoding ? { "content-encoding": options.encoding } : {}) } }) as unknown as IncomingMessage;
  const guard = createLocalApiGuard();
  const next = vi.fn();
  let denied = "";
  const response = { writableEnded: false, destroyed: false, statusCode: 200, setHeader: vi.fn(),
    end(value: string) { denied = value; this.writableEnded = true; } };
  const completed = new Promise<void>((resolve) => {
    const end = response.end.bind(response);
    response.end = (value: string) => { end(value); resolve(); };
    guard.middleware(incoming, response as unknown as ServerResponse, () => { next(); resolve(); });
  });
  stream.end(body);
  return { completed, guard, incoming, next, response, denied: () => denied };
}

it("permits only exact activation and deletion schemas", () => {
  const target={source_id:"agents",name:"demo"};
  expect(isAllowedLocalSkillRequest(allowed)).toBe(true);
  expect(isAllowedLocalSkillRequest({...allowed,payload:{...allowed.payload,enabled:true}})).toBe(true);
  expect(isAllowedLocalSkillRequest({op:"uninstall",machine_id:"pc1",payload:target})).toBe(true);
  for(const op of ["list_trash","purge_trash","restore","recovery_status","install_git","upload","read_file","write_file"]){
    expect(isAllowedLocalSkillRequest({op,machine_id:"pc1",payload:target})).toBe(false);
  }
  for(const value of [null,[],{}, {...allowed,confirmed:true},{...allowed,machine_id:""},
    {...allowed,payload:{...allowed.payload,enabled:"true"}},{...allowed,payload:{...allowed.payload,path:"SKILL.md"}},
    {op:"uninstall",machine_id:"pc1",payload:{...target,confirmed:true}}]){
    expect(isAllowedLocalSkillRequest(value)).toBe(false);
  }
  for(const name of ["",".","..","../other","other/skill","other\\skill"]){
    expect(isAllowedLocalSkillRequest({op:"uninstall",machine_id:"pc1",payload:{...target,name}})).toBe(false);
  }
});
it("forwards exact management request bytes once with the correct length",async()=>{
  for(const value of [allowed,{op:"uninstall",machine_id:"pc1",payload:{source_id:"agents",name:"demo"}}]){
    const body=JSON.stringify(value);
    const state=request(body);await state.completed;
    expect(state.next).toHaveBeenCalledTimes(1);
    const outgoing={removeHeader:vi.fn(),setHeader:vi.fn(),write:vi.fn()};
    state.guard.forward(outgoing as unknown as ClientRequest,state.incoming);
    expect(outgoing.write.mock.calls[0][0].toString()).toBe(body);
    expect(outgoing.setHeader).toHaveBeenCalledWith("content-length",Buffer.byteLength(body));
    expect(outgoing.removeHeader).toHaveBeenCalledWith("transfer-encoding");
    expect(outgoing.setHeader).toHaveBeenCalledWith("origin","https://agentcenter.tail9fdb3c.ts.net");
    expect(outgoing.removeHeader).toHaveBeenCalledWith("referer");
    state.guard.forward(outgoing as unknown as ClientRequest,state.incoming);
    expect(outgoing.write).toHaveBeenCalledTimes(1);
  }
});
it("rejects withdrawn operations and invalid transport without forwarding",async()=>{
  const cases=[request("{"),request("x".repeat(8193)),request(JSON.stringify(allowed),{type:"text/plain"}),
    request(JSON.stringify(allowed),{encoding:"gzip"}),request(JSON.stringify(allowed),{url:"/api/v1/skills/ops?x=1"}),
    request(JSON.stringify(allowed),{url:"/api/v1/operations"}),request(JSON.stringify(allowed),{method:"DELETE"}),
    request(JSON.stringify({op:"list_trash",machine_id:"pc1",payload:{source_id:"agents"}})),
    request(JSON.stringify({op:"purge_trash",machine_id:"pc1",payload:{source_id:"agents",backup_id:"a".repeat(32),name:"demo",confirmed:true}}))];
  await Promise.all(cases.map(s=>s.completed));
  for(const state of cases){
    expect(state.next).not.toHaveBeenCalled();expect(state.response.statusCode).toBe(403);
    expect(state.denied()).toContain("dev_read_only");
    const outgoing={write:vi.fn()};
    state.guard.forward(outgoing as unknown as ClientRequest,state.incoming);
    expect(outgoing.write).not.toHaveBeenCalled();
  }
});
it("preserves GET forwarding and OIDC session protection",async()=>{
  const read=request("",{method:"GET",url:"/api/v1/skills"});await read.completed;
  expect(read.next).toHaveBeenCalledTimes(1);
  const auth=request("",{method:"GET",url:"/api/v1/auth/oidc/login"});await auth.completed;
  expect(auth.response.statusCode).toBe(401);expect(auth.next).not.toHaveBeenCalled();
});

it("rejects missing, null, foreign and wrong-port origins before upstream forwarding",async()=>{
  for(const origin of [null,"null","http://localhost:5173","http://127.0.0.1:5174","https://evil.example","http://127.0.0.1:5173.evil.example"]){
    const state=request(JSON.stringify(allowed),{origin});await state.completed;
    expect(state.next).not.toHaveBeenCalled();
    expect(state.response.statusCode).toBe(403);
    const outgoing={setHeader:vi.fn(),removeHeader:vi.fn(),write:vi.fn()};
    state.guard.forward(outgoing as unknown as ClientRequest,state.incoming);
    expect(outgoing.setHeader).not.toHaveBeenCalled();
    expect(outgoing.write).not.toHaveBeenCalled();
  }
});
