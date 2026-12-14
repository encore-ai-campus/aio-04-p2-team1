import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { ApiError } from "../../api/client";
import { accessFromError, RadarAccessGate } from "./RadarAccessGate";

it("does not mount child queries or cached dialogs before access is checked",()=>{
 const child=vi.fn(()=> <div>private radar content</div>);
 const Child=child;
 const html=renderToStaticMarkup(<RadarAccessGate><Child/></RadarAccessGate>);
 expect(child).not.toHaveBeenCalled();
 expect(html).toContain("수집기 연결 상태를 확인");expect(html).not.toContain("private radar content");
});
it.each(["machine_not_registered","collector_offline","connection_expired","permission_denied","lookup_failed"])("reuses the server denied reason %s without retaining allowed data",reason=>{
 const result=accessFromError(new ApiError(403,"denied","radar_collector_required",{access:{allowed:false,reason}}));
 expect(result.allowed).toBe(false);expect(result.reason).toBe(reason);
});
it("fails closed for missing auth, server failures and invalid access details",()=>{
 expect(accessFromError(new ApiError(401,"auth")).reason).toBe("permission_denied");
 expect(accessFromError(new ApiError(503,"down")).reason).toBe("lookup_failed");
 expect(accessFromError(new ApiError(503,"down",undefined,{access:{allowed:true,reason:"connected"}})).allowed).toBe(false);
});
