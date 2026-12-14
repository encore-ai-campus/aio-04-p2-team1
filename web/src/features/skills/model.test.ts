import { describe, expect, it } from "vitest";
import type { SkillItem, SkillSource } from "./api";
import { filterByUser } from "../monitor/model";
import {
  applyFilters,
  assignSourceColors,
  fmtMtimeShort,
  fmtSize,
  groupSkillInstallations,
  matchesSkillKey,
  resolveInstallation,
  resolveSkillDetail,
  skillEnabled,
  skillKey,
  skillKpis,
  skillTopic,
  sourceLabel,
  topicLabel,
  groupStats,
  groupAtlasCells,
  GROUP_ATLAS_CELLS,
} from "./model";

function item(overrides: Partial<SkillItem>): SkillItem {
  return {
    source_id: "claude",
    name: "review-helper",
    description: "코드 리뷰 도우미",
    ...overrides,
  };
}

function source(overrides: Partial<SkillSource>): SkillSource {
  return { id: "claude", reachable: true, ...overrides };
}

describe("skillKey / skillEnabled", () => {
  it("키는 machine+source+name 복합이다", () => {
    expect(skillKey(item({ machine_id: "m1" }))).not.toBe(skillKey(item({ machine_id: "m2" })));
    expect(skillKey(item({}))).toBe(skillKey(item({})));
  });

  it("enabled undefined는 활성으로 본다", () => {
    expect(skillEnabled(item({}))).toBe(true);
    expect(skillEnabled(item({ enabled: false }))).toBe(false);
    expect(skillEnabled(item({ enabled: true }))).toBe(true);
  });
});

describe("groupStats", () => {
  it("그룹별 total/enabled/disabled/bySource를 집계하고 other는 마지막", () => {
    const rows = groupStats([
      item({ name: "aws-deploy", source_id: "s1" }),
      item({ name: "pentest-x", source_id: "s2", enabled: false }),
      item({ name: "zzzzz", source_id: "s1" }), // other
      item({ name: "aws-cost", source_id: "s2" }),
    ]);
    expect(rows.at(-1)?.key).toBe("other");
    const cloud = rows.find((r) => r.key === "cloud");
    const trust = rows.find((r) => r.key === "trust");
    expect(cloud?.total).toBe(2);
    expect(cloud?.bySource.get("s1")).toBe(1);
    expect(trust?.disabled).toBe(1);
    // 총계 내림차순 — other 제외
    const nonOther = rows.filter((r) => r.key !== "other");
    for (let i = 1; i < nonOther.length; i++) {
      expect(nonOther[i - 1]!.total).toBeGreaterThanOrEqual(nonOther[i]!.total);
    }
  });
});

describe("topicLabel", () => {
  it("알려진 키는 ko 라벨, 미등록 키는 other 라벨", () => {
    expect(topicLabel("security")).toBe("보안");
    expect(topicLabel("nope")).toBe("기타");
  });
});

describe("skillTopic", () => {
  it("분류 결과는 topics.classifyTopic과 동일", () => {
    expect(skillTopic(item({ name: "docker-helper" }))).toBe("cloud");
    expect(skillTopic(item({ name: "random", description: "nothing" }))).toBe("other");
  });
});

describe("applyFilters", () => {
  const items = [
    item({ name: "alpha", source_id: "s1", enabled: true }),
    item({ name: "beta", source_id: "s2", enabled: false, description: "aws deploy" }),
  ];

  it("필터 없음이면 전부", () => {
    expect(applyFilters(items, {})).toHaveLength(2);
  });

  it("enabled 필터", () => {
    expect(applyFilters(items, { enabled: "true" }).map((i) => i.name)).toEqual(["alpha"]);
    expect(applyFilters(items, { enabled: "false" }).map((i) => i.name)).toEqual(["beta"]);
    expect(applyFilters(items, { enabled: "all" })).toHaveLength(2);
  });

  it("source 필터", () => {
    expect(applyFilters(items, { source: "s2" }).map((i) => i.name)).toEqual(["beta"]);
  });

  it("q는 name/description/relpath 부분일치(대소문자 무시)", () => {
    expect(applyFilters(items, { q: "AWS" }).map((i) => i.name)).toEqual(["beta"]);
    expect(applyFilters(items, { q: "  " })).toHaveLength(2);
    expect(applyFilters(items, { q: "zzz" })).toHaveLength(0);
  });
});

describe("filterByUser with skill rows", () => {
  const owners = new Map([["m1", "u1"], ["m2", "u2"]]);

  it("빈 userId는 전체를 반환한다", () => {
    const rows = [item({ machine_id: "m1" }), item({ machine_id: "m2" })];
    expect(filterByUser(rows, owners, "")).toHaveLength(2);
  });

  it("머신 소유자와 일치하는 스킬만 남긴다", () => {
    const rows = [
      item({ machine_id: "m1", name: "owned" }),
      item({ machine_id: "m2", name: "other-user" }),
    ];
    expect(filterByUser(rows, owners, "u1").map((row) => row.name)).toEqual(["owned"]);
  });

  it("소유자 없는 머신·머신 없는 스킬은 사용자 뷰에서 제외된다", () => {
    const rows = [
      item({ machine_id: "unowned", name: "unowned-machine" }),
      item({ machine_id: undefined, name: "no-machine" }),
    ];
    expect(filterByUser(rows, owners, "u1")).toHaveLength(0);
    expect(filterByUser(rows, owners, "")).toHaveLength(2);
  });

  it("사용자 필터 후 그룹핑하면 그룹이 소유자를 섞지 않는다", () => {
    const digest = "c".repeat(64);
    const rows = [
      item({ machine_id: "m1", source_id: "claude", package_sha256: digest }),
      item({ machine_id: "m1", source_id: "agents", package_sha256: digest }),
      item({ machine_id: "m2", source_id: "claude", package_sha256: digest }),
    ];
    const grouped = groupSkillInstallations(filterByUser(rows, owners, "u1"));
    expect(grouped).toHaveLength(1);
    expect(grouped[0]!.machine_id).toBe("m1");
    expect(grouped[0]!.groupSize).toBe(2);
    expect(grouped[0]!.installations!.every((row) => row.machine_id === "m1")).toBe(true);
  });

  it("검색·소스·활성·머신·주제 필터와 함께 적용된다", () => {
    const rows = [
      item({ machine_id: "m1", source_id: "claude", name: "security target", enabled: true }),
      item({ machine_id: "m1", source_id: "claude", name: "security disabled", enabled: false }),
      item({ machine_id: "m1", source_id: "codex", name: "security wrong-source", enabled: true }),
      item({ machine_id: "m2", source_id: "claude", name: "security wrong-owner", enabled: true }),
    ];
    const scoped = applyFilters(filterByUser(rows, owners, "u1"), { q: "security", source: "claude", enabled: "true" })
      .filter((row) => row.machine_id === "m1");
    expect(applyFilters(scoped, { topic: "security" }).map((row) => row.name)).toEqual(["security target"]);
  });
});

describe("skillKpis", () => {
  it("활성/비활성/소스/ops_pending 집계", () => {
    const k = skillKpis(
      [item({}), item({ enabled: false }), item({ source_id: "s2" })],
      [source({}), source({ id: "s2" }), source({ id: "s3", reachable: false })],
      4,
    );
    expect(k).toEqual({ total: 3, enabled: 2, disabled: 1, sources: 3, opsPending: 4 });
  });
});

describe("fmtSize", () => {
  it("단위 변환과 폴백", () => {
    expect(fmtSize(512)).toBe("512 B");
    expect(fmtSize(2048)).toBe("2.0 KB");
    expect(fmtSize(3 * 1024 * 1024)).toBe("3.0 MB");
    expect(fmtSize(undefined)).toBe("–");
    expect(fmtSize(-1)).toBe("–");
  });
});

describe("fmtMtimeShort", () => {
  it("유효 ISO는 MM.DD HH:mm 형태, 무효/없음은 –", () => {
    expect(fmtMtimeShort("2026-12-04T13:39:32+09:00")).toMatch(/^[\d.\s:]+$/);
    expect(fmtMtimeShort("2026-12-04T13:39:32+09:00")).not.toContain("32");
    expect(fmtMtimeShort(undefined)).toBe("–");
    expect(fmtMtimeShort("not-a-date")).toBe("–");
  });
});

describe("sourceLabel", () => {
  it("machine_name이 있으면 병기", () => {
    expect(sourceLabel(source({ id: "claude", machine_name: "dev-pc" }))).toBe("claude · dev-pc");
    expect(sourceLabel(source({ id: "claude" }))).toBe("claude");
    expect(sourceLabel(source({ id: "claude", machine_name: "claude" }))).toBe("claude");
  });
});

describe("assignSourceColors", () => {
  it("정렬된 id에 순환 배정 — 결정적", () => {
    const a = assignSourceColors(["b", "a"]);
    const b = assignSourceColors(["a", "b"]);
    expect(a.get("a")).toBe(b.get("a"));
    expect(a.get("a")).not.toBe(a.get("b"));
    expect(assignSourceColors([]).size).toBe(0);
  });
});

describe("groupSkillInstallations", () => {
  const DIGEST = "a".repeat(64);

  it("같은 머신·같은 digest 설치는 한 카드로 묶고 전체 설치를 보존한다", () => {
    const rows = [
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST }),
      item({ source_id: "agents", machine_id: "m1", package_sha256: DIGEST }),
      item({ source_id: "devin", machine_id: "m1", package_sha256: DIGEST }),
    ];
    const grouped = groupSkillInstallations(rows);
    expect(grouped).toHaveLength(1);
    expect(grouped[0]!.groupSize).toBe(3);
    expect(grouped[0]!.installations!.map((i) => i.source_id)).toEqual(["claude", "agents", "devin"]);
  });

  it("머신이 다르면 같은 digest도 합치지 않는다", () => {
    const rows = [
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST }),
      item({ source_id: "claude", machine_id: "m2", package_sha256: DIGEST }),
    ];
    const grouped = groupSkillInstallations(rows);
    expect(grouped).toHaveLength(2);
    // 단일 설치 카드는 입력 객체 그대로(참조 동일) — 그룹 필드 없음.
    expect(grouped[0]).toBe(rows[0]);
    expect(grouped[0]!.groupSize).toBeUndefined();
    expect(grouped[0]!.installations).toBeUndefined();
  });

  it("digest가 없거나 다르면 묶지 않는다", () => {
    const grouped = groupSkillInstallations([
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST }),
      item({ source_id: "agents", machine_id: "m1", package_sha256: "b".repeat(64) }),
      item({ source_id: "devin", machine_id: "m1" }),
      item({ source_id: "codex", machine_id: "m1", package_sha256: "" }),
    ]);
    expect(grouped).toHaveLength(4);
  });

  it("primary는 활성 설치를 우선하고 카드 필드는 primary 것이다", () => {
    const grouped = groupSkillInstallations([
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST, enabled: false }),
      item({ source_id: "agents", machine_id: "m1", package_sha256: DIGEST, enabled: true }),
    ]);
    expect(grouped[0]!.source_id).toBe("agents");
    // 모두 비활성이면 입력 첫 행이 primary — 결정적.
    const allDisabled = groupSkillInstallations([
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST, enabled: false }),
      item({ source_id: "agents", machine_id: "m1", package_sha256: DIGEST, enabled: false }),
    ]);
    expect(allDisabled[0]!.source_id).toBe("claude");
  });

  it("matchesSkillKey는 그룹 내 비primary 설치 키에도 매칭된다", () => {
    const grouped = groupSkillInstallations([
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST }),
      item({ source_id: "agents", machine_id: "m1", package_sha256: DIGEST }),
    ])[0]!;
    expect(matchesSkillKey(grouped, skillKey(grouped))).toBe(true);
    expect(matchesSkillKey(grouped, skillKey(grouped.installations![1]!))).toBe(true);
    expect(matchesSkillKey(grouped, "m1 devin other")).toBe(false);
    expect(matchesSkillKey(grouped, null)).toBe(false);
    // 비그룹 항목은 자기 키만 매칭된다.
    expect(matchesSkillKey(item({ source_id: "claude" }), skillKey(item({ source_id: "claude" })))).toBe(true);
  });

  it("resolveInstallation은 키가 지목하는 설치 행을 정확히 고른다", () => {
    const grouped = groupSkillInstallations([
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST }),
      item({ source_id: "agents", machine_id: "m1", package_sha256: DIGEST }),
    ])[0]!;
    // primary 키 → primary 설치 행(원본 row).
    expect(resolveInstallation(grouped, skillKey(grouped))).toBe(grouped.installations![0]);
    // 비primary 키 → 그 설치 행 — op이 정확한 소스에 적용된다.
    expect(resolveInstallation(grouped, skillKey(grouped.installations![1]!))).toBe(grouped.installations![1]);
    // 모르는 키/널 → 카드 그대로.
    expect(resolveInstallation(grouped, "m1 devin x")).toBe(grouped);
    expect(resolveInstallation(grouped, null)).toBe(grouped);
    // 비그룹 항목은 항상 자기 자신.
    const single = item({ source_id: "claude" });
    expect(resolveInstallation(single, skillKey(single))).toBe(single);
  });

  it("resolveSkillDetail은 비primary 설치 키로 선택돼도 캐시를 재사용한다", () => {
    const grouped = groupSkillInstallations([
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST }),
      item({ source_id: "agents", machine_id: "m1", package_sha256: DIGEST }),
    ])[0]!;
    const nonPrimaryKey = skillKey(grouped.installations![1]!);
    expect(resolveSkillDetail(nonPrimaryKey, null, grouped, true, false)).toBe(grouped);
    expect(resolveSkillDetail(nonPrimaryKey, null, grouped, false, false)).toBeNull();
  });

  it("applyFilters는 그룹 카드 타입과 첨부 필드를 보존한다", () => {
    const grouped = groupSkillInstallations([
      item({ source_id: "claude", machine_id: "m1", package_sha256: DIGEST }),
      item({ source_id: "agents", machine_id: "m1", package_sha256: DIGEST }),
    ]);
    const filtered = applyFilters(grouped, {});
    expect(filtered[0]!.groupSize).toBe(2);
    expect(filtered[0]!.installations).toHaveLength(2);
  });
});

describe("groupAtlasCells", () => {
  it("always renders the fixed 12-group grid in TOPIC_GROUPS order", () => {
    const cells = groupAtlasCells([
      item({ name: "security-hunt", description: "owasp pentest" }),
      item({ name: "cloud-deploy", description: "kubernetes terraform" }),
    ]);
    expect(cells).toHaveLength(GROUP_ATLAS_CELLS);
    expect(GROUP_ATLAS_CELLS).toBe(12);
    // 그룹 키 → 세부 주제 집계: security→trust, cloud→cloud.
    expect(cells.find((c) => c.key === "trust")?.total).toBe(1);
    expect(cells.find((c) => c.key === "cloud")?.total).toBe(1);
    expect(cells.find((c) => c.key === "testing")?.total).toBe(0); // 데이터 없는 그룹도 0
    expect(cells.at(-1)?.key).toBe("other");
  });

  it("merges same-group skills into one cell", () => {
    const cells = groupAtlasCells([
      item({ name: "security-audit", description: "security review" }),
      item({ name: "security-hunt", description: "pentest" }),
      item({ name: "misc-helper", description: "zzz" }),
    ]);
    expect(cells.find((c) => c.key === "trust")?.total).toBe(2);
    const other = cells.at(-1);
    expect(other?.key).toBe("other");
    expect(other?.total).toBe(1);
  });
});
