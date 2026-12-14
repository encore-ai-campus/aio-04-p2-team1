import { LocalKoreanContent } from "./KoreanGeneration";
import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../../api/client";
import { t } from "../../../i18n";
import {
  createSkillOp,
  type SkillItem,
  type SkillOpRecord,
} from "../api";
import { skillEnabled, skillTopic, topicLabel } from "../model";
import { EnabledSwitch } from "./EnabledSwitch";
import { SkillHistory } from "./SkillHistory";
import { SkillOperationStatus } from "./SkillOperationStatus";
import { skillOpSettled } from "../api";
import { LocalAssetReview } from "./LocalAssetReview";

type Tab = "overview" | "inspection" | "history" | "usage" | "korean";

const TABS: Tab[] = ["overview", "inspection", "history", "usage", "korean"];

/** 로컬 상세. 삭제 접수 시 부모가 모달을 닫고 작업·인벤토리 추적을 계속한다. */
export function SkillDetail({ item, onOp, onNotice, onClose, onDeleted, operation, disabledReason, initialConfirmDelete = false, fileActionsDisabled = false, recoveryAvailable = true }: {
  item: SkillItem;
  /** op 큐잉 래퍼 — 목록 갱신+폴링 틱을 공통 처리한다. */
  onOp: (op: Parameters<typeof createSkillOp>[0], payload: Record<string, unknown>) => Promise<SkillOpRecord | null>;
  onNotice: (msg: string) => void;
  onClose: () => void;
  /** 삭제 완료 콜백 — 목록 갱신 + 모달 닫기. */
  onDeleted?: () => void;
  operation?: SkillOpRecord;
  disabledReason?: string;
  initialConfirmDelete?: boolean;
  fileActionsDisabled?: boolean;
  recoveryAvailable?: boolean;
}) {
  const [tab, setTab] = useState<Tab>("overview");
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [readState, setReadState] = useState<"idle" | "loading" | "failed">("idle");
  const [loadedContent, setLoadedContent] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(initialConfirmDelete);
  const locked = !!disabledReason || (!!operation && !skillOpSettled(operation));
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  const content = editing ? draft : loadedContent;
  const hasContent = typeof content === "string" && content.length > 0;

  const opBase = { source_id: item.source_id, name: item.name, machine_id: item.machine_id };

  const reportErr = (e: unknown) => {
    onNotice(e instanceof ApiError ? `HTTP ${e.status}` : String(e));
  };

  const loadContent = async () => {
    if (busy) return;
    setBusy("read");
    setReadState("loading");
    try {
      const op = await onOp("read_file", { ...opBase, path: "SKILL.md" });
      if (!mounted.current) return;
      if (op?.id != null) {
        const done = op;
        if (done.status === "done" && done.result?.content != null) {
          setLoadedContent(done.result.content);
          setReadState("idle");
        } else {
          setReadState("failed");
        }
      } else {
        setReadState("failed");
      }
    } catch {
      // 언마운트로 인한 abort는 실패가 아니다 — 상태를 건드리지 않는다.
      if (mounted.current) setReadState("failed");
    } finally {
      setBusy(null);
    }
  };

  const toggle = async () => {
    if (busy) return;
    setBusy("toggle");
    try {
      const rec = await onOp("set_enabled", { ...opBase, enabled: !skillEnabled(item) });
      if (rec?.completed) onNotice(t("skills.operation.completed"));
    } catch (e) {
      reportErr(e);
    } finally {
      setBusy(null);
    }
  };

  const startEdit = () => {
    setDraft(loadedContent ?? "");
    setEditing(true);
  };

  const save = async () => {
    if (busy) return;
    setBusy("save");
    try {
      const rec = await onOp("write_file", { ...opBase, path: "SKILL.md", content: draft });
      if (!rec) return;
      setEditing(false);
      setLoadedContent(draft);
      onNotice(t("skills.operation.completed"));
    } catch (e) {
      reportErr(e);
    } finally {
      setBusy(null);
    }
  };

  /** 제거 op 큐잉 — 성공하면 onDeleted로 목록을 갱신하고 모달을 닫는다. */
  const doDelete = async () => {
    if (busy) return;
    setBusy("delete");
    try {
      const rec = await onOp("uninstall", opBase);
      if (!rec || !mounted.current) return;
      onNotice(t("skills.operation.completed"));
      setConfirmDelete(false);
      onDeleted?.();
    } catch (e) {
      reportErr(e);
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  return (
    <section className="panel skills-panel">
      <header className="panel-head skill-detail-head">
        <span className="skill-detail-eyebrow">{t("skills.detail.title")}</span>
        <button type="button" className="skill-close" onClick={onClose} aria-label={t("common.close")}>
          ✕
        </button>
      </header>
      <div className="panel-body">
        <div className="skill-detail-title-row">
          <h2 className="skill-detail-title">
            <span className="skill-detail-name">{item.name}</span>
            {item.version && <span className="mono skills-card-ver">{item.version}</span>}
            <span className="pill">{topicLabel(skillTopic(item))}</span>
            {!skillEnabled(item) && <span className="pill waiting">{t("skills.filterDisabled")}</span>}
          </h2>
          <span className="skill-detail-switch">
            <span className="skill-switch-label">
              {skillEnabled(item) ? t("skills.filterEnabled") : t("skills.filterDisabled")}
            </span>
            <EnabledSwitch
              enabled={skillEnabled(item)}
              disabled={busy != null || locked}
              onToggle={() => void toggle()}
              label={skillEnabled(item) ? t("skills.detail.disable") : t("skills.detail.enable")}
            />
          </span>
        </div>
        <div className="skill-detail-meta">
          <span className="pill start">{item.source_id}</span>
          {item.machine_name && <span className="pill">{item.machine_name}</span>}
        </div>
        {item.parse_error && (
          <p className="notice" role="status" style={{ marginTop: "8px" }}>
            {t("skills.detail.parseError")}: {item.parse_error}
          </p>
        )}
        {item.description && <p className="skill-detail-desc">{item.description}</p>}
        {disabledReason && <p role="status" className="notice">{disabledReason}</p>}
        <SkillOperationStatus operation={operation} />

        <div className="skill-tabs" role="tablist">
          {TABS.map((key) => (
            <button
              key={key}
              role="tab"
              aria-selected={tab === key}
              aria-pressed={tab === key}
              onClick={() => setTab(key)}
            >
              {t(`skills.detail.tab.${key}`)}
            </button>
          ))}
        </div>

        {tab === "korean" && <LocalKoreanContent key={JSON.stringify([item.machine_id, item.source_id, item.name])} item={item} disabled={locked || busy != null} />}
        {tab === "overview" && (
          <div>
            <div className="panel" style={{ padding: "14px 16px", marginBottom: "12px" }}>
              <div className="skill-detail-content-head">
                <span className="skill-detail-label">{t("skills.detail.content")}</span>
                {!editing && hasContent && (
                  <button className="panel-link" disabled={fileActionsDisabled || busy != null || locked} onClick={startEdit}>
                    {t("skills.detail.edit")}
                  </button>
                )}
              </div>

              {editing ? (
                <div>
                  <textarea
                    value={draft}
                    onChange={(e) => setDraft(e.target.value)}
                    rows={16}
                    className="skill-editor"
                  />
                  <div className="work-controls" style={{ justifyContent: "flex-end" }}>
                    <button disabled={busy != null} onClick={() => setEditing(false)}>
                      {t("skills.detail.cancel")}
                    </button>
                    <button disabled={fileActionsDisabled || busy != null || locked} onClick={() => void save()}>
                      {busy === "save" ? t("skills.detail.saving") : t("skills.detail.save")}
                    </button>
                  </div>
                </div>
              ) : hasContent ? (
                <pre className="skill-md-view">{content}</pre>
              ) : (
                <div className="skill-detail-empty">
                  <span className="empty">{t("skills.detail.noContent")}</span>
                  {readState === "idle" && item.has_skill_md !== false && (
                    <button disabled={fileActionsDisabled || busy != null || locked} onClick={() => void loadContent()}>
                      {t("skills.detail.loadContent")}
                    </button>
                  )}
                  {readState === "loading" && <span className="empty">{t("skills.detail.loadingContent")}</span>}
                  {readState === "failed" && <span className="notice">{t("skills.detail.contentFail")}</span>}
                </div>
              )}
            </div>

            <div className="panel" style={{ padding: "14px 16px", marginBottom: "12px" }}>
              <h3 className="radar-h">{t("skills.detail.sourceTitle")}</h3>
              <div className="skill-detail-meta">
                <span className="pill">{t("skills.detail.source")}: {item.source_id}</span>
                {item.machine_name && <span className="pill">{t("skills.detail.machine")}: {item.machine_name}</span>}
              </div>
              <p className="panel-sub">
                {t("skills.detail.hash")}: {t("skills.detail.unverified")}
              </p>
            </div>

            <div className="panel" style={{ padding: "14px 16px" }}>
              <h3 className="radar-h">{t("skills.detail.permissions")}</h3>
              <p className="panel-sub">{t("skills.detail.permissionsMissing")}</p>
            </div>
          </div>
        )}

        {tab === "inspection" && (
          <div className="panel" style={{ padding: "14px 16px" }}>
            <LocalAssetReview item={item} onNavigate={onClose} />
          </div>
        )}

        {tab === "history" && (
          <div className="panel" style={{ padding: "14px 16px" }}>
            <SkillHistory machineId={item.machine_id} sourceId={item.source_id} name={item.name} recoveryAvailable={recoveryAvailable} />
          </div>
        )}

        {tab === "usage" && (
          <div className="panel" style={{ padding: "14px 16px" }}>
            <LocalAssetReview item={item} onNavigate={onClose} />
          </div>
        )}
      </div>
      {confirmDelete ? (
        <footer className="skill-detail-foot skill-confirm">
          <p className="skill-confirm-body">
            {t("skills.delete.body", { name: item.name })}
          </p>
          <div className="skill-detail-actions">
            <button type="button" disabled={busy != null} onClick={() => setConfirmDelete(false)}>
              {t("skills.delete.cancel")}
            </button>
            <button
              type="button"
              className="skill-danger"
              disabled={busy != null || locked}
              onClick={() => void doDelete()}
            >
              {busy === "delete" ? t("skills.detail.saving") : t("skills.delete.confirm")}
            </button>
          </div>
        </footer>
      ) : (
        <footer className="skill-detail-foot">
          <span className="skill-detail-note">{t("skills.delete.pendingNote")}</span>
          <div className="skill-detail-actions">
            <button type="button" onClick={onClose}>{t("common.close")}</button>
            <button
              type="button"
              className="skill-danger"
              disabled={busy != null || locked}
              onClick={() => setConfirmDelete(true)}
            >
              {busy === "delete" ? t("skills.detail.saving") : t("skills.detail.delete")}
            </button>
          </div>
        </footer>
      )}
    </section>
  );
}




