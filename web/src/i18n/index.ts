/** 표시 언어(ko/en) — UI 문자열·시간 표기 로케일의 단일 기준.
 *
 * App이 useState로 구독해 토글 시 전체를 리렌더하고, 순수 함수
 * (fmtTime/model 집계/라벨 맵)는 getLang()/t()로 현재값을 읽는다.
 * 저장은 localStorage — 서버 프로필 없이 브라우저별 선호를 유지한다.
 *
 * 사전은 ./ko.ts(기준)와 ./en.ts — 키는 ko.ts를 기준으로 parity를 맞춘다.
 * 두 사전은 동적 import로 분리해 현재 언어만 초기 번들에 포함한다.
 * labelMap()은 Record형 라벨 맵을 getter로 만들어 접근 시점에 t()를
 * 호출하게 한다 — 모듈 로드 시점에 언어가 굳지 않고 토글에 반응한다.
 */
export type Lang = "ko" | "en";

const KEY = "agentcenter-lang";
let current: Lang = "ko";

try {
  const saved = window.localStorage.getItem(KEY);
  if (saved === "ko" || saved === "en") current = saved;
} catch {
  // localStorage 접근 불가(프라이빗 모드 등) — 기본값 유지
}

const dicts: Partial<Record<Lang, Record<string, string>>> = {};

/** 언어 사전 로드 — ko/en을 별도 청크로 분리하기 위해 정적 import를 쓰지 않는다. */
function loadDict(lang: Lang): Promise<Record<string, string>> {
  return lang === "ko"
    ? import("./ko").then((m) => m.ko)
    : import("./en").then((m) => m.en);
}

// 현재 언어 사전은 top-level await로 모듈 평가를 지연시켜 첫 렌더 전에
// 확보한다 — t()는 동기 API라 사전이 없으면 키를 그대로 반환하기 때문이다.
dicts[current] = await loadDict(current);
// ko는 en에 없는 키의 폴백 사전 — 백그라운드로 미리 받아 둔다.
if (current === "en") {
  void loadDict("ko").then((d) => {
    dicts.ko = d;
  });
}

export function getLang(): Lang {
  return current;
}

/** 언어 전환 전 해당 사전 로드 — setLang 호출부가 먼저 await한다. */
export async function ensureLang(lang: Lang): Promise<void> {
  if (!dicts[lang]) dicts[lang] = await loadDict(lang);
}

export function setLang(lang: Lang): void {
  current = lang;
  try {
    window.localStorage.setItem(KEY, lang);
  } catch {
    // 저장 실패해도 이번 세션 표시는 유지
  }
}

/** toLocaleString 계열에 넘길 BCP-47 태그. */
export function localeTag(): string {
  return current === "en" ? "en-US" : "ko-KR";
}

/** UI 문자열 조회 — {var} 플레이스홀더를 vars로 치환한다.
 *  en에 키가 없으면 ko로, ko에도 없으면 키 자체를 반환한다. */
export function t(key: string, vars?: Record<string, string | number>): string {
  let s = dicts[current]?.[key] ?? dicts.ko?.[key] ?? key;
  if (vars) {
    for (const [name, value] of Object.entries(vars)) {
      s = s.replaceAll(`{${name}}`, String(value));
    }
  }
  return s;
}

/** 상태값 → 표시 라벨 Record를 만든다. 각 프로퍼티는 getter라
 *  접근 시점의 언어로 t()를 평가한다(렌더 중 접근 → 토글에 반응).
 *  미등록 키는 undefined — 호출부의 `?? raw` 폴백이 그대로 동작한다. */
export function labelMap<K extends string>(
  keys: readonly K[],
  prefix: string,
): Record<K, string> {
  const map = {} as Record<K, string>;
  for (const key of keys) {
    Object.defineProperty(map, key, {
      enumerable: true,
      configurable: true,
      get: () => t(`${prefix}.${key}`),
    });
  }
  return map;
}
