/** 스킬 주제 그룹 아틀라스 — 3행 × 4열 3D 막대그래프.
 *  12개 주제 그룹(3D 그래프와 동일 분류)별 스킬 수를 격자에
 *  배치하고, 막대 앞면 높이로 수량을 나타낸다.
 *  workmateboard `artifacts/skill-topic-atlas.html` 프로토타입을 제품 데이터
 *  (groupAtlasCells)에 맞게 이식 — 다크 테마·i18n·키보드 접근성 유지.
 *  입체 측면/윗면은 시각적 깊이 표현이며, 수량은 앞면 높이만 나타낸다. */
import { useMemo, useState } from "react";
import { t } from "../../i18n";
import type { SkillItem } from "./api";
import {
  GROUP_ATLAS_CELLS,
  GROUP_ATLAS_COLS,
  groupAtlasCells,
  groupHex,
  groupLabel,
  skillTopic,
} from "./model";
import { groupOf } from "./topics";

const PAD = 18;
const CELL_W = 236;
const CELL_H = 152;
const GAP = 12;
const BAR_W = 44;
const BAR_DEPTH = 12;
const BAR_LIFT = 10;
const BAR_MAX_H = 74;
const ROWS = GROUP_ATLAS_CELLS / GROUP_ATLAS_COLS;
const VIEW_W = PAD * 2 + GROUP_ATLAS_COLS * CELL_W + (GROUP_ATLAS_COLS - 1) * GAP;
const VIEW_H = PAD * 2 + ROWS * CELL_H + (ROWS - 1) * GAP;

export function SkillsBarChart({ items }: { items: SkillItem[] }) {
  const cells = useMemo(() => groupAtlasCells(items), [items]);
  const max = useMemo(() => Math.max(1, ...cells.map((c) => c.total)), [cells]);
  const [selected, setSelected] = useState<string | null>(null);
  const selectedSkills = useMemo(
    () => (selected ? items.filter((it) => groupOf(skillTopic(it)) === selected) : []),
    [items, selected],
  );

  if (!items.length) return <p className="empty">{t("skills.empty")}</p>;

  return (
    <section className="panel skills-panel skills-atlas-panel">
      <header className="panel-head">
        <h2>{t("skills.graph.atlasTitle")}</h2>
        <small>
          {t("skills.graph.total")} {items.length}
        </small>
      </header>
      <div className="skills-atlas">
        <svg
          viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
          role="group"
          aria-label={t("skills.graph.atlasTitle")}
        >
          {cells.map((cell, i) => {
            const row = Math.floor(i / GROUP_ATLAS_COLS);
            const col = i % GROUP_ATLAS_COLS;
            const x = PAD + col * (CELL_W + GAP);
            const y = PAD + row * (CELL_H + GAP);
            const tint = groupHex(cell.key);

            const label = groupLabel(cell.key);
            const base = y + CELL_H - 24;
            const barX = x + CELL_W - 78;
            const h = Math.max(2, (cell.total / max) * BAR_MAX_H);
            const top = base - h;
            const pressed = selected === cell.key;

            return (
              <g
                key={cell.key}
                className="skills-atlas-cell"
                role="button"
                tabIndex={0}
                aria-pressed={pressed}
                aria-label={t("skills.graph.atlasCell", { topic: label, n: cell.total })}
                onClick={() => setSelected(pressed ? null : cell.key)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    setSelected(pressed ? null : cell.key);
                  }
                }}
              >
                <rect
                  className="atlas-hit"
                  x={x}
                  y={y}
                  width={CELL_W}
                  height={CELL_H}
                  fill="#071924"
                  stroke={pressed ? tint : "#17394a"}
                  strokeWidth={pressed ? 2 : 1}
                  rx={6}
                />
                <circle cx={x + 16} cy={y + 22} r={4} fill={tint} />
                {/* 그룹 색은 점으로만 표시 — 선명 팔레트 7색이 어두운 셀
                    배경(#071924)에서 4.5:1 대비 미달이라 라벨은 밝은 색 유지. */}
                <text x={x + 26} y={y + 26} fill="#edf4fa" fontSize={11} fontWeight={700}>
                  {label}
                </text>
                <text
                  x={x + 12}
                  y={y + CELL_H - 58}
                  fill="#edf4fa"
                  fontSize={28}
                  fontWeight={800}
                  style={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {cell.total}
                </text>
                {cell.disabled > 0 && (
                  <text x={x + 12 + String(cell.total).length * 17} y={y + CELL_H - 58} fill="#ff9d76" fontSize={11}>
                    {t("skills.graph.disabledShort")} {cell.disabled}
                  </text>
                )}
                <line x1={barX - 6} y1={base} x2={barX + BAR_W + BAR_DEPTH + 4} y2={base} stroke="#3a5a68" />
                <polygon
                  points={`${barX + BAR_W},${base} ${barX + BAR_W + BAR_DEPTH},${base - BAR_LIFT} ${barX + BAR_W + BAR_DEPTH},${top - BAR_LIFT} ${barX + BAR_W},${top}`}
                  fill={tint}
                  fillOpacity={0.38}
                  stroke={tint}
                  strokeOpacity={0.55}
                />
                <rect
                  className="atlas-front"
                  x={barX}
                  y={top}
                  width={BAR_W}
                  height={h}
                  fill={tint}
                  fillOpacity={0.35}
                  stroke={tint}
                  strokeWidth={1.2}
                />
                <polygon
                  className="atlas-top"
                  points={`${barX},${top} ${barX + BAR_DEPTH},${top - BAR_LIFT} ${barX + BAR_W + BAR_DEPTH},${top - BAR_LIFT} ${barX + BAR_W},${top}`}
                  fill="#9fd8e6"
                  fillOpacity={0.25}
                  stroke={tint}
                  strokeWidth={1.2}
                />
              </g>
            );
          })}
        </svg>
      </div>
      <div className="skills-atlas-foot">
        <small>{t("skills.graph.atlasHint")}</small>
        <small>{t("skills.graph.atlasScale")}</small>
      </div>
      {selected && (
        <div className="skills-atlas-selected">
          <strong>
            {t("skills.graph.atlasSelected", {
              topic: groupLabel(selected),
              n: selectedSkills.length,
            })}
          </strong>
          <ul>
            {selectedSkills.map((it) => (
              <li key={`${it.source_id}:${it.machine_id ?? ""}:${it.name}`}>
                <code>{it.name}</code>
                <span className="src">{it.source_id}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
