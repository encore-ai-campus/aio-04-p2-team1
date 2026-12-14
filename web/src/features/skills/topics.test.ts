import { describe, expect, it } from "vitest";
import { classifyTopic, OTHER_TOPIC, TOPICS, TOPIC_COUNT } from "./topics";

describe("classifyTopic", () => {
  it("첫 매칭 주제를 반환한다", () => {
    expect(classifyTopic("aws-deploy-helper")).toBe("cloud");
    expect(classifyTopic("pentest-toolkit", "취약점 스캐너")).toBe("security");
    expect(classifyTopic("speckit-runner")).toBe("spec");
  });

  it("매칭 없으면 other", () => {
    expect(classifyTopic("zzz-nothing", "")).toBe(OTHER_TOPIC);
  });

  it("짧은 키워드는 단어 경계 매칭 — git이 digital에 오탐하지 않는다", () => {
    expect(classifyTopic("digital-garden", "legitimate notes")).not.toBe("devtools");
    expect(classifyTopic("git-helper", "버전 관리")).toBe("devtools");
  });

  it("description도 매칭 대상이며 300자로 절단된다", () => {
    expect(classifyTopic("misc", "aws 관련 설명")).toBe("cloud");
    const long = `x${"a".repeat(400)}aws`;
    expect(classifyTopic("misc", long)).toBe(OTHER_TOPIC);
  });

  it("대소문자를 무시한다", () => {
    expect(classifyTopic("DockerBuild")).toBe("cloud");
  });
});

describe("TOPICS", () => {
  it("아틀라스 25칸 = 주제 24개 + 기타", () => {
    expect(TOPICS).toHaveLength(24);
    expect(TOPIC_COUNT).toBe(25);
  });

  it("세분화된 주제가 각각 분류된다", () => {
    expect(classifyTopic("npm-typosquat-guard")).toBe("supplychain");
    expect(classifyTopic("oauth-session-hardening")).toBe("identity");
    expect(classifyTopic("rag-memory-helper")).toBe("retrieval");
    expect(classifyTopic("eval-benchmark-runner")).toBe("evals");
    expect(classifyTopic("k8s-deploy")).toBe("cloud");
  });

  it("모든 주제 키가 유일하고 other를 포함한 카운트가 맞다", () => {
    const keys = TOPICS.map((tp) => tp.key);
    expect(new Set(keys).size).toBe(keys.length);
    expect(TOPIC_COUNT).toBe(TOPICS.length + 1);
  });

  it("각 주제는 ko/en 라벨과 키워드를 가진다", () => {
    for (const tp of TOPICS) {
      expect(tp.ko.length).toBeGreaterThan(0);
      expect(tp.en.length).toBeGreaterThan(0);
      expect(tp.kw.length).toBeGreaterThan(0);
    }
  });
});

describe("TOPIC_GROUPS / groupOf", () => {
  it("모든 주제+other가 정확히 하나의 그룹에 속한다 (12그룹)", async () => {
    const { TOPIC_GROUPS, OTHER_TOPIC } = await import("./topics");
    expect(TOPIC_GROUPS).toHaveLength(12);
    const all = new Set<string>();
    for (const g of TOPIC_GROUPS) {
      for (const m of g.members) {
        expect(all.has(m)).toBe(false);
        all.add(m);
      }
    }
    for (const tp of TOPICS) expect(all.has(tp.key)).toBe(true);
    expect(all.has(OTHER_TOPIC)).toBe(true);
    expect(all.size).toBe(TOPICS.length + 1);
  });

  it("groupOf는 세부 주제를 그룹으로, 미등록은 other로 보낸다", async () => {
    const { groupOf } = await import("./topics");
    expect(groupOf("security")).toBe("trust");
    expect(groupOf("model")).toBe("ai");
    expect(groupOf("nope")).toBe("other");
  });
});
