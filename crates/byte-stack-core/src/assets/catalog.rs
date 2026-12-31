//! Finds an asset: a repo's own copy first, then the one that the skill ships.

use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use super::installs::{Hosts, cache_path_components, infer_plugin_root, plugin_name};
use super::markdown::{
    Kind, SkillRef, Summary, has_suffix, lookup_key, parse_frontmatter, parse_markdown,
    parse_skill_list, validate_key,
};
use crate::fs_safe::{AssetError, checked, is_under, read_bounded};
use crate::git::Git;
use crate::rx::{is_printable, unix_line_ends};
use crate::safety::FixedError;

const NOT_REGULAR: FixedError = FixedError::new("expected regular file");
const NOT_DIRECTORY: FixedError = FixedError::new("expected directory");
const NOT_UTF8: FixedError = FixedError::new("file is not valid UTF-8");

/// The frontmatter fields of a playbook that name skills, in output order.
pub const EXPAND_SECTIONS: [&str; 3] = ["skills", "principles", "optional-companions"];

/// The skill whose assets are looked up.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Owner {
    dir: PathBuf,
    is_bmode: bool,
}

impl Owner {
    /// Names an installed skill folder. The assets of bmode itself sit one level higher in a repo's `.byte-stack/`.
    #[must_use]
    pub fn new(dir: &Path, bmode_dir: &Path) -> Self {
        Self {
            dir: dir.to_path_buf(),
            is_bmode: dir == bmode_dir,
        }
    }

    /// Returns the skill's folder.
    #[must_use]
    pub fn dir(&self) -> &Path {
        &self.dir
    }

    /// Returns the parts of the folder for one kind below a repo's root.
    #[must_use]
    pub fn repo_parts(&self, kind: Kind) -> Vec<&std::ffi::OsStr> {
        let mut parts = vec![".byte-stack".as_ref(), kind.as_str().as_ref()];
        if !self.is_bmode {
            parts.extend(self.dir.file_name());
        }
        parts
    }
}

/// Where an asset comes from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Source {
    /// The repo's `.byte-stack/` folder.
    Repo,
    /// The installed skill.
    Bundled,
}

impl Source {
    /// Returns the word that output uses.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Repo => "repo",
            Self::Bundled => "bundled",
        }
    }
}

/// Returns the asset folders of one kind, the repo's first. Without `cwd`, or outside Git, there is no repo folder.
///
/// # Errors
///
/// Returns an [`AssetError`] when Git fails or a symlink is on the way to the repo's folder.
pub fn roots(
    git: &Git,
    cwd: Option<&Path>,
    kind: Kind,
    owner: &Owner,
) -> Result<Vec<(Source, PathBuf)>, AssetError> {
    let mut found = Vec::new();
    if let Some(cwd) = cwd {
        let repo = git
            .checkout(cwd)
            .map_err(|error| AssetError::invalid(error.fixed(), Some(cwd)))?;
        if let Some(repo) = repo {
            found.push((Source::Repo, checked(&repo, &owner.repo_parts(kind))?));
        }
    }
    found.push((Source::Bundled, owner.dir.join(kind.as_str())));
    Ok(found)
}

/// Reports a file whose text is read as Markdown.
fn is_markdown(path: &Path, kind: Kind) -> bool {
    kind != Kind::Scripts && path.extension().is_some_and(|ext| ext == "md")
}

fn read_text(path: &Path) -> Result<String, AssetError> {
    let (raw, _) = read_bounded(path, u64::MAX)?;
    decode(raw, path).map(unix_line_ends)
}

fn decode(raw: Vec<u8>, path: &Path) -> Result<String, AssetError> {
    String::from_utf8(raw)
        .ok()
        .ok_or_else(|| AssetError::invalid(NOT_UTF8, Some(path)))
}

/// Checks that an asset can be used, and returns its trigger and title. Both are empty for a file that is no Markdown.
///
/// # Errors
///
/// Returns an [`AssetError`] when the file is missing, not regular, not readable or not a valid asset.
pub fn inspect_file(path: &Path, kind: Kind) -> Result<Summary, AssetError> {
    if is_markdown(path, kind) {
        return parse_markdown(&read_text(path)?)
            .map_err(|error| AssetError::invalid(error, Some(path)));
    }
    read_bounded(path, 0).map(|_| Summary::default())
}

/// Finds the file for a key. `None` means that no folder has the key.
///
/// # Errors
///
/// Returns an [`AssetError`] for an invalid key, and for a repo copy that can't be used: it never falls back silently.
pub fn resolve(
    git: &Git,
    cwd: Option<&Path>,
    kind: Kind,
    key: &str,
    owner: &Owner,
) -> Result<Option<(Source, PathBuf)>, AssetError> {
    let invalid = |error| AssetError::invalid(error, None);
    let mut keys = vec![lookup_key(kind, key).map_err(invalid)?];
    if kind == Kind::References && !has_suffix(key) {
        keys.push(format!("{key}.md"));
    }
    let mut folders = None;
    for candidate in &keys {
        let parts = validate_key(kind, candidate).map_err(invalid)?;
        let folders = match &mut folders {
            Some(known) => known,
            empty => empty.insert(roots(git, cwd, kind, owner)?),
        };
        for (source, base) in folders {
            let path = checked(base, &parts)?;
            match inspect_file(&path, kind) {
                Ok(_) => return Ok(Some((*source, path))),
                Err(error) if error.is_not_found() => {}
                Err(error) => return Err(error),
            }
        }
    }
    Ok(None)
}

/// The start of a repo file, as a [`RepoFiles`] reader loaded it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Loaded {
    /// The bytes that were read.
    pub content: Vec<u8>,
    /// Whether the file goes on after them.
    pub truncated: bool,
}

/// Lets a caller of [`catalog`] leave out repo files, and limit how much of them is read.
pub trait RepoFiles {
    /// Reports a path to leave out without opening it.
    fn skip(&self, key: &str, is_dir: bool) -> bool;

    /// Reads a file, or returns `None` to leave it out. It never gets a name that [`resolve`] refuses.
    ///
    /// # Errors
    ///
    /// Returns an [`AssetError`] when the file can't be used. The catalog then lists it as broken.
    fn load(&mut self, path: &Path, is_markdown: bool) -> Result<Option<Loaded>, AssetError>;
}

/// One usable asset.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Entry {
    /// Where the asset comes from.
    pub source: Source,
    /// The file.
    pub path: PathBuf,
    /// When to use the asset. A repo file without a trigger keeps the bundled file's.
    pub trigger: String,
    /// The first heading.
    pub title: String,
    /// Whether only the start of the file was read.
    pub truncated: bool,
}

/// One file that can't be used, or a folder of bundled assets that a repo file hides.
#[derive(Debug)]
pub struct Broken {
    /// The asset kind.
    pub kind: Kind,
    /// The key. It ends in `/` for a hidden folder, and is empty when the whole kind can't be listed.
    pub key: String,
    /// Where the file is.
    pub source: Source,
    /// A name that prints on one line: the path in the repo, or `bundled <kind>/<key>`.
    pub name: String,
    /// Whether only the start of the file was read.
    pub truncated: bool,
    /// What is wrong.
    pub error: AssetError,
}

/// The assets of one kind.
#[derive(Debug, Default)]
pub struct Catalog {
    /// Each usable asset by key.
    pub entries: BTreeMap<String, Entry>,
    /// Each file that can't be used.
    pub broken: Vec<Broken>,
}

/// Lists the bundled assets of one kind and the repo's, which replace bundled ones with the same key.
///
/// A broken repo file also hides the bundled asset it replaces, because [`resolve`] fails for that key. A file whose
/// reading was cut off hides nothing, because the rest of it can be good. A repo file with the name of a bundled
/// folder hides the assets of that folder, even when `repo_files` leaves the file out: those assets get one record
/// with a key that ends in `/`. When loading fails, the file's own record stands for them instead.
///
/// # Errors
///
/// Returns an [`AssetError`] when the folders can't be found, or when one of them is a file.
pub fn catalog(
    git: &Git,
    cwd: Option<&Path>,
    kind: Kind,
    owner: &Owner,
    mut repo_files: Option<&mut dyn RepoFiles>,
) -> Result<Catalog, AssetError> {
    let mut all = Catalog::default();
    for (source, base) in roots(git, cwd, kind, owner)?.into_iter().rev() {
        if !base.exists() {
            continue;
        }
        if !base.is_dir() {
            return Err(AssetError::invalid(NOT_DIRECTORY, Some(&base)));
        }
        let mut reader = match source {
            Source::Repo => repo_files.take(),
            Source::Bundled => None,
        };
        let prefix = match source {
            Source::Repo => owner
                .repo_parts(kind)
                .iter()
                .map(|part| part.to_string_lossy())
                .collect::<Vec<_>>()
                .join("/"),
            Source::Bundled => format!("bundled {}", kind.as_str()),
        };
        let mut walk = Walk {
            base: &base,
            kind,
            bundled: &all.entries,
            repo_files: reader.as_deref(),
            found: Vec::new(),
        };
        if let Err(error) = walk.folder(&base) {
            let fault = AssetError::place(FixedError::from_io(&error), &base);
            walk.push(String::new(), &base, Some(fault));
        }
        let mut found = BTreeMap::new();
        let mut hidden = Vec::new();
        for item in walk.found {
            let key = item.key.clone();
            match read_entry(item, kind, source, &all.entries, &mut reader) {
                Ok(read) => {
                    if read.hides_folder {
                        let folder = format!("{key}/");
                        all.broken.push(Broken {
                            kind,
                            name: printable(&format!("bundled {}/{folder}", kind.as_str())),
                            key: folder.clone(),
                            source: Source::Bundled,
                            truncated: false,
                            error: AssetError::place(
                                FixedError::new("a repo file has this name"),
                                &base.join(&key),
                            ),
                        });
                        hidden.push(folder);
                    }
                    if let Some(error) = read.fault {
                        if !read.truncated {
                            hidden.push(format!("{key}/"));
                        }
                        let name = printable(&format!("{prefix}/{key}"));
                        all.broken.push(Broken {
                            kind,
                            key,
                            source,
                            name,
                            truncated: read.truncated,
                            error,
                        });
                    } else if let Some(entry) = read.entry {
                        found.insert(key, entry);
                    }
                }
                Err(error) => {
                    let name = printable(format!("{prefix}/{key}").trim_end_matches('/'));
                    if !key.is_empty() {
                        hidden.push(format!("{key}/"));
                    }
                    all.broken.push(Broken {
                        kind,
                        key,
                        source,
                        name,
                        truncated: false,
                        error,
                    });
                }
            }
        }
        all.entries.retain(|key, _| {
            let folder = format!("{key}/");
            !hidden.iter().any(|name| folder.starts_with(name))
        });
        all.entries.append(&mut found);
    }
    Ok(all)
}

/// What reading one file gave: an entry, a fault in its content, or neither when the reader left it out.
#[derive(Default)]
struct Read {
    entry: Option<Entry>,
    fault: Option<AssetError>,
    truncated: bool,
    hides_folder: bool,
}

/// Reads one file. An error means that the file could not be loaded at all.
fn read_entry(
    item: Walked,
    kind: Kind,
    source: Source,
    known: &BTreeMap<String, Entry>,
    reader: &mut Option<&mut dyn RepoFiles>,
) -> Result<Read, AssetError> {
    let Walked { key, path, error } = item;
    if let Some(error) = error {
        return Err(error);
    }
    let name = if path.to_str().is_some() {
        validate_key(kind, &key).err()
    } else {
        Some(FixedError::new("invalid asset key"))
    };
    let misnamed = name.map(|reason| AssetError::place(reason, &path));
    let markdown = is_markdown(&path, kind);
    let loaded = match (reader, &misnamed) {
        (Some(_), Some(_)) => return Err(misnamed.expect("matched above")),
        (Some(reader), None) => reader.load(&path, markdown)?,
        (None, _) => {
            let limit = if markdown { u64::MAX } else { 0 };
            Some(Loaded {
                content: read_bounded(&path, limit)?.0,
                truncated: false,
            })
        }
    };
    let hides_folder = has_children(known, &key);
    let Some(Loaded { content, truncated }) = loaded else {
        return Ok(Read {
            hides_folder,
            ..Read::default()
        });
    };
    let old = known.get(&key).map_or("", |entry| entry.trigger.as_str());
    let summary = summarize(content, truncated, markdown, kind, &path, old);
    // `resolve` reports a fault of the content before one of the name.
    let (entry, fault) = match (summary, misnamed) {
        (Err(error), _) | (Ok(_), Some(error)) => (None, Some(error)),
        (Ok(Summary { trigger, title }), None) => (
            Some(Entry {
                source,
                path,
                trigger,
                title,
                truncated,
            }),
            None,
        ),
    };
    Ok(Read {
        entry,
        fault,
        truncated,
        hides_folder,
    })
}

fn summarize(
    mut content: Vec<u8>,
    truncated: bool,
    markdown: bool,
    kind: Kind,
    path: &Path,
    old_trigger: &str,
) -> Result<Summary, AssetError> {
    let read = i64::try_from(content.len()).unwrap_or(i64::MAX);
    let missing = |what: &'static str, within: &'static str| {
        let reason = if truncated {
            FixedError::counted(within, read, " bytes")
        } else {
            FixedError::new(what)
        };
        AssetError::invalid(reason, Some(path))
    };
    let mut summary = Summary::default();
    if markdown {
        if truncated {
            // The limit cut the last line.
            content.truncate(
                content
                    .iter()
                    .rposition(|&b| b == b'\n')
                    .map_or(0, |at| at + 1),
            );
            if content.is_empty() {
                return Err(missing("", "trigger not established within first "));
            }
        }
        summary = parse_markdown(&decode(content, path)?)
            .map_err(|error| AssetError::invalid(error, Some(path)))?;
    }
    if summary.trigger.is_empty() {
        old_trigger.clone_into(&mut summary.trigger);
    }
    if kind == Kind::Playbooks && summary.trigger.is_empty() {
        return Err(missing(
            "missing 'Use when: ' description",
            "missing 'Use when: ' description within first ",
        ));
    }
    Ok(summary)
}

fn has_children(entries: &BTreeMap<String, Entry>, key: &str) -> bool {
    let folder = format!("{key}/");
    entries
        .range(folder.clone()..)
        .next()
        .is_some_and(|(name, _)| name.starts_with(&folder))
}

/// Escapes a name that would break a line or hide text.
fn printable(name: &str) -> String {
    if is_printable(name) {
        name.to_owned()
    } else {
        name.escape_default().to_string()
    }
}

struct Walked {
    key: String,
    path: PathBuf,
    error: Option<AssetError>,
}

/// Lists the files below a folder in order, without opening one or following a symlink.
struct Walk<'a> {
    base: &'a Path,
    kind: Kind,
    bundled: &'a BTreeMap<String, Entry>,
    repo_files: Option<&'a dyn RepoFiles>,
    found: Vec<Walked>,
}

impl Walk<'_> {
    fn push(&mut self, key: String, path: &Path, error: Option<AssetError>) {
        self.found.push(Walked {
            key,
            path: path.to_path_buf(),
            error,
        });
    }

    fn folder(&mut self, folder: &Path) -> io::Result<()> {
        for path in sorted_paths(folder)? {
            let key = path
                .strip_prefix(self.base)
                .unwrap_or(&path)
                .to_string_lossy()
                .into_owned();
            let meta = match fs::symlink_metadata(&path) {
                Ok(meta) => meta,
                Err(error) => {
                    let error = AssetError::io(error, &path);
                    self.push(key, &path, Some(error));
                    continue;
                }
            };
            let hidden = path
                .file_name()
                .is_some_and(|name| is_hidden_asset(&name.to_string_lossy()));
            // A symlink that the caller would skip is still reported, because `resolve` fails on it.
            let left_out = match self.repo_files {
                Some(_) if meta.is_symlink() => false,
                Some(files) => hidden || files.skip(&key, meta.is_dir()),
                None => hidden,
            };
            if left_out {
                continue;
            }
            if meta.is_symlink() {
                let error = FixedError::new("symlink in asset path");
                self.push(key, &path, Some(AssetError::invalid(error, Some(&path))));
            } else if meta.is_dir() {
                if self.bundled.contains_key(&key) {
                    let fault = AssetError::place(NOT_REGULAR, &path);
                    self.push(key.clone(), &path, Some(fault));
                }
                if let Err(error) = self.folder(&path) {
                    let fault = AssetError::place(FixedError::from_io(&error), &path);
                    self.push(key, &path, Some(fault));
                }
            } else if self.kind.is_markdown_only() && path.extension().is_none_or(|ext| ext != "md")
            {
                if has_children(self.bundled, &key) {
                    let fault = AssetError::place(NOT_DIRECTORY, &path);
                    self.push(key, &path, Some(fault));
                }
            } else if meta.is_file() {
                self.push(key, &path, None);
            } else {
                self.push(
                    key,
                    &path,
                    Some(AssetError::invalid(NOT_REGULAR, Some(&path))),
                );
            }
        }
        Ok(())
    }
}

pub(super) fn sorted_paths(folder: &Path) -> io::Result<Vec<PathBuf>> {
    let mut paths = fs::read_dir(folder)?
        .map(|item| item.map(|item| item.path()))
        .collect::<io::Result<Vec<_>>>()?;
    paths.sort();
    Ok(paths)
}

pub(super) fn is_hidden_asset(name: &str) -> bool {
    name.starts_with('.') || name == "__pycache__"
}

/// One skill or principle that a playbook names.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Expanded {
    /// The frontmatter field, one of [`EXPAND_SECTIONS`].
    pub section: &'static str,
    /// The skill or principle as the playbook names it.
    pub skill: SkillRef,
    /// Its installed `SKILL.md`, or the reference card of a principle. `None` means that it is missing.
    pub path: Option<PathBuf>,
}

/// A playbook with the skills and principles it names.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Expansion {
    /// Where the playbook comes from.
    pub source: Source,
    /// The playbook's file.
    pub path: PathBuf,
    /// The playbook's text.
    pub content: String,
    /// The skills and principles, in the order of [`EXPAND_SECTIONS`].
    pub skills: Vec<Expanded>,
}

impl Expansion {
    /// Returns the playbook's text, then the text of each installed principle of at most `max_bytes` bytes.
    ///
    /// A longer or missing principle is left out: [`Self::skills`] still names it.
    ///
    /// # Errors
    ///
    /// Returns an [`AssetError`] when a principle can't be read.
    pub fn inline(&self, max_bytes: u64) -> Result<String, AssetError> {
        let mut out = self.content.trim_end().to_owned();
        out.push('\n');
        for item in self
            .skills
            .iter()
            .filter(|item| item.section == "principles")
        {
            let Some(path) = &item.path else { continue };
            let (raw, more) = read_bounded(path, max_bytes)?;
            if more {
                continue;
            }
            let text = decode(raw, path).map(unix_line_ends)?;
            let _ = writeln!(out, "\n<!-- principle: {} -->\n", item.skill);
            out.push_str(after_frontmatter(&text).trim());
            out.push('\n');
        }
        Ok(out)
    }
}

/// Lists what the frontmatter of a playbook names, each with its section, in the order in which an agent loads them.
///
/// # Errors
///
/// Returns a [`FixedError`] for a frontmatter that can't be read, and for an entry that is not a skill name.
pub fn listed_skills(playbook: &str) -> Result<Vec<(&'static str, SkillRef)>, FixedError> {
    let front = parse_frontmatter(playbook)?;
    let mut listed = Vec::new();
    for section in EXPAND_SECTIONS {
        let skills = parse_skill_list(front.get(section).unwrap_or(""))?;
        listed.extend(skills.into_iter().map(|skill| (section, skill)));
    }
    Ok(listed)
}

/// Drops the frontmatter of a skill file or a principle card. It can hold YAML that is not flat, so nothing in it is read.
fn after_frontmatter(text: &str) -> &str {
    text.strip_prefix("---\n")
        .and_then(|rest| rest.split_once("\n---\n"))
        .map_or(text, |(_, body)| body)
}

/// Finds a playbook and the skills that its frontmatter names. `None` means an unknown key.
///
/// A principle of the owner's own plugin is the reference `principles/<name>`, so a repo can override it.
///
/// # Errors
///
/// Returns an [`AssetError`] for a playbook that can't be used or that names a skill badly, and for a principle
/// whose file can't be used.
pub fn expand_playbook(
    hosts: &Hosts,
    cwd: &Path,
    key: &str,
    owner: &Owner,
    project: &Path,
) -> Result<Option<Expansion>, AssetError> {
    let Some((source, path)) = resolve(hosts.git(), Some(cwd), Kind::Playbooks, key, owner)? else {
        return Ok(None);
    };
    let content = read_text(&path)?;
    let invalid = |error| AssetError::invalid(error, Some(&path));
    let mut finder = SkillFinder::new(hosts, owner, project);
    let mut skills = Vec::new();
    for (section, skill) in listed_skills(&content).map_err(invalid)? {
        let path = if section == "principles" && finder.is_own(&skill) {
            let key = format!("principles/{}", skill.slug);
            resolve(hosts.git(), Some(cwd), Kind::References, &key, owner)?.map(|(_, path)| path)
        } else {
            finder.find(&skill)
        };
        skills.push(Expanded {
            section,
            skill,
            path,
        });
    }
    Ok(Some(Expansion {
        source,
        path,
        content,
        skills,
    }))
}

/// Finds skills in the owner's own plugin, in a plugin next to it, and in the host's plugin cache.
struct SkillFinder<'a> {
    hosts: &'a Hosts,
    owner: &'a Path,
    project: &'a Path,
    plugin_root: Option<PathBuf>,
    own_plugin: Option<String>,
    claude: BTreeMap<String, Option<PathBuf>>,
}

impl<'a> SkillFinder<'a> {
    fn new(hosts: &'a Hosts, owner: &'a Owner, project: &'a Path) -> Self {
        let plugin_root = infer_plugin_root(owner.dir());
        Self {
            hosts,
            owner: owner.dir(),
            project,
            own_plugin: plugin_root.as_deref().and_then(plugin_name),
            plugin_root,
            claude: BTreeMap::new(),
        }
    }

    /// Reports whether a name belongs to the owner's own plugin. Without a plugin root, every name does.
    fn is_own(&self, skill: &SkillRef) -> bool {
        self.plugin_root.is_none() || skill.is_in(self.own_plugin.as_deref())
    }

    fn find(&mut self, skill: &SkillRef) -> Option<PathBuf> {
        if self.is_own(skill) {
            return skill_file(self.owner.parent()?, &skill.slug);
        }
        let plugin = skill.plugin.as_ref()?;
        let plugin_root = self.plugin_root.as_ref()?;
        let next_to_it = plugin_root.parent()?.join(plugin);
        if let Some(found) = plugin_skill(&next_to_it, &skill.slug) {
            return Some(found);
        }
        let (marketplace, _, _) = cache_path_components(plugin_root)?;
        if is_under(self.owner, &self.hosts.claude_config_dir().join("plugins")) {
            let hosts = self.hosts;
            let project = self.project;
            let root = self.claude.entry(plugin.clone()).or_insert_with(|| {
                let records = hosts.discover_claude_installs(plugin, false).ok()?;
                let current = super::installs::effective_claude_install(&records, Some(project))?;
                Some(current.plugin_root.clone())
            });
            return plugin_skill(root.as_deref()?, &skill.slug);
        }
        if is_under(self.owner, &self.hosts.codex_home_dir().join("plugins")) {
            let id = format!("{plugin}@{marketplace}");
            let mut records = self.hosts.discover_codex_installs(plugin).ok()?;
            records.retain(|record| record.plugin_id == id);
            records.sort_by_cached_key(|record| {
                let name = record.plugin_root.file_name().unwrap_or_default();
                std::cmp::Reverse(super::installs::version_sort_key(&name.to_string_lossy()))
            });
            return records
                .iter()
                .find_map(|record| plugin_skill(&record.plugin_root, &skill.slug));
        }
        None
    }
}

/// Returns a skill of a plugin, unless a symlink is on the way.
fn plugin_skill(plugin_root: &Path, slug: &str) -> Option<PathBuf> {
    let skills = plugin_root.join("skills");
    let plain = |path: &Path| !path.is_symlink() && path.is_dir();
    (plain(plugin_root) && plain(&skills))
        .then(|| skill_file(&skills, slug))
        .flatten()
}

fn skill_file(skills: &Path, slug: &str) -> Option<PathBuf> {
    checked(skills, &[slug, "SKILL.md"])
        .ok()
        .filter(|path| path.is_file())
}
