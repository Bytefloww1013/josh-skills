//! Records the files of the loaded bmode skill, and reports what changed since.

use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::path::{Component, Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value, json};

use super::catalog::{is_hidden_asset, sorted_paths};
use super::installs::{
    Hosts, InstallHost, InstallRecord, cache_path_components, effective_claude_install,
    infer_plugin_root,
};
use super::markdown::KINDS;
use super::pins::{PinScan, scan_paths};
use crate::fs_safe::{AssetError, read_bounded, resolve_lenient, sha256_file, write_json_atomic};
use crate::rx::strip;
use crate::safety::{FixedError, RegistryError};

/// The version of the manifest's form.
pub const MANIFEST_SCHEMA_VERSION: i64 = 1;

const REPLACED: FixedError = FixedError::new(
    "recorded skill root is missing and no current install of its plugin replaces it",
);

/// The SHA-256 digest of each file, by its path below the skill's folder.
pub type Hashes = BTreeMap<String, String>;

fn fixed(reason: &'static str) -> AssetError {
    AssetError::invalid(FixedError::new(reason), None)
}

impl From<RegistryError> for AssetError {
    fn from(error: RegistryError) -> Self {
        Self::invalid(error.into(), None)
    }
}

/// Hashes `SKILL.md` and every asset of a skill. Hidden files are left out.
///
/// # Errors
///
/// Returns an [`AssetError`] when the folder is not a skill, when it holds a symlink, or when a file can't be read.
pub fn collect_skill_hashes(skill_root: &Path) -> Result<Hashes, AssetError> {
    let plain_dir = |path: &Path| !path.is_symlink() && path.is_dir();
    if !plain_dir(skill_root) {
        return Err(fixed("expected skill directory"));
    }
    let skill_md = skill_root.join("SKILL.md");
    if skill_md.is_symlink() || !skill_md.is_file() {
        return Err(fixed("missing SKILL.md in skill root"));
    }
    let mut hashes = Hashes::from([("SKILL.md".to_owned(), sha256_file(&skill_md)?)]);
    let mut pending = Vec::new();
    for kind in KINDS {
        let base = skill_root.join(kind.as_str());
        if base.symlink_metadata().is_err() {
            continue;
        }
        if !plain_dir(&base) {
            return Err(fixed("expected directory for an asset kind"));
        }
        pending.push(base);
    }
    while let Some(folder) = pending.pop() {
        for path in sorted_paths(&folder).map_err(|error| AssetError::io(error, &folder))? {
            let name = path.file_name().unwrap_or_default().to_string_lossy();
            if is_hidden_asset(&name) {
                continue;
            }
            if path.is_symlink() {
                return Err(fixed("symlink in asset path"));
            }
            if path.is_dir() {
                pending.push(path);
                continue;
            }
            let key = path
                .strip_prefix(skill_root)
                .ok()
                .and_then(Path::to_str)
                .ok_or_else(|| fixed("asset name is not valid UTF-8"))?;
            hashes.insert(key.to_owned(), sha256_file(&path)?);
        }
    }
    Ok(hashes)
}

/// Hashes a skill, and names its role in the error instead of what is wrong in the tree.
fn role_hashes(skill_root: &Path, invalid: &'static str) -> Result<Hashes, AssetError> {
    collect_skill_hashes(skill_root).map_err(
        |error| {
            if error.is_io() { error } else { fixed(invalid) }
        },
    )
}

/// How one tree of files differs from another.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct TreeDiff {
    /// Files that only the new tree has.
    pub added: Vec<String>,
    /// Files with other content.
    pub changed: Vec<String>,
    /// Files that only the old tree has.
    pub removed: Vec<String>,
}

impl TreeDiff {
    /// Reports two equal trees.
    #[must_use]
    pub const fn is_empty(&self) -> bool {
        self.added.is_empty() && self.changed.is_empty() && self.removed.is_empty()
    }

    fn lists(&self) -> [(&'static str, &[String]); 3] {
        [
            ("added", &self.added),
            ("changed", &self.changed),
            ("removed", &self.removed),
        ]
    }
}

/// Compares two trees of file hashes.
#[must_use]
pub fn diff_hashes(old: &Hashes, new: &Hashes) -> TreeDiff {
    let only = |tree: &Hashes, other: &Hashes| {
        tree.keys()
            .filter(|key| !other.contains_key(*key))
            .cloned()
            .collect()
    };
    TreeDiff {
        added: only(new, old),
        changed: old
            .iter()
            .filter(|(key, hash)| new.get(*key).is_some_and(|other| other != *hash))
            .map(|(key, _)| key.clone())
            .collect(),
        removed: only(old, new),
    }
}

/// One copy of the skill whose files differ from the loaded ones.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DriftEntry {
    /// The copy's host, or `loaded` for the loaded copy itself.
    pub source: &'static str,
    /// The copy's version.
    pub version: Option<String>,
    /// The copy's commit.
    pub git_commit: Option<String>,
    /// The copy's bmode folder.
    pub root: PathBuf,
    /// The copy's plugin folder.
    pub plugin_root: Option<PathBuf>,
    /// The files that differ.
    pub files: TreeDiff,
}

impl DriftEntry {
    fn installed(install: &InstallRecord, files: TreeDiff) -> Self {
        Self {
            source: install.host.as_str(),
            version: install.version.clone(),
            git_commit: install.git_commit.clone(),
            root: install.skill_root.clone(),
            plugin_root: Some(install.plugin_root.clone()),
            files,
        }
    }

    fn to_json(&self) -> Value {
        json!({
            "source": self.source,
            "version": self.version,
            "git_commit": self.git_commit,
            "root": self.root.to_string_lossy(),
            "plugin_root": path_json(self.plugin_root.as_deref()),
            "added": self.files.added,
            "changed": self.files.changed,
            "removed": self.files.removed,
        })
    }

    /// Writes the copy on one line, and each differing file on its own line below.
    #[must_use]
    pub fn describe(&self) -> String {
        let version = self.version.as_deref().unwrap_or(self.source);
        let root = self.root.display();
        let mut out = format!("{} version={version} root={root}", self.source);
        for (what, names) in self.files.lists() {
            for name in names {
                let _ = write!(out, "\n  {what}: {name}");
            }
        }
        out
    }
}

fn path_json(path: Option<&Path>) -> Value {
    path.map_or(Value::Null, |path| path.to_string_lossy().into())
}

/// An installed copy, as a manifest recorded it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecordedInstall {
    /// The copy's host.
    pub host: InstallHost,
    /// The copy's version.
    pub version: Option<String>,
    /// The copy's files.
    pub files: Hashes,
}

/// The state of the loaded skill at the start of a run.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Manifest {
    /// When it was recorded, in UTC.
    pub recorded_at: String,
    /// The loaded bmode folder.
    pub loaded_root: PathBuf,
    /// The plugin that holds it.
    pub plugin_root: Option<PathBuf>,
    /// The host that loaded it.
    pub host: InstallHost,
    /// The plugin's version.
    pub plugin_version: Option<String>,
    /// The plugin's commit.
    pub git_commit: Option<String>,
    /// The skill's files.
    pub files: Hashes,
    /// The digest of each watched file outside the skill, by its path.
    pub watched: Hashes,
    /// Each installed copy, by its resolved bmode folder.
    pub installs: BTreeMap<PathBuf, RecordedInstall>,
}

impl Manifest {
    /// Reads a manifest file.
    ///
    /// # Errors
    ///
    /// Returns an [`AssetError`] when the path is not a regular file, or when a field is missing or has another type.
    pub fn load(path: &Path) -> Result<Self, AssetError> {
        if path.is_symlink() || !path.is_file() {
            return Err(fixed("manifest path must be an existing regular file"));
        }
        let (raw, _) = read_bounded(path, u64::MAX)?;
        let data: Value = serde_json::from_slice(&raw)
            .ok()
            .ok_or_else(|| fixed("invalid JSON in manifest file"))?;
        Self::from_json(&data).map_err(|error| AssetError::invalid(error, None))
    }

    fn from_json(data: &Value) -> Result<Self, FixedError> {
        let data = data
            .as_object()
            .filter(|data| {
                data.get("schema_version").and_then(Value::as_i64) == Some(MANIFEST_SCHEMA_VERSION)
            })
            .ok_or(FixedError::new("unsupported or malformed manifest"))?;
        let text = |key: &str, fault: &'static str| match data.get(key) {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(text)) => Ok(Some(text.clone())),
            Some(_) => Err(FixedError::new(fault)),
        };
        let loaded_root = data
            .get("loaded_root")
            .and_then(Value::as_str)
            .filter(|root| !strip(root).is_empty())
            .ok_or(FixedError::new("manifest missing loaded_root"))?;
        let plugin_root = text("plugin_root", "manifest field plugin_root must be a string")?;
        let host = text("host", "manifest field host must be a string")?;
        let is_source = match data.get("source_checkout") {
            None => false,
            Some(Value::Bool(flag)) => *flag,
            Some(_) => {
                let reason = "manifest field source_checkout must be a boolean";
                return Err(FixedError::new(reason));
            }
        };
        let bad_installs = || FixedError::new("manifest has invalid installs map");
        let mut installs = BTreeMap::new();
        let recorded = match data.get("installs") {
            None => &Map::new(),
            Some(value) => value.as_object().ok_or_else(bad_installs)?,
        };
        for (root, record) in recorded {
            let text = |key: &str| record.get(key).and_then(Value::as_str);
            let record = RecordedInstall {
                host: InstallHost::parse(text("source").unwrap_or("")),
                version: text("version").map(str::to_owned),
                files: hashes(record.get("files")).ok_or_else(bad_installs)?,
            };
            installs.insert(PathBuf::from(root), record);
        }
        Ok(Self {
            recorded_at: text("recorded_at", "manifest field recorded_at must be a string")?
                .unwrap_or_default(),
            loaded_root: PathBuf::from(loaded_root),
            plugin_root: plugin_root
                .filter(|root| !root.is_empty())
                .map(PathBuf::from),
            host: if is_source {
                InstallHost::Source
            } else {
                InstallHost::parse(host.as_deref().unwrap_or(""))
            },
            plugin_version: text(
                "plugin_version",
                "manifest field plugin_version must be a string",
            )?,
            git_commit: text("git_commit", "manifest field git_commit must be a string")?,
            files: hashes(data.get("files"))
                .ok_or(FixedError::new("manifest has invalid files map"))?,
            watched: match data.get("watched") {
                None => Hashes::new(),
                watched => {
                    hashes(watched).ok_or(FixedError::new("manifest has invalid watched map"))?
                }
            },
            installs,
        })
    }

    /// Returns the manifest as JSON.
    #[must_use]
    pub fn to_json(&self) -> Value {
        let installs: Map<String, Value> = self
            .installs
            .iter()
            .map(|(root, install)| {
                let record = json!({
                    "source": install.host.as_str(),
                    "version": install.version,
                    "files": install.files,
                });
                (root.to_string_lossy().into_owned(), record)
            })
            .collect();
        json!({
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "recorded_at": self.recorded_at,
            "loaded_root": self.loaded_root.to_string_lossy(),
            "plugin_root": path_json(self.plugin_root.as_deref()),
            "host": self.host.as_str(),
            "source_checkout": self.host == InstallHost::Source,
            "plugin_version": self.plugin_version,
            "git_commit": self.git_commit,
            "files": self.files,
            "watched": self.watched,
            "installs": installs,
        })
    }
}

fn hashes(value: Option<&Value>) -> Option<Hashes> {
    value?
        .as_object()?
        .iter()
        .map(|(key, hash)| Some((key.clone(), hash.as_str()?.to_owned())))
        .collect()
}

/// An installed copy with its resolved folder and its files.
struct Installed<'a> {
    key: PathBuf,
    record: &'a InstallRecord,
    files: Hashes,
}

fn hash_installs(records: &[InstallRecord]) -> Result<Vec<Installed<'_>>, AssetError> {
    let mut found: Vec<Installed<'_>> = Vec::new();
    for record in records {
        if !record.skill_root.join("SKILL.md").is_file() {
            return Err(fixed("installed byte-stack root is missing from disk"));
        }
        let key = resolve_lenient(&record.skill_root);
        if found.iter().all(|known| known.key != key) {
            found.push(Installed {
                key,
                record,
                files: role_hashes(
                    &record.skill_root,
                    "invalid installed byte-stack asset tree",
                )?,
            });
        }
    }
    Ok(found)
}

/// Returns the plugin id of a path in a cache, as `plugin@marketplace`.
fn cached_id(loaded_root: &Path, plugin_root: Option<&Path>) -> Option<String> {
    let (marketplace, plugin, _) = cache_path_components(plugin_root.unwrap_or(loaded_root))?;
    Some(format!("{plugin}@{marketplace}"))
}

/// Returns the folder of the Claude Code install that replaced the loaded one for a project.
fn superseding_root(
    host: InstallHost,
    loaded_root: &Path,
    plugin_root: Option<&Path>,
    installs: &[InstallRecord],
    project: &Path,
) -> Option<PathBuf> {
    if host != InstallHost::Claude {
        return None;
    }
    let id = cached_id(loaded_root, plugin_root)?;
    let same: Vec<InstallRecord> = installs
        .iter()
        .filter(|install| install.host == host && install.plugin_id == id)
        .cloned()
        .collect();
    let current = resolve_lenient(&effective_claude_install(&same, Some(project))?.skill_root);
    (current != resolve_lenient(loaded_root)).then_some(current)
}

/// What to record.
#[derive(Clone, Copy, Debug)]
pub struct RecordRequest<'a> {
    /// The folder that relative paths start from.
    pub cwd: &'a Path,
    /// The loaded bmode folder.
    pub loaded_root: &'a Path,
    /// The manifest file to write.
    pub out: &'a Path,
    /// Files outside the skill to hash too, such as a repo's own rules.
    pub watch: &'a [PathBuf],
    /// The project that selects the Claude Code install.
    pub project: &'a Path,
    /// The time to record.
    pub now: SystemTime,
}

/// The result of [`record_manifest`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Recorded {
    /// The manifest was written to the path.
    Written(PathBuf, Box<Manifest>),
    /// Nothing was written, because this install replaced the loaded copy with other files.
    Superseded(DriftEntry),
}

/// Records the loaded skill's files, every installed copy's files and the watched files.
///
/// # Errors
///
/// Returns an [`AssetError`] when a tree or a watched file can't be read, or when the manifest can't be written.
pub fn record_manifest(hosts: &Hosts, request: &RecordRequest<'_>) -> Result<Recorded, AssetError> {
    let RecordRequest {
        cwd, loaded_root, ..
    } = *request;
    let files = role_hashes(loaded_root, "invalid loaded skill asset tree")?;
    let mut watched = Hashes::new();
    for path in request.watch {
        // Symlinks stay in the path, so that a later check hashes what the path leads to then.
        let path = absolute(&cwd.join(path));
        if !path.is_file() {
            return Err(fixed("watched path must be an existing regular file"));
        }
        let key = path
            .to_str()
            .ok_or_else(|| fixed("watched path is not valid UTF-8"))?;
        watched.insert(key.to_owned(), sha256_file(&path)?);
    }
    let records = if hosts.is_source_checkout(loaded_root) {
        Vec::new()
    } else {
        hosts.discover_all()?
    };
    let info = hosts.detect_loaded(loaded_root, &records);
    let installed = hash_installs(&records)?;
    let plugin_root = info.plugin_root.as_deref();
    let newer = superseding_root(
        info.host,
        loaded_root,
        plugin_root,
        &records,
        request.project,
    );
    if let Some(install) = installed
        .iter()
        .find(|install| Some(&install.key) == newer.as_ref())
    {
        let diff = diff_hashes(&files, &install.files);
        if !diff.is_empty() {
            return Ok(Recorded::Superseded(DriftEntry::installed(
                install.record,
                diff,
            )));
        }
    }
    let manifest = Manifest {
        recorded_at: utc(request.now),
        loaded_root: loaded_root.to_path_buf(),
        plugin_root: info.plugin_root,
        host: info.host,
        plugin_version: info.version,
        git_commit: info.git_commit,
        files,
        watched,
        installs: installed
            .into_iter()
            .map(|install| {
                let record = RecordedInstall {
                    host: install.record.host,
                    version: install.record.version.clone(),
                    files: install.files,
                };
                (install.key, record)
            })
            .collect(),
    };
    let out = cwd.join(request.out);
    write_json_atomic(&out, &manifest.to_json())?;
    Ok(Recorded::Written(out, Box::new(manifest)))
}

/// Makes a path absolute and removes `.` and `..`, without looking at the disk.
fn absolute(path: &Path) -> PathBuf {
    let whole = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let mut out = PathBuf::new();
    for part in whole.components() {
        if part == Component::ParentDir {
            out.pop();
        } else {
            out.push(part);
        }
    }
    out
}

/// Writes a time as `2026-01-02T03:04:05Z`.
fn utc(now: SystemTime) -> String {
    let seconds = now
        .duration_since(UNIX_EPOCH)
        .map_or(0, |since| since.as_secs());
    let (mut days, time) = (seconds / 86_400, seconds % 86_400);
    let is_leap = |year: u64| {
        year.is_multiple_of(4) && (!year.is_multiple_of(100) || year.is_multiple_of(400))
    };
    let mut year = 1970;
    while days >= 365 + u64::from(is_leap(year)) {
        days -= 365 + u64::from(is_leap(year));
        year += 1;
    }
    let mut month = 1;
    for length in [
        31,
        28 + u64::from(is_leap(year)),
        31,
        30,
        31,
        30,
        31,
        31,
        30,
        31,
        30,
    ] {
        if days < length {
            break;
        }
        days -= length;
        month += 1;
    }
    let (hour, minute, second) = (time / 3600, time / 60 % 60, time % 60);
    let day = days + 1;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z")
}

/// What to check.
#[derive(Clone, Copy, Debug)]
pub struct CheckRequest<'a> {
    /// The folder that relative paths start from.
    pub cwd: &'a Path,
    /// The loaded bmode folder. A manifest's own folder replaces it.
    pub loaded_root: &'a Path,
    /// The manifest from [`record_manifest`].
    pub manifest: Option<&'a Path>,
    /// Paths to scan for pinned cache paths. `None` scans the manifest's folder.
    pub scan: Option<&'a [PathBuf]>,
    /// The project that selects the Claude Code install.
    pub project: &'a Path,
}

/// The loaded copy, as a report shows it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LoadedState {
    /// The bmode folder.
    pub root: PathBuf,
    /// The plugin that holds it.
    pub plugin_root: Option<PathBuf>,
    /// The host.
    pub host: InstallHost,
    /// The version.
    pub version: Option<String>,
    /// The commit.
    pub git_commit: Option<String>,
    /// Whether the host marked the plugin's folder as no longer in use.
    pub orphaned: bool,
    /// Whether the folder is gone.
    pub missing: bool,
}

/// A watched file that is not as it was recorded.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Watched {
    /// The file.
    pub path: String,
    /// Whether the file is gone. Otherwise its content changed.
    pub removed: bool,
}

/// The result of [`check_drift`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DriftReport {
    /// The loaded copy.
    pub loaded: LoadedState,
    /// The manifest that was read.
    pub manifest: Option<PathBuf>,
    /// Copies that differ and were not recorded that way.
    pub drifts: Vec<DriftEntry>,
    /// Copies that already differed when the manifest was recorded.
    pub known: Vec<DriftEntry>,
    /// Watched files that changed.
    pub watched: Vec<Watched>,
    /// Pinned cache paths.
    pub pins: PinScan,
}

/// Compares the loaded skill with the manifest, the installed copies and the watched files, and looks for pinned paths.
///
/// # Errors
///
/// Returns an [`AssetError`] when something could not be read, so the caller must not report "no drift". It also
/// fails when the loaded folder is gone and no install of its plugin replaced it.
pub fn check_drift(hosts: &Hosts, request: &CheckRequest<'_>) -> Result<DriftReport, AssetError> {
    let cwd = request.cwd;
    let manifest_path = request.manifest.map(|path| cwd.join(path));
    let manifest = manifest_path.as_deref().map(Manifest::load).transpose()?;
    let (mut loaded, baseline) = match &manifest {
        Some(known) => recorded_state(known),
        None => current_state(hosts, request.loaded_root)?,
    };
    let recorded = manifest.as_ref();
    let mut drifts = Vec::new();
    let mut known = Vec::new();
    if recorded.is_some() && !loaded.missing {
        let now = role_hashes(&loaded.root, "invalid recorded skill asset tree")?;
        let files = diff_hashes(&baseline, &now);
        if !files.is_empty() {
            drifts.push(DriftEntry {
                source: "loaded",
                version: loaded.version.clone(),
                git_commit: loaded.git_commit.clone(),
                root: loaded.root.clone(),
                plugin_root: loaded.plugin_root.clone(),
                files,
            });
        }
    }
    if loaded.host == InstallHost::Source {
        if loaded.missing {
            return Err(AssetError::invalid(REPLACED, None));
        }
    } else {
        let records = hosts.discover_all()?;
        if recorded.is_none() {
            let info = hosts.detect_loaded(&loaded.root, &records);
            loaded.host = info.host;
            loaded.version = info.version;
            loaded.git_commit = info.git_commit;
        }
        let installed = hash_installs(&records)?;
        let plugin_root = loaded.plugin_root.as_deref();
        let id = cached_id(&loaded.root, plugin_root);
        let replaced = records
            .iter()
            .any(|install| install.host == loaded.host && Some(&install.plugin_id) == id.as_ref());
        if loaded.missing && !replaced {
            return Err(AssetError::invalid(REPLACED, None));
        }
        let loaded_key = (!loaded.missing).then(|| resolve_lenient(&loaded.root));
        // A current install that replaced the loaded copy is always new drift, recorded or not.
        let newer = superseding_root(
            loaded.host,
            &loaded.root,
            plugin_root,
            &records,
            request.project,
        );
        for install in installed {
            let files = diff_hashes(&baseline, &install.files);
            let is_other = Some(&install.key) != loaded_key.as_ref();
            if files.is_empty() && !(loaded.orphaned && is_other) {
                continue;
            }
            let was_recorded = Some(&install.key) != newer.as_ref()
                && recorded
                    .and_then(|manifest| manifest.installs.get(&install.key))
                    .is_some_and(|old| old.files == install.files);
            let entry = DriftEntry::installed(install.record, files);
            if was_recorded {
                &mut known
            } else {
                &mut drifts
            }
            .push(entry);
        }
    }
    let mut watched = Vec::new();
    for (path, hash) in recorded.into_iter().flat_map(|manifest| &manifest.watched) {
        let removed = !Path::new(path).exists();
        if removed || sha256_file(Path::new(path))? != *hash {
            watched.push(Watched {
                path: path.clone(),
                removed,
            });
        }
    }
    let resolved = manifest_path.as_deref().map(resolve_lenient);
    let targets: Vec<PathBuf> = request.scan.map_or_else(
        || {
            let folder = resolved.as_deref().and_then(Path::parent);
            folder.map(Path::to_path_buf).into_iter().collect()
        },
        |paths| paths.iter().map(|path| cwd.join(path)).collect(),
    );
    Ok(DriftReport {
        pins: scan_paths(&targets, resolved.as_deref())?,
        loaded,
        manifest: resolved,
        drifts,
        known,
        watched,
    })
}

fn recorded_state(manifest: &Manifest) -> (LoadedState, Hashes) {
    let root = manifest.loaded_root.clone();
    let plugin_root = manifest
        .plugin_root
        .clone()
        .or_else(|| infer_plugin_root(&root));
    let state = LoadedState {
        missing: !root.join("SKILL.md").is_file(),
        orphaned: is_orphaned(plugin_root.as_deref()),
        host: manifest.host,
        version: manifest.plugin_version.clone(),
        git_commit: manifest.git_commit.clone(),
        root,
        plugin_root,
    };
    (state, manifest.files.clone())
}

fn current_state(hosts: &Hosts, root: &Path) -> Result<(LoadedState, Hashes), AssetError> {
    let files = role_hashes(root, "invalid loaded skill asset tree")?;
    let info = hosts.detect_loaded(root, &[]);
    let state = LoadedState {
        root: root.to_path_buf(),
        missing: false,
        orphaned: is_orphaned(info.plugin_root.as_deref()),
        plugin_root: info.plugin_root,
        host: info.host,
        version: info.version,
        git_commit: info.git_commit,
    };
    Ok((state, files))
}

fn is_orphaned(plugin_root: Option<&Path>) -> bool {
    plugin_root.is_some_and(|root| root.join(".orphaned_at").exists())
}

impl DriftReport {
    /// Reports any difference that the manifest did not record, and any pinned path.
    #[must_use]
    pub const fn has_drift(&self) -> bool {
        !self.drifts.is_empty()
            || self.loaded.orphaned
            || !self.watched.is_empty()
            || !self.pins.hits.is_empty()
    }

    /// Returns the report as JSON. Its paths are whole, so clean it before you print it.
    #[must_use]
    pub fn to_json(&self) -> Value {
        let entries =
            |list: &[DriftEntry]| -> Value { list.iter().map(DriftEntry::to_json).collect() };
        let watched = self.watched.iter().map(|item| {
            let status = if item.removed { "removed" } else { "changed" };
            json!({"path": item.path, "status": status})
        });
        let pins = self.pins.hits.iter().map(
            |hit| json!({"path": hit.path.to_string_lossy(), "line": hit.line, "match": hit.text}),
        );
        json!({
            "status": if self.has_drift() { "drift" } else { "ok" },
            "loaded": {
                "root": self.loaded.root.to_string_lossy(),
                "plugin_root": path_json(self.loaded.plugin_root.as_deref()),
                "host": self.loaded.host.as_str(),
                "version": self.loaded.version,
                "git_commit": self.loaded.git_commit,
                "orphaned": self.loaded.orphaned,
                "source_checkout": self.loaded.host == InstallHost::Source,
                "missing": self.loaded.missing,
            },
            "manifest": path_json(self.manifest.as_deref()),
            "drifts": entries(&self.drifts),
            "known": entries(&self.known),
            "watched": watched.collect::<Value>(),
            "pinned_paths": pins.collect::<Value>(),
            "skipped_unscannable": self.pins.skipped_unscannable,
        })
    }

    /// Writes the report as text. `verbose` lists the recorded differences of a report without drift too.
    #[must_use]
    pub fn describe(&self, verbose: bool) -> String {
        let loaded = &self.loaded;
        let host = loaded.host.as_str();
        let version = loaded.version.as_deref().unwrap_or(host);
        let root = loaded.root.display();
        let mut out = if self.has_drift() {
            format!("drift: loaded={version} host={host} root={root}")
        } else {
            format!("ok: loaded={version} ({root})")
        };
        // A `String` takes every write.
        let mut line = |text: std::fmt::Arguments<'_>| {
            let _ = write!(out, "\n{text}");
        };
        if self.pins.skipped_unscannable > 0 {
            let count = self.pins.skipped_unscannable;
            line(format_args!("skipped_unscannable: {count}"));
        }
        if !self.has_drift() && !verbose {
            return out;
        }
        if loaded.orphaned {
            line(format_args!(
                "orphaned: loaded plugin root has .orphaned_at marker"
            ));
        }
        for item in &self.drifts {
            line(format_args!("target: {}", item.describe()));
        }
        for item in &self.known {
            line(format_args!("recorded (not new): {}", item.describe()));
        }
        for item in &self.watched {
            let status = if item.removed { "removed" } else { "changed" };
            line(format_args!("watched {status}: {}", item.path));
        }
        for hit in &self.pins.hits {
            line(format_args!(
                "pinned: {}:{}: {}",
                hit.path.display(),
                hit.line,
                hit.text
            ));
        }
        out
    }
}
