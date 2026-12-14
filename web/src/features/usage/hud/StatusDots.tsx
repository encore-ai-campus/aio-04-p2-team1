import type { HudHealth } from "./api";
import { healthTone } from "./model";

/** 프로바이더 health 수준 점 — operational/degraded/partialOutage/
 *  majorOutage/maintenance 색상 + hover 요약 + statuspage 링크. */
export function HealthDot({ health }: { health?: HudHealth | null }) {
  if (!health) return null;
  const tone = healthTone(health.level);
  const label = health.summary || health.level;
  const dot = (
    <i
      className={`hud-health hud-health-${tone}`}
      title={label}
      aria-label={label}
    />
  );
  if (health.page_url) {
    return (
      <a
        className="hud-health-link"
        href={health.page_url}
        target="_blank"
        rel="noreferrer"
        title={label}
        onClick={(e) => e.stopPropagation()}
      >
        {dot}
      </a>
    );
  }
  return dot;
}
