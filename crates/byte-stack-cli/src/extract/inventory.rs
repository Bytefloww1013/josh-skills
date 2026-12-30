//! Lists what a repository says about how to work in it, within a limit of files and bytes.

use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

use byte_stack_core::assets::{
    Entry, KINDS, Kind, Loaded, RepoFiles, SCHEMA_VERSION, Source, catalog,
};
use byte_stack_core::fs_safe::{AssetError, checked, read_bounded};
use byte_stack_core::rx::lines;
use byte_stack_core::safety::FixedError;
use serde_json::{Map, Value, json};

use super::Worktree;
use super::signals::{MAX_SIGNALS, Signal, Signals};
use super::sort::{Group, PLAIN, asset_path, exclusion, group};
use crate::context::reason;

/// How much of a Markdown asset is read. Its trigger and title are at its start.
const CATALOG_HEAD: u64 = 4096;

/// The limits of one inventory.
#[derive(Clone, Copy, Debug)]
pub(super) struct Limits {
    pub(super) files: u64,
    pub(super) bytes: u64,
}

/// What was left out, by reason.
#[derive(Debug, Default)]
struct LeftOut {
    counts: BTreeMap<&'static str, usize>,
    /// The paths that count already, so that a catalog does not count them again.
    paths: BTreeSet<String>,
}

impl LeftOut {
    fn add(&mut self, reason: &'static str) {
        *self.counts.entry(reason).or_default() += 1;
    }
}

/// What an inventory has read, and what it may still read.
struct Budget {
    limits: Limits,
    files_read: u64,
    bytes_left: u64,
    is_cut_by_files: bool,
    is_cut_by_bytes: bool,
    is_cut_by_signals: bool,
    left_out: RefCell<LeftOut>,
}

impl Budget {
    fn new(limits: Limits) -> Self {
        Self {
            limits,
            files_read: 0,
            bytes_left: limits.bytes,
            is_cut_by_files: false,
            is_cut_by_bytes: false,
            is_cut_by_signals: false,
            left_out: RefCell::default(),
        }
    }

    fn leave_out(&self, reason: &'static str) {
        self.left_out.borrow_mut().add(reason);
    }

    fn has_room(&mut self) -> bool {
        if self.files_read >= self.limits.files {
            self.is_cut_by_files = true;
            self.leave_out("max_files_limit");
            return false;
        }
        if self.bytes_left == 0 {
            self.is_cut_by_bytes = true;
            self.leave_out("max_bytes_limit");
            return false;
        }
        true
    }

    /// Reads a file up to `limit` and the bytes that are left, and reports whether the file goes on.
    fn read(&mut self, path: &Path, limit: u64) -> Result<(Vec<u8>, bool), AssetError> {
        let (raw, is_cut) = read_bounded(path, limit.min(self.bytes_left))?;
        self.files_read += 1;
        self.bytes_left -= raw.len() as u64;
        Ok((raw, is_cut))
    }
}

/// Reads the repository's own assets within the budget.
struct RepoAssets<'a> {
    kind: Kind,
    budget: &'a mut Budget,
}

impl RepoFiles for RepoAssets<'_> {
    fn skip(&self, key: &str, is_dir: bool) -> bool {
        let Some(reason) = exclusion(&asset_path(key, is_dir), PLAIN) else {
            return false;
        };
        let mut left_out = self.budget.left_out.borrow_mut();
        let path = format!(".byte-stack/{}/{key}", self.kind.as_str());
        if left_out.paths.insert(path) {
            left_out.add(reason);
        }
        true
    }

    fn load(&mut self, path: &Path, is_markdown: bool) -> Result<Option<Loaded>, AssetError> {
        let budget = &mut *self.budget;
        if !budget.has_room() {
            return Ok(None);
        }
        let had = budget.bytes_left;
        let limit = if is_markdown { CATALOG_HEAD } else { 0 };
        let (content, is_cut) = budget.read(path, limit)?;
        let truncated = is_cut && is_markdown;
        if truncated && had < CATALOG_HEAD {
            budget.is_cut_by_bytes = true;
        }
        if content.contains(&0) {
            budget.leave_out("binary");
            return Ok(None);
        }
        Ok(Some(Loaded { content, truncated }))
    }
}

/// Cuts the last line off when the reading stopped inside it.
fn whole_lines(raw: &[u8], is_cut: bool) -> &[u8] {
    if !is_cut {
        return raw;
    }
    let end = raw.iter().rposition(|&byte| byte == b'\n');
    &raw[..end.map_or(0, |at| at + 1)]
}

/// Reads one classified file, or returns why it is left out.
fn read_tracked(
    worktree: &Worktree<'_>,
    budget: &mut Budget,
    path: &str,
    group: Group,
) -> Result<Value, &'static str> {
    let parts: Vec<&str> = path.split('/').collect();
    let target = checked(&worktree.repo, &parts).map_err(|_error| "symlink")?;
    let meta = match fs::symlink_metadata(&target) {
        Ok(meta) => meta,
        Err(_) if !target.exists() => return Err("missing_in_worktree"),
        Err(_) => return Err("unreadable"),
    };
    if !meta.is_file() {
        return Err("non_regular_file");
    }
    let (raw, is_cut) = budget
        .read(&target, u64::MAX)
        .map_err(|_error| "unreadable")?;
    budget.is_cut_by_bytes |= is_cut;
    if raw.contains(&0) {
        return Err("binary");
    }
    let text = String::from_utf8_lossy(whole_lines(&raw, is_cut));
    let signals = Signals::for_inventory(path, &text, group == Group::Scripts, &worktree.sanitizer);
    budget.is_cut_by_signals |= signals.is_cut;
    let mut item = Map::new();
    item.insert("bytes".into(), meta.len().into());
    item.insert("bytes_read".into(), raw.len().into());
    item.insert("lines".into(), lines(&text).len().into());
    item.insert("path".into(), path.into());
    item.insert(
        "signals".into(),
        signals.found.iter().map(Signal::to_json).collect(),
    );
    item.insert("truncated".into(), (is_cut || signals.is_cut).into());
    if signals.withheld > 0 {
        item.insert("signals_withheld".into(), signals.withheld.into());
        let mut left_out = budget.left_out.borrow_mut();
        *left_out
            .counts
            .entry("sensitive_signals_dropped")
            .or_default() += signals.withheld;
    }
    Ok(Value::Object(item))
}

fn catalog_item(kind: Kind, key: &str, entry: &Entry, bundled: &BTreeMap<String, Entry>) -> Value {
    let is_repo = entry.source == Source::Repo;
    let mut item = Map::new();
    item.insert("key".into(), key.into());
    item.insert("origin".into(), entry.source.as_str().into());
    item.insert(
        "overrides_bundled".into(),
        (is_repo && bundled.contains_key(key)).into(),
    );
    item.insert("trigger".into(), entry.trigger.as_str().into());
    if is_repo {
        let path = format!(".byte-stack/{}/{key}", kind.as_str());
        item.insert("repo_path".into(), path.into());
    }
    if entry.truncated {
        item.insert("truncated".into(), true.into());
    }
    Value::Object(item)
}

/// Lists the bundled assets and the repository's own, and what is wrong with the unusable ones.
fn catalogs(
    worktree: &Worktree<'_>,
    budget: &mut Budget,
) -> Result<(Map<String, Value>, Vec<Value>), FixedError> {
    let mut found = Map::new();
    let mut faults: Vec<(&str, String)> = Vec::new();
    for kind in KINDS {
        let list = |cwd, files| catalog(&worktree.git, cwd, kind, &worktree.owner, files);
        let bundled = list(None, None).map_err(|error| reason(&error))?;
        let mut reader = RepoAssets { kind, budget };
        let all = list(Some(&worktree.repo), Some(&mut reader));
        let entries = match &all {
            Ok(all) => {
                for broken in &all.broken {
                    faults.push((kind.as_str(), format!("{}: {}", broken.error, broken.name)));
                    budget.is_cut_by_bytes |= broken.truncated;
                }
                &all.entries
            }
            Err(error) => {
                faults.push((kind.as_str(), error.to_string()));
                &bundled.entries
            }
        };
        let items = entries
            .iter()
            .map(|(key, entry)| catalog_item(kind, key, entry, &bundled.entries))
            .collect();
        found.insert(kind.as_str().into(), items);
    }
    faults.sort();
    let faults = faults
        .into_iter()
        .map(|(kind, message)| json!({"kind": kind, "message": message, "scope": "byte_stack"}))
        .collect();
    Ok((found, faults))
}

/// Makes the whole inventory.
pub(super) fn inventory(worktree: &Worktree<'_>, limits: Limits) -> Result<Value, FixedError> {
    let mut budget = Budget::new(limits);
    let mut groups: BTreeMap<Group, Vec<Value>> =
        Group::ALL.map(|group| (group, Vec::new())).into();
    let mut unclassified = 0;
    for file in &worktree.tracked {
        if let Some(reason) = exclusion(&file.path, &file.mode) {
            budget.leave_out(reason);
            budget.left_out.borrow_mut().paths.insert(file.path.clone());
            continue;
        }
        let Some(group) = group(&file.path, &file.mode) else {
            unclassified += usize::from(!file.path.starts_with(".byte-stack/"));
            continue;
        };
        if !budget.has_room() {
            continue;
        }
        match read_tracked(worktree, &mut budget, &file.path, group) {
            Ok(item) => groups.entry(group).or_default().push(item),
            Err(reason) => budget.leave_out(reason),
        }
    }
    let (byte_stack, diagnostics) = catalogs(worktree, &mut budget)?;
    let categories: Map<String, Value> = groups
        .into_iter()
        .map(|(group, items)| (group.as_str().to_owned(), items.into()))
        .collect();
    Ok(json!({
        "byte_stack": byte_stack,
        "categories": categories,
        "diagnostics": diagnostics,
        "exclusions": budget.left_out.into_inner().counts,
        "limits": {
            "max_bytes": limits.bytes,
            "max_files": limits.files,
            "max_signals_per_file": MAX_SIGNALS,
        },
        "schema_version": SCHEMA_VERSION,
        "summary": {
            "bytes_read": limits.bytes - budget.bytes_left,
            "files_read": budget.files_read,
            "tracked_files": worktree.tracked.len(),
            "unclassified_tracked_files": unclassified,
        },
        "truncated": {
            "bytes": budget.is_cut_by_bytes,
            "files": budget.is_cut_by_files,
            "signals": budget.is_cut_by_signals,
        },
    }))
}
