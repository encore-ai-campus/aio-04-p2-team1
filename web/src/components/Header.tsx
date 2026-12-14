import { useEffect, useRef, useState } from "react";
import { useApi } from "../api/hooks";
import { useMachineDirectory } from "../features/infra/MachineDirectory";
import { t } from "../i18n";
import { Modal } from "./common";
import { Icon, LogoMark } from "./icons";

/** 로컬 수집기 다운로드 — GitHub Releases 에셋. 플랫폼 미감지 시 릴리스 페이지. */
const COLLECTOR_DOWNLOADS = {
  macos: "https://github.com/dokaeby/agentcenter/releases/download/collector-v0.3.0/agentcenter-collector-macos-universal",
  windows: "https://github.com/dokaeby/agentcenter/releases/download/collector-v0.3.0/agentcenter-collector-windows-x86_64.exe",
  linuxX64: "https://github.com/dokaeby/agentcenter/releases/download/collector-v0.3.0/agentcenter-collector-linux-x86_64",
  linuxArm: "https://github.com/dokaeby/agentcenter/releases/download/collector-v0.3.0/agentcenter-collector-linux-aarch64",
  page: "https://github.com/dokaeby/agentcenter/releases/tag/collector-v0.3.0",
};

interface CollectorTarget {
  url: string;
  os: "macOS" | "Windows" | "Linux" | "";
  apiOs: "macos" | "windows" | "linux" | "";
  arch: "x64" | "arm" | "";
}

function collectorTarget(): CollectorTarget {
  const nav = navigator as Navigator & { userAgentData?: { platform?: string } };
  const ua = `${nav.userAgentData?.platform ?? ""} ${navigator.platform ?? ""} ${navigator.userAgent}`;
  if (/windows/i.test(ua)) {
    return { url: COLLECTOR_DOWNLOADS.windows, os: "Windows", apiOs: "windows", arch: "" };
  }
  // 모바일(iOS·Android)은 데스크톱 수집기가 아니므로 릴리스 페이지로 안내
  if (/iphone|ipad|ipod|android/i.test(ua)) {
    return { url: COLLECTOR_DOWNLOADS.page, os: "", apiOs: "", arch: "" };
  }
  if (/mac/i.test(ua)) {
    return { url: COLLECTOR_DOWNLOADS.macos, os: "macOS", apiOs: "macos", arch: "" };
  }
  if (/linux/i.test(ua)) {
    return { url: COLLECTOR_DOWNLOADS.page, os: "Linux", apiOs: "linux", arch: "" };
  }
  return { url: COLLECTOR_DOWNLOADS.page, os: "", apiOs: "", arch: "" };
}

/** Linux는 에셋이 아키텍처별 — 판별 실패 시 x64로 안내한다. */
async function collectorArch(target: CollectorTarget): Promise<"x64" | "arm" | ""> {
  if (target.apiOs !== "linux") return "";
  const nav = navigator as Navigator & {
    userAgentData?: { getHighEntropyValues?: (h: string[]) => Promise<{ architecture?: string }> };
  };
  try {
    const hints = await nav.userAgentData?.getHighEntropyValues?.(["architecture"]);
    if (hints?.architecture === "arm") return "arm";
    if (hints?.architecture) return "x64";
  } catch { /* 판별 실패 */ }
  return "";
}

function saveBlob(blob: Blob, filename: string): string {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  return url;
}

/** 운영자 권한이 있으면 device-code 등록용 원클릭 스크립트를 받는다. */
async function fetchInstaller(target: CollectorTarget, arch: "x64" | "arm" | ""): Promise<Response> {
  return fetch("/api/v1/collector/installer", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ os: target.apiOs, arch }),
  });
}

interface HeaderProps {
  live: boolean;
  hours: number;
  section: string;
  alertCount: number;
  lang: "ko" | "en";
  setLive: (value: boolean) => void;
  setHours: (value: number) => void;
  onAlerts: () => void;
  onLang: (lang: "ko" | "en") => void;
  machineId?: string;
  onMachine?: (id: string) => void;
  memberId?: string;
  onMember?: (id: string) => void;
  showHours?: boolean;
  hostStatus?: { name: string; online: boolean; title?: string } | null;
}

export default function Header({ live, hours, section, alertCount, lang, setLive, setHours, onAlerts, onLang, machineId = "", onMachine, memberId = "", onMember, showHours = true, hostStatus }: HeaderProps) {
  const { items: machines } = useMachineDirectory();
  // 팀원 필터 — /org/members는 viewer 이상이면 읽을 수 있는 조직 내부 메타데이터다.
  // 비로그인·API키 컨텍스트에선 실패하며, 그 경우 목록이 비어 드롭다운이 숨겨진다.
  const members = useApi<{ items: { user_id: string; display_name: string; email: string }[] }>(
    onMember ? "/api/v1/org/members" : null, false,
  );
  // 선택지는 머신을 하나라도 소유한 팀원으로 제한 — 머신 없는 팀원을 골라도
  // 표시할 데이터가 없어 선택 의미가 없다(MonitorPage와 같은 기준).
  const ownerIds = new Set(machines.map((m) => m.owner_user_id).filter((id): id is string => Boolean(id)));
  const filterableMembers = (members.data?.items ?? []).filter((m) => ownerIds.has(m.user_id));
  // 팀원을 고르면 머신 드롭다운은 그 팀원의 머신으로 좁힌다 — 두 필터가
  // 모순되는 조합(남의 머신+본인 팀원)을 UI에서 원천 차단한다.
  const visibleMachines = memberId ? machines.filter((m) => m.owner_user_id === memberId) : machines;
  const [installOpen, setInstallOpen] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [installFailed, setInstallFailed] = useState(false);
  // 다운로드 blob URL의 지연 revoke — 언마운트 시 타이머를 지우고 즉시
  // revoke해 객체 URL이 새지 않게 한다.
  const pendingRevoke = useRef<{ url: string; timer: ReturnType<typeof setTimeout> } | null>(null);
  useEffect(() => () => {
    if (pendingRevoke.current) {
      clearTimeout(pendingRevoke.current.timer);
      URL.revokeObjectURL(pendingRevoke.current.url);
      pendingRevoke.current = null;
    }
  }, []);
  const scheduleRevoke = (url: string) => {
    if (pendingRevoke.current) {
      clearTimeout(pendingRevoke.current.timer);
      URL.revokeObjectURL(pendingRevoke.current.url);
    }
    pendingRevoke.current = {
      url,
      timer: setTimeout(() => {
        URL.revokeObjectURL(url);
        pendingRevoke.current = null;
      }, 10_000),
    };
  };
  const installTarget = installOpen ? collectorTarget() : null;

  const onCollectorDownload = async () => {
    if (!installTarget) return;
    setDownloading(true);
    setInstallFailed(false);
    try {
      // 설치 스크립트를 만들 수 없는 플랫폼(모바일 등)은 릴리스 페이지로 보낸다.
      if (!installTarget.apiOs) {
        window.location.href = installTarget.url;
        return;
      }
      const arch = await collectorArch(installTarget);
      // Linux ARM/x64를 구분하지 못하면 잘못된 바이너리를 설치하지 않는다.
      if (installTarget.apiOs === "linux" && !arch) {
        window.location.href = installTarget.url;
        return;
      }
      const res = await fetchInstaller(installTarget, arch);
      if (res.ok) {
        const name = res.headers.get("X-AgentCenter-Filename") || "install-agentcenter-collector";
        scheduleRevoke(saveBlob(await res.blob(), name));
        return;
      }
      setInstallFailed(true);
    } catch {
      setInstallFailed(true);
    } finally {
      setDownloading(false);
    }
  };
  const health = useApi<{ status: string }>("/api/v1/health", live ? 10000 : false);
  const account = useApi<{
    user: { display_name: string; email: string; role: "admin" | "lead" | "member" };
    current_org_id: string;
    organizations: { id: string; name: string; role: string }[];
  }>("/api/v1/me", false);
  // 조직 전환 — 세션의 current_org를 서버에서 바꾼 뒤 전체 리로드한다.
  // 모든 쿼리가 조직 스코프라 부분 갱신으로는 일관성을 보장할 수 없다.
  const onOrgSwitch = async (orgId: string, select: HTMLSelectElement) => {
    const current = account.data?.current_org_id ?? "";
    if (!orgId || orgId === current) return;
    try {
      const res = await fetch("/api/v1/me/current-org", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ org_id: orgId }),
      });
      if (res.ok) {
        window.location.reload();
        return;
      }
    } catch { /* 네트워크 실패 시 현재 조직 유지 */ }
    // 실패 — controlled select는 리렌더가 없으면 사용자 선택이 그대로 남으므로 되돌린다.
    select.value = current;
  };
  const onLogout = async () => {
    try {
      // 302 → '/' 를 fetch가 따라간 뒤 최종 화면으로 이동한다.
      await fetch("/api/v1/auth/logout", { method: "POST", credentials: "same-origin" });
    } finally {
      window.location.assign("/");
    }
  };
  // 설치 스크립트 다운로드는 조직 멤버(viewer+)면 허용한다 — 스크립트에 credential이
  // 없고 실제 등록은 device code 승인(멤버 개방)으로 완결된다(skill-ops-authz-v2 정합).
  // /api/v1/me는 세션 전용 — 비로그인·API 키 컨텍스트에서는 버튼을 숨긴다.
  const installRole = account.data?.organizations.find(
    (o) => o.id === account.data?.current_org_id
  )?.role;
  const canInstall = !!installRole;
  const online = !health.error && health.data?.status === "ok";
  const healthLabel = online
    ? t("header.online")
    : health.loading
      ? t("header.checking")
      : t("header.offline");

  return <header className="topbar">
    <a className="brand" href="#"><LogoMark /><span>AgentCenter</span></a>
    {account.data && (
      <button
        className="header-chip install-btn"
        type="button"
        title={canInstall ? t("header.installHint") : t("header.installMemberOnly")}
        disabled={!canInstall}
        onClick={() => setInstallOpen(true)}
      >
        <Icon name="download" size={15} />{t("header.install")}
      </button>
    )}
    <div className="office">{section}</div>
    <div className="topbar-right">
      {(account.data?.organizations?.length ?? 0) > 1 && (
        <label className="header-chip org-filter"><Icon name="layers" size={15} />
          <select
            aria-label={t("header.orgSwitch")}
            value={account.data?.current_org_id ?? ""}
            onChange={(e) => onOrgSwitch(e.target.value, e.target)}
          >
            {account.data?.organizations.map((o) => (
              <option key={o.id} value={o.id}>{o.name || o.id.slice(0, 8)}</option>
            ))}
          </select>
        </label>
      )}
      {filterableMembers.length > 1 && onMember && (
        <label className="header-chip member-filter"><Icon name="user" size={15} />
          <select aria-label={t("header.memberFilter")} value={memberId} onChange={(e) => onMember(e.target.value)}>
            <option value="">{t("header.memberAll")}</option>
            {filterableMembers.map((m) => <option key={m.user_id} value={m.user_id}>{m.display_name || m.email}</option>)}
          </select>
        </label>
      )}
      {visibleMachines.length > 1 && onMachine && (
        <label className="header-chip machine-filter"><Icon name="robot" size={15} />
          <select aria-label={t("header.machineFilter")} value={machineId} onChange={(e) => onMachine(e.target.value)}>
            <option value="">{t("header.machineAll")}</option>
            {visibleMachines.map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}
          </select>
        </label>
      )}
      <span className={`online-badge ${online ? "" : "offline"}`} role="status">
        <i />{online ? t("header.systemOk", { ms: health.latency ?? "–" }) : healthLabel}
      </span>
      {hostStatus && (
        <span className={`online-badge ${hostStatus.online ? "" : "offline"}`} title={hostStatus.title || hostStatus.name}>
          <i />{hostStatus.name} {hostStatus.online ? "온라인" : "오프라인"}
        </span>
      )}
      <button className="header-chip" type="button" role="switch" aria-label={t("header.live")} aria-checked={live} onClick={() => setLive(!live)}>
        <Icon name="refresh" size={16} />{t("header.live")} <strong>{live ? "ON" : "OFF"}</strong><i className="switch-track" />
      </button>
      {showHours && (
        <label className="header-chip period"><Icon name="calendar" size={15} />
          <select aria-label={t("header.period")} value={hours} onChange={(event) => setHours(Number(event.target.value))}>
            <option value={1}>{t("header.period1h")}</option><option value={24}>{t("header.period24h")}</option><option value={168}>{t("header.period7d")}</option>
          </select>
        </label>
      )}
      <div className="view-switch" role="group" aria-label={t("header.langToggle")} style={{ transform: "scale(0.88)", transformOrigin: "right center" }}>
        <button type="button" aria-pressed={lang === "ko"} onClick={() => onLang("ko")}>KO</button>
        <button type="button" aria-pressed={lang === "en"} onClick={() => onLang("en")}>EN</button>
      </div>
      <button className="icon-btn" aria-label={t("header.alerts", { n: alertCount })} onClick={onAlerts}><Icon name="bell" />{alertCount > 0 && <sup>{alertCount}</sup>}</button>
      {installRole && (
        <span className="header-chip" title={t("header.account")} data-testid="header-org-role">
          {installRole}
        </span>
      )}
      <details className="profile">
        <summary className="icon-btn" aria-label={t("header.account")}><Icon name="user" /></summary>
        <div className="profile-menu">
          {account.data ? (
            <span style={{ display: "flex", alignItems: "baseline", gap: 8 }}>
              <span>{account.data.user.display_name || account.data.user.email}</span>
              <small style={{ opacity: 0.7 }}>{t(`role.${account.data.user.role}`)}</small>
            </span>
          ) : <a href="/api/v1/auth/oidc/login">{t("common.login")}</a>}
          {account.data && (
            <button type="button" onClick={onLogout}>{t("header.logout")}</button>
          )}
        </div>
      </details>
    </div>
    {installTarget && (
      <Modal title={t("header.installTitle")} close={() => setInstallOpen(false)}>
        <p>{t("header.installBody")}</p>
        <p><small>{t("header.installPlatforms")}</small></p>
        {installTarget.os && (
          <p><small>{t("header.installDetected", { os: installTarget.os })}</small></p>
        )}
        <p><small>{t("header.installOneClickHint")}</small></p>
        {installTarget.os === "macOS" && (
          <p><small>{t("header.installMacBlocked")}</small></p>
        )}
        {installFailed && (
          <p className="notice" role="status">
            {t("header.installFailed")}{" "}
            <a href={installTarget.url}>{t("header.installManualLink")}</a>
          </p>
        )}
        <p>
          <button
            className="header-chip install-btn"
            type="button"
            disabled={downloading}
            onClick={onCollectorDownload}
          >
            <Icon name="download" size={15} />{t("header.installOneClick")}
          </button>
        </p>
      </Modal>
    )}
  </header>;
}
