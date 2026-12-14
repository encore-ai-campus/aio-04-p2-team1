import { describe, expect, it } from "vitest";
import { comparisonKind, parseRadarSelection, parseSkillSelection, radarSelectionHref, resolveSkillSelection, skillDetailHref } from "./skill-navigation";
import type { SkillItem } from "../skills/api";

const selected = {machineId:"pc-a", sourceId:"agents", name:"same & 한글", packageHash:"a".repeat(64)};
const local: SkillItem = {machine_id:selected.machineId,source_id:selected.sourceId,name:selected.name,package_sha256:selected.packageHash,package_identity:"computed"};
describe("read-only Skill navigation", () => {
  it("round trips exact identifiers without delete intent", () => {
    const href = skillDetailHref(selected)!;
    expect(parseSkillSelection(href)).toEqual(selected);
    expect(href).not.toContain("delete_");
    expect(resolveSkillSelection([local,{...local,machine_id:"pc-b"},{...local,source_id:"codex"}],selected)).toBe(local);
  });
  it("rejects missing, changed and ambiguous installations", () => {
    expect(resolveSkillSelection([],selected)).toBeNull();
    expect(resolveSkillSelection([local,local],selected)).toBeNull();
    expect(resolveSkillSelection([{...local,package_sha256:"b".repeat(64)}],selected)).toBeNull();
    expect(skillDetailHref({...selected,name:"../other"})).toBeNull();
    expect(parseSkillSelection("#skills?view_name=same")).toBeNull();
  });
  it("round trips pinned Radar identity and rejects branch/path injection", () => {
    const value = {repo:"org/demo",commit:"a".repeat(40),path:"skills/한글 & test"};
    expect(parseRadarSelection(radarSelectionHref(value)!)).toEqual(value);
    for (const path of ["../secret","/abs","skills/../other","skills\\other","C:/home"]) expect(radarSelectionHref({...value,path})).toBeNull();
    expect(radarSelectionHref({...value,commit:"main"})).toBeNull();
    expect(radarSelectionHref({...value,repo:"../demo"})).toBeNull();
    expect(parseRadarSelection("#radar?repo=org/demo")).toBeNull();
  });
});
it("only calls exact computed package hashes identical; keyword relevance is advisory", () => {
  expect(comparisonKind(selected.packageHash,[local])).toBe("same");
  expect(comparisonKind("b".repeat(64),[local],1)).toBe("similar");
  expect(comparisonKind(undefined,[local])).toBe("unknown");
  expect(comparisonKind(selected.packageHash,[{...local,package_identity:"unknown"}])).toBe("unknown");
});
