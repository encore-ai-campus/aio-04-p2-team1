import { useState } from "react";
import { hudApi } from "./api";

/** 프로바이더 배지 — 서버 icons 목록에 있는 base id는 로고 <img>,
 *  아니거나 이미지 로드 실패 시 기존 모노그램 배지로 폴백한다. */
export function ProviderBadge({
  iconId,
  icons,
  monogram,
  color,
  className = "hud-mono",
}: {
  iconId?: string;
  icons?: ReadonlySet<string>;
  monogram: string;
  color: string;
  className?: string;
}) {
  const [failed, setFailed] = useState(false);
  if (iconId && icons?.has(iconId) && !failed) {
    return (
      <img
        className={`${className} hud-logo`}
        style={{ background: "#0d1420" }}
        src={hudApi.icon(iconId)}
        alt=""
        loading="lazy"
        onError={() => setFailed(true)}
      />
    );
  }
  return (
    <span className={className} style={{ background: color }} aria-hidden="true">
      {monogram}
    </span>
  );
}
