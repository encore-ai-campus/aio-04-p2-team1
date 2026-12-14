/** 기기 코드 승인 화면의 순수 로직 — 해시 파싱·코드 정규화·오류 매핑.
 *
 * 서버 계약: user_code는 8자(혼동 문자 0/O/1/I 제외) XXXX-XXXX 표기.
 * 입력은 사람이 타이핑하므로 하이픈·공백·소문자를 허용하고 여기서 맞춘다.
 */

export const USER_CODE_LENGTH = 8;
const USER_CODE = /^[A-Z0-9]{8}$/;

/** 입력 문자열에서 코드 문자만 남긴다 — 대문자, 영숫자만. 8자 초과분은
 *  잘라내지 않는다: 잘린 앞 8자가 다른 유효 코드로 조회·승인될 수 있어
 *  초과 입력은 isCompleteUserCode가 거부해야 한다. */
export function normalizeUserCode(raw: string): string {
  return raw.toUpperCase().replace(/[^A-Z0-9]/g, "");
}

/** 표시용 하이픈 표기 — 4자 초과분에만 하이픈을 넣는다(입력 중에도 안전). */
export function formatUserCode(raw: string): string {
  const code = normalizeUserCode(raw);
  return code.length > 4 ? `${code.slice(0, 4)}-${code.slice(4)}` : code;
}

/** 조회를 보낼 수 있는 완성 코드인가. */
export function isCompleteUserCode(raw: string): boolean {
  return USER_CODE.test(normalizeUserCode(raw));
}

/** 해시 라우트에서 코드를 읽는다 — 기기 승인이 인프라 섹션으로 옮겨진 뒤에는
 *  `#infra?code=ABCD-EFGH`가 기준이고, 수집기가 이미 출력한 `#device?code=`
 *  링크도 하위 호환으로 인정한다. 그 외 라우트나 쿼리 없는 해시는 빈 문자열. */
export function deviceCodeFromHash(hash: string): string {
  const isDevice = hash === "#device" || hash.startsWith("#device?");
  const isInfra = hash === "#infra" || hash.startsWith("#infra?");
  if (!isDevice && !isInfra) return "";
  const queryStart = hash.indexOf("?");
  if (queryStart < 0) return "";
  return formatUserCode(new URLSearchParams(hash.slice(queryStart + 1)).get("code") ?? "");
}

export const DEVICE_STATUSES = ["pending", "approved", "consumed", "expired"] as const;

/** 상태 → 기존 pill 톤. 승인 대기는 waiting, 완료는 running. */
export function devicePillClass(status: string): string {
  if (status === "pending") return "waiting";
  if (status === "approved") return "running";
  if (status === "consumed") return "end";
  if (status === "expired") return "danger";
  return "start";
}

/** POST /device/verify 실패 상태 → 안내 문구 키. 404/409/410/401을 구분한다. */
export function approveErrorKey(status: number): string {
  if (status === 401) return "device.errAuth";
  if (status === 403) return "device.errForbidden";
  if (status === 404) return "device.errUnknown";
  if (status === 409) return "device.errConflict";
  if (status === 410) return "device.errExpired";
  return "device.errGeneric";
}
