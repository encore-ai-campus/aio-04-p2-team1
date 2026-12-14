import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import TaskList from "./TaskList";

const collected = {
  collection_state: "collected",
  agent_client: "omp",
  phases: [
    {
      name: "Backend",
      tasks: [
        { content: "Enforce verified email", status: "completed" },
        { content: "Expose tasks API", status: "in_progress" },
        { content: "Wire polling", status: "pending" },
      ],
    },
    {
      name: "Cleanup",
      tasks: [
        { content: "Remove obsolete branch", status: "abandoned" },
        { content: "Investigate native state", status: "paused" },
      ],
    },
  ],
  progress: { done: 2, total: 5 },
  truncated: false,
};

describe("TaskList", () => {
  it("renders collected phases with progress counts and per-status styles", () => {
    const html = renderToStaticMarkup(<TaskList data={collected} />);

    expect(html).toContain("작업 목록");
    expect(html).toContain("2/5");
    expect(html).toContain("Backend");
    expect(html).toContain("1/3");
    expect(html).toContain("Cleanup");
    expect(html).toContain("1/2");
    expect(html).toContain("Enforce verified email");
    expect(html).toContain("Expose tasks API");
    expect(html).toContain("Wire polling");
    expect(html).toContain("Remove obsolete branch");
    expect(html).toContain("Investigate native state");
    expect(html).toContain("task-status-completed");
    expect(html).toContain("task-status-in-progress");
    expect(html).toContain("task-status-pending");
    expect(html).toContain("task-status-abandoned");
    expect(html).toContain("task-status-unknown");
    expect(html).toContain("paused");
  });

  it("renders a collected empty list as cleared, not as unavailable", () => {
    const html = renderToStaticMarkup(
      <TaskList data={{ collection_state: "collected", phases: [], progress: { done: 0, total: 0 } }} />,
    );
    expect(html).toContain("목록이 비워졌습니다.");
    expect(html).not.toContain("수집된 작업 목록이 없습니다.");
  });

  it("renders all-empty phases as cleared, not as a 0/0 checklist", () => {
    // omp가 목록을 통째로 비우면 phases에 빈 phase만 남는다 — 이것을
    // 0/0 체크리스트로 렌더하면 SC-003(비워짐과 미수집 구분) 위반.
    const html = renderToStaticMarkup(
      <TaskList
        data={{
          collection_state: "collected",
          phases: [{ name: "Tasks", tasks: [] }],
          progress: { done: 0, total: 0 },
        }}
      />,
    );
    expect(html).toContain("목록이 비워졌습니다.");
    expect(html).not.toContain("task-phase");
  });

  it("renders mixed empty and non-empty phases normally, not as cleared", () => {
    // every() 오탐 방지 — 한 phase라도 task가 있으면 체크리스트 렌더.
    const html = renderToStaticMarkup(
      <TaskList
        data={{
          collection_state: "collected",
          phases: [
            { name: "Empty", tasks: [] },
            { name: "Active", tasks: [{ content: "real-work", status: "pending" }] },
          ],
          progress: { done: 0, total: 1 },
        }}
      />,
    );
    expect(html).not.toContain("목록이 비워졌습니다.");
    expect(html).toContain("real-work");
  });

  it("renders not_available without asserting a cause", () => {
    const html = renderToStaticMarkup(
      <TaskList data={{ collection_state: "not_available", phases: null, progress: null }} />,
    );
    expect(html).toContain("수집된 작업 목록이 없습니다.");
    expect(html).not.toContain("구버전");
    expect(html).not.toContain("사용하지 않");
  });

  it("renders unsupported separately from not_available", () => {
    const html = renderToStaticMarkup(
      <TaskList data={{ collection_state: "unsupported", phases: null, progress: null }} />,
    );
    expect(html).toContain("이 에이전트는 작업 목록 수집을 지원하지 않습니다.");
    expect(html).not.toContain("수집된 작업 목록이 없습니다.");
  });

  it("renders malformed data as unavailable for display without throwing", () => {
    const html = renderToStaticMarkup(
      <TaskList data={{ collection_state: "collected", phases: [{ name: "Broken" }] }} />,
    );
    expect(html).toContain("작업 목록을 표시할 수 없습니다.");
  });

  it("shows a truncation notice when the server clipped the snapshot", () => {
    const html = renderToStaticMarkup(<TaskList data={{ ...collected, truncated: true }} />);
    expect(html).toContain("작업 목록이 길어 일부만 표시합니다.");
  });
});
