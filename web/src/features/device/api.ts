import { apiPost } from "../../api/client";

/** wrong-org 안전망의 조직 힌트 — fingerprint 자체는 절대 노출되지 않는다. */
export interface CrossOrgMatch {
  organization_id: string;
  organization_name: string;
}

/** GET /api/v1/collector/device/verify 응답 — 계약 필드만 읽는다. */
export interface DeviceVerifyInfo {
  user_code: string;
  machine_name: string | null;
  machine_os: string | null;
  status: string;
  organization_id?: string;
  expires_at: string;
  requested_at: string | null;
  cross_org_matches?: CrossOrgMatch[];
}

/** POST /api/v1/collector/device/verify 응답. */
export interface DeviceApproveResult {
  status: "approved";
  machine_name: string | null;
  machine_os: string | null;
  cross_org_matches?: CrossOrgMatch[];
}

export const DEVICE_VERIFY_PATH = "/api/v1/collector/device/verify";

/** 조회 경로 — tick을 _r로 붙여 같은 코드를 강제 재조회한다(서버는
 *  알 수 없는 쿼리 파라미터를 무시한다). 명시 org이 있으면 승인 대상과
 *  같은 organization_id로 조회한다. */
export function deviceVerifyPath(code: string, tick = 0, organizationId = ""): string {
  const org = organizationId ? `&organization_id=${encodeURIComponent(organizationId)}` : "";
  const suffix = tick ? `&_r=${tick}` : "";
  return `${DEVICE_VERIFY_PATH}?code=${encodeURIComponent(code)}${org}${suffix}`;
}

/** 승인 본문 — 명시 org이 없으면 레거시 current-org 계약과 같은 형태다. */
export function deviceApprovalPayload(
  userCode: string,
  organizationId = "",
): Record<string, string> {
  const body: Record<string, string> = { user_code: userCode };
  if (organizationId) body.organization_id = organizationId;
  return body;
}

/** OIDC 로그인 후 같은 기기 코드 화면으로 돌아오는 링크. */
export function loginHref(userCode: string): string {
  return `/api/v1/auth/oidc/login?next=${encodeURIComponent(`#device?code=${userCode}`)}`;
}

export function approveDevice(userCode: string, organizationId = ""): Promise<DeviceApproveResult> {
  return apiPost<DeviceApproveResult>(DEVICE_VERIFY_PATH, deviceApprovalPayload(userCode, organizationId));
}
