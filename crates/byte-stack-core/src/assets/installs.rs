//! Finds the installed copies of a plugin in Claude Code, Codex and Antigravity.

use std::ffi::OsStr;
use std::fs;
use std::io;
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

use serde_json::{Map, Value};

use super::catalog::sorted_paths;
use crate::fs_safe::{is_under, resolve_lenient};
use crate::git::Git;
use crate::proc::{Call, EnvMap, Runner};
use crate::rx::strip;
use crate::safety::{FixedError, RegistryError};

/// The manifest folders that mark the root of a plugin, in the order that versions are read from them.
pub const PLUGIN_MANIFEST_DIRS: [&str; 3] =
    [".claude-plugin", ".codex-plugin", ".antigravity-plugin"];

const BYTE_STACK: &str = "byte-stack";
const REGISTRY: &str = "Claude Code installed_plugins.json";

/// The host that a copy of the plugin belongs to.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum InstallHost {
    /// Claude Code.
    Claude,
    /// Codex.
    Codex,
    /// Antigravity, and the Antigravity providers of T3 Code.
    Antigravity,
    /// A Git checkout of the source.
    Source,
    /// None of these.
    Unknown,
}

impl InstallHost {
    /// Returns the word that manifests and reports use.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Claude => "claude",
            Self::Codex => "codex",
            Self::Antigravity => "antigravity",
            Self::Source => "source",
            Self::Unknown => "unknown",
        }
    }

    /// Reads the word from a manifest. An unknown word is [`Self::Unknown`].
    #[must_use]
    pub fn parse(name: &str) -> Self {
        [Self::Claude, Self::Codex, Self::Antigravity, Self::Source]
            .into_iter()
            .find(|host| host.as_str() == name)
            .unwrap_or(Self::Unknown)
    }
}

/// One installed copy of a plugin.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct InstallRecord {
    /// The host that installed it.
    pub host: InstallHost,
    /// `name@marketplace`, or only the name when the host has no marketplaces.
    pub plugin_id: String,
    /// The plugin's folder.
    pub plugin_root: PathBuf,
    /// The bmode folder in it.
    pub skill_root: PathBuf,
    /// The installed version.
    pub version: Option<String>,
    /// The commit that Claude Code installed.
    pub git_commit: Option<String>,
    /// Claude Code's `user`, `project` or `local` scope.
    pub scope: Option<String>,
    /// The project of a Claude Code project install.
    pub project_path: Option<PathBuf>,
}

impl InstallRecord {
    fn new(host: InstallHost, plugin_id: String, plugin_root: PathBuf) -> Self {
        Self {
            host,
            plugin_id,
            skill_root: plugin_root.join("skills").join("bmode"),
            plugin_root,
            version: None,
            git_commit: None,
            scope: None,
            project_path: None,
        }
    }
}

/// Where a loaded skill comes from.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LoadedInfo {
    /// The plugin that holds the skill, or `None` for a standalone skill.
    pub plugin_root: Option<PathBuf>,
    /// The host, or [`InstallHost::Source`] for a checkout.
    pub host: InstallHost,
    /// The version.
    pub version: Option<String>,
    /// The commit.
    pub git_commit: Option<String>,
}

/// The folders where each host keeps its plugins, for one environment.
#[derive(Clone, Debug)]
pub struct Hosts {
    home: PathBuf,
    claude: PathBuf,
    codex: PathBuf,
    gemini: Option<PathBuf>,
    project: Option<PathBuf>,
    git: Git,
    runner: Runner,
    env: EnvMap,
}

impl Hosts {
    /// Reads `HOME`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME` and `GEMINI_HOME`. `project` can hold `.agents/plugins`.
    #[must_use]
    pub fn new(runner: &Runner, env: &EnvMap, project: Option<&Path>) -> Self {
        let home = env
            .get(OsStr::new("HOME"))
            .filter(|home| !home.is_empty())
            .map(PathBuf::from)
            .or_else(std::env::home_dir)
            .unwrap_or_default();
        let folder = |name: &str| {
            let raw = env.get(OsStr::new(name))?;
            // A name that is not UTF-8 has nothing to trim or expand.
            let Some(text) = raw.to_str().map(strip) else {
                return Some(PathBuf::from(raw));
            };
            match text.strip_prefix('~') {
                Some("") => Some(home.clone()),
                Some(rest) if rest.starts_with('/') => {
                    Some(home.join(rest.trim_start_matches('/')))
                }
                _ => (!text.is_empty()).then(|| PathBuf::from(text)),
            }
        };
        Self {
            claude: folder("CLAUDE_CONFIG_DIR").unwrap_or_else(|| home.join(".claude")),
            codex: folder("CODEX_HOME").unwrap_or_else(|| home.join(".codex")),
            gemini: folder("GEMINI_HOME"),
            project: project.map(Path::to_path_buf),
            git: Git::new(runner.clone(), env),
            runner: runner.clone(),
            env: env.clone(),
            home,
        }
    }

    /// Returns the Git runner that these lookups use.
    #[must_use]
    pub const fn git(&self) -> &Git {
        &self.git
    }

    /// Returns `$CLAUDE_CONFIG_DIR`, or `~/.claude`.
    #[must_use]
    pub fn claude_config_dir(&self) -> &Path {
        &self.claude
    }

    /// Returns `$CODEX_HOME`, or `~/.codex`.
    #[must_use]
    pub fn codex_home_dir(&self) -> &Path {
        &self.codex
    }

    /// Returns each folder that can hold Antigravity plugins, without repeats.
    ///
    /// These are `config/plugins` in `$GEMINI_HOME`, in `~/.gemini` and in each Antigravity provider home of T3 Code,
    /// and `.agents/plugins` in the project.
    ///
    /// # Errors
    ///
    /// Returns a [`RegistryError`] when the folder of T3 Code's providers exists and can't be listed.
    pub fn antigravity_plugin_dirs(&self) -> Result<Vec<PathBuf>, RegistryError> {
        let providers = self.home.join(".t3/userdata/providers/antigravity");
        let t3 =
            list(&providers).map_err(|error| unreadable("T3 Antigravity providers", &error))?;
        let homes = self.gemini.iter().cloned();
        let homes = homes.chain([self.home.join(".gemini")]).chain(t3);
        let project = self.project.iter().map(|dir| dir.join(".agents/plugins"));
        let mut folders: Vec<PathBuf> = Vec::new();
        for folder in homes.map(|home| home.join("config/plugins")).chain(project) {
            if !folders.contains(&folder) {
                folders.push(folder);
            }
        }
        Ok(folders)
    }

    /// Returns the copies of a plugin that Claude Code's registry lists.
    ///
    /// With `cli_fallback`, a registry that can't be read is replaced by `claude plugin list --json`.
    ///
    /// # Errors
    ///
    /// Returns a [`RegistryError`] when the registry exists and can't be read or understood.
    pub fn discover_claude_installs(
        &self,
        plugin: &str,
        cli_fallback: bool,
    ) -> Result<Vec<InstallRecord>, RegistryError> {
        let registry = self.claude.join("plugins/installed_plugins.json");
        let raw = match fs::read(&registry) {
            Ok(raw) => raw,
            Err(_) if registry.symlink_metadata().is_err_and(is_absent) => return Ok(Vec::new()),
            Err(_) if cli_fallback => return self.claude_cli_list(plugin),
            Err(_) => return Err(broken("Claude Code installed_plugins.json is unreadable")),
        };
        let data: Value = serde_json::from_slice(&raw)
            .ok()
            .ok_or(broken("invalid JSON in Claude Code installed_plugins.json"))?;
        let plugins = data
            .get("plugins")
            .and_then(Value::as_object)
            .ok_or(broken(
                "unexpected structure in Claude Code installed_plugins.json",
            ))?;
        let mut records = Vec::new();
        for (id, entries) in plugins.iter().filter(|(id, _)| is_plugin_id(id, plugin)) {
            let entries = match entries {
                Value::Array(items) => items.as_slice(),
                Value::Object(_) => std::slice::from_ref(entries),
                _ => {
                    return Err(broken(
                        "invalid plugin entry list in Claude Code installed_plugins.json",
                    ));
                }
            };
            for entry in entries {
                records.push(claude_record(id, entry, REGISTRY)?);
            }
        }
        Ok(records)
    }

    fn claude_cli_list(&self, plugin: &str) -> Result<Vec<InstallRecord>, RegistryError> {
        let args = ["plugin", "list", "--json"];
        let call = Call::new("claude", args, self.env.clone(), Duration::from_secs(15));
        let output = self.runner.run(&call).map_err(|error| {
            broken(if error.is_missing() {
                "Claude Code plugin registry is unreadable and claude CLI is unavailable"
            } else {
                "failed to run claude plugin list --json fallback"
            })
        })?;
        if !output.success() {
            return Err(broken("claude plugin list --json fallback exited non-zero"));
        }
        let items: Value = serde_json::from_slice(&output.stdout)
            .ok()
            .ok_or(broken("claude plugin list --json returned invalid JSON"))?;
        items
            .as_array()
            .ok_or(broken(
                "claude plugin list --json returned unexpected structure",
            ))?
            .iter()
            .filter_map(|item| {
                let id = item.get("id")?.as_str()?;
                is_plugin_id(id, plugin)
                    .then(|| claude_record(id, item, "claude plugin list output"))
            })
            .collect()
    }

    /// Returns the copies of a plugin in Codex's plugin cache.
    ///
    /// # Errors
    ///
    /// Returns a [`RegistryError`] when the cache exists and can't be listed.
    pub fn discover_codex_installs(
        &self,
        plugin: &str,
    ) -> Result<Vec<InstallRecord>, RegistryError> {
        const BAD: &str = "invalid Codex plugin cache path";
        let cache = self.codex.join("plugins/cache");
        if cache.symlink_metadata().is_err_and(is_absent) {
            return Ok(Vec::new());
        }
        if !is_plain_dir(&cache) {
            return Err(broken(BAD));
        }
        let folders = |path: &Path| {
            let found = list(path).map_err(|error| unreadable("Codex plugin cache", &error))?;
            Ok::<_, RegistryError>(found.into_iter().filter(|path| is_plain_dir(path)))
        };
        let mut records = Vec::new();
        for marketplace in folders(&cache)? {
            let plugin_dir = marketplace.join(plugin);
            if !is_plain_dir(&plugin_dir) {
                continue;
            }
            for root in folders(&plugin_dir)? {
                let skills = root.join("skills");
                let needed = if plugin == BYTE_STACK {
                    skills.join("bmode")
                } else {
                    skills
                };
                if root.join(".orphaned_at").exists() || !is_plain_dir(&needed) {
                    continue;
                }
                let id = format!("{plugin}@{}", name_of(&marketplace));
                let version = manifest_version(&root).unwrap_or_else(|| name_of(&root));
                let mut record = InstallRecord::new(InstallHost::Codex, id, root);
                record.version = Some(version);
                records.push(record);
            }
        }
        Ok(records)
    }

    /// Returns the copies of a plugin in the folders of [`Self::antigravity_plugin_dirs`].
    ///
    /// A folder is a copy when it is no symlink, holds `skills/`, and for byte-stack also holds bmode's `SKILL.md`.
    ///
    /// # Errors
    ///
    /// Returns a [`RegistryError`] when the folder of T3 Code's providers can't be listed.
    pub fn discover_antigravity_installs(
        &self,
        plugin: &str,
    ) -> Result<Vec<InstallRecord>, RegistryError> {
        let mut records: Vec<InstallRecord> = Vec::new();
        for folder in self.antigravity_plugin_dirs()? {
            let root = folder.join(plugin);
            let skills = root.join("skills");
            let skill = skills.join("bmode");
            let complete =
                plugin != BYTE_STACK || (is_plain_dir(&skill) && skill.join("SKILL.md").is_file());
            if !is_plain_dir(&root) || !is_plain_dir(&skills) || !complete {
                continue;
            }
            let mut record = InstallRecord::new(InstallHost::Antigravity, plugin.to_owned(), root);
            record.version = manifest_version(&record.plugin_root);
            records.push(record);
        }
        Ok(records)
    }

    /// Returns every installed copy of byte-stack: Claude Code's, then Codex's, then Antigravity's.
    ///
    /// # Errors
    ///
    /// Returns a [`RegistryError`] when one host's list can't be read. A partial list would look like "no drift".
    pub fn discover_all(&self) -> Result<Vec<InstallRecord>, RegistryError> {
        let mut records = self.discover_claude_installs(BYTE_STACK, true)?;
        records.extend(self.discover_codex_installs(BYTE_STACK)?);
        records.extend(self.discover_antigravity_installs(BYTE_STACK)?);
        Ok(records)
    }

    /// Reports a skill in a Git checkout outside every host's plugin folders.
    #[must_use]
    pub fn is_source_checkout(&self, skill_root: &Path) -> bool {
        cache_path_components(skill_root).is_none()
            && self.host_of(skill_root).is_none()
            && skill_root.exists()
            && matches!(self.git.checkout(skill_root), Ok(Some(_)))
    }

    /// Returns the host whose plugin folder holds a path.
    fn host_of(&self, path: &Path) -> Option<InstallHost> {
        if is_under(path, &self.claude.join("plugins")) {
            return Some(InstallHost::Claude);
        }
        if is_under(path, &self.codex.join("plugins")) {
            return Some(InstallHost::Codex);
        }
        self.antigravity_plugin_dirs()
            .unwrap_or_default()
            .iter()
            .any(|folder| is_under(path, folder))
            .then_some(InstallHost::Antigravity)
    }

    /// Describes a loaded skill: its host, plugin, version and commit.
    #[must_use]
    pub fn detect_loaded(&self, skill_root: &Path, installs: &[InstallRecord]) -> LoadedInfo {
        let plugin_root = infer_plugin_root(skill_root);
        let manifest = plugin_root.as_deref().and_then(manifest_version);
        if self.is_source_checkout(skill_root) {
            return LoadedInfo {
                host: InstallHost::Source,
                git_commit: self.git.head_sha(skill_root).ok(),
                version: manifest,
                plugin_root,
            };
        }
        let resolved = resolve_lenient(skill_root);
        let known = installs
            .iter()
            .find(|install| resolve_lenient(&install.skill_root) == resolved);
        let host = known.map_or_else(
            || self.guess_host(skill_root, plugin_root.as_deref()),
            |k| k.host,
        );
        let cached = cache_path_components(plugin_root.as_deref().unwrap_or(skill_root))
            .map(|(_, _, version)| version);
        let version = known
            .and_then(|install| install.version.clone())
            .or_else(|| {
                if host == InstallHost::Claude {
                    cached.or(manifest)
                } else {
                    manifest.or(cached)
                }
            });
        LoadedInfo {
            host,
            version,
            git_commit: known.and_then(|install| install.git_commit.clone()),
            plugin_root,
        }
    }

    fn guess_host(&self, skill_root: &Path, plugin_root: Option<&Path>) -> InstallHost {
        let has_part = |name: &str| skill_root.components().any(|part| part.as_os_str() == name);
        let antigravity = plugin_root.is_some_and(|root| root.join(".antigravity-plugin").is_dir());
        match self.host_of(skill_root) {
            Some(host) => host,
            None if has_part(".claude") => InstallHost::Claude,
            None if has_part(".codex") => InstallHost::Codex,
            None if antigravity && (has_part(".gemini") || has_part(".agents")) => {
                InstallHost::Antigravity
            }
            None => InstallHost::Unknown,
        }
    }
}

const fn broken(reason: &'static str) -> RegistryError {
    RegistryError::new(FixedError::new(reason))
}

fn unreadable(what: &'static str, error: &io::Error) -> RegistryError {
    let what = FixedError::new(what).joined(&FixedError::new(" can't be listed: "));
    RegistryError::new(what.joined(&FixedError::from_io(error)))
}

/// Tells a missing path from one that can't be read.
#[expect(
    clippy::needless_pass_by_value,
    reason = "`is_err_and` passes the error by value"
)]
fn is_absent(error: io::Error) -> bool {
    error.kind() == io::ErrorKind::NotFound
}

/// Lists a folder in order. A missing one is empty.
fn list(folder: &Path) -> io::Result<Vec<PathBuf>> {
    match sorted_paths(folder) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(Vec::new()),
        other => other,
    }
}

fn is_plain_dir(path: &Path) -> bool {
    path.symlink_metadata().is_ok_and(|meta| meta.is_dir())
}

fn name_of(path: &Path) -> String {
    path.file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned()
}

fn is_plugin_id(id: &str, plugin: &str) -> bool {
    id.strip_prefix(plugin)
        .is_some_and(|rest| rest.is_empty() || rest.starts_with('@'))
}

/// Reads one install from the registry or from `claude plugin list --json`.
fn claude_record(
    id: &str,
    entry: &Value,
    place: &'static str,
) -> Result<InstallRecord, RegistryError> {
    let fail = |what: &'static str| {
        RegistryError::new(FixedError::new(what).joined(&FixedError::new(place)))
    };
    let entry: &Map<String, Value> = entry
        .as_object()
        .ok_or_else(|| fail("invalid plugin record in "))?;
    let text = |key: &str| {
        let value = strip(entry.get(key)?.as_str()?);
        (!value.is_empty()).then(|| value.to_owned())
    };
    let root = entry
        .get("installPath")
        .and_then(Value::as_str)
        .filter(|path| !strip(path).is_empty())
        .ok_or_else(|| fail("missing installPath in "))?;
    let mut record = InstallRecord::new(InstallHost::Claude, id.to_owned(), PathBuf::from(root));
    record.version = text("version");
    record.git_commit = text("gitCommitSha");
    record.scope = text("scope");
    record.project_path = text("projectPath").map(PathBuf::from);
    Ok(record)
}

/// Returns the marketplace, plugin and version of a path in a host's plugin cache.
#[must_use]
pub fn cache_path_components(path: &Path) -> Option<(String, String, String)> {
    let parts: Vec<Component<'_>> = path.components().collect();
    parts.windows(5).find_map(|five| {
        let [folder, cache, names @ ..] = five else {
            return None;
        };
        if folder.as_os_str() != "plugins" || cache.as_os_str() != "cache" {
            return None;
        }
        let name = |at: usize| match names[at] {
            Component::Normal(name) => Some(name.to_string_lossy().into_owned()),
            _ => None,
        };
        Some((name(0)?, name(1)?, name(2)?))
    })
}

/// Returns the plugin that holds a skill, or `None` for a standalone skill.
#[must_use]
pub fn infer_plugin_root(skill_root: &Path) -> Option<PathBuf> {
    let skills = skill_root.parent()?;
    let root = skills.parent()?;
    let marked = PLUGIN_MANIFEST_DIRS
        .iter()
        .chain(&[".orphaned_at"])
        .any(|marker| root.join(marker).exists());
    (skills.file_name()? == "skills" && (marked || cache_path_components(root).is_some()))
        .then(|| root.to_path_buf())
}

/// Returns the version in the first plugin manifest that has one.
#[must_use]
pub fn manifest_version(plugin_root: &Path) -> Option<String> {
    manifest_text(plugin_root, "version")
}

/// Returns a plugin's name from its place in a cache, its manifest or its folder.
#[must_use]
pub fn plugin_name(plugin_root: &Path) -> Option<String> {
    cache_path_components(plugin_root)
        .map(|(_, plugin, _)| plugin)
        .or_else(|| manifest_text(plugin_root, "name"))
        .or_else(|| Some(plugin_root.file_name()?.to_string_lossy().into_owned()))
}

fn manifest_text(plugin_root: &Path, field: &str) -> Option<String> {
    PLUGIN_MANIFEST_DIRS.iter().find_map(|folder| {
        let manifest = plugin_root.join(folder).join("plugin.json");
        if manifest.is_symlink() || !manifest.is_file() {
            return None;
        }
        let data: Value = serde_json::from_slice(&fs::read(manifest).ok()?).ok()?;
        let text = strip(data.get(field)?.as_str()?);
        (!text.is_empty()).then(|| text.to_owned())
    })
}

/// Returns a plugin's folder in a clone of its marketplace, from `.claude-plugin/marketplace.json`.
///
/// `None` means that the list can't be read, that it does not have the plugin, or that the plugin's source is not a
/// folder below the clone.
#[must_use]
pub fn plugin_source_dir(clone: &Path, plugin: &str) -> Option<PathBuf> {
    let raw = fs::read(clone.join(".claude-plugin/marketplace.json")).ok()?;
    let list: Value = serde_json::from_slice(&raw).ok()?;
    let entry = list
        .get("plugins")?
        .as_array()?
        .iter()
        .find(|entry| entry.get("name").and_then(Value::as_str) == Some(plugin))?;
    let source = Path::new(
        entry
            .get("source")?
            .as_str()?
            .strip_prefix("./")?
            .trim_matches('/'),
    );
    source
        .components()
        .all(|part| matches!(part, Component::Normal(_)))
        .then(|| source.to_path_buf())
}

/// Returns the Claude Code install that applies to a project.
///
/// An install for a folder that contains the project wins, then a user install, then the first one.
#[must_use]
pub fn effective_claude_install<'a>(
    records: &'a [InstallRecord],
    project: Option<&Path>,
) -> Option<&'a InstallRecord> {
    let holds = |record: &&InstallRecord| {
        project
            .zip(record.project_path.as_deref())
            .is_some_and(|(project, folder)| is_under(project, folder))
    };
    records
        .iter()
        .find(holds)
        .or_else(|| {
            records
                .iter()
                .find(|record| record.scope.as_deref() == Some("user"))
        })
        .or_else(|| records.first())
}

/// The order of versions: a name that is no version comes first, then dotted numbers by value.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum VersionKey {
    /// Anything else, such as a commit.
    Name(String),
    /// Dotted numbers. Each is its length without leading zeros and its digits, so no number is too large.
    Numeric(Vec<(usize, String)>, String),
}

/// Returns the sort key of a version or of a version folder's name.
#[must_use]
pub fn version_sort_key(version: &str) -> VersionKey {
    let is_number = |part: &str| !part.is_empty() && part.bytes().all(|b| b.is_ascii_digit());
    if !version.split('.').all(is_number) {
        return VersionKey::Name(version.to_owned());
    }
    let numbers = version.split('.').map(|part| {
        let digits = part.trim_start_matches('0');
        (digits.len(), digits.to_owned())
    });
    VersionKey::Numeric(numbers.collect(), version.to_owned())
}
