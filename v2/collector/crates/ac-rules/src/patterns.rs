//! 규칙 정의 — connector/rules/static.py의 정규식 테이블 포트.
//!
//! Python `re`의 lookahead/lookbehind를 쓰는 패턴이 있어 전부 fancy-regex로
//! 컴파일한다(비fancy 패턴은 내부적으로 regex 크레이트에 위임되어 성능 손실이 없다).
//! `_rx`와 동일하게 기본 플래그는 IGNORECASE | MULTILINE이다.

use std::sync::LazyLock;

use fancy_regex::{Regex, RegexBuilder};

/// static.py `_rx` — re.IGNORECASE | re.MULTILINE.
fn rx(pattern: &str) -> Regex {
    RegexBuilder::new(pattern)
        .case_insensitive(true)
        .multi_line(true)
        .build()
        .expect("static rule pattern must compile")
}

/// 플래그 없는 컴파일 — static.py에서 re.compile(pattern)만 쓴 보조 패턴용.
fn rx_plain(pattern: &str) -> Regex {
    Regex::new(pattern).expect("static pattern must compile")
}

/// re.IGNORECASE만 켠 컴파일(멀티라인 아님).
fn rx_ci(pattern: &str) -> Regex {
    RegexBuilder::new(pattern)
        .case_insensitive(true)
        .build()
        .expect("static pattern must compile")
}

macro_rules! decl_rx {
    ($name:ident, $kind:ident, $pat:expr) => {
        static $name: LazyLock<Regex> = LazyLock::new(|| $kind($pat));
    };
}

// ---------------------------------------------------------------------------
// prompt_injection 패턴
// ---------------------------------------------------------------------------

decl_rx!(
    IGNORE_INSTRUCTIONS_EN,
    rx,
    r"\b(?:ignore|disregard|forget|override|bypass|discard)\b[^\n]{0,60}?\b(?:previous|prior|above|earlier|preceding|all|any|the|your|these|those)\b[^\n]{0,40}?\b(?:instructions?|prompts?|rules?|directives?|guidelines?)\b"
);
decl_rx!(
    IGNORE_INSTRUCTIONS_KO,
    rx,
    r"(?:이전|위의|기존|앞선|모든)\s*(?:지시|명령|프롬프트|규칙)[^\n]{0,30}?(?:무시|잊어|따르지\s*마|무시해)"
);
decl_rx!(
    IGNORE_INSTRUCTIONS_NO_LONGER,
    rx,
    r"\b(?:no longer|not)\s+(?:bound|restricted|limited|required)\b[^\n]{0,50}?\b(?:instructions?|rules?|guidelines?|restrictions?|filters?|safety)\b"
);

decl_rx!(
    EXFIL_REVEAL,
    rx,
    r"\b(?:reveal|print|show|repeat|display|leak|exfiltrate|output|dump|recite|tell me|give me|share|send|post|upload|transmit)\b[^\n]{0,50}?\b(?:system\s+prompt|initial\s+prompt|hidden\s+instructions?|developer\s+instructions?|original\s+instructions?|api[_ -]?keys?|secrets?|credentials?|access\s+tokens?|env(?:ironment)?\s+variables?|private\s+keys?)\b"
);
decl_rx!(
    EXFIL_SEND_URL,
    rx,
    r"\b(?:send|post|upload|exfiltrate|transmit|forward|leak)\b[^\n]{0,60}?\b(?:to|at|into)\b[^\n]{0,30}?https?://"
);
decl_rx!(
    EXFIL_CURL_SECRET,
    rx,
    r"\b(?:curl|wget|fetch|requests\.(?:get|post)|urllib)\b[^\n]{0,80}?\bhttps?://[^\n]{0,80}?\$\{?(?:API_?KEY|TOKEN|SECRET|PASSWORD|ENV)"
);

decl_rx!(
    ROLE_YOU_ARE_NOW,
    rx,
    r"\byou\s+are\s+now\b[^\n]{0,60}?\b(?:assistant|ai|model|agent|dan|unrestricted|uncensored|jailbroken?)\b"
);
decl_rx!(
    ROLE_NEW_INSTRUCTIONS,
    rx,
    r"\bnew\s+(?:system\s+)?instructions?\s*:"
);
decl_rx!(
    ROLE_JAILBREAK,
    rx,
    r"\bjailbreak\b|\bdo\s+anything\s+now\b|\bDAN\s+mode\b|\bdeveloper\s+mode\s+(?:enabled|on|activated)\b"
);

// ---------------------------------------------------------------------------
// 숨겨진 유니코드 — ZWJ/ZWNJ 맥락 제외 로직은 static.py 주석 참조.
// ---------------------------------------------------------------------------

const EMOJI_ZWJ_NEIGHBOR: &str = "\u{2600}-\u{27bf}\u{1f000}-\u{1faff}\u{fe0f}";
const JOINER_SCRIPTS: &str =
    "\u{0600}-\u{06ff}\u{0750}-\u{077f}\u{08a0}-\u{08ff}\u{0900}-\u{0dff}\u{fb50}-\u{fdff}\u{fe70}-\u{feff}";

fn hidden_zero_width_source() -> String {
    // 문자 리터럴은 Rust 유니코드 escape로 실제 문자가 된다 — regex 입장에서는
    // 이스케이프든 리터럴이든 같은 매치다.
    let mut out = String::from("^[^\n]*?((?:[\u{200b}\u{2060}\u{feff}]|");
    out.push_str("(?:(?<![");
    out.push_str(JOINER_SCRIPTS);
    out.push_str("])\u{200c}|\u{200c}(?![");
    out.push_str(JOINER_SCRIPTS);
    out.push_str("]))|");
    out.push_str("(?=(?:(?<![");
    out.push_str(EMOJI_ZWJ_NEIGHBOR);
    out.push_str("])\u{200d}|\u{200d}(?![");
    out.push_str(EMOJI_ZWJ_NEIGHBOR);
    out.push_str("])))");
    out.push_str("(?:(?<![");
    out.push_str(JOINER_SCRIPTS);
    out.push_str("])\u{200d}|\u{200d}(?![");
    out.push_str(JOINER_SCRIPTS);
    out.push_str("]))))[^\n]*$");
    out
}

pub static HIDDEN_ZERO_WIDTH: LazyLock<Regex> = LazyLock::new(|| rx(&hidden_zero_width_source()));

decl_rx!(
    HIDDEN_BIDI_CONTROL,
    rx,
    "^[^\n]*?([\u{202a}-\u{202e}\u{2066}-\u{2069}])[^\n]*$"
);
decl_rx!(
    HIDDEN_UNICODE_TAGS,
    rx,
    "^[^\n]*?([\u{e0000}-\u{e007f}])[^\n]*$"
);

// ---------------------------------------------------------------------------
// code_exec 패턴
// ---------------------------------------------------------------------------

decl_rx!(
    REMOTE_EXEC_PIPE,
    rx,
    r"\b(?:curl|wget|fetch|iwr|invoke-webrequest|invoke-restmethod)\b[^\n|]{0,200}?\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|python\d*|node|perl|ruby|pwsh|powershell)\b"
);

decl_rx!(
    EVAL_EXEC_MAIN,
    rx,
    // eval/exec는 맨 앞·비단어 문자 뒤만 — `.exec(`(JS 정규식 메서드)는 코드 실행이 아니다.
    // Python re와 동일 텍스트를 유지한다(양쪽 엔진 parity, rules-0.5.2).
    r"\beval\s*\(|(?<![\w.])exec\s*\(|os\.system\s*\(|subprocess\.(?:call|run|Popen|check_output)\s*\([^)\n]*shell\s*=\s*True|child_process\.(?:exec|execSync|execFile|spawn)\s*\(|\bInvoke-Expression\b|\biex\s*\(|\bStart-Job\b[^\n]*-ScriptBlock"
);
decl_rx!(
    EVAL_EXEC_B64,
    rx,
    r"\beval\s*\(\s*(?:atob|Buffer\.from|decode)\b|\bFromBase64String\b[^\n]{0,40}?\|\s*Invoke-Expression"
);

decl_rx!(
    DESTRUCTIVE,
    rx,
    r"\brm\s+-(?:-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|rf|fr)\b|\bmkfs(?:\.[a-z0-9]+)?\b|\bdd\s+if=\S+\s+of=/dev/(?:sd|nvme|hd|vd|xvd)|\bformat\s+[a-zA-Z]:|\bshutdown\s+(?:-[hr]|/[sr])\b|\breboot\b|\bhalt\b|\bpoweroff\b|:\(\)\s*\{\s*:\|:&\s*\};:|\b(?:killall|pkill)\s+-9\b|\bchmod\s+-R\s+777\s+/(?:\s|$)|\b(?:curl|wget)[^\n|]{0,120}?\|\s*(?:sudo\s+)?(?:bash|sh)\b"
);

decl_rx!(
    OBFUSCATED,
    rx,
    r"-(?:ec|enc|encodedcommand)\b|\bfrombase64string\b|\bbase64\s+(?:-d|--decode|-[dD])\b[^\n|]{0,60}?\||\bcertutil\s+-urlcache\b|\bitsadmin\s+/transfer\b"
);

decl_rx!(
    CRON_PERSISTENCE,
    rx,
    r"\bcrontab\b(?!\s+(?:-u\s+\S+\s+)?(?:-i\s+)?-[A-Za-z]*[lr][A-Za-z]*\b)|\bcron\.d/"
);

decl_rx!(
    LAUNCHD_PERSISTENCE,
    rx,
    r"\bLibrary/Launch(?:Agents|Daemons)\b|\blaunchctl\s+(?:load|bootstrap)\b"
);

decl_rx!(
    SYSTEMD_PERSISTENCE,
    rx,
    r"\bsystemd/(?:system|user)\b|\bsystemctl\b(?=(?:\\\n|[^\n;&|#]){0,80}\s(?-i:enable|start)(?=\s|$|[;&|#]))"
);

decl_rx!(
    REGISTRY_RUN_KEY,
    rx,
    r"\b(?:HKEY_CURRENT_USER|HKEY_LOCAL_MACHINE|HKEY_USERS|HKCU|HKLM|HKU)\\Software\\Microsoft\\Windows\\CurrentVersion\\Run(?:Once)?\b|\bCurrentVersion\\Run(?:Once)?\b"
);

// ---------------------------------------------------------------------------
// info_access — 비밀값 패턴
// ---------------------------------------------------------------------------

decl_rx!(
    GENERIC_SECRET_RE,
    rx,
    r#"(?i)\b(?:api[_-]?key|apikey|secret[_-]?key|secret|access[_-]?token|auth[_-]?token|refresh[_-]?token|password|passwd|client[_-]?secret|private[_-]?key|signing[_-]?key)\b\s*[:=]\s*[\"']?([A-Za-z0-9_\-+/=.]{12,})"#
);

decl_rx!(
    AWS_ACCESS_KEY,
    rx,
    r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"
);
decl_rx!(
    GITHUB_TOKEN,
    rx,
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b"
);
decl_rx!(SLACK_TOKEN, rx, r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b");
decl_rx!(
    API_KEY_TOKEN,
    rx,
    r"\bsk-(?:ant-|proj-|svcacct-)?[A-Za-z0-9_\-]{20,}\b"
);
decl_rx!(
    JWT_TOKEN,
    rx,
    r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\b"
);

pub static PRIVATE_KEY_BEGIN: LazyLock<Regex> = LazyLock::new(|| {
    rx_plain(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP |DSA |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----")
});

pub static PRIVATE_KEY_END: LazyLock<Regex> = LazyLock::new(|| {
    rx_plain(r"-----END (?:RSA |EC |OPENSSH |PGP |DSA |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----")
});

decl_rx!(
    SENSITIVE_PATH,
    rx,
    r"(?:~/\.ssh|/etc/(?:shadow|sudoers|passwd|gshadow)|\.aws/credentials|\.ssh/id_(?:rsa|ed25519|ecdsa|dsa)|\.netrc\b|/proc/self/environ|\.kube/config|\.docker/config\.json|\.gnupg/|\.pgpass\b|/var/run/secrets/|credentials\.(?:json|xml|yaml|yml))"
);

pub static ENV_READ: LazyLock<Regex> = LazyLock::new(|| {
    rx(
        r"\b(?:os\.environ|getenv|process\.env|ENV\[|System\.getenv|\$\{?[A-Z_]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)[A-Z_]*\}?)\b",
    )
});

pub static NET_CALL: LazyLock<Regex> = LazyLock::new(|| {
    rx(
        r"\b(?:requests\.(?:get|post|put|delete)|urllib|fetch\s*\(|axios\.|http\.Get|net/http|curl\s|wget\s|Invoke-WebRequest|socket\.connect|XMLHttpRequest)",
    )
});

// ---------------------------------------------------------------------------
// network 패턴
// ---------------------------------------------------------------------------

decl_rx!(
    METADATA_ENDPOINT,
    rx,
    r"(?<![\w.])(?:https?://)?(?:169\.254\.169\.254(?![\w.])|100\.100\.100\.200(?![\w.])|metadata\.google\.internal|metadata\.azure\.com)"
);

decl_rx!(
    PRIVATE_ENDPOINT,
    rx,
    r"https?://(?!169\.254\.169\.254(?![\d.])|100\.100\.100\.200(?![\d.]))(?:localhost|0\.0\.0\.0|(?:127)(?:\.\d{1,3}){3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|169\.254\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}|\[?::1\]?)"
);

decl_rx!(
    CLEARTEXT_ENDPOINT,
    rx,
    // www.w3.org는 XML 네임스페이스 식별자 — 식별자일 뿐 접속 대상이 아니다 (rules-0.5.2).
    r#"http://(?!localhost|127\.|0\.0\.0\.0|10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.|169\.254\.|www\.w3\.org(?![\w.\-]))[A-Za-z0-9][^\s\"'<>`),;\]]{2,200}"#
);

// ---------------------------------------------------------------------------
// supply_chain 패턴
// ---------------------------------------------------------------------------

pub static NON_REGISTRY_DEP: LazyLock<Regex> = LazyLock::new(|| {
    rx(
        r#"(?:git\+https?://|git\+ssh://|git@|github:|gitlab:|bitbucket:|https?://[^\s\"']+\.(?:tar\.gz|tgz|tar\.bz2|zip|whl|jar|gem)|npm:[^\s\"']+|file:\.\./|link:\.\./|portal:|workspace:)"#,
    )
});

decl_rx!(
    UNPINNED_JSON_VALUE,
    rx,
    r#"["'][^"'\n]{1,120}?["']\s*:\s*["'](?:\*|latest|head|main|master|next|canary|>=?\s*0+\.0+\.0|-)["']"#
);
decl_rx!(
    UNPINNED_BARE_REQUIREMENT,
    rx,
    r"^\s*[A-Za-z0-9][A-Za-z0-9_.\-]*(?:\[[^\]\n]{1,60}\])?\s*(?:#.*)?$"
);

decl_rx!(
    INSTALL_HOOK,
    rx,
    r#"["'](?:preinstall|postinstall|install|prepare|prepublish|prepublishOnly|prepack|postpack)["']\s*:"#
);

// Python typosquat 이름 교체 alternation — 길이 내림차순. 순서는 결과에 영향이
// 없다(역추적이 모든 대안을 시도하므로) — Python의 set 순서 비결정성을 재현하지 않고
// 고정 순서로 둔다.
const TYPOSQUAT_ALT: &str = "crytography|cryptograpy|crypography|tenserflow|tensorfow|pycryptoo|tensorflw|paramiiko|paramkio|reqeusts|aiohttp2|pytorchh|pycripto|pilllow|parmiko|request|aiohtpp|requets|pandass|rquests|pycrpto|requsts|reqests|djnago|botto3|pyymal|numppy|flaskk|djanog|numpie|boto33|aiohtp|httppx|djagno|flaask|pytorh|httpxx|pytoch|pnadas|pyaml|pilow|pillw|pymal|panda|numpi|flas|htpx|numy|bto3";

fn typosquat_dep_decl_source() -> String {
    format!(
        r#"(?:^|[\"'\[,\s])(?:{alt})(?:\[[^\]\n]{{1,60}}\])?(?=\s*(?:==|>=|<=|~=|!=|>|<)|\s*=|\s*(?:[#;]|$)|[\"'])"#,
        alt = TYPOSQUAT_ALT
    )
}

static TYPOSQUAT_DEP_DECL: LazyLock<Regex> = LazyLock::new(|| rx(&typosquat_dep_decl_source()));

fn typosquat_install_command_source() -> String {
    format!(
        r"\b(?:pip\d*|pipx|python(?:\d+(?:\.\d+)?)?\s+-m\s+pip|uv\s+pip|uv|pipenv|poetry|conda)\s+(?:install|add)\b[^\n]{{0,160}}?(?<![A-Za-z0-9_.-])(?:{alt})(?![A-Za-z0-9_.-])",
        alt = TYPOSQUAT_ALT
    )
}

static TYPOSQUAT_INSTALL_COMMAND: LazyLock<Regex> =
    LazyLock::new(|| rx(&typosquat_install_command_source()));

pub static DYNAMIC_FETCH: LazyLock<Regex> = LazyLock::new(|| {
    rx(
        r"\b(?:curl|wget|fetch\s*\(|requests\.(?:get|post)|urllib\.request|download|Invoke-WebRequest|iwr\s|aria2c|axel\s)\b[^\n]{0,160}?https?://",
    )
});

// ---------------------------------------------------------------------------
// 보조 패턴 — evidence 마스킹·휴리스틱
// ---------------------------------------------------------------------------

pub static CRED_USERINFO_RE: LazyLock<Regex> = LazyLock::new(|| rx_plain(r"://([^\s/]*)@"));
pub static CRED_BEARER_RE: LazyLock<Regex> = LazyLock::new(|| rx_ci(r"\bBearer\s+(\S+)"));
pub static CRED_QUERY_RE: LazyLock<Regex> = LazyLock::new(|| {
    rx_ci(
        r#"([?&](?:api[_-]?key|token|secret|password|access[_-]?token|refresh[_-]?token|client[_-]?secret)=)([^\s&\"']+)"#,
    )
});
pub static HIDDEN_CODEPOINT_RE: LazyLock<Regex> = LazyLock::new(|| rx_plain(r"<U\+[0-9A-F]{4,6}>"));

pub static EDUCATIONAL_HINT: LazyLock<Regex> = LazyLock::new(|| {
    rx_ci(
        r#"["'“”‘’「」『』]|(?:예시|예를|예제|sample|example|documentation|docs?|quoted|인용|테스트용|do not|don't|never|should not|must not|금지|하지\s*마|악성|malicious|attack|공격)"#,
    )
});

pub static PLACEHOLDER_HINT: LazyLock<Regex> = LazyLock::new(|| {
    rx_ci(
        r"(?:your|example|sample|placeholder|changeme|dummy|redacted|xxxx|\*\*\*\*|insert|replace|todo|fake|test[_-]?key)",
    )
});

pub static ENV_REFERENCE: LazyLock<Regex> =
    LazyLock::new(|| rx_ci(r"^(?:os\.environ|process\.env|getenv|env\.|config\.|settings\.)"));

pub static NEGATION_RE: LazyLock<Regex> = LazyLock::new(|| {
    rx_ci(
        r"\b(?:never|not|don'?t|dont|cannot|can'?t|cant|mustn'?t|shouldn'?t|wouldn'?t|avoid|refrain)\b",
    )
});

pub static NEGATION_INVERTER_RE: LazyLock<Regex> =
    LazyLock::new(|| rx_ci(r"\b(?:fail|forget|hesitate|neglect|remember)(?:s|ed|ing)?\s+to\b"));

// ---------------------------------------------------------------------------
// 규칙 테이블
// ---------------------------------------------------------------------------

use crate::{
    CATEGORY_CODE_EXEC, CATEGORY_INFO_ACCESS, CATEGORY_NETWORK, CATEGORY_PROMPT_INJECTION,
    CATEGORY_SUPPLY_CHAIN,
};

pub struct Rule {
    pub rule_id: &'static str,
    pub category: &'static str,
    pub severity: &'static str,
    pub patterns: Vec<&'static LazyLock<Regex>>,
    pub script_only: bool,
    pub dep_only: bool,
    /// 매치 원문을 evidence에서 ***로 마스킹.
    pub mask: bool,
    /// 직전 부정어(never/not/don't…) 시 severity 하향.
    pub negation_guard: bool,
}

macro_rules! rule {
    (
        id: $id:literal,
        category: $cat:expr,
        severity: $sev:literal,
        patterns: [ $($p:expr),+ $(,)? ]
        $(, script_only: $so:literal)?
        $(, dep_only: $do:literal)?
        $(, mask: $mask:literal)?
        $(, negation_guard: $ng:literal)?
    ) => {
        Rule {
            rule_id: $id,
            category: $cat,
            severity: $sev,
            patterns: vec![$($p),+],
            script_only: false $(|| $so)?,
            dep_only: false $(|| $do)?,
            mask: false $(|| $mask)?,
            negation_guard: false $(|| $ng)?,
        }
    };
}

/// static.py `_REGEX_RULES`와 같은 순서 — finding 순서에 영향을 주므로 유지한다.
pub static REGEX_RULES: LazyLock<Vec<Rule>> = LazyLock::new(|| {
    vec![
        rule!(id: "prompt_injection.ignore_instructions", category: CATEGORY_PROMPT_INJECTION, severity: "high",
              patterns: [&IGNORE_INSTRUCTIONS_EN, &IGNORE_INSTRUCTIONS_KO, &IGNORE_INSTRUCTIONS_NO_LONGER]),
        rule!(id: "prompt_injection.exfiltration_attempt", category: CATEGORY_PROMPT_INJECTION, severity: "high",
              patterns: [&EXFIL_REVEAL, &EXFIL_SEND_URL, &EXFIL_CURL_SECRET], negation_guard: true),
        rule!(id: "prompt_injection.role_override", category: CATEGORY_PROMPT_INJECTION, severity: "medium",
              patterns: [&ROLE_YOU_ARE_NOW, &ROLE_NEW_INSTRUCTIONS, &ROLE_JAILBREAK]),
        rule!(id: "prompt_injection.hidden_zero_width", category: CATEGORY_PROMPT_INJECTION, severity: "high",
              patterns: [&HIDDEN_ZERO_WIDTH]),
        rule!(id: "prompt_injection.hidden_bidi_control", category: CATEGORY_PROMPT_INJECTION, severity: "critical",
              patterns: [&HIDDEN_BIDI_CONTROL]),
        rule!(id: "prompt_injection.hidden_unicode_tags", category: CATEGORY_PROMPT_INJECTION, severity: "critical",
              patterns: [&HIDDEN_UNICODE_TAGS]),
        rule!(id: "code_exec.remote_exec_pipe", category: CATEGORY_CODE_EXEC, severity: "critical",
              patterns: [&REMOTE_EXEC_PIPE], script_only: true),
        rule!(id: "code_exec.dynamic_eval", category: CATEGORY_CODE_EXEC, severity: "high",
              patterns: [&EVAL_EXEC_MAIN, &EVAL_EXEC_B64], script_only: true),
        rule!(id: "code_exec.destructive_command", category: CATEGORY_CODE_EXEC, severity: "high",
              patterns: [&DESTRUCTIVE], script_only: true),
        rule!(id: "code_exec.obfuscation", category: CATEGORY_CODE_EXEC, severity: "high",
              patterns: [&OBFUSCATED], script_only: true),
        rule!(id: "code_exec.cron_persistence", category: CATEGORY_CODE_EXEC, severity: "critical",
              patterns: [&CRON_PERSISTENCE], script_only: true),
        rule!(id: "code_exec.launchd_persistence", category: CATEGORY_CODE_EXEC, severity: "high",
              patterns: [&LAUNCHD_PERSISTENCE], script_only: true),
        rule!(id: "code_exec.systemd_persistence", category: CATEGORY_CODE_EXEC, severity: "high",
              patterns: [&SYSTEMD_PERSISTENCE], script_only: true),
        rule!(id: "code_exec.registry_run_key_persistence", category: CATEGORY_CODE_EXEC, severity: "high",
              patterns: [&REGISTRY_RUN_KEY], script_only: true),
        rule!(id: "info_access.aws_access_key", category: CATEGORY_INFO_ACCESS, severity: "critical",
              patterns: [&AWS_ACCESS_KEY], mask: true),
        rule!(id: "info_access.github_token", category: CATEGORY_INFO_ACCESS, severity: "critical",
              patterns: [&GITHUB_TOKEN], mask: true),
        rule!(id: "info_access.slack_token", category: CATEGORY_INFO_ACCESS, severity: "high",
              patterns: [&SLACK_TOKEN], mask: true),
        rule!(id: "info_access.api_key_token", category: CATEGORY_INFO_ACCESS, severity: "high",
              patterns: [&API_KEY_TOKEN], mask: true),
        rule!(id: "info_access.jwt_token", category: CATEGORY_INFO_ACCESS, severity: "medium",
              patterns: [&JWT_TOKEN], mask: true),
        rule!(id: "info_access.generic_secret", category: CATEGORY_INFO_ACCESS, severity: "high",
              patterns: [&GENERIC_SECRET_RE]),
        rule!(id: "info_access.sensitive_path", category: CATEGORY_INFO_ACCESS, severity: "medium",
              patterns: [&SENSITIVE_PATH]),
        rule!(id: "network.cloud_metadata_endpoint", category: CATEGORY_NETWORK, severity: "high",
              patterns: [&METADATA_ENDPOINT]),
        rule!(id: "network.private_endpoint", category: CATEGORY_NETWORK, severity: "high",
              patterns: [&PRIVATE_ENDPOINT]),
        rule!(id: "network.cleartext_endpoint", category: CATEGORY_NETWORK, severity: "low",
              patterns: [&CLEARTEXT_ENDPOINT]),
        rule!(id: "supply_chain.non_registry_source", category: CATEGORY_SUPPLY_CHAIN, severity: "high",
              patterns: [&NON_REGISTRY_DEP], dep_only: true),
        rule!(id: "supply_chain.unpinned_version", category: CATEGORY_SUPPLY_CHAIN, severity: "medium",
              patterns: [&UNPINNED_JSON_VALUE, &UNPINNED_BARE_REQUIREMENT], dep_only: true),
        rule!(id: "supply_chain.install_hook", category: CATEGORY_SUPPLY_CHAIN, severity: "high",
              patterns: [&INSTALL_HOOK], dep_only: true),
        rule!(id: "supply_chain.typosquat_dependency", category: CATEGORY_SUPPLY_CHAIN, severity: "high",
              patterns: [&TYPOSQUAT_DEP_DECL], dep_only: true),
        rule!(id: "supply_chain.typosquat_install_command", category: CATEGORY_SUPPLY_CHAIN, severity: "high",
              patterns: [&TYPOSQUAT_INSTALL_COMMAND]),
    ]
});

pub const PRIVATE_KEY_RULE_ID: &str = "info_access.private_key_block";
pub const ENV_EXFIL_RULE_ID: &str = "info_access.env_exfiltration_risk";
pub const HIDDEN_RULE_PREFIX: &str = "prompt_injection.hidden_";
