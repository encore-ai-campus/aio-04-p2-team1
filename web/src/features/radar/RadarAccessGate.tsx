import { flushSync } from "react-dom";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { apiGet, ApiError } from "../../api/client";
import { t } from "../../i18n";

export type RadarAccessReason = "connected" | "machine_not_registered" | "collector_offline" | "connection_expired" | "permission_denied" | "lookup_failed" | "checking";
export interface RadarAccess {
  allowed: boolean; reason: RadarAccessReason; ttl_seconds: number;
  qualifying_machine_ids: string[];
}
const denied = (reason: RadarAccessReason): RadarAccess => ({allowed:false,reason,ttl_seconds:90,qualifying_machine_ids:[]});
export function accessFromError(error: unknown): RadarAccess {
  const details=error instanceof ApiError?error.details:null;
  const access=details && typeof details==="object" && "access" in details?details.access:null;
  if(access && typeof access==="object" && "reason" in access){
    const reason=String(access.reason);
    if(["machine_not_registered","collector_offline","connection_expired","permission_denied","lookup_failed"].includes(reason)){
      const result=denied(reason as RadarAccessReason);
      if("ttl_seconds" in access && typeof access.ttl_seconds==="number" && access.ttl_seconds>0)result.ttl_seconds=access.ttl_seconds;
      return result;
    }
  }
  return denied(error instanceof ApiError && [401,403].includes(error.status)?"permission_denied":"lookup_failed");
}

/** Unmount the whole Radar subtree on denial: hook data, selections and native dialogs are discarded together.
 * There is no react-query or module-level Radar data cache in this application. */
export function RadarAccessGate({children}:{children:ReactNode}) {
  const [access,setAccess]=useState<RadarAccess>(()=>denied("checking"));
  const retry=useRef<()=>void>(()=>{});
  useEffect(()=>{
    let stopped=false;let timer:ReturnType<typeof setTimeout>|undefined;
    let controller:AbortController|undefined;let generation=0;let ttl=90;
    const schedule=(ttl:number)=>{clearTimeout(timer);timer=setTimeout(()=>void check(),Math.max(500,Math.min(45000,(Number.isFinite(ttl) && ttl>0?ttl:90)*500)));};
    const check=async()=>{
      const current=++generation;controller?.abort();controller=new AbortController();clearTimeout(timer);
      try{
        const result=await apiGet<RadarAccess>("/api/v1/radar/access",undefined,controller.signal);
        if(stopped || current!==generation)return;
        const valid=result.allowed===true && result.reason==="connected";
        setAccess(valid?result:accessFromError(new ApiError(403,"access denied",undefined,{access:result})));
        ttl=Number.isFinite(result.ttl_seconds) && result.ttl_seconds>0?result.ttl_seconds:ttl;
        schedule(ttl);
      }catch(error){if(stopped || current!==generation)return;setAccess(accessFromError(error));schedule(ttl);}
    };
    const onDenied=(event:Event)=>{
      generation++;controller?.abort();
      const next=accessFromError((event as CustomEvent<unknown>).detail);
      flushSync(()=>setAccess(next));schedule(Math.min(ttl,next.ttl_seconds));
    };
    retry.current=()=>void check();
    window.addEventListener("radar-access-denied",onDenied);
    window.addEventListener("focus",retry.current);
    void check();
    const focus=retry.current;
    return ()=>{stopped=true;generation++;controller?.abort();clearTimeout(timer);window.removeEventListener("radar-access-denied",onDenied);window.removeEventListener("focus",focus);};
  },[]);
  if(access.allowed)return <>{children}</>;
  return <div className="skill-ui"><div className="page-head"><h1>{t("nav.radar")}</h1></div>
    <section className="panel"><div className="panel-body" role="status">
      <p>{t(`radarAccess.${access.reason}`)}</p>
      {access.reason==="permission_denied" && <a href="/api/v1/auth/oidc/login">{t("common.login")}</a>}
      {access.reason!=="checking" && <button type="button" onClick={()=>retry.current()}>{t("radarAccess.retry")}</button>}
    </div></section></div>;
}
