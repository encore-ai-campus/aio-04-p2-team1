//! 파일 분류 — 어떤 규칙을 어떤 파일에 적용할지 (static.py의 분류 함수 포트).

/// 스크립트 확장자 집합 — static.py `_SCRIPT_EXTS`(점 제외 형태).
const SCRIPT_EXTS: &[&str] = &[
    "sh", "bash", "zsh", "ksh", "py", "pyw", "js", "mjs", "cjs", "jsx", "ts", "tsx", "ps1", "psm1",
    "bat", "cmd", "rb", "pl", "pm", "php", "lua", "r", "scala", "groovy", "ex", "exs", "erl", "hs",
    "go", "rs", "c", "cc", "cpp", "h", "hpp", "java", "kt", "swift", "m", "mm", "cs", "fs", "vb",
    "sql",
];

/// 문서 확장자 — static.py `_DOC_EXTS`.
const DOC_EXTS: &[&str] = &["md", "mdx", "markdown", "txt", "rst"];

const DEP_MANIFEST_NAMES: &[&str] = &[
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-test.txt",
    "requirements.in",
    "uv.lock",
    "pyproject.toml",
    "pipfile",
    "pipfile.lock",
    "poetry.lock",
    "setup.py",
    "setup.cfg",
    "gemfile",
    "gemfile.lock",
    "go.mod",
    "go.sum",
    "cargo.toml",
    "cargo.lock",
    "composer.json",
    "composer.lock",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "packages.config",
    "podfile",
    "podfile.lock",
    "pubspec.yaml",
    "pubspec.lock",
    "deno.json",
    "deno.jsonc",
    "bun.lockb",
    "flake.nix",
    "shell.nix",
    "dockerfile",
    "makefile",
    "makefile.am",
    "cmakelists.txt",
    "meson.build",
    "conanfile.txt",
    "vcpkg.json",
    "packages.lock.json",
    "paket.dependencies",
    "paket.lock",
    "mix.exs",
    "mix.lock",
];

const PYTHON_DEP_MANIFEST_NAMES: &[&str] = &[
    "pyproject.toml",
    "pipfile",
    "pipfile.lock",
    "poetry.lock",
    "setup.py",
    "setup.cfg",
    "uv.lock",
];

/// 확장자 없이 실행 명령을 담는 파일.
const EXEC_BASENAMES: &[&str] = &[
    "dockerfile",
    "makefile",
    "justfile",
    "taskfile",
    "rakefile",
    "procfile",
];

/// Python `path.rsplit("/", 1)[-1].lower()` — 슬래시 뒤 마지막 세그먼트의 lowercase.
pub fn basename(path: &str) -> String {
    let last = path.rsplit('/').next().unwrap_or(path);
    last.to_lowercase()
}

fn is_requirements_variant(name: &str) -> bool {
    // Python의 startswith(("requirements", "requirements-", "requirements_"))는
    // "requirements" 접두 하나가 나머지 둘을 포함한다.
    name.starts_with("requirements") && (name.ends_with(".txt") || name.ends_with(".in"))
}

/// 실행 가능 계열 파일 — 확장자 또는 shebang(#!)으로 판별.
pub fn is_script(path: &str, text: &str) -> bool {
    let name = basename(path);
    if name.contains('.') {
        if let Some(ext) = name.rsplit('.').next() {
            if SCRIPT_EXTS.contains(&ext) {
                return true;
            }
        }
    }
    if EXEC_BASENAMES.contains(&name.as_str()) {
        return true;
    }
    // Dockerfile.dev 같은 변형은 실행 파일 — 단 Dockerfile.md 등 문서는 제외.
    if name.starts_with("dockerfile") {
        let suffix = if name.contains('.') {
            name.rsplit('.').next().unwrap_or("")
        } else {
            ""
        };
        if !DOC_EXTS.contains(&suffix) {
            return true;
        }
    }
    text.trim_start().starts_with("#!")
}

pub fn is_dep_manifest(path: &str) -> bool {
    let name = basename(path);
    if DEP_MANIFEST_NAMES.contains(&name.as_str()) {
        return true;
    }
    is_requirements_variant(&name)
}

/// Python 패키지 typosquat 표를 적용하는 Python 의존성 파일.
pub fn is_python_dep_manifest(path: &str) -> bool {
    let name = basename(path);
    if PYTHON_DEP_MANIFEST_NAMES.contains(&name.as_str()) {
        return true;
    }
    is_requirements_variant(&name)
}

/// Documentation-only file (examples there are not executable).
pub fn is_doc_file(path: &str) -> bool {
    let name = basename(path);
    if !name.contains('.') {
        return false;
    }
    let ext = name.rsplit('.').next().unwrap_or("");
    DOC_EXTS.contains(&ext)
}
