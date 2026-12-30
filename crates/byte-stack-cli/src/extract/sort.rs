//! Sorts tracked files into the groups that an inventory reports, and leaves out the ones that it never opens.

use std::path::Path;

use byte_stack_core::rx;
use byte_stack_core::safety::{has_local_path, has_secret};

const VENDOR_BUILD_DIRS: [&str; 24] = [
    "node_modules",
    "vendor",
    "third_party",
    "dist",
    "build",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    ".tox",
    ".nox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    ".cache",
    "coverage",
    "htmlcov",
    ".gradle",
    "Pods",
    "bower_components",
    ".terraform",
    ".eggs",
];

rx! {
    SECRET_NAME = concat!(
        r"(?i)^\.env|\.(?:pem|key|p12|pfx|jks|keystore|kdbx|secret|secrets)\n?$",
        r"|^id_(?:rsa|ed25519|ecdsa|dsa)(?:\..+)?\n?$|^credentials(?:\..+)?\n?$",
        r"|credentials.*\.(?:json|ya?ml|toml|ini|txt)\n?$|^secrets?\.(?:json|ya?ml|toml|ini|txt)\n?$",
        r"|^service[-_]account.*\.json\n?$|^\.(?:netrc|npmrc|pypirc|htpasswd)\n?$",
    )
}
rx! {
    MACHINE_LOCAL = concat!(
        r"(?i)^\.local(?:\..+)?$|.\.local(?:\..+)?$|^(?:\.DS_Store|Thumbs\.db|Desktop\.ini)$",
        r"|.\.(?:swp|swo)$|.~$",
    )
}

const CI_PATHS: [&str; 9] = [
    ".gitlab-ci.yml",
    ".gitlab-ci.yaml",
    ".circleci/config.yml",
    ".circleci/config.yaml",
    "jenkinsfile",
    "azure-pipelines.yml",
    "azure-pipelines.yaml",
    ".travis.yml",
    "bitbucket-pipelines.yml",
];
const HOOK_PATHS: [&str; 7] = [
    ".pre-commit-config.yaml",
    ".pre-commit-config.yml",
    ".lefthook.yml",
    "lefthook.yml",
    "lefthook.yaml",
    ".gitattributes",
    ".claude/settings.json",
];
const STEERING_NAMES: [&str; 5] = [
    "agents.md",
    "claude.md",
    "gemini.md",
    "codex.md",
    "copilot.md",
];
const DIRECTIVE_NAMES: [&str; 10] = [
    "contributing.md",
    "glossary.md",
    "standards.md",
    "conventions.md",
    "style.md",
    "styleguide.md",
    "style-guide.md",
    "scripts.md",
    "code_of_conduct.md",
    "security.md",
];
const DIRECTIVE_PATHS: [&str; 7] = [
    "docs/standards.md",
    "docs/conventions.md",
    "docs/style-guide.md",
    "docs/styleguide.md",
    "docs/workflow.md",
    "docs/contributing.md",
    ".github/contributing.md",
];
const TASK_RUNNER_NAMES: [&str; 17] = [
    "makefile",
    "gnumakefile",
    "justfile",
    "taskfile.yml",
    "taskfile.yaml",
    "package.json",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "noxfile.py",
    "cargo.toml",
    "go.mod",
    "rakefile",
    "turbo.json",
    "nx.json",
    "mise.toml",
    "procfile",
];
const QUALITY_NAMES: [&str; 26] = [
    ".editorconfig",
    ".flake8",
    ".pylintrc",
    "pylintrc",
    ".isort.cfg",
    ".bandit",
    ".shellcheckrc",
    ".hadolint.yaml",
    "biome.json",
    "biome.jsonc",
    "pyrightconfig.json",
    "jsconfig.json",
    "oxlint.json",
    ".oxlintrc.json",
    "deno.json",
    "renovate.json",
    "ruff.toml",
    ".ruff.toml",
    "mypy.ini",
    ".mypy.ini",
    ".golangci.yml",
    ".golangci.yaml",
    "rustfmt.toml",
    ".rustfmt.toml",
    "clippy.toml",
    ".clippy.toml",
];
const QUALITY_PREFIXES: [&str; 8] = [
    ".eslintrc",
    "eslint.config.",
    ".prettierrc",
    "prettier.config.",
    "tsconfig.",
    ".stylelintrc",
    ".markdownlint",
    ".yamllint",
];
const SCRIPT_DIRS: [&str; 4] = ["scripts", "script", "bin", "tools"];
const SCRIPT_SUFFIXES: [&str; 11] = [
    "sh", "bash", "zsh", "py", "ts", "js", "mjs", "cjs", "rb", "pl", "ps1",
];

/// A tracked file as Git lists it.
#[derive(Clone, Debug)]
pub(super) struct Tracked {
    pub(super) path: String,
    pub(super) mode: String,
}

/// A group of files in an inventory.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(super) enum Group {
    Adrs,
    Ci,
    Directives,
    GitHooks,
    Quality,
    Scripts,
    Steering,
    TaskRunners,
}

impl Group {
    pub(super) const ALL: [Self; 8] = [
        Self::Adrs,
        Self::Ci,
        Self::Directives,
        Self::GitHooks,
        Self::Quality,
        Self::Scripts,
        Self::Steering,
        Self::TaskRunners,
    ];

    pub(super) const fn as_str(self) -> &'static str {
        match self {
            Self::Adrs => "adrs",
            Self::Ci => "ci",
            Self::Directives => "directives",
            Self::GitHooks => "git_hooks",
            Self::Quality => "quality",
            Self::Scripts => "scripts",
            Self::Steering => "steering",
            Self::TaskRunners => "task_runners",
        }
    }
}

/// Returns why a path is never opened, from its mode and the name of each of its parts.
pub(super) fn exclusion_by_name(path: &str, mode: &str) -> Option<&'static str> {
    match mode {
        "120000" => return Some("symlink"),
        "160000" => return Some("submodule"),
        _ => {}
    }
    let parts: Vec<&str> = path.split('/').collect();
    let folders = &parts[..parts.len() - 1];
    if folders.iter().any(|part| VENDOR_BUILD_DIRS.contains(part)) {
        return Some("vendored_or_build");
    }
    if parts.iter().any(|part| SECRET_NAME.is_match(part, true)) {
        return Some("secret_file");
    }
    let is_local = parts.iter().any(|part| MACHINE_LOCAL.is_match(part, true));
    is_local.then_some("machine_local")
}

/// Returns why a path is never opened or shown. A path that itself holds a secret or a home path is one of these.
pub(super) fn exclusion(path: &str, mode: &str) -> Option<&'static str> {
    exclusion_by_name(path, mode)
        .or_else(|| has_secret(path).then_some("secret_file"))
        .or_else(|| has_local_path(path, true).then_some("machine_local"))
}

/// Returns the path that stands for an asset of the repository in the checks above. A folder stands for a file in it.
pub(super) fn asset_path(key: &str, is_dir: bool) -> String {
    if is_dir {
        format!("{key}/_")
    } else {
        key.to_owned()
    }
}

/// The mode of a plain file.
pub(super) const PLAIN: &str = "100644";

/// Returns the suffix of a file name without its dot.
pub(super) fn suffix(name: &str) -> &str {
    Path::new(name)
        .extension()
        .and_then(|suffix| suffix.to_str())
        .unwrap_or_default()
}

/// Returns the group of a path that [`exclusion`] lets through.
pub(super) fn group(path: &str, mode: &str) -> Option<Group> {
    let parts: Vec<&str> = path.split('/').collect();
    let first = parts[0];
    if first == ".byte-stack" {
        return None;
    }
    let lower = path.to_lowercase();
    let name = lower.rsplit('/').next().unwrap_or_default();
    let suffix = suffix(name);
    let is_below = |folders: &[&str]| folders.iter().any(|folder| lower.starts_with(folder));
    let is_named = |starts: &[&str]| starts.iter().any(|start| name.starts_with(start));
    let is_yaml = matches!(suffix, "yml" | "yaml");
    let is_markdown = matches!(suffix, "md" | "mdx");

    let is_workflow = parts.len() >= 3 && first == ".github" && parts[1] == "workflows";
    let is_buildkite = parts.len() >= 2 && first == ".buildkite";
    if (is_yaml && (is_workflow || is_buildkite)) || CI_PATHS.contains(&lower.as_str()) {
        return Some(Group::Ci);
    }
    let is_husky = first == ".husky" && parts.len() == 2 && !name.starts_with('_');
    let is_hook_folder = matches!(first, ".githooks" | "githooks") && parts.len() >= 2;
    if HOOK_PATHS.contains(&lower.as_str())
        || is_husky
        || is_hook_folder
        || is_named(&[".lintstagedrc", "lint-staged.config."])
    {
        return Some(Group::GitHooks);
    }
    if STEERING_NAMES.contains(&name)
        || matches!(
            lower.as_str(),
            ".github/copilot-instructions.md" | ".cursorrules"
        )
        || is_below(&[".cursor/rules/"])
    {
        return Some(Group::Steering);
    }
    if is_markdown
        && is_below(&[
            "docs/adr/",
            "docs/adrs/",
            "docs/decisions/",
            "adr/",
            "adrs/",
        ])
    {
        return Some(Group::Adrs);
    }
    let in_directives = is_below(&[
        "docs/directives/",
        "docs/standards/",
        "docs/guidelines/",
        "docs/policies/",
    ]);
    if (in_directives && (is_markdown || suffix == "txt"))
        || DIRECTIVE_NAMES.contains(&name)
        || DIRECTIVE_PATHS.contains(&lower.as_str())
    {
        return Some(Group::Directives);
    }
    if QUALITY_NAMES.contains(&name)
        || is_named(&QUALITY_PREFIXES)
        || matches!(
            lower.as_str(),
            ".github/dependabot.yml" | ".github/dependabot.yaml"
        )
    {
        return Some(Group::Quality);
    }
    if TASK_RUNNER_NAMES.contains(&name) || suffix == "mk" || is_named(&["gruntfile.", "gulpfile."])
    {
        return Some(Group::TaskRunners);
    }
    let is_script = SCRIPT_SUFFIXES.contains(&suffix) || mode == "100755";
    (SCRIPT_DIRS.contains(&first) && is_script).then_some(Group::Scripts)
}
