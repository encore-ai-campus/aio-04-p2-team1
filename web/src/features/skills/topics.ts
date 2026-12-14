/** 스킬 주제 분류 — name+description 키워드 규칙.
 *  workmateboard v2/features/skills/topics.ts 이식 후 agentcenter 아틀라스
 *  (5×5 고정 격자)에 맞춰 24개 주제 + 기타 = 25칸으로 세분화했다.
 *  배열 순서가 곧 아틀라스 배치 순서다 — 5개씩 5행(보안/개발/AI/지식/운영).
 *  첫 매칭 우선이므로 구체 주제를 앞에, 일반 주제를 뒤에 둔다. */

/* ---------------- 주제 분류 ---------------- */

interface TopicDef {
  key: string;
  ko: string;
  en: string;
  /** 소문자 substring 매칭 키워드 (name + description 대상) */
  kw: string[];
}

export const TOPICS: TopicDef[] = [
  // ---- 1행: 보안·신뢰 ----
  {
    key: "security",
    ko: "보안",
    en: "Security",
    kw: ["보안", "취약점", "security", "pentest", "redteam", "red-team", "red team", "burp", "bugcrowd", "hackerone", "hunt", "owasp", "cve", "exploit", "xss", "sqli", "ssrf", "injection", "csrf", "malware", "reverse engineering"],
  },
  {
    key: "supplychain",
    ko: "공급망",
    en: "Supply chain",
    kw: ["공급망", "supply chain", "supplychain", "typosquat", "dependency confusion", "sbom", "provenance", "slsa", "signature", "서명", "license", "라이선스", "package registry", "pip-audit", "npm audit", "취약 의존성"],
  },
  {
    key: "identity",
    ko: "인증·권한",
    en: "Identity",
    kw: ["인증", "auth", "oauth", "oidc", "saml", "jwt", "sso", "mfa", "2fa", "session", "세션", "rbac", "abac", "acl", "keycloak", "okta", "entra", "로그인", "권한"],
  },
  {
    key: "network",
    ko: "네트워크",
    en: "Network",
    kw: ["네트워크", "dns", "tcp", "udp", "tls", "ssl", "http", "grpc", "websocket", "proxy", "cdn", "bgp", "vpn", "firewall", "방화벽", "packet", "패킷", "로드밸런서", "nginx", "caddy"],
  },
  {
    key: "cloudsec",
    ko: "클라우드 보안",
    en: "Cloud security",
    kw: ["iam", "kms", "secrets", "시크릿", "vault", "hardening", "misconfig", "설정 오류", "imds", "metadata service", "bucket", "s3", "security group", "보안 그룹", "최소 권한"],
  },

  // ---- 2행: 개발·품질 ----
  {
    key: "backend",
    ko: "백엔드",
    en: "Backend",
    kw: ["backend", "백엔드", "api", "rest", "graphql", "fastapi", "django", "flask", "express", "nestjs", "spring", "rails", "laravel", "microservice", "마이크로서비스", "queue", "celery", "worker", "서버", "postgres", "mysql", "sqlite", "redis", "mongo", "migration", "마이그레이션", "orm", "database", "데이터베이스", "트랜잭션", "인덱스"],
  },
  {
    key: "frontend",
    ko: "프런트엔드",
    en: "Frontend",
    kw: ["frontend", "프런트", "react", "next.js", "nextjs", "vue", "nuxt", "svelte", "angular", "css", "tailwind", "html", "dom", "브라우저", "browser", "a11y", "접근성", "spa", "ssr", "storybook", "웹"],
  },
  {
    key: "runtime",
    ko: "언어·런타임",
    en: "Language runtime",
    kw: ["python", "rust", "golang", "java", "kotlin", "swift", "typescript", "javascript", "perl", "php", "ruby", "f#", "c#", "wasm", "컴파일", "concurrency", "async", "coroutine", "메모리 관리", "runtime", "런타임", "deno", "bun"],
  },
  {
    key: "testing",
    ko: "테스트",
    en: "Testing",
    kw: ["test", "테스트", "pytest", "vitest", "jest", "playwright", "cypress", "e2e", "coverage", "tdd", "fuzz", "property-based", "mock", "fixture", "회귀"],
  },
  {
    key: "debugging",
    ko: "디버그",
    en: "Debugging",
    kw: ["debug", "디버그", "breakpoint", "dap", "profiler", "profiling", "trace", "스택트레이스", "repro", "bisect", "gdb", "lldb", "valgrind", "sanitizer"],
  },

  // ---- 3행: AI·에이전트 ----
  {
    key: "agent",
    ko: "에이전트",
    en: "Agents",
    kw: ["에이전트", "agent", "harness", "autonomous", "loop", "planner", "subagent", "swarm", "mcp", "computer use", "tool use", "오케스트레이션", "orchestration"],
  },
  {
    key: "prompt",
    ko: "프롬프트·맥락",
    en: "Prompt & context",
    kw: ["prompt", "프롬프트", "context", "컨텍스트", "compaction", "instruction", "few-shot", "chain-of-thought", "system prompt", "토큰 예산", "token budget"],
  },
  {
    key: "retrieval",
    ko: "검색·기억",
    en: "Retrieval & memory",
    kw: ["rag", "retrieval", "임베딩", "embedding", "vector", "벡터", "semantic search", "memory", "메모리", "recall", "knowledge base", "지식 베이스", "rerank", "graphrag", "chunk"],
  },
  {
    key: "evals",
    ko: "평가·관측",
    en: "Evals & observability",
    kw: ["eval", "평가", "benchmark", "벤치마크", "observability", "관측", "telemetry", "tracing", "latency", "지연", "token usage"],
  },
  {
    key: "model",
    ko: "모델·추론",
    en: "Models & inference",
    kw: ["모델", "model", "llm", "gpt", "claude", "gemini", "inference", "추론", "fine-tune", "파인튜닝", "quantization", "serving", "ollama", "vllm", "머신러닝", "딥러닝", "transformer"],
  },

  // ---- 4행: 지식·콘텐츠 ----
  {
    key: "spec",
    ko: "기획·명세",
    en: "Spec & planning",
    kw: ["speckit", "spec-kit", "spec kit", "specify", "명세", "기획", "prd", "roadmap", "요구사항", "user story", "acceptance criteria", "rfc"],
  },
  {
    key: "writing",
    ko: "글쓰기",
    en: "Writing",
    kw: ["글쓰기", "writing", "article", "blog", "essay", "report", "리포트", "번역", "humanize", "copywriting", "카피", "뉴스레터", "newsletter"],
  },
  {
    key: "docs",
    ko: "문서·위키",
    en: "Docs & wiki",
    kw: ["docs", "문서", "wiki", "위키", "adr", "changelog", "readme", "runbook", "문서화", "매뉴얼", "manual"],
  },
  {
    key: "research",
    ko: "연구·분석",
    en: "Research",
    kw: ["research", "연구", "논문", "paper", "literature", "survey", "due diligence", "market", "경쟁사", "osint", "리서치"],
  },
  {
    key: "design",
    ko: "디자인·경험",
    en: "Design & UX",
    kw: ["디자인", "design", "ux", "ui", "figma", "typography", "타이포", "layout", "레이아웃", "color", "색상", "animation", "애니메이션", "mockup", "와이어프레임"],
  },

  // ---- 5행: 인프라·운영 ----
  {
    key: "data",
    ko: "데이터",
    en: "Data",
    kw: ["데이터", "data", "sql", "etl", "pipeline", "warehouse", "spark", "pandas", "dataframe", "analytics", "시각화", "chart", "대시보드", "dashboard", "metric", "kpi", "통계"],
  },
  {
    key: "cloud",
    ko: "클라우드·배포",
    en: "Cloud & deploy",
    kw: ["cloud", "aws", "gcp", "azure", "vercel", "netlify", "render", "deploy", "배포", "vps", "terraform", "iac", "serverless", "heroku", "fly.io", "docker", "kubernetes", "k8s", "helm", "container", "컨테이너", "compose", "argo", "istio"],
  },
  {
    key: "automation",
    ko: "자동화·CI",
    en: "Automation & CI",
    kw: ["자동화", "automation", "ci", "cd", "github actions", "cron", "schedule", "스케줄", "workflow", "워크플로", "webhook", "hook", "task runner", "n8n", "zapier"],
  },
  {
    key: "devtools",
    ko: "개발 도구",
    en: "DevTools",
    kw: ["git", "github", "gitlab", "cli", "terminal", "터미널", "shell", "bash", "zsh", "lint", "eslint", "ruff", "build", "빌드", "vscode", "editor", "code review", "shellcheck", "pre-commit", "husky"],
  },
];

export const OTHER_TOPIC = "other";
/** 아틀라스 25칸 = 24개 주제 + 기타. */
export const TOPIC_COUNT = TOPICS.length + 1;

/* ---------------- 12개 주제 그룹 ---------------- */

export interface TopicGroup {
  key: string;
  ko: string;
  en: string;
  /** 이 그룹에 속하는 세부 주제 키 (TOPICS/OTHER_TOPIC) */
  members: string[];
}

export const TOPIC_GROUPS: TopicGroup[] = [
  { key: "trust",     ko: "보안·신뢰",   en: "Trust & security", members: ["security", "supplychain", "cloudsec"] },
  { key: "netid",     ko: "인증·네트워크", en: "Identity & network", members: ["identity", "network"] },
  { key: "backend",   ko: "백엔드·데이터", en: "Backend & data",  members: ["backend", "data"] },
  { key: "frontend",  ko: "프런트·디자인", en: "Frontend & design", members: ["frontend", "design"] },
  { key: "runtime",   ko: "언어·런타임",  en: "Language runtime", members: ["runtime", "debugging"] },
  { key: "testing",   ko: "테스트",       en: "Testing",          members: ["testing"] },
  { key: "ai",        ko: "AI·에이전트",   en: "AI & agents",      members: ["agent", "prompt", "retrieval", "evals", "model"] },
  { key: "spec",      ko: "기획·문서",    en: "Spec & docs",      members: ["spec", "docs"] },
  { key: "writing",   ko: "글쓰기·연구",  en: "Writing & research", members: ["writing", "research"] },
  { key: "cloud",     ko: "클라우드·배포", en: "Cloud & deploy",   members: ["cloud"] },
  { key: "automation",ko: "자동화·도구",  en: "Automation & tools", members: ["automation", "devtools"] },
  { key: "other",     ko: "기타",         en: "Other",            members: [OTHER_TOPIC] },
];

const GROUP_OF = new Map<string, string>(
  TOPIC_GROUPS.flatMap((g) => g.members.map((m) => [m, g.key] as const)),
);
/** 세부 주제 키 → 12개 그룹 키. 미등록 주제는 other로 보낸다. */
export function groupOf(topic: string): string {
  return GROUP_OF.get(topic) ?? "other";
}

/** name + description의 키워드 규칙으로 주제를 분류. 첫 매칭 우선, 없으면 "other".
 *  짧은 ASCII 키워드(≤4자)는 단어 경계 매칭 — "git"이 digital/legitimate에 오탐하지 않도록. */
export function classifyTopic(name: string, description?: string): string {
  const text = `${name} ${(description || "").slice(0, 300)}`.toLowerCase();
  const bounded = new Map<string, RegExp>();
  const isBoundaryKw = (k: string) => /^[a-z0-9]{1,4}$/.test(k);
  const match = (k: string): boolean => {
    if (!isBoundaryKw(k)) return text.includes(k);
    let re = bounded.get(k);
    if (!re) {
      re = new RegExp(`(^|[^a-z0-9])${k.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}([^a-z0-9]|$)`);
      bounded.set(k, re);
    }
    return re.test(text);
  };
  for (const tp of TOPICS) {
    if (tp.kw.some(match)) return tp.key;
  }
  return OTHER_TOPIC;
}
