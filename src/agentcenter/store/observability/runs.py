# mypy: disable-error-code="attr-defined"
"""RunsMixin — runs 저장소 (spec 005, 07_DB §7).

observability 패키지 분할의 일부 — 실행 투영·terminal 가드·목록/통계."""
from __future__ import annotations

import json
from typing import Any

from ..util import _clamp_limit, _iso, _now
from ._common import _REVIEW_THREAD_SQL, _UNSET, _new_id


class RunsMixin:
    # ---- runs ----

    @staticmethod
    def _run_filters(
        sql: str,
        params: list[Any],
        *,
        session_id: str = "",
        project_id: str = "",
        machine_id: str = "",
        status: str = "",
        model: str = "",
        observed_from: str = "",
        observed_to: str = "",
        statuses: tuple[str, ...] = (),
        observed_before: str = "",
        exclude_session_ended: bool = False,
    ) -> str:
        """runs 목록/통계 공통 필터 — list_runs와 run_stats가 공유한다."""
        if session_id:
            sql += " AND r.session_id=?"
            params.append(session_id)
        if project_id:
            sql += " AND s.project_id=?"
            params.append(project_id)
        if machine_id:
            sql += " AND a.machine_id=?"
            params.append(machine_id)
        if status:
            sql += " AND r.status=?"
            params.append(status)
        if model:
            sql += " AND (r.requested_model LIKE ? OR r.response_model LIKE ?)"
            like = f"%{model}%"
            params += [like, like]
        if observed_from:
            sql += " AND r.last_observed_at >= ?"
            params.append(observed_from)
        if observed_to:
            sql += " AND r.last_observed_at <= ?"
            params.append(observed_to)
        if statuses:
            sql += f" AND r.status IN ({','.join('?' * len(statuses))})"
            params.extend(statuses)
        if observed_before:
            # 마지막 활동 = last_observed_at(이벤트 투영마다 갱신), 미기록
            # 행은 updated_at으로 폴백 — 빈 문자열은 어떤 cutoff보다 작아
            # COALESCE로 반드시 폴백하게 한다.
            sql += (
                " AND COALESCE(NULLIF(r.last_observed_at,''), r.updated_at) < ?"
            )
            params.append(observed_before)
        if exclude_session_ended:
            # 세션이 종료된 run은 "정체"가 아니라 수명 종료된 것이다.
            # (session_ended는 run 상태를 바꾸지 않으므로 status만으로는 제외 불가)
            sql += " AND (s.ended_at IS NULL OR s.ended_at = '')"
        return sql

    _RUN_JOINS = (
        " FROM runs r"
        " JOIN agent_sessions s ON s.id = r.session_id"
        " JOIN agents a ON a.id = s.agent_id"
    )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(r) if r else None

    def get_run_by_external(
        self, organization_id: str, session_id: str, external_run_id: str
    ) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM runs WHERE organization_id=? AND session_id=?"
            " AND external_run_id=?",
            (organization_id, session_id, external_run_id),
        ).fetchone()
        return dict(r) if r else None

    # ---- run_task_states (spec 014) ----

    @staticmethod
    def _task_counts(phases: list[dict[str, Any]]) -> tuple[int, int]:
        """(total, done) — done은 completed+abandoned(omp closed 정의)."""
        total = 0
        done = 0
        for phase in phases:
            tasks = phase.get("tasks") if isinstance(phase, dict) else None
            if not isinstance(tasks, list):
                continue
            total += len(tasks)
            done += sum(
                1
                for task in tasks
                if isinstance(task, dict)
                and task.get("status") in {"completed", "abandoned"}
            )
        return total, done

    def get_run_task_state(self, run_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM run_task_states WHERE run_id=?", (run_id,)
        ).fetchone()
        return dict(r) if r else None

    def upsert_run_task_state(
        self,
        organization_id: str,
        *,
        run_id: str,
        agent_vocab: str = "",
        fingerprint: str,
        phases: list[dict[str, Any]],
        truncated: bool | int = False,
        occurred_at: str,
        source_observed_at: str = "",
        last_event_id: str = "",
    ) -> dict[str, Any] | None:
        """run_task_states 최신 스냅샷 투영 — data-model 전이 규칙 4개.

        규칙은 INSERT ... ON CONFLICT의 UPDATE WHERE로 원자적으로 강제한다:
        1. 행이 없으면 삽입, 2. fingerprint가 같으면 무시,
        3. incoming occurred_at >= 현재 occurred_at이면 갱신,
        4. 더 과거면 투영 불변(이력은 events에 별도 보존).
        반환은 갱신 여부와 무관한 현재 투영 행이다."""
        phases_json = json.dumps(phases, ensure_ascii=False, separators=(",", ":"))
        task_total, task_done = self._task_counts(phases)
        now = _iso(_now())
        truncated_int = 1 if truncated else 0
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO run_task_states("
                "run_id,organization_id,agent_vocab,fingerprint,phases_json,"
                "truncated,task_total,task_done,occurred_at,source_observed_at,"
                "last_event_id,updated_at,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(run_id) DO UPDATE SET"
                " organization_id=excluded.organization_id,"
                " agent_vocab=excluded.agent_vocab,"
                " fingerprint=excluded.fingerprint,"
                " phases_json=excluded.phases_json,"
                " truncated=excluded.truncated,"
                " task_total=excluded.task_total,"
                " task_done=excluded.task_done,"
                " occurred_at=excluded.occurred_at,"
                " source_observed_at=excluded.source_observed_at,"
                " last_event_id=excluded.last_event_id,"
                " updated_at=excluded.updated_at"
                " WHERE run_task_states.fingerprint<>excluded.fingerprint"
                " AND run_task_states.occurred_at<=excluded.occurred_at",
                (
                    run_id,
                    organization_id,
                    agent_vocab,
                    fingerprint,
                    phases_json,
                    truncated_int,
                    task_total,
                    task_done,
                    occurred_at,
                    source_observed_at,
                    last_event_id,
                    now,
                    now,
                ),
            )
        return self.get_run_task_state(run_id)

    def reproject_task_states(self) -> dict[str, int]:
        """events의 task_snapshot 이력에서 run_task_states 투영을 재구축한다 (spec 014 T028).

        data-model §버전 스큐 — 구 서버가 이벤트를 이력으로만 저장한 뒤 서버가
        업그레이드된 경우의 1회성 절차다. occurred_at ASC(receive_cursor tiebreak)
        순으로 replay하므로 run별 최신 상태가 마지막에 이기고, upsert의 전이 규칙이
        순서 흔들림과 이미 최신인 투영을 방어하므로 멱등이다.
        미해석(resolved_run_id 없음)·비JSON·필수 구조(fingerprint/phases)가 빠진
        이벤트는 건너뛴다. 구 서버 이력은 검증을 거치지 않은 원시 payload일 수
        있으나, 화이트리스트는 수집기 측 계약(FR-012)이므로 최소 구조 확인만 둔다.
        """
        rows = self._conn.execute(
            "SELECT id, organization_id, resolved_run_id, occurred_at, payload"
            " FROM events"
            " WHERE type='task_snapshot' AND resolved_run_id<>''"
            " ORDER BY occurred_at ASC, receive_cursor ASC"
        ).fetchall()
        stats = {"scanned": 0, "projected": 0, "skipped": 0}
        for row in rows:
            stats["scanned"] += 1
            try:
                payload = json.loads(str(row["payload"] or ""))
            except (TypeError, ValueError):
                payload = None
            if not isinstance(payload, dict):
                stats["skipped"] += 1
                continue
            fingerprint = payload.get("fingerprint")
            phases = payload.get("phases")
            if not isinstance(fingerprint, str) or not isinstance(phases, list):
                stats["skipped"] += 1
                continue
            agent_vocab = payload.get("agent_vocab")
            source_observed_at = payload.get("source_observed_at")
            self.upsert_run_task_state(
                str(row["organization_id"]),
                run_id=str(row["resolved_run_id"]),
                agent_vocab=agent_vocab if isinstance(agent_vocab, str) else "",
                fingerprint=fingerprint,
                phases=phases,
                truncated=payload.get("truncated") is True,
                occurred_at=str(row["occurred_at"] or ""),
                source_observed_at=(
                    source_observed_at if isinstance(source_observed_at, str) else ""
                ),
                last_event_id=str(row["id"]),
            )
            stats["projected"] += 1
        return stats

    def list_run_task_progress(
        self, organization_id: str, run_ids: list[str]
    ) -> dict[str, dict[str, int] | None]:
        """Run 목록용 작업 진행률 일괄 조회 — runs LEFT JOIN 단일 쿼리.

        반환은 {run_id: {"done","total"} | None}. 투영 행이 없는 기존 Run은
        None(미표시), 존재하지 않는 Run id는 키 자체가 없다. per-row 조회를
        금지한 data-model §조회를 위해 목록 라우터는 이 배치만 사용해야 한다."""
        ids = [str(rid) for rid in run_ids if str(rid)]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = self._conn.execute(
            "SELECT r.id AS run_id, t.task_done AS task_done,"  # noqa: S608 — 고정 SQL + 바인딩
            " t.task_total AS task_total"
            " FROM runs r"
            " LEFT JOIN run_task_states t ON t.run_id=r.id"
            f" WHERE r.organization_id=? AND r.id IN ({marks})",
            [organization_id, *ids],
        ).fetchall()
        out: dict[str, dict[str, int] | None] = {}
        for row in rows:
            if row["task_total"] is None:
                out[str(row["run_id"])] = None
            else:
                out[str(row["run_id"])] = {
                    "done": int(row["task_done"] or 0),
                    "total": int(row["task_total"] or 0),
                }
        return out

    def create_run(
        self,
        organization_id: str,
        *,
        session_id: str,
        external_run_id: str,
        snapshot_id: str = "",
        requested_model: str | None = None,
        response_model: str | None = None,
        model_evidence: str = "unknown",
        status: str = "unknown",
        last_source_epoch: str = "",
        last_source_sequence: int | None = None,
        last_observed_at: str = "",
    ) -> dict[str, Any]:
        rid = _new_id()
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO runs(id,organization_id,session_id,external_run_id,"
                "snapshot_id,requested_model,response_model,model_evidence,status,"
                "last_source_epoch,last_source_sequence,last_observed_at,version,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid,
                    organization_id,
                    session_id,
                    external_run_id,
                    snapshot_id,
                    requested_model,
                    response_model,
                    model_evidence,
                    status,
                    last_source_epoch,
                    last_source_sequence,
                    last_observed_at,
                    1,
                    now,
                    now,
                ),
            )
        row = self.get_run(rid)
        assert row is not None
        return row

    def update_run_projection(
        self,
        run_id: str,
        *,
        status: str | None = None,
        last_source_epoch: str | None = None,
        last_source_sequence: int | None = _UNSET,
        last_observed_at: str | None = None,
        requested_model: Any = _UNSET,
        response_model: Any = _UNSET,
        model_evidence: str | None = None,
        snapshot_id: str | None = None,
        reasoning_effort: Any = _UNSET,
    ) -> dict[str, Any] | None:
        """Run 투영 갱신 — terminal 불변은 호출부(서비스) 판정 + 이 UPDATE의
        CAS 가드가 이중으로 강제한다.

        status를 설정하는 경우 WHERE에 `status NOT IN (terminal) OR
        status=<신규값>`을 추가한다 — 이미 terminal인 행의 status 변경은
        rowcount=0으로 차단되고 현재 행을 그대로 반환한다(동시 이벤트가
        terminal 상태를 덮어쓰지 못한다). 동일 status 재기록은 멱등
        재투영으로 허용한다.

        last_source_sequence/requested_model/response_model은 _UNSET이면
        변경하지 않고, 명시 값(None 포함)이면 덮어쓴다 — response_model의
        명시 NULL은 "미수집" 보존에 필요하다."""
        now = _iso(_now())
        sets = ["version=version+1", "updated_at=?"]
        params: list[Any] = [now]
        if status is not None:
            sets.append("status=?")
            params.append(status)
        if last_source_epoch is not None:
            sets.append("last_source_epoch=?")
            params.append(last_source_epoch)
        if last_source_sequence is not _UNSET:
            sets.append("last_source_sequence=?")
            params.append(last_source_sequence)
        if last_observed_at is not None:
            sets.append("last_observed_at=?")
            params.append(last_observed_at)
        if requested_model is not _UNSET:
            sets.append("requested_model=?")
            params.append(requested_model)
        if response_model is not _UNSET:
            sets.append("response_model=?")
            params.append(response_model)
        if model_evidence is not None:
            sets.append("model_evidence=?")
            params.append(model_evidence)
        if reasoning_effort is not _UNSET:
            sets.append("reasoning_effort=?")
            params.append(reasoning_effort)
        if snapshot_id is not None:
            sets.append("snapshot_id=?")
            params.append(snapshot_id)
        params.append(run_id)
        where = "id=?"
        if status is not None:
            where += (
                " AND (status NOT IN ('completed','failed','cancelled')"
                " OR status=?)"
            )
            params.append(status)
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE runs SET {', '.join(sets)} WHERE {where}",  # noqa: S608 — sets/where는 고정 컬럼명·SQL만 포함, 값은 전부 바인딩
                params,
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                # CAS 실패 — terminal 전이 차단 또는 행 소실. 현재 행을
                # 그대로 반환해 호출부가 실제 상태를 보게 한다.
                return self.get_run(run_id)
        return self.get_run(run_id)

    def cas_run_status(self, run_id: str, *, from_status: str, to_status: str) -> bool:
        """run status expected CAS — status=from_status일 때만 UPDATE, rowcount==1이면 성공.

        resume의 waiting_approval→queued 등 전이 레이스 방지에 사용: 전이에 성공한
        호출부만 진행한다. update_run_projection의 terminal 가드는 terminal 덮어를
        막을 뿐이라 queued→queued는 통과한다 — 이 메서드는 from 정확 일치다."""
        now = _iso(_now())
        with self.tx() as c:
            cur = c.execute(
                "UPDATE runs SET status=?, version=version+1, updated_at=?"
                " WHERE id=? AND status=?",
                (to_status, now, run_id, from_status),
            )
            return int(getattr(cur, "rowcount", 0) or 0) == 1

    def list_runs(
        self,
        organization_id: str,
        *,
        session_id: str = "",
        project_id: str = "",
        machine_id: str = "",
        status: str = "",
        model: str = "",
        observed_from: str = "",
        observed_to: str = "",
        statuses: tuple[str, ...] = (),
        observed_before: str = "",
        exclude_session_ended: bool = False,
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Run 목록 — last_observed_at,id DESC keyset 페이지.

        cursor는 라우터가 (last_observed_at,id) 2파트로 디코드해 넘긴다.
        machine_id/project_id 필터는 agent_sessions·agents 조인으로 적용.
        statuses는 status 단일값 필터와 별개의 IN 목록(정체 큐 등 복수 상태
        선택용), observed_before는 마지막 활동 시각 상한(ISO 문자열 비교)이다."""
        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = (
            "SELECT r.*, s.external_session_id AS session_external_id,"
            " s.title AS session_title,"
            " s.project_id AS session_project_id,"
            " s.ended_at AS session_ended_at,"
            " a.id AS agent_id, a.machine_id AS agent_machine_id,"
            " a.client_name AS agent_client_name,"
            + _REVIEW_THREAD_SQL
            + " AS is_review_thread"
            + self._RUN_JOINS
            + " WHERE r.organization_id=?"
        )
        params: list[Any] = [organization_id]
        sql = self._run_filters(
            sql,
            params,
            session_id=session_id,
            project_id=project_id,
            machine_id=machine_id,
            status=status,
            model=model,
            observed_from=observed_from,
            observed_to=observed_to,
            statuses=statuses,
            observed_before=observed_before,
            exclude_session_ended=exclude_session_ended,
        )
        if cursor is not None:
            ts, rid = cursor
            sql += " AND (r.last_observed_at < ? OR (r.last_observed_at = ? AND r.id < ?))"
            params += [ts, ts, rid]
        sql += " ORDER BY r.last_observed_at DESC, r.id DESC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def run_stats(
        self,
        organization_id: str,
        *,
        session_id: str = "",
        project_id: str = "",
        machine_id: str = "",
        status: str = "",
        model: str = "",
        observed_from: str = "",
        observed_to: str = "",
        statuses: tuple[str, ...] = (),
        observed_before: str = "",
        exclude_session_ended: bool = False,
    ) -> dict[str, Any]:
        """runs 집계 메타 — 필터 조건 전체의 총 건수와 마지막 관측 시각.

        커서·limit과 무관하게 같은 필터의 전체 규모를 돌려준다 —
        목록 API의 meta.total/last_observed_at 용도."""
        sql = (
            "SELECT COUNT(*) AS total, MAX(r.last_observed_at) AS last_observed_at"
            + self._RUN_JOINS
            + " WHERE r.organization_id=?"
        )
        params: list[Any] = [organization_id]
        sql = self._run_filters(
            sql,
            params,
            session_id=session_id,
            project_id=project_id,
            machine_id=machine_id,
            status=status,
            model=model,
            observed_from=observed_from,
            observed_to=observed_to,
            statuses=statuses,
            observed_before=observed_before,
            exclude_session_ended=exclude_session_ended,
        )
        row = self._conn.execute(sql, params).fetchone()
        r = dict(row) if row else {}
        return {
            "total": int(r.get("total") or 0),
            "last_observed_at": r.get("last_observed_at"),
        }
