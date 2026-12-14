import { useEffect, useState } from "react";
import { ApiError } from "../../../api/client";
import { Modal } from "../../../components/common";
import { t } from "../../../i18n";
import { type SkillOpRecord, type SkillSource } from "../api";
import { SourceSelect } from "./SourceSelect";

export function UploadDialog({ sources, onClose, onOp, onDone }: {
  sources: SkillSource[];
  onClose: () => void;
  onOp: (op: "upload", payload: Record<string, unknown>) => Promise<SkillOpRecord | null>;
  onDone: () => void;
}) {
  const [name, setName] = useState("");
  const [skillMd, setSkillMd] = useState("");
  const [sourceId, setSourceId] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const reachable = sources.filter((s) => s.reachable !== false);
  useEffect(() => {
    if (!sourceId && reachable.length) setSourceId(`${reachable[0]!.machine_id ?? ""}|${reachable[0]!.id}`);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sources]);

  const submit = async () => {
    if (busy || !sourceId || !name.trim() || !skillMd.trim()) return;
    setBusy(true);
    setErr("");
    try {
      const [mId, sId] = sourceId.split("|");
      const rec = await onOp("upload", {
        source_id: sId ?? sourceId,
        machine_id: mId ?? "",
        name: name.trim(),
        files: [{ path: "SKILL.md", content: skillMd }],
      });
      if (!rec) { setErr(t("skills.op.forbidden")); return; }
      onDone();
      onClose();
    } catch (e) {
      setErr(e instanceof ApiError ? `HTTP ${e.status}` : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal title={t("skills.upload.title")} close={onClose}>
      <p className="notice">{t("skillFlow.legacyBlocked")}</p>
      <a href="#skills?section=catalog" onClick={onClose}>{t("skillFlow.openLibrary")}</a>
      <div className="skill-form">
        <label>
          {t("skills.install.source")}
          <SourceSelect sources={reachable} value={sourceId} onChange={setSourceId} withMachine />
        </label>
        <label>
          {t("skills.upload.name")}
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder={t("skills.upload.namePh")} />
        </label>
        <label>
          {t("skills.upload.skillMd")}
          <textarea
            value={skillMd}
            onChange={(e) => setSkillMd(e.target.value)}
            rows={12}
            placeholder={t("skills.upload.skillMdPh")}
            className="skill-editor"
          />
        </label>
        {!reachable.length && <p className="notice">{t("skills.noSourceReachable")}</p>}
        {err && <p className="notice" role="status">{err}</p>}
        <div className="work-controls" style={{ justifyContent: "flex-end" }}>
          <button disabled={busy} onClick={onClose}>{t("common.close")}</button>
          <button disabled title={t("skillFlow.legacyBlocked")} onClick={() => void submit()}>
            {t("skills.upload.submit")}
          </button>
        </div>
      </div>
    </Modal>
  );
}
