use super::*;

impl super::Daemon {
    pub(crate) async fn tick_skill_ops(&self) -> anyhow::Result<()> {
        let dirs: std::collections::BTreeMap<String, std::path::PathBuf> =
            default_roots(&dirs::home_dir().unwrap_or_else(|| std::path::PathBuf::from(".")))
                .into_iter()
                .map(|(id, root)| (id.to_string(), root))
                .collect();
        let data = self.client.pending_ops().await?;
        let ops = data
            .get("ops")
            .or_else(|| data.get("items"))
            .and_then(|v| v.as_array())
            .cloned()
            .unwrap_or_default();
        *self.skill_pending.lock().expect("pending lock") = ops.len();
        for op in ops {
            let Some(id) = op.get("id").and_then(|v| v.as_str()) else {
                continue;
            };
            let op_name = op.get("op").and_then(|v| v.as_str()).unwrap_or("");
            let payload = op
                .get("payload")
                .cloned()
                .unwrap_or(serde_json::Value::Null);
            let code = match self.client.claim_op(id).await {
                Ok(resp) => resp
                    .get("claim_token")
                    .and_then(|v| v.as_str())
                    .map(str::to_string),
                Err(_) => None,
            };
            let Some(token) = code else { continue };
            let outcome = run_op(op_name, &payload, &dirs);
            let mut body = serde_json::json!({
                "status": match outcome.status {
                    ac_skills::OpStatus::Done => "done",
                    ac_skills::OpStatus::Failed => "failed",
                },
                "claim_token": token,
            });
            if let Some(result) = outcome.result {
                body["result"] = result;
            }
            if let Some(error) = outcome.error {
                body["error"] = serde_json::Value::String(error);
            }
            if let Err(err) = self.client.report_op(id, &body).await {
                tracing::warn!(error = %err, op = %op_name, id = %id, "op result report failed");
            }
        }
        Ok(())
    }

    pub(crate) async fn sync_skills(&self) -> anyhow::Result<()> {
        let home = dirs::home_dir().unwrap_or_else(|| PathBuf::from("."));
        let sources: Vec<_> = default_roots(&home)
            .into_iter()
            .map(|(id, root)| scan_source(id, &root))
            .collect();
        let mut payload = serde_json::json!({ "sources": sources });
        fit_sync_budget(&mut payload);
        self.client.skill_sync(&payload).await?;
        tracing::info!(
            sources = payload["sources"].as_array().map(|a| a.len()).unwrap_or(0),
            "skill sync sent"
        );
        Ok(())
    }
}

// 서버 sync 본문 상한은 1 MiB — 초과 시 통째로 거부돼 동기화가 영구 실패하므로
// inspection findings를 먼저 잘라 맞춘다. connector/skill_inventory.py의
// fit_sync_budget과 동일 규칙(900KB 예산, cap 10→0 순차 적용).
// finding_count/risk는 원래 총계를 유지하고 findings_truncated만 세운다.
const SYNC_BODY_BUDGET: usize = 900_000;
const FINDINGS_TRIM_STEPS: [usize; 2] = [10, 0];

fn body_size(payload: &serde_json::Value) -> usize {
    serde_json::to_string(payload).map(|s| s.len()).unwrap_or(0)
}

fn fit_sync_budget(payload: &mut serde_json::Value) {
    if body_size(payload) <= SYNC_BODY_BUDGET {
        return;
    }
    for cap in FINDINGS_TRIM_STEPS {
        if let Some(sources) = payload.get_mut("sources").and_then(|v| v.as_array_mut()) {
            for src in sources {
                if let Some(skills) = src.get_mut("skills").and_then(|v| v.as_array_mut()) {
                    for skill in skills {
                        if let Some(security) = skill
                            .get_mut("inspection")
                            .and_then(|v| v.get_mut("security"))
                        {
                            if let Some(findings) =
                                security.get_mut("findings").and_then(|v| v.as_array_mut())
                            {
                                if findings.len() > cap {
                                    findings.truncate(cap);
                                    security["findings_truncated"] = serde_json::Value::Bool(true);
                                }
                            }
                        }
                    }
                }
            }
        }
        if body_size(payload) <= SYNC_BODY_BUDGET {
            break;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn payload_with_findings(
        skills: usize,
        findings: usize,
        evidence_len: usize,
    ) -> serde_json::Value {
        let finding = serde_json::json!({
            "rule_id": "info_access.generic_secret",
            "category": "info_access",
            "severity": "medium",
            "file": "SKILL.md",
            "start_line": 1,
            "end_line": 1,
            "evidence": "x".repeat(evidence_len),
        });
        let skills_json: Vec<_> = (0..skills)
            .map(|i| {
                serde_json::json!({
                    "name": format!("skill-{i}"),
                    "inspection": {
                        "security": {
                            "status": "inspected",
                            "findings": vec![finding.clone(); findings],
                            "findings_truncated": false,
                        }
                    }
                })
            })
            .collect();
        serde_json::json!({ "sources": [{ "id": "agents", "skills": skills_json }] })
    }

    #[test]
    fn small_payload_is_untouched() {
        let mut p = payload_with_findings(2, 3, 10);
        let before = p.clone();
        fit_sync_budget(&mut p);
        assert_eq!(p, before);
    }

    #[test]
    fn oversized_payload_is_trimmed_under_budget() {
        // 120 skills × 30 findings × ~470B/finding ≈ 1.7MB — cap 10만으로 부족하면 0까지.
        let mut p = payload_with_findings(120, 30, 400);
        assert!(body_size(&p) > SYNC_BODY_BUDGET);
        fit_sync_budget(&mut p);
        assert!(body_size(&p) <= SYNC_BODY_BUDGET);
        let findings = &p["sources"][0]["skills"][0]["inspection"]["security"]["findings"];
        assert!(findings.as_array().unwrap().len() <= 10);
        assert_eq!(
            p["sources"][0]["skills"][0]["inspection"]["security"]["findings_truncated"],
            serde_json::Value::Bool(true)
        );
    }

    #[test]
    fn extreme_payload_drops_all_findings_but_keeps_count() {
        // cap 0까지 가도 findings 배열만 비울 뿐 스킬 자체는 유지한다.
        let mut p = payload_with_findings(200, 20, 900);
        fit_sync_budget(&mut p);
        let skills = p["sources"][0]["skills"].as_array().unwrap();
        assert_eq!(skills.len(), 200);
    }
}
