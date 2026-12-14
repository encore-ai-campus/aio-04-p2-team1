/** 스킬 3D 그래프 — three.js WebGL. 주제(클러스터) × 소스(색) × 활성(밝기).
 *  노드=스킬, 색=소스(source_id), 위치=12개 주제 그룹 클러스터, 어두운 점=비활성.
 *  드래그 회전 / 휠 줌 / 유휴 자동 회전, 호버 툴팁, 클릭 → 상세 패널 콜백,
 *  선택 노드는 링으로 강조. 클러스터 중심에는 와이어 구체 + 라벨 오버레이.
 *  workmateboard v2/features/skills/graph3d.tsx 이식 — i18n/스타일만
 *  agentcenter 규약(t(), styles.css 클래스)으로 치환. */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import * as THREE from "three";
import { t } from "../../i18n";
import type { SkillItem } from "./api";
import { groupOf, OTHER_TOPIC } from "./topics";
import { assignSourceColors, groupLabel, skillEnabled, skillKey, skillTopic } from "./model";

function hash01(s: string): number {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0) % 100000;
}

interface NodeMeta {
  item: SkillItem;
  topic: string;
  source: string;
  enabled: boolean;
  key: string;
}

interface ClusterLayout {
  key: string;
  center: THREE.Vector3;
  count: number;
  radius: number;
}

interface BakedLayout {
  positions: Float32Array;
  colors: Float32Array;
  clusters: ClusterLayout[];
  indexByKey: Map<string, number>;
}

/** 레이아웃 1회 베이크 — 클러스터 중심은 피보나치 구면, 노드는 해시 지터(결정적). */
function bakeLayout(metas: NodeMeta[], colorMap: Map<string, string>): BakedLayout {
  const byTopic = new Map<string, number[]>();
  metas.forEach((m, i) => {
    const arr = byTopic.get(m.topic) || [];
    arr.push(i);
    byTopic.set(m.topic, arr);
  });
  const topicKeys = [...byTopic.keys()].sort((a, b) =>
    a === OTHER_TOPIC ? 1 : b === OTHER_TOPIC ? -1 : byTopic.get(b)!.length - byTopic.get(a)!.length,
  );
  const nClusters = Math.max(1, topicKeys.length);
  const golden = Math.PI * (3 - Math.sqrt(5));
  const R = 6.5;

  const positions = new Float32Array(metas.length * 3);
  const colors = new Float32Array(metas.length * 3);
  const clusters: ClusterLayout[] = [];
  const indexByKey = new Map<string, number>();
  const c = new THREE.Color();

  topicKeys.forEach((tk, ci) => {
    const memberIdx = byTopic.get(tk)!;
    const y = nClusters === 1 ? 0 : 1 - (ci / (nClusters - 1)) * 2;
    const rad = Math.sqrt(Math.max(0, 1 - y * y));
    const theta = golden * ci;
    const center = nClusters === 1
      ? new THREE.Vector3(0, 0, 0)
      : new THREE.Vector3(Math.cos(theta) * rad, y, Math.sin(theta) * rad).multiplyScalar(R);
    const clusterRadius = Math.min(2.6, 0.55 + Math.sqrt(memberIdx.length) * 0.28);
    clusters.push({ key: tk, center, count: memberIdx.length, radius: clusterRadius });

    for (const idx of memberIdx) {
      const m = metas[idx];
      indexByKey.set(m.key, idx);
      const jx = (hash01(`${tk}:${m.item.name}:x`) / 100000 - 0.5) * 2 * clusterRadius;
      const jy = (hash01(`${tk}:${m.item.name}:y`) / 100000 - 0.5) * 2 * clusterRadius * 0.7;
      const jz = (hash01(`${tk}:${m.item.name}:z`) / 100000 - 0.5) * 2 * clusterRadius;
      positions[idx * 3] = center.x + jx;
      positions[idx * 3 + 1] = center.y + jy;
      positions[idx * 3 + 2] = center.z + jz;
      c.set(colorMap.get(m.source) || "#888888");
      if (!m.enabled) c.multiplyScalar(0.45);
      colors[idx * 3] = c.r;
      colors[idx * 3 + 1] = c.g;
      colors[idx * 3 + 2] = c.b;
    }
  });
  return { positions, colors, clusters, indexByKey };
}

function makeDotTexture(): THREE.Texture {
  const s = 64;
  const cv = document.createElement("canvas");
  cv.width = cv.height = s;
  const ctx = cv.getContext("2d")!;
  const g = ctx.createRadialGradient(s / 2, s / 2, 0, s / 2, s / 2, s / 2);
  g.addColorStop(0, "rgba(255,255,255,1)");
  g.addColorStop(0.4, "rgba(255,255,255,0.9)");
  g.addColorStop(1, "rgba(255,255,255,0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, s, s);
  const tex = new THREE.CanvasTexture(cv);
  tex.needsUpdate = true;
  return tex;
}

export function SkillsGraph3D({
  items,
  onSelect,
  selectedKey,
}: {
  items: SkillItem[];
  onSelect?: (item: SkillItem) => void;
  selectedKey?: string | null;
}) {
  const mountRef = useRef<HTMLDivElement>(null);
  const labelRefs = useRef(new Map<string, HTMLDivElement>());
  const tipRef = useRef<HTMLDivElement | null>(null);
  const [hover, setHover] = useState<{ x: number; y: number; text: string; sub: string } | null>(null);
  const onSelectRef = useRef(onSelect);
  const selectedKeyRef = useRef(selectedKey);
  useEffect(() => {
    onSelectRef.current = onSelect;
    selectedKeyRef.current = selectedKey;
  }, [onSelect, selectedKey]);

  const metas = useMemo<NodeMeta[]>(
    () =>
      items.map((it) => ({
        item: it,
        topic: groupOf(skillTopic(it)),
        source: it.source_id,
        enabled: skillEnabled(it),
        key: skillKey(it),
      })),
    [items],
  );
  const sourceIds = useMemo(() => [...new Set(items.map((i) => i.source_id))], [items]);
  const colorMap = useMemo(() => assignSourceColors(sourceIds), [sourceIds]);
  const layout = useMemo(() => bakeLayout(metas, colorMap), [metas, colorMap]);
  // groupLabel은 호출 시점의 getLang()을 읽으므로 언어 토글에 반응한다.
  const topicText = useCallback((key: string) => groupLabel(key), []);

  useEffect(() => {
    const mount = mountRef.current;
    if (!mount || !metas.length) return;

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(55, 1, 0.1, 100);
    camera.position.set(0, 2.5, 15);

    const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.domElement.style.display = "block";
    renderer.domElement.style.width = "100%";
    renderer.domElement.style.height = "100%";
    renderer.domElement.style.cursor = "grab";
    mount.appendChild(renderer.domElement);

    const geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.BufferAttribute(layout.positions, 3));
    geo.setAttribute("color", new THREE.BufferAttribute(layout.colors, 3));
    const dotTex = makeDotTexture();
    const mat = new THREE.PointsMaterial({
      size: 0.34,
      map: dotTex,
      vertexColors: true,
      transparent: true,
      opacity: 0.95,
      depthWrite: false,
      sizeAttenuation: true,
    });
    const points = new THREE.Points(geo, mat);
    const group = new THREE.Group();
    group.add(points);

    // 클러스터 경계 — 와이어frame 저오클리 icosahedron
    const clusterGeos: THREE.BufferGeometry[] = [];
    const wireMat = new THREE.LineBasicMaterial({ color: 0x888888, transparent: true, opacity: 0.1 });
    for (const cl of layout.clusters) {
      const wg = new THREE.WireframeGeometry(new THREE.IcosahedronGeometry(cl.radius * 1.2, 1));
      clusterGeos.push(wg);
      const wire = new THREE.LineSegments(wg, wireMat);
      wire.position.copy(cl.center);
      group.add(wire);
    }

    // 선택 노드 링 — 씬 레벨에 두고 매 프레임 노드 world 좌표로 이동
    const selRing = new THREE.Mesh(
      new THREE.RingGeometry(0.28, 0.4, 24),
      new THREE.MeshBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0.9, side: THREE.DoubleSide }),
    );
    selRing.visible = false;
    scene.add(selRing);

    scene.add(group);

    const raycaster = new THREE.Raycaster();
    raycaster.params.Points.threshold = 0.6;
    const pointer = new THREE.Vector2(-10, -10);
    let hovered = -1;
    let dragging = false;
    let moved = 0;
    let lastX = 0, lastY = 0;
    let velY = 0, velX = 0;
    let lastInteract = 0;
    let raf = 0;
    let lastFrame = performance.now();

    const nodeIndexAt = (ev: PointerEvent): number => {
      const rect = renderer.domElement.getBoundingClientRect();
      pointer.x = ((ev.clientX - rect.left) / rect.width) * 2 - 1;
      pointer.y = -((ev.clientY - rect.top) / rect.height) * 2 + 1;
      raycaster.setFromCamera(pointer, camera);
      const hits = raycaster.intersectObject(points);
      return hits.length ? (hits[0].index ?? -1) : -1;
    };

    const onPointerDown = (ev: PointerEvent) => {
      dragging = true;
      moved = 0;
      lastX = ev.clientX; lastY = ev.clientY;
      velY = velX = 0;
      lastInteract = performance.now();
      renderer.domElement.setPointerCapture(ev.pointerId);
      renderer.domElement.style.cursor = "grabbing";
    };
    const onPointerMove = (ev: PointerEvent) => {
      const rect = renderer.domElement.getBoundingClientRect();
      if (dragging) {
        const dx = ev.clientX - lastX, dy = ev.clientY - lastY;
        moved += Math.abs(dx) + Math.abs(dy);
        group.rotation.y += dx * 0.005;
        group.rotation.x = Math.max(-1.2, Math.min(1.2, group.rotation.x + dy * 0.005));
        velY = dx * 0.005; velX = dy * 0.005;
        lastX = ev.clientX; lastY = ev.clientY;
        lastInteract = performance.now();
        return;
      }
      const idx = nodeIndexAt(ev);
      if (idx !== hovered) {
        hovered = idx;
        renderer.domElement.style.cursor = idx >= 0 ? "pointer" : "grab";
        if (idx >= 0) {
          const m = metas[idx];
          setHover({
            x: ev.clientX - rect.left,
            y: ev.clientY - rect.top,
            text: m.item.name,
            sub: `${topicText(m.topic)} · ${m.source}${m.enabled ? "" : ` · ${t("skills.filterDisabled")}`}`,
          });
        } else {
          setHover(null);
        }
      } else if (idx >= 0) {
        setHover((h) => (h ? { ...h, x: ev.clientX - rect.left, y: ev.clientY - rect.top } : h));
      }
    };
    const onPointerUp = (ev: PointerEvent) => {
      dragging = false;
      renderer.domElement.style.cursor = hovered >= 0 ? "pointer" : "grab";
      if (moved < 5) {
        const idx = nodeIndexAt(ev);
        if (idx >= 0) onSelectRef.current?.(metas[idx].item);
      }
    };
    const onPointerLeave = () => {
      setHover(null);
      hovered = -1;
    };
    const onWheel = (ev: WheelEvent) => {
      ev.preventDefault();
      const d = ev.deltaY > 0 ? 1.15 : 0.87;
      const len = camera.position.length() * d;
      camera.position.setLength(Math.max(7, Math.min(30, len)));
      lastInteract = performance.now();
    };

    const el = renderer.domElement;
    el.addEventListener("pointerdown", onPointerDown);
    el.addEventListener("pointermove", onPointerMove);
    el.addEventListener("pointerup", onPointerUp);
    el.addEventListener("pointerleave", onPointerLeave);
    el.addEventListener("wheel", onWheel, { passive: false });

    const resize = () => {
      const w = mount.clientWidth, h = mount.clientHeight;
      if (!w || !h) return;
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h, false);
    };
    resize();
    const ro = new ResizeObserver(resize);
    ro.observe(mount);

    const labelVec = new THREE.Vector3();
    const tick = () => {
      raf = requestAnimationFrame(tick);
      const now = performance.now();
      const dt = Math.min((now - lastFrame) / 1000, 0.05);
      lastFrame = now;
      const idle = performance.now() - lastInteract > 2500;
      if (!dragging) {
        group.rotation.y += velY;
        group.rotation.x = Math.max(-1.2, Math.min(1.2, group.rotation.x + velX));
        velY *= 0.94; velX *= 0.94;
        if (idle) group.rotation.y += dt * 0.12;
      }
      // 선택 링 — 노드 local 좌표 → group 회전을 적용한 world 좌표로 이동
      const selIdx = selectedKeyRef.current
        ? layout.indexByKey.get(selectedKeyRef.current)
        : undefined;
      if (selIdx != null) {
        selRing.visible = true;
        selRing.position.set(
          layout.positions[selIdx * 3],
          layout.positions[selIdx * 3 + 1],
          layout.positions[selIdx * 3 + 2],
        ).applyMatrix4(group.matrixWorld);
        selRing.lookAt(camera.position);
      } else {
        selRing.visible = false;
      }
      renderer.render(scene, camera);
      const placed: Array<{ l: number; t: number; r: number; b: number }> = [];
      for (const cl of layout.clusters) {
        const el2 = labelRefs.current.get(cl.key);
        if (!el2) continue;
        labelVec.copy(cl.center).applyMatrix4(group.matrixWorld).project(camera);
        const w = mount.clientWidth;
        const h = mount.clientHeight;
        const x = (labelVec.x * 0.5 + 0.5) * w;
        const y = (-labelVec.y * 0.5 + 0.5) * h;
        // 라벨이 캔버스 경계에서 잘리지 않게 가장자리로 클램프하고,
        // 중심이 화면 밖인 클러스터는 숨긴다.
        const lw = el2.offsetWidth;
        const lh = el2.offsetHeight;
        const mx = lw / 2 + 4;
        const my = lh / 2 + 4;
        const cx = Math.min(Math.max(x, mx), Math.max(mx, w - mx));
        const cy = Math.min(Math.max(y, my), Math.max(my, h - my));
        el2.style.transform = `translate(-50%,-50%) translate(${cx.toFixed(1)}px,${cy.toFixed(1)}px)`;
        let hidden = labelVec.z > 1 || x < 0 || x > w || y < 0 || y > h;
        // 라벨끼리 겹치면 뒤 라벨을 숨긴다(가독성 우선).
        if (!hidden) {
          const l = cx - lw / 2, t = cy - lh / 2, r = cx + lw / 2, b = cy + lh / 2;
          if (placed.some((p) => l < p.r && r > p.l && t < p.b && b > p.t)) hidden = true;
          else placed.push({ l, t, r, b });
        }
        el2.style.opacity = hidden ? "0" : "0.85";
      }
    };
    tick();

    return () => {
      cancelAnimationFrame(raf);
      ro.disconnect();
      el.removeEventListener("pointerdown", onPointerDown);
      el.removeEventListener("pointermove", onPointerMove);
      el.removeEventListener("pointerup", onPointerUp);
      el.removeEventListener("pointerleave", onPointerLeave);
      el.removeEventListener("wheel", onWheel);
      geo.dispose();
      mat.dispose();
      dotTex.dispose();
      wireMat.dispose();
      selRing.geometry.dispose();
      (selRing.material as THREE.Material).dispose();
      clusterGeos.forEach((g) => g.dispose());
      renderer.dispose();
      if (el.parentElement === mount) mount.removeChild(el);
    };
    // topicText/t는 안정 참조 — 재실행 없이 최신 클로저를 유지한다.
  }, [metas, layout, colorMap]);

  // 툴팁 실제 크기로 경계 클램프 — 줄바꿈으로 높이가 커져도 잘리지 않는다.
  useLayoutEffect(() => {
    const el = tipRef.current;
    const host = mountRef.current;
    if (!el || !host || !hover) return;
    const pad = 6;
    const maxLeft = Math.max(pad, host.clientWidth - el.offsetWidth - pad);
    const maxTop = Math.max(pad, host.clientHeight - el.offsetHeight - pad);
    el.style.left = `${Math.min(Math.max(pad, hover.x + 12), maxLeft)}px`;
    el.style.top = `${Math.min(Math.max(pad, hover.y + 12), maxTop)}px`;
  }, [hover]);

  if (!items.length) {
    return <p className="empty">{t("skills.empty")}</p>;
  }

  return (
    <section className="panel graph3d-panel">
      <header className="panel-head"><h2>{t("skills.tab.graph")}</h2></header>
      <div className="graph3d">
        <div ref={mountRef} className="graph3d-mount" />
        {/* 클러스터 라벨 — 위치는 RAF에서 투영 좌표로 갱신 */}
        <div className="graph3d-labels">
          {layout.clusters.map((cl) => (
            <div
              key={cl.key}
              ref={(el2) => {
                if (el2) labelRefs.current.set(cl.key, el2);
                else labelRefs.current.delete(cl.key);
              }}
              className="graph3d-label"
            >
              {topicText(cl.key)}
              <span className="graph3d-label-count">{cl.count}</span>
            </div>
          ))}
        </div>
        {/* 범례 — 소스 색상 */}
        <div className="graph3d-legend">
          {sourceIds.map((sid) => (
            <span key={sid} className="graph3d-legend-item">
              <i style={{ background: colorMap.get(sid) }} />
              {sid}
            </span>
          ))}
        </div>
        <div className="graph3d-hint">{t("skills.graph3d.hint")}</div>
        {hover && (
          <div
            ref={tipRef}
            className="graph3d-tip"
            style={{ left: hover.x + 12, top: hover.y + 12 }}
          >
            <div className="graph3d-tip-name">{hover.text}</div>
            <div className="graph3d-tip-sub">{hover.sub}</div>
          </div>
        )}
      </div>
    </section>
  );
}
