//! Compares a candidate with the assets that exist, with the candidates before it, and with the steering files.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use byte_stack_core::assets::{Broken, Entry, KINDS, Kind, Loaded, RepoFiles, Source, catalog};
use byte_stack_core::claims::squash;
use byte_stack_core::fs_safe::{AssetError, check_regular, checked, read_bounded, sha256_file};
use byte_stack_core::rx;
use byte_stack_core::rx::{lines, strip};
use byte_stack_core::safety::FixedError;
use serde_json::{Value, json};

use super::Worktree;
use super::candidates::{Body, Candidate, MAX_CITED, MAX_CONTENT};
use super::sort::{Group, PLAIN, asset_path, exclusion, exclusion_by_name, group};
use crate::context::reason;

/// Words that say nothing about what an asset is for.
const STOPWORDS: [&str; 25] = [
    "the",
    "and",
    "for",
    "with",
    "from",
    "this",
    "that",
    "use",
    "when",
    "run",
    "file",
    "files",
    "repo",
    "repository",
    "are",
    "not",
    "all",
    "any",
    "only",
    "into",
    "before",
    "after",
    "check",
    "steps",
    "verification",
];

/// The part of a candidate's lines that steering files may hold word for word before it only restates them.
const RESTATED_SHARE: f64 = 0.80;
/// The most similar sources that a result names.
const MAX_SIMILAR: usize = 3;

rx! { BULLET = r"^(?:[-*+]|[0-9]+\.)\s+" }

type Words = BTreeSet<String>;

/// Returns the words of a text that say what it is about.
fn words(text: &str) -> Words {
    text.to_lowercase()
        .split(|ch: char| !(ch.is_ascii_lowercase() || ch.is_ascii_digit()))
        .filter(|word| word.len() >= 3 && !STOPWORDS.contains(word))
        .map(str::to_owned)
        .collect()
}

/// Returns the words that two assets of a kind are compared by.
fn asset_words(kind: Kind, title: &str, trigger: &str) -> Words {
    match kind {
        Kind::Playbooks | Kind::Workflows => words(&format!("{title} {trigger}")),
        Kind::References => words(title),
        Kind::Scripts => Words::new(),
    }
}

fn normal(text: &str) -> String {
    squash(text)
        .to_lowercase()
        .trim_end_matches(['.', ':'])
        .to_owned()
}

fn without_bullet(line: &str) -> &str {
    let bullet = BULLET.spans(line).and_then(|spans| spans.first().cloned());
    strip(bullet.map_or(line, |bullet| &line[bullet.end..]))
}

/// An asset that a candidate can duplicate.
struct Known {
    origin: &'static str,
    kind: Kind,
    key: String,
    title: String,
    trigger: String,
    sha256: Option<String>,
    words: Words,
}

impl Known {
    fn name(&self) -> String {
        format!("{} {}/{}", self.origin, self.kind.as_str(), self.key)
    }

    fn read(kind: Kind, key: &str, entry: &Entry) -> Result<Self, FixedError> {
        let size = entry
            .path
            .metadata()
            .map_err(|error| FixedError::from_io(&error))?
            .len();
        let sha256 = (size <= MAX_CONTENT as u64)
            .then(|| sha256_file(&entry.path))
            .transpose()
            .map_err(|error| reason(&error))?;
        Ok(Self {
            origin: entry.source.as_str(),
            kind,
            key: key.to_owned(),
            title: normal(&entry.title),
            trigger: normal(&entry.trigger),
            sha256,
            words: asset_words(kind, &entry.title, &entry.trigger),
        })
    }
}

/// A steering file, such as `AGENTS.md`.
struct Steering {
    path: String,
    words: Words,
    /// The lines without their bullets.
    points: BTreeSet<String>,
}

/// Reads every repository asset in full, but the ones that a name rules out.
///
/// A name that holds a secret stays in: a candidate can duplicate that file, and the output hides the name.
struct WholeFiles;

impl RepoFiles for WholeFiles {
    fn skip(&self, key: &str, is_dir: bool) -> bool {
        exclusion_by_name(&asset_path(key, is_dir), PLAIN).is_some()
    }

    fn load(&mut self, path: &Path, is_markdown: bool) -> Result<Option<Loaded>, AssetError> {
        let limit = if is_markdown { u64::MAX } else { 0 };
        let (content, _) = read_bounded(path, limit)?;
        Ok(Some(Loaded {
            content,
            truncated: false,
        }))
    }
}

/// Everything that candidates are compared with.
pub(super) struct Sources {
    bundled: BTreeSet<(Kind, String)>,
    known: Vec<Known>,
    steering: Vec<Steering>,
    steering_lines: BTreeSet<String>,
    /// The assets that can't be used, so no candidate was compared with them.
    pub(super) broken: Vec<Broken>,
    /// The steering files that can't be read.
    pub(super) skipped_steering: Vec<String>,
}

/// How a candidate relates to what exists.
#[derive(Debug)]
pub(super) struct Verdict {
    pub(super) flags: Vec<&'static str>,
    pub(super) reason: String,
    pub(super) similar: Vec<(String, f64)>,
}

/// The flags in the order in which one of them becomes the verdict.
const VERDICTS: [&str; 5] = [
    "exists-identical",
    "exists-differs",
    "overrides-bundled",
    "restates-steering",
    "duplicates-catalog",
];

impl Verdict {
    pub(super) fn word(&self) -> &'static str {
        VERDICTS
            .into_iter()
            .find(|word| self.flags.contains(word))
            .unwrap_or("new")
    }

    pub(super) fn similar_json(&self) -> Value {
        self.similar
            .iter()
            .map(|(source, score)| json!({"score": score, "source": source}))
            .collect()
    }
}

/// How much two sets of words share.
struct Overlap {
    shared: usize,
    /// The shared part of all words.
    of_all: f64,
    /// The shared part of the smaller set.
    of_smaller: f64,
}

#[expect(
    clippy::cast_precision_loss,
    reason = "the counts of words and lines of a file are far below 2^52"
)]
fn share(part: usize, whole: usize) -> f64 {
    if whole == 0 {
        0.0
    } else {
        part as f64 / whole as f64
    }
}

impl Overlap {
    fn of(a: &Words, b: &Words) -> Self {
        let shared = a.intersection(b).count();
        Self {
            shared,
            of_all: share(shared, a.len() + b.len() - shared),
            of_smaller: share(shared, a.len().min(b.len())),
        }
    }

    fn score(&self) -> f64 {
        self.of_all.max(self.of_smaller)
    }
}

/// Rounds to two digits as Python's `round` does, which works on the exact value.
fn rounded(score: f64) -> f64 {
    format!("{score:.2}").parse().unwrap_or(score)
}

/// What is at a candidate's place now.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Existing {
    Nothing,
    Same,
    Other,
}

impl Sources {
    pub(super) fn read(worktree: &Worktree<'_>) -> Result<Self, FixedError> {
        let mut sources = Self {
            bundled: BTreeSet::new(),
            known: Vec::new(),
            steering: Vec::new(),
            steering_lines: BTreeSet::new(),
            broken: Vec::new(),
            skipped_steering: Vec::new(),
        };
        for kind in KINDS {
            let list = |cwd, files| {
                catalog(&worktree.git, cwd, kind, &worktree.owner, files)
                    .map_err(|error| reason(&error))
            };
            let bundled = list(None, None)?;
            let all = list(Some(&worktree.repo), Some(&mut WholeFiles))?;
            let own = all
                .entries
                .iter()
                .filter(|(_, entry)| entry.source == Source::Repo);
            // A bundled asset stays a source when a repository file replaces it.
            for (key, entry) in bundled.entries.iter().chain(own) {
                sources.known.push(Known::read(kind, key, entry)?);
            }
            let keys = bundled.entries.into_keys();
            sources.bundled.extend(keys.map(|key| (kind, key)));
            sources.broken.extend(all.broken);
        }
        sources.broken.sort_by(|a, b| a.name.cmp(&b.name));
        for file in &worktree.tracked {
            let is_link = file.mode == "120000";
            if group(&file.path, &file.mode) != Some(Group::Steering)
                || file.mode == "160000"
                || exclusion(&file.path, PLAIN).is_some()
            {
                continue;
            }
            match read_steering(&worktree.repo, &file.path) {
                Some(text) if !is_link => sources.add_steering(&file.path, &text),
                _ => sources.skipped_steering.push(file.path.clone()),
            }
        }
        Ok(sources)
    }

    fn add_steering(&mut self, path: &str, text: &str) {
        let mut points = BTreeSet::new();
        for line in filled_lines(text) {
            self.steering_lines.insert(line.to_owned());
            points.insert(without_bullet(line).to_owned());
        }
        points.remove("");
        self.steering.push(Steering {
            path: path.to_owned(),
            words: words(text),
            points,
        });
    }

    /// Makes a planned candidate a source for the ones after it.
    pub(super) fn add_planned(&mut self, candidate: &Candidate, sha256: Option<String>) {
        self.known.push(Known {
            origin: "batch",
            kind: candidate.kind,
            key: candidate.key.clone(),
            title: normal(&candidate.title),
            trigger: normal(&candidate.trigger),
            sha256,
            words: asset_words(candidate.kind, &candidate.title, &candidate.trigger),
        });
    }

    pub(super) fn judge(
        &self,
        candidate: &Candidate,
        existing: Existing,
        sha256: Option<&str>,
    ) -> Verdict {
        let place = format!("{}/{}", candidate.kind.as_str(), candidate.key);
        let mut flags = Vec::new();
        let mut reasons = Vec::new();
        match existing {
            Existing::Same => {
                flags.push("exists-identical");
                reasons.push(format!(
                    "existing .byte-stack/{place} matches byte-for-byte"
                ));
            }
            Existing::Other => {
                flags.push("exists-differs");
                reasons.push(format!("existing .byte-stack/{place} differs"));
            }
            Existing::Nothing => {
                let key = (candidate.kind, candidate.key.clone());
                if self.bundled.contains(&key) {
                    flags.push("overrides-bundled");
                    let id = &candidate.id;
                    reasons.push(format!("overrides bundled byte-stack {place} (pass --override-bundled {id} to proceed)"));
                }
            }
        }
        let lines = candidate_lines(candidate);
        if let Some(reason) = self.restates(candidate, &lines) {
            flags.push("restates-steering");
            reasons.push(reason);
        }
        if let Some(reason) = self.duplicates(candidate, sha256) {
            flags.push("duplicates-catalog");
            reasons.push(reason);
        }
        if flags.is_empty() {
            let none = "no conflict with bundled catalog, existing .byte-stack/, or steering files";
            reasons.push(none.to_owned());
        }
        Verdict {
            flags,
            reason: reasons.join("; "),
            similar: self.similar(candidate, &lines),
        }
    }

    fn restates(&self, candidate: &Candidate, lines: &[&str]) -> Option<String> {
        let mut cited = candidate.cited();
        if cited.all(|path| group(path, PLAIN) == Some(Group::Steering)) {
            return Some("all provenance cites standing steering files only".to_owned());
        }
        let is_known = |line: &&&str| self.steering_lines.contains(**line);
        let count = lines.iter().filter(is_known).count();
        let part = share(count, lines.len());
        (part >= RESTATED_SHARE).then(|| {
            let (all, percent) = (lines.len(), part * 100.0);
            format!("{count}/{all} ({percent:.0}%) of lines occur verbatim in steering files")
        })
    }

    /// Returns the known assets but the one at the candidate's own place.
    fn others<'a>(&'a self, candidate: &'a Candidate) -> impl Iterator<Item = &'a Known> {
        let is_same = |known: &Known| known.kind == candidate.kind && known.key == candidate.key;
        self.known.iter().filter(move |known| !is_same(known))
    }

    fn duplicates(&self, candidate: &Candidate, sha256: Option<&str>) -> Option<String> {
        let (title, trigger) = (normal(&candidate.title), normal(&candidate.trigger));
        self.others(candidate).find_map(|known| {
            if sha256.is_some() && known.kind == candidate.kind && known.sha256.as_deref() == sha256
            {
                return Some(format!("identical content to {}", known.name()));
            }
            let is_same = (!trigger.is_empty() && trigger == known.trigger)
                || (!title.is_empty() && title == known.title);
            is_same.then(|| format!("same trigger or title as {}", known.name()))
        })
    }

    fn similar(&self, candidate: &Candidate, lines: &[&str]) -> Vec<(String, f64)> {
        let kind = candidate.kind;
        if kind == Kind::Scripts {
            return Vec::new();
        }
        let mut scores: BTreeMap<String, f64> = BTreeMap::new();
        let mut add = |source: String, score: f64| {
            let best = scores.entry(source).or_default();
            *best = best.max(rounded(score));
        };
        let own = asset_words(kind, &normal(&candidate.title), &normal(&candidate.trigger));
        for known in self.others(candidate) {
            if known.kind.is_markdown_only() != kind.is_markdown_only()
                || known.kind == Kind::Scripts
            {
                continue;
            }
            let overlap = Overlap::of(&own, &known.words);
            let is_close = if kind.is_markdown_only() {
                overlap.shared >= 3 && (overlap.of_all >= 0.40 || overlap.of_smaller >= 0.50)
            } else {
                overlap.shared >= 2 && overlap.of_all >= 0.50
            };
            if is_close {
                let source = format!("{}:{}/{}", known.origin, known.kind.as_str(), known.key);
                add(source, overlap.score());
            }
        }
        let body = words(&lines.join("\n"));
        let points: Vec<&str> = lines
            .iter()
            .map(|line| without_bullet(line))
            .filter(|point| !point.is_empty())
            .collect();
        for steering in &self.steering {
            let source = format!("steering:{}", steering.path);
            let overlap = Overlap::of(&body, &steering.words);
            if overlap.shared >= 4 && (overlap.of_all >= 0.25 || overlap.of_smaller >= 0.30) {
                add(source.clone(), overlap.score());
            }
            let is_known = |point: &&&str| steering.points.contains(**point);
            let count = points.iter().filter(is_known).count();
            let part = share(count, points.len());
            if count >= 2 && part >= 0.50 {
                add(source, part);
            }
        }
        let mut similar: Vec<(String, f64)> = scores.into_iter().collect();
        // A stable sort keeps the sources of one score in their order.
        similar.sort_by(|(_, a), (_, b)| b.total_cmp(a));
        similar.truncate(MAX_SIMILAR);
        similar
    }
}

fn filled_lines(text: &str) -> impl Iterator<Item = &str> {
    lines(text)
        .into_iter()
        .map(strip)
        .filter(|line| !line.is_empty())
}

fn read_steering(repo: &Path, path: &str) -> Option<String> {
    let parts: Vec<&str> = path.split('/').collect();
    let target = checked(repo, &parts).ok()?;
    check_regular(&target).ok()?;
    let (raw, _) = read_bounded(&target, MAX_CITED).ok()?;
    Some(String::from_utf8_lossy(&raw).into_owned())
}

/// Returns the lines of a candidate that are compared with steering files.
fn candidate_lines(candidate: &Candidate) -> Vec<&str> {
    match &candidate.body {
        Body::Payload(payload) => {
            let lists = ["prerequisites", "steps", "verification", "guardrails"];
            let lists = lists
                .into_iter()
                .filter_map(|name| payload.get(name)?.as_array())
                .flatten();
            ["title", "use_when"]
                .into_iter()
                .filter_map(|name| payload.get(name))
                .chain(lists)
                .filter_map(Value::as_str)
                .map(strip)
                .filter(|line| !line.is_empty())
                .collect()
        }
        Body::Content { text, .. } => filled_lines(text).filter(|line| *line != "---").collect(),
    }
}
