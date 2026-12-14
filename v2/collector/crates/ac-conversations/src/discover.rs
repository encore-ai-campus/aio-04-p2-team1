use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, Default)]
pub struct ConversationRoots {
    pub claude: PathBuf,
    pub codex: PathBuf,
    pub devin: PathBuf,
    pub gemini_conversations: PathBuf,
    pub opencode_db: PathBuf,
    pub omp_root: PathBuf,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SessionSource {
    pub tool: String,
    pub key: String,
    pub path: PathBuf,
    pub brain_dir: Option<PathBuf>,
    pub db_path: Option<PathBuf>,
}

impl SessionSource {
    fn jsonl(tool: &str, key: String, path: PathBuf) -> Self {
        Self {
            tool: tool.into(),
            key,
            path,
            brain_dir: None,
            db_path: None,
        }
    }
}

fn allowed(
    tool: &str,
    path: &Path,
    enabled_tools: &BTreeSet<String>,
    excluded_tools: &BTreeSet<String>,
    excluded_paths: &[String],
) -> bool {
    if !enabled_tools.contains(tool) || excluded_tools.contains(tool) {
        return false;
    }
    let text = path.to_string_lossy();
    !excluded_paths.iter().any(|needle| text.contains(needle))
}

fn push_jsonl(
    out: &mut Vec<SessionSource>,
    tool: &str,
    key: String,
    path: PathBuf,
    enabled_tools: &BTreeSet<String>,
    excluded_tools: &BTreeSet<String>,
    excluded_paths: &[String],
) {
    if allowed(tool, &path, enabled_tools, excluded_tools, excluded_paths) {
        out.push(SessionSource::jsonl(tool, key, path));
    }
}

fn discover_claude(
    roots: &ConversationRoots,
    enabled_tools: &BTreeSet<String>,
    excluded_tools: &BTreeSet<String>,
    excluded_paths: &[String],
    out: &mut Vec<SessionSource>,
) {
    let Ok(projects) = std::fs::read_dir(&roots.claude) else {
        return;
    };
    for project in projects.flatten() {
        if !project.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            continue;
        }
        let Ok(files) = std::fs::read_dir(project.path()) else {
            continue;
        };
        for file in files.flatten() {
            if !file.file_type().map(|t| t.is_file()).unwrap_or(false) {
                continue;
            }
            let path = file.path();
            let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
                continue;
            };
            if name == "memory.jsonl" || !name.ends_with(".jsonl") {
                continue;
            }
            let key = path
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_string();
            if key.is_empty() {
                continue;
            }
            push_jsonl(
                out,
                "claude",
                key,
                path,
                enabled_tools,
                excluded_tools,
                excluded_paths,
            );
        }
    }
}

fn discover_codex_tree(
    dir: &Path,
    enabled_tools: &BTreeSet<String>,
    excluded_tools: &BTreeSet<String>,
    excluded_paths: &[String],
    out: &mut Vec<SessionSource>,
) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let Ok(file_type) = entry.file_type() else {
            continue;
        };
        if file_type.is_symlink() {
            continue;
        }
        let path = entry.path();
        if file_type.is_dir() {
            discover_codex_tree(&path, enabled_tools, excluded_tools, excluded_paths, out);
            continue;
        }
        if !file_type.is_file() {
            continue;
        }
        let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        if !name.starts_with("rollout-") || !name.ends_with(".jsonl") {
            continue;
        }
        let key = crate::extract::codex::session_key_from_filename(name);
        push_jsonl(
            out,
            "codex",
            key,
            path,
            enabled_tools,
            excluded_tools,
            excluded_paths,
        );
    }
}

fn discover_devin(
    roots: &ConversationRoots,
    enabled_tools: &BTreeSet<String>,
    excluded_tools: &BTreeSet<String>,
    excluded_paths: &[String],
    out: &mut Vec<SessionSource>,
) {
    let transcripts = roots.devin.join("transcripts");
    let Ok(entries) = std::fs::read_dir(transcripts) else {
        return;
    };
    for entry in entries.flatten() {
        if !entry.file_type().map(|t| t.is_file()).unwrap_or(false) {
            continue;
        }
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("json") {
            continue;
        }
        let key = path
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_string();
        if key.is_empty() {
            continue;
        }
        push_jsonl(
            out,
            "devin",
            key,
            path,
            enabled_tools,
            excluded_tools,
            excluded_paths,
        );
    }
}

fn discover_omp_tree(
    roots: &ConversationRoots,
    enabled_tools: &BTreeSet<String>,
    excluded_tools: &BTreeSet<String>,
    excluded_paths: &[String],
    out: &mut Vec<SessionSource>,
) {
    let sessions = roots.omp_root.join("sessions");
    let Ok(meta) = std::fs::symlink_metadata(&sessions) else {
        return;
    };
    if meta.file_type().is_symlink() || !meta.file_type().is_dir() {
        return;
    }
    let Ok(projects) = std::fs::read_dir(sessions) else {
        return;
    };
    for project in projects.flatten() {
        if !project.file_type().map(|t| t.is_dir()).unwrap_or(false) {
            continue;
        }
        let Ok(files) = std::fs::read_dir(project.path()) else {
            continue;
        };
        for file in files.flatten() {
            if !file.file_type().map(|t| t.is_file()).unwrap_or(false) {
                continue;
            }
            let path = file.path();
            let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
                continue;
            };
            if name.starts_with('.') || path.extension().and_then(|e| e.to_str()) != Some("jsonl") {
                continue;
            }
            let stem = path.file_stem().and_then(|s| s.to_str()).unwrap_or("");
            let key = crate::extract::omp::session_id_from_stem(stem);
            if key.is_empty() {
                continue;
            }
            push_jsonl(
                out,
                "omp",
                key,
                path,
                enabled_tools,
                excluded_tools,
                excluded_paths,
            );
        }
    }
}

fn transcript_path(brain_dir: &Path) -> Option<PathBuf> {
    [
        brain_dir.join(".system_generated/logs/transcript.jsonl"),
        brain_dir.join("logs/transcript.jsonl"),
        brain_dir.join("transcript.jsonl"),
    ]
    .into_iter()
    .find(|path| path.is_file())
}

fn discover_antigravity(
    roots: &ConversationRoots,
    enabled_tools: &BTreeSet<String>,
    excluded_tools: &BTreeSet<String>,
    excluded_paths: &[String],
    out: &mut Vec<SessionSource>,
) {
    let Some(base) = roots.gemini_conversations.parent() else {
        return;
    };
    let brain = base.join("brain");
    let Ok(brain_real) = std::fs::canonicalize(&brain) else {
        return;
    };
    let Ok(entries) = std::fs::read_dir(&brain_real) else {
        return;
    };
    for entry in entries.flatten() {
        let Ok(file_type) = entry.file_type() else {
            continue;
        };
        if file_type.is_symlink() || !file_type.is_dir() {
            continue;
        }
        let dir = entry.path();
        let Ok(real_dir) = std::fs::canonicalize(&dir) else {
            continue;
        };
        if !real_dir.starts_with(&brain_real) {
            continue;
        }
        let Some(transcript) = transcript_path(&real_dir) else {
            continue;
        };
        let Ok(real_transcript) = std::fs::canonicalize(&transcript) else {
            continue;
        };
        if !real_transcript.starts_with(&real_dir) {
            continue;
        }
        let key = real_dir
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_string();
        if key.is_empty()
            || !allowed(
                "antigravity",
                &real_transcript,
                enabled_tools,
                excluded_tools,
                excluded_paths,
            )
        {
            continue;
        }
        let db = base.join("conversations").join(format!("{key}.db"));
        out.push(SessionSource {
            tool: "antigravity".into(),
            key,
            path: real_transcript,
            brain_dir: Some(real_dir),
            db_path: db.is_file().then_some(db),
        });
    }
}

pub fn discover(
    roots: &ConversationRoots,
    enabled_tools: &BTreeSet<String>,
    excluded_tools: &BTreeSet<String>,
    excluded_paths: &[String],
) -> Vec<SessionSource> {
    let mut out = Vec::new();
    discover_claude(
        roots,
        enabled_tools,
        excluded_tools,
        excluded_paths,
        &mut out,
    );
    if enabled_tools.contains("codex") && !excluded_tools.contains("codex") {
        discover_codex_tree(
            &roots.codex,
            enabled_tools,
            excluded_tools,
            excluded_paths,
            &mut out,
        );
    }
    discover_devin(
        roots,
        enabled_tools,
        excluded_tools,
        excluded_paths,
        &mut out,
    );
    discover_antigravity(
        roots,
        enabled_tools,
        excluded_tools,
        excluded_paths,
        &mut out,
    );
    discover_omp_tree(
        roots,
        enabled_tools,
        excluded_tools,
        excluded_paths,
        &mut out,
    );
    if roots.opencode_db.is_file()
        && allowed(
            "opencode",
            &roots.opencode_db,
            enabled_tools,
            excluded_tools,
            excluded_paths,
        )
    {
        out.push(SessionSource::jsonl(
            "opencode",
            "db".into(),
            roots.opencode_db.clone(),
        ));
    }
    out.sort_by_key(|source| (source.tool.clone(), source.key.clone(), source.path.clone()));
    out.dedup_by_key(|source| (source.tool.clone(), source.key.clone()));
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn enabled() -> BTreeSet<String> {
        ["claude", "codex", "antigravity", "devin", "opencode", "omp"]
            .iter()
            .map(|s| s.to_string())
            .collect()
    }

    #[test]
    fn discovers_all_tool_source_shapes() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let claude = root.join("claude");
        std::fs::create_dir_all(claude.join("proj")).unwrap();
        std::fs::write(claude.join("proj/a.jsonl"), "").unwrap();
        std::fs::write(claude.join("proj/memory.jsonl"), "").unwrap();

        let codex = root.join("codex");
        std::fs::create_dir_all(codex.join("2026/01")).unwrap();
        std::fs::write(
            codex.join(
                "2026/01/rollout-2026-01-01T00-00-00-123e4567-e89b-12d3-a456-426614174000.jsonl",
            ),
            "",
        )
        .unwrap();

        let devin = root.join("devin");
        std::fs::create_dir_all(devin.join("transcripts")).unwrap();
        std::fs::write(devin.join("transcripts/devin-session.json"), "{}").unwrap();

        let omp = root.join("omp");
        std::fs::create_dir_all(omp.join("sessions/proj")).unwrap();
        std::fs::write(omp.join("sessions/proj/2026-01-01_x-y.jsonl"), "").unwrap();

        let agy_base = root.join("antigravity-cli");
        let transcript = agy_base.join("brain/agy/.system_generated/logs/transcript.jsonl");
        std::fs::create_dir_all(transcript.parent().unwrap()).unwrap();
        std::fs::write(&transcript, "").unwrap();
        std::fs::create_dir_all(agy_base.join("conversations")).unwrap();

        let roots = ConversationRoots {
            claude,
            codex,
            devin,
            gemini_conversations: agy_base.join("conversations"),
            opencode_db: root.join("opencode.db"),
            omp_root: omp,
        };
        let mut found = discover(&roots, &enabled(), &BTreeSet::new(), &[]);
        found.sort_by_key(|s| (s.tool.clone(), s.key.clone()));
        let tools: Vec<&str> = found.iter().map(|s| s.tool.as_str()).collect();
        assert!(tools.contains(&"claude"));
        assert!(tools.contains(&"codex"));
        assert!(tools.contains(&"devin"));
        assert!(tools.contains(&"omp"));
        assert!(tools.contains(&"antigravity"));
        assert!(!found.iter().any(|s| s.key == "memory"));
        assert_eq!(
            found.iter().find(|s| s.tool == "codex").unwrap().key,
            "123e4567-e89b-12d3-a456-426614174000"
        );
        assert_eq!(found.iter().find(|s| s.tool == "omp").unwrap().key, "x-y");
    }

    #[test]
    fn excluded_tools_and_paths_are_not_read() {
        let dir = tempfile::tempdir().unwrap();
        let claude = dir.path().join("claude");
        std::fs::create_dir_all(claude.join("proj")).unwrap();
        std::fs::write(claude.join("proj/a.jsonl"), "").unwrap();
        let roots = ConversationRoots {
            claude: claude.clone(),
            ..Default::default()
        };
        let excluded_tools = BTreeSet::from(["claude".to_string()]);
        assert!(discover(&roots, &enabled(), &excluded_tools, &[]).is_empty());
        assert!(discover(&roots, &enabled(), &BTreeSet::new(), &["proj".to_string()]).is_empty());
    }
}
