import { useEffect, useRef, useState } from "react";
import { ApiError, apiPost } from "../../../api/client";
import { useApi } from "../../../api/hooks";
import { Modal } from "../../../components/common";
import { t } from "../../../i18n";
import type { KoreanContentResponse } from "../../radar/api";
import type { SkillItem } from "../api";
import { KoreanContent } from "./KoreanContent";
export interface GeneratedContent extends KoreanContentResponse {
  basis?: string; private_generation_enabled?: boolean; current_package_sha256?: string | null; model_host?: string | null;
  request?: { status?: string; failure_reason?: string | null } | null;
  details_generation?: { status?: string; failure_reason?: string | null } | null;
  snapshot_binding?: string;
}

/** 동의 다이얼로그의 전송 호스트 안내 — host가 있으면 표시, 없으면 불가 사유만 띄운다. */
export function ConsentHostLine({ host }: { host?: string | null }) {
  return host
    ? <p className="panel-sub">{t("koreanGen.modelHost", { host })}</p>
    : <p role="status">{t("koreanGen.hostUnavailable")}</p>;
}
export function generationPending(c?: GeneratedContent | null) {
  return [c?.content_state, c?.request?.status, c?.details_generation?.status].some(s => ["reading", "queued", "running"].includes(s ?? ""));
}
export function generationNeeded(c?: GeneratedContent | null) {
  return !!c && !generationPending(c) && (!c.description_ko || !c.usage_ko || ["failed", "stale"].includes(c.content_state ?? ""));
}
export function KoreanGeneration({ repo, item, disabled, content, onRefresh }: {
  repo?: string; item?: SkillItem; disabled?: boolean; content?: GeneratedContent | null; onRefresh: () => void;
}) {
  const account = useApi<{current_org_id: string; organizations: {id: string; role: string}[]}>("/api/v1/me", false);
  const role = account.data?.organizations?.find(o => o.id === account.data?.current_org_id)?.role;
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const [consent, setConsent] = useState(false);
  const [message, setMessage] = useState("");
  const allowed = !account.error && role === "operator" && generationNeeded(content) && (!item || content?.private_generation_enabled === true);
  async function generate() {
    if (!allowed || inFlight.current || disabled || item || !repo) return;
    inFlight.current = true; setBusy(true); setMessage("");
    try { await apiPost("/api/v1/radar/korean-content/generate", {repo}); if (mounted.current) onRefresh(); }
    catch (e) { if (mounted.current) setMessage(e instanceof ApiError ? `${t("koreanGen.failed")} (${e.code ?? `HTTP ${e.status}`})` : t("koreanGen.uncertain")); }
    finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }
  async function generateLocal() {
    if (!allowed || inFlight.current || disabled || !item) return;
    const digest = content?.current_package_sha256 ?? "";
    inFlight.current = true; setBusy(true); setMessage("");
    try {
      await apiPost("/api/v1/skills/korean-content/generate", {
        machine_id: item.machine_id ?? "",
        source_id: item.source_id,
        name: item.name,
        package_sha256: digest,
        consent: { external_model: true },
      });
      setConsent(false);
      if (mounted.current) onRefresh();
    }
    catch (e) { if (mounted.current) setMessage(e instanceof ApiError ? `${t("koreanGen.failed")} (${e.code ?? `HTTP ${e.status}`})` : t("koreanGen.uncertain")); }
    finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }
  return <div className="work-controls">
    <button type="button" disabled={busy} onClick={onRefresh}>{t("koreanGen.refresh")}</button>
    {allowed && <button type="button" disabled={busy || disabled} onClick={() => item ? setConsent(true) : void generate()}>{t("koreanGen.generate")}</button>}
    {message && <p role="status">{message}</p>}
    {consent && <Modal title={t("koreanGen.consentTitle")} close={() => setConsent(false)}>
      <p>{t("koreanGen.consent")}</p>
      <ConsentHostLine host={content?.model_host} />
      <button type="button" disabled={busy} onClick={() => void generateLocal()}>{t("koreanGen.generate")}</button>
      <button type="button" onClick={() => setConsent(false)}>{t("common.close")}</button>
    </Modal>}
  </div>;
}
export function LocalKoreanContent({item, disabled}: {item: SkillItem; disabled?: boolean}) {
  const [tick, setTick] = useState(0);
  const params = new URLSearchParams({machine_id: item.machine_id ?? "", source_id: item.source_id, name: item.name, _r: String(tick)});
  const query = useApi<GeneratedContent>(item.machine_id ? `/api/v1/skills/korean-content?${params}` : null, false);
  return <section>
    {(!query.data || query.data.basis === "none") && item.description && <p>{item.description}</p>}
    <KoreanContent content={query.data} loading={query.loading} error={query.error} />
    <KoreanGeneration item={item} disabled={disabled} content={query.error ? null : query.data} onRefresh={() => setTick(n => n + 1)} />
  </section>;
}

