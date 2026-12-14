/** SVG 차트 공통 컴포넌트 — recharts 등 외부 의존 없이 직접 렌더링. */

export interface ChartSeries {
  name: string;
  color: string;
  /** null은 "미수집" — 선을 끊고(area 미적용) 0으로 위장하지 않는다. */
  values: (number | null)[];
  /** 점 호버 툴팁용 값 포맷터 (미지정 시 기본 숫자 표기) */
  formatPoint?: (v: number) => string;
}

interface LineChartProps {
  labels: string[];
  series: ChartSeries[];
  max: number;
  width?: number;
  height?: number;
  /** y축 눈금 라벨 포맷 */
  formatY?: (v: number) => string;
}

const PAD_L = 52;
const PAD_R = 24;
const PAD_T = 14;
const PAD_B = 30;

export function LineChart({
  labels,
  series,
  max,
  width = 520,
  height = 190,
  formatY = (v) => String(Math.round(v)),
}: LineChartProps) {
  const W = width;
  const H = height;
  const iw = W - PAD_L - PAD_R;
  const ih = H - PAD_T - PAD_B;
  const n = Math.max(...series.map((s) => s.values.length), labels.length, 2);
  const safeMax = max > 0 ? max : 1;

  const x = (i: number) => PAD_L + (i / (n - 1)) * iw;
  const y = (v: number) => PAD_T + ih - (v / safeMax) * ih;

  const pathFor = (values: (number | null)[]) => {
    let d = "";
    let pen = false;
    values.forEach((v, i) => {
      if (v == null) {
        pen = false;
        return;
      }
      d += `${pen ? "L" : "M"} ${x(i).toFixed(1)} ${y(v).toFixed(1)} `;
      pen = true;
    });
    return d.trim();
  };

  const ticks = [0, 0.2, 0.4, 0.6, 0.8, 1].map((t) => t * max);

  return (
    <svg className="chart-svg" viewBox={`0 0 ${W} ${H}`} role="img" aria-hidden="true">
      <defs>
        {series.map((item, idx) => <linearGradient key={item.name} id={`line-area-${idx}`} x2="0%" y2="100%">
          <stop stopColor={item.color} stopOpacity=".45" />
          <stop offset="1" stopColor={item.color} stopOpacity=".04" />
        </linearGradient>)}
      </defs>
      {ticks.map((t) => (
        <g key={t}>
          <line className="chart-grid" x1={PAD_L} x2={W - PAD_R} y1={y(t)} y2={y(t)} />
          <text className="chart-axis-label" x={PAD_L - 7} y={y(t) + 5} textAnchor="end">
            {formatY(t)}
          </text>
        </g>
      ))}
      <path className="chart-axis" d={`M${PAD_L} ${PAD_T}V${y(0)}H${W - PAD_R}`} />
      {labels.map((l, i) =>
        l ? (
          <text key={i} className="chart-axis-label" x={x(i)} y={H - 7} textAnchor="middle">
            {l}
          </text>
        ) : null,
      )}
      {series.map((s, idx) => {
        const d = pathFor(s.values);
        const hasNull = s.values.some((v) => v == null);
        const areaD = hasNull
          ? ""
          : `${d} L ${x(s.values.length - 1)} ${y(0)} H ${x(0)} Z`;
        const fmt = s.formatPoint ?? formatY;
        return (
          <g key={s.name}>
            {areaD ? <path d={areaD} fill={`url(#line-area-${idx})`} /> : null}
            <path className="chart-line" d={d} stroke={s.color} />
            {s.values.map((v, i) =>
              v == null ? null : (
                <circle key={i} cx={x(i)} cy={y(v)} r={3.2} fill={s.color}>
                  <title>{`${labels[i] ? `${labels[i]} · ` : ""}${s.name}: ${fmt(v)}`}</title>
                </circle>
              ),
            )}
          </g>
        );
      })}
    </svg>
  );
}

interface StackedBarsProps {
  labels: string[];
  /** id는 React key용 고유값 — name(표시명)은 중복될 수 있다. */
  series: { id?: string; name: string; color: string; values: number[] }[];
  height?: number;
  formatY?: (v: number) => string;
}

/** 일별 스택 막대 — phosphor-hud의 "14일 툴별 토큰/비용" 차트에 대응. */
export function StackedBars({
  labels,
  series,
  height = 190,
  formatY = (v) => String(Math.round(v)),
}: StackedBarsProps) {
  const W = 560;
  const H = height;
  const iw = W - PAD_L - PAD_R;
  const ih = H - PAD_T - PAD_B;
  const n = Math.max(labels.length, 2);
  const daySum = (i: number) =>
    series.reduce((acc, s) => acc + (s.values[i] ?? 0), 0);
  const max = Math.max(1, ...labels.map((_, i) => daySum(i)));
  const slot = iw / (n - 1);
  const barW = Math.min(28, slot * 0.62);
  // 마지막 막대 중심이 W-PAD_R에 놓이면 barW/2만큼 viewBox를 넘어
  // 잘린다 — 슬롯을 barW만큼 안쪽으로 당겨 양 끝 막대가 모두 들어가게 한다.
  const step = (iw - barW) / (n - 1);
  const barX = (i: number) => PAD_L + barW / 2 + i * step;
  const y = (v: number) => PAD_T + ih - (v / max) * ih;

  return (
    <svg className="chart-svg" viewBox={`0 0 ${W} ${H}`} role="img" aria-hidden="true">
      {[0, 0.25, 0.5, 0.75, 1].map((t) => (
        <g key={t}>
          <line className="chart-grid" x1={PAD_L} x2={W - PAD_R} y1={y(t * max)} y2={y(t * max)} />
          <text className="chart-axis-label" x={PAD_L - 7} y={y(t * max) + 5} textAnchor="end">
            {formatY(t * max)}
          </text>
        </g>
      ))}
      <path className="chart-axis" d={`M${PAD_L} ${PAD_T}V${y(0)}H${W - PAD_R}`} />
      {labels.map((l, i) =>
        l ? (
          <text key={i} className="chart-axis-label" x={barX(i)} y={H - 7} textAnchor="middle">
            {l}
          </text>
        ) : null,
      )}
      {labels.map((_, i) => {
        const cx = barX(i);
        let acc = 0;
        return series.map((s) => {
          const v = s.values[i] ?? 0;
          const y0 = y(acc);
          acc += v;
          const y1 = y(acc);
          if (v <= 0) return null;
          return (
            <rect
              key={`${i}-${s.id ?? s.name}`}
              x={cx - barW / 2}
              y={y1}
              width={barW}
              height={Math.max(0, y0 - y1)}
              fill={s.color}
            >
              <title>{`${s.name}: ${formatY(v)}`}</title>
            </rect>
          );
        });
      })}
    </svg>
  );
}

interface DonutProps {
  segments: { name: string; pct: number; color: string }[];
  size?: number;
  thickness?: number;
  centerTop?: string;
  centerBottom?: string;
}

export function Donut({
  segments,
  size = 128,
  thickness = 16,
  centerTop = "",
  centerBottom = "",
}: DonutProps) {
  const r = (size - thickness) / 2;
  const c = 2 * Math.PI * r;
  let offset = 0;
  return (
    <div className="donut-wrap" style={{ width: size, height: size }}>
      <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} role="img" aria-hidden="true">
        <g transform={`rotate(-90 ${size / 2} ${size / 2})`}>
          <circle
            cx={size / 2}
            cy={size / 2}
            r={r}
            fill="none"
            stroke="rgba(255,255,255,0.06)"
            strokeWidth={thickness}
          />
          {segments.map((s) => {
            const len = (s.pct / 100) * c;
            const el = (
              <circle
                key={s.name}
                cx={size / 2}
                cy={size / 2}
                r={r}
                fill="none"
                stroke={s.color}
                strokeWidth={thickness}
                strokeDasharray={`${len} ${c - len}`}
                strokeDashoffset={-offset}
                strokeLinecap="butt"
              />
            );
            offset += len;
            return el;
          })}
        </g>
      </svg>
      <div className="donut-center">
        <span>{centerBottom}</span>
        <strong>{centerTop}</strong>
      </div>
    </div>
  );
}
