//! 전송 전 민감정보 마스킹 — 토큰·키·PII 패턴 치환 + 길이 상한.

use regex::Regex;
use serde_json::Value;

/// 단일 문자열 길이 상한(문자 수).
pub const MAX_TEXT_CHARS: usize = 16_000;
const TRUNCATED_SUFFIX: &str = "…[truncated]";
const REPLACEMENT: &str = "***";

/// 비밀 패턴 치환기.
pub struct Masker {
    /// 형태가 뚜렷한 토큰/키 패턴. 순서대로 적용한다.
    token_patterns: Vec<Regex>,
    /// `key=value`, `key: value` 형태의 일반 자격증명 패턴.
    key_value: Regex,
    /// 객체 필드명 기준 마스킹 대상 키.
    field_key: Regex,
}

impl Masker {
    pub fn new() -> Self {
        Self {
            token_patterns: vec![
                Regex::new(r"sk-[A-Za-z0-9_-]{16,}").expect("valid sk regex"),
                Regex::new(r"oc_[a-z]_[A-Za-z0-9]{16,}").expect("valid oc regex"),
                Regex::new(r"AKIA[0-9A-Z]{16}").expect("valid AKIA regex"),
                Regex::new(r"ghp_[A-Za-z0-9]{20,}").expect("valid ghp regex"),
                Regex::new(r"xox[bap]-[A-Za-z0-9-]{10,}").expect("valid xox regex"),
                Regex::new(r"(?i)Bearer\s+\S+").expect("valid bearer regex"),
            ],
            key_value: Regex::new(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*\S+")
                .expect("valid key-value regex"),
            field_key: Regex::new(
                r"(?i)token|secret|password|api[_-]?key|authorization|credential",
            )
            .expect("valid field-key regex"),
        }
    }

    /// 텍스트에서 비밀 패턴을 치환하고 길이를 상한으로 절단한다.
    pub fn mask_text(&self, text: &str) -> String {
        let mut masked = text.to_string();
        for re in &self.token_patterns {
            masked = re.replace_all(&masked, REPLACEMENT).into_owned();
        }
        masked = self
            .key_value
            .replace_all(&masked, REPLACEMENT)
            .into_owned();

        if masked.chars().count() > MAX_TEXT_CHARS {
            let mut truncated: String = masked.chars().take(MAX_TEXT_CHARS).collect();
            truncated.push_str(TRUNCATED_SUFFIX);
            truncated
        } else {
            masked
        }
    }

    /// JSON 값을 재귀 순회하며 문자열과 비밀 필드명 값을 마스킹한다.
    pub fn mask_value(&self, v: &mut Value) {
        match v {
            Value::String(s) => {
                *s = self.mask_text(s);
            }
            Value::Array(items) => {
                for item in items {
                    self.mask_value(item);
                }
            }
            Value::Object(map) => {
                for (key, value) in map.iter_mut() {
                    let secret_field = self.field_key.is_match(key);
                    match value {
                        Value::String(_) if secret_field => {
                            *value = Value::String(REPLACEMENT.into())
                        }
                        _ => self.mask_value(value),
                    }
                }
            }
            _ => {}
        }
    }
}

impl Default for Masker {
    fn default() -> Self {
        Self::new()
    }
}
