import { useEffect, useState } from "react";
import { ApiError } from "../../../api/client";
import { Modal } from "../../../components/common";
import { t } from "../../../i18n";
import { type SkillOpRecord, type SkillSource } from "../api";
import { SourceSelect } from "./SourceSelect";

export function InstallDialog({ sources, onClose, onOp, onDone }: {
  sources: SkillSource[];
  onClose: () => void;
  onOp: (op: "install_git", payload: Record<string, unknown>) => Promise<SkillOpRecord | null>;
  onDone: () => void;
}) {
  const [repoUrl, setRepoUrl] = useState("");
  const [name, setName] = useState("");
  const [git, setGit] = useState("");
  const [sourceId, setSourceId] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const reachable = sources.filter((s) => s.reachable !== false);
  useEffect(() => {
    if (!sourceId && reachable.length) setSourceId(`${reachable[0]!.machine_id ?? ""}|${reachable[0]!.id}`);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sources]);

  const submit = async () => {
    if (busy || !sourceId || !repoUrl.trim()) return;
    setBusy(true);
    setErr("");
    try {
      const [mId, sId] = sourceId.split("|");
      const payload: Record<string, unknown> = {
        source_id: sId ?? sourceId,
        machine_id: mId ?? "",
        url: repoUrl.trim(),
      };
      if (name.trim()) payload.name = name.trim();
      if (git.trim()) payload.ref = git.trim();
      const rec = await onOp("install_git", payload);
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
    <Modal title={t("skills.install.title")} close={onClose}>
      <p className="notice">{t("skillFlow.legacyBlocked")}</p>
      <a href="#skills?section=catalog" onClick={onClose}>{t("skillFlow.openLibrary")}</a>
      <div className="skill-form">
        <label>
          {t("skills.install.source")}
          <SourceSelect sources={reachable} value={sourceId} onChange={setSourceId} withMachine />
        </label>
        <label>
          {t("skills.install.repoUrl")}
          <input
            value={repoUrl}
            onChange={(e) => setRepoUrl(e.target.value)}
            placeholder={t("skills.install.repoUrlPh")}
          />
        </label>
        <label>
          {t("skills.install.name")}
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder={t("skills.install.namePh")} />
        </label>
        <label>
          {t("skills.install.git")}
          <input value={git} onChange={(e) => setGit(e.target.value)} placeholder={t("skills.install.gitPh")} />
        </label>
        {!reachable.length && <p className="notice">{t("skills.noSourceReachable")}</p>}
        {err && <p className="notice" role="status">{err}</p>}
        <div className="work-controls" style={{ justifyContent: "flex-end" }}>
          <button disabled={busy} onClick={onClose}>{t("common.close")}</button>
          <button disabled title={t("skillFlow.legacyBlocked")} onClick={() => void submit()}>
            {t("skills.install.submit")}
          </button>
        </div>
      </div>
    </Modal>
  );
}
