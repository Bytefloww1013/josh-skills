//! Finds paths that name one version of a plugin in a host's cache. Such a path breaks at the next update.

use std::ffi::OsStr;
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};

use super::catalog::sorted_paths;
use super::installs::Hosts;
use crate::fs_safe::{AssetError, resolve_lenient};
use crate::rx::rx;
use crate::safety::FixedError;

// The parts keep a literal cache path out of this file and out of the binaries built from it.
macro_rules! sep {
    () => {
        r"(?>(?:(?:\\?/)+|\\+|(?:%2[fF])+)(?:\.(?:(?:\\?/)+|\\+|(?:%2[fF])+))*)"
    };
}
macro_rules! pinned {
    ($name:literal) => {
        concat!(
            r"(?:(?<![A-Za-z0-9_-])|(?<=%2f)|(?<=%2F))plugins",
            sep!(),
            "cache",
            sep!(),
            "(",
            $name,
            ")",
            sep!(),
            "(",
            $name,
            ")",
            sep!(),
            r"([0-9a-fA-F]{7,40}|v?[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[-+][A-Za-z0-9._-]+)?)",
            r#"(?=$|[/\\ "'`\t\r\n;|&)>:,\]}]|%2[fF])"#,
        )
    };
}
rx! { PINNED = pinned!(r"(?>[A-Za-z0-9._-]+)") }
// The shell can match these names against the installed folders.
rx! { PINNED_GLOB = pinned!(r"(?>[A-Za-z0-9._*?\[\]!^-]+)") }
rx! {
    LOCAL_PREFIX = concat!(
        r#"(?:(?<![^\s'"`=(])(?:~|\$HOME|\$\{HOME\}|(?:/[^\s'"`:]*)?)/+\.(?:claude|codex)"#,
        r"|\$CLAUDE_CONFIG_DIR|\$\{CLAUDE_CONFIG_DIR\}|\$CODEX_HOME|\$\{CODEX_HOME\})/+\z",
    )
}

/// A local path starts the text or follows one of these. `:` and `@` are not here: they put a path on another machine.
const PATH_BOUNDARY: &[char] = &[
    ' ', '\t', '\r', '\n', '\'', '"', '`', '=', '(', '|', ';', '&', ',',
];

/// A path to one version of a plugin in a cache.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PinMatch {
    /// The marketplace's name.
    pub marketplace: String,
    /// The plugin's name.
    pub plugin: String,
    /// The version or commit.
    pub version: String,
    /// The byte where `plugins` starts in the text.
    pub start: usize,
}

/// Finds each path to one version of a plugin in a cache. The separators can be escaped, repeated or URL-encoded.
///
/// # Errors
///
/// Returns a [`FixedError`] when the text could not be read to its end. A guard has to treat that as a match.
pub fn find_pinned_cache_matches(text: &str) -> Result<Vec<PinMatch>, FixedError> {
    find(&PINNED, text)
}

fn find(rx: &crate::rx::Rx, text: &str) -> Result<Vec<PinMatch>, FixedError> {
    // Most texts hold no path, and this check costs far less than the pattern.
    if !text.contains("plugins") {
        return Ok(Vec::new());
    }
    let found = rx
        .all_groups(text)
        .ok_or(FixedError::new("text can't be checked for cache paths"))?;
    Ok(found
        .iter()
        .filter_map(|groups| {
            let group = |at: usize| Some(text[groups.get(at)?.clone()?].to_owned());
            let (marketplace, plugin) = (group(1)?, group(2)?);
            let is_name = |name: &str| !matches!(name, "." | "..");
            Some(PinMatch {
                version: group(3)?,
                start: groups.first()?.as_ref()?.start,
                marketplace: is_name(&marketplace).then_some(marketplace)?,
                plugin: is_name(&plugin).then_some(plugin)?,
            })
        })
        .collect())
}

/// Returns the version of each pinned byte-stack path in a text, and whether the path is in a local cache.
///
/// A plugin name with a shell pattern, such as `byte-st*`, counts when it matches `byte-stack`.
///
/// # Errors
///
/// Returns a [`FixedError`] when the text could not be read to its end. A guard has to treat that as a match.
pub fn byte_stack_pins(hosts: &Hosts, text: &str) -> Result<Vec<(String, bool)>, FixedError> {
    Ok(find(&PINNED_GLOB, text)?
        .into_iter()
        .filter(|pin| glob_matches(pin.plugin.as_bytes(), b"byte-stack"))
        .map(|pin| {
            let local = hosts.is_local_cache_pin(text, pin.start);
            (pin.version, local)
        })
        .collect())
}

/// Matches a shell pattern with `*`, `?` and `[...]` against a name.
fn glob_matches(pattern: &[u8], name: &[u8]) -> bool {
    let (mut p, mut n) = (0, 0);
    let mut star: Option<(usize, usize)> = None;
    while n < name.len() {
        match pattern.get(p) {
            Some(b'*') => {
                star = Some((p + 1, n));
                p += 1;
                continue;
            }
            Some(b'[') => {
                if let Some((matched, after)) = class_matches(pattern, p, name[n]) {
                    if matched {
                        p = after;
                        n += 1;
                        continue;
                    }
                } else if name[n] == b'[' {
                    p += 1;
                    n += 1;
                    continue;
                }
            }
            Some(&byte) if byte == b'?' || byte == name[n] => {
                p += 1;
                n += 1;
                continue;
            }
            Some(_) | None => {}
        }
        // Let the last star take one more character.
        let Some((after, from)) = star else {
            return false;
        };
        star = Some((after, from + 1));
        p = after;
        n = from + 1;
    }
    pattern[p..].iter().all(|&byte| byte == b'*')
}

/// Matches one character class and returns the place after it, or `None` when the class has no end.
fn class_matches(pattern: &[u8], start: usize, byte: u8) -> Option<(bool, usize)> {
    let mut at = start + 1;
    let negated = matches!(pattern.get(at), Some(b'!' | b'^'));
    at += usize::from(negated);
    let first = at;
    let mut matched = false;
    loop {
        let low = *pattern.get(at)?;
        if low == b']' && at > first {
            return Some((matched != negated, at + 1));
        }
        match (pattern.get(at + 1), pattern.get(at + 2)) {
            (Some(b'-'), Some(&high)) if high != b']' => {
                matched |= (low..=high).contains(&byte);
                at += 3;
            }
            _ => {
                matched |= low == byte;
                at += 1;
            }
        }
    }
}

impl Hosts {
    /// Reports a pin at `start` that follows the path of a local host folder, not a URL or an unrelated path.
    #[must_use]
    pub fn is_local_cache_pin(&self, text: &str, start: usize) -> bool {
        let Some(before) = text.get(..start) else {
            return true;
        };
        let window = before.char_indices().rev().nth(511).map_or(0, |(at, _)| at);
        if LOCAL_PREFIX.is_match(&before[window..], true) {
            return true;
        }
        let path = before.trim_end_matches('/');
        if path == before {
            return false;
        }
        [self.claude_config_dir(), self.codex_home_dir()]
            .iter()
            .filter_map(|folder| folder.to_str())
            .map(|folder| folder.trim_end_matches('/'))
            .filter(|folder| !folder.is_empty())
            .filter_map(|folder| path.strip_suffix(folder))
            .any(|lead| {
                // A query value such as `?root=<path>` follows `=` or `&`, but it is part of a URL.
                let token = lead.rfind([' ', '\t', '\r', '\n', '\'', '"', '`']);
                let token = &lead[token.map_or(0, |at| at + 1)..];
                (lead.is_empty() || lead.ends_with(PATH_BOUNDARY)) && !token.contains("://")
            })
    }
}

/// A pinned path in a file.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PinHit {
    /// The file.
    pub path: PathBuf,
    /// The line, counted from 1.
    pub line: usize,
    /// The path from `plugins/` to the version, with plain separators.
    pub text: String,
}

/// What a scan found.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct PinScan {
    /// Each pinned path, in file order.
    pub hits: Vec<PinHit>,
    /// How many paths were left out because they are symlinks, pipes, sockets or devices.
    pub skipped_unscannable: usize,
}

const CHUNK: usize = 1 << 20;
/// How many bytes two chunks share, so that a path across their border is still found.
const OVERLAP: usize = 8192;

/// Reads files, and every file below folders, and finds pinned cache paths in their bytes.
///
/// The type and the size of a file do not matter. `.git` and `__pycache__` folders and `skip_file` are left out.
///
/// # Errors
///
/// Returns an [`AssetError`] when a target does not exist, or when a file or folder can't be read.
pub fn scan_paths(targets: &[PathBuf], skip_file: Option<&Path>) -> Result<PinScan, AssetError> {
    let mut scan = PinScan::default();
    let skip_file = skip_file.map(resolve_lenient);
    // A folder on the stack comes out before the files that sort after it.
    let mut pending: Vec<PathBuf> = targets.iter().rev().cloned().collect();
    for target in targets {
        if target.symlink_metadata().is_err() {
            let reason = FixedError::new("scan path does not exist");
            return Err(AssetError::invalid(reason, Some(target)));
        }
    }
    while let Some(path) = pending.pop() {
        let io_error = |error| AssetError::io(error, &path);
        let meta = fs::symlink_metadata(&path).map_err(io_error)?;
        if meta.is_dir() {
            let skipped = [".git", "__pycache__"].map(OsStr::new);
            let below = sorted_paths(&path).map_err(io_error)?;
            pending.extend(below.into_iter().rev().filter(|child| {
                let named = child
                    .file_name()
                    .is_some_and(|name| skipped.contains(&name));
                !named || !child.is_dir() || child.is_symlink()
            }));
        } else if !meta.is_file() {
            scan.skipped_unscannable += 1;
        } else if skip_file.as_ref() != Some(&resolve_lenient(&path)) {
            let file = File::open(&path).map_err(io_error)?;
            scan_bytes(file, &path, &mut scan.hits)?;
        }
    }
    Ok(scan)
}

fn scan_bytes(mut file: impl Read, path: &Path, hits: &mut Vec<PinHit>) -> Result<(), AssetError> {
    let mut text = String::with_capacity(CHUNK + OVERLAP);
    let mut raw = Vec::with_capacity(CHUNK);
    let mut line = 1;
    // Matches before this place were reported with the chunk before.
    let mut fresh = 0;
    loop {
        raw.clear();
        let read = file
            .by_ref()
            .take(CHUNK as u64)
            .read_to_end(&mut raw)
            .map_err(|error| AssetError::io(error, path))?;
        text.extend(raw.iter().map(|&byte| ascii(byte)));
        let is_last = read < CHUNK;
        let limit = if is_last {
            text.len()
        } else {
            text.len() - OVERLAP / 2
        };
        let mut counted = 0;
        for pin in find_pinned_cache_matches(&text)
            .map_err(|error| AssetError::invalid(error, Some(path)))?
        {
            if pin.start < fresh || pin.start >= limit {
                continue;
            }
            line += text[counted..pin.start].matches('\n').count();
            counted = pin.start;
            hits.push(PinHit {
                path: path.to_path_buf(),
                line,
                text: [
                    "plugins",
                    "cache",
                    &pin.marketplace,
                    &pin.plugin,
                    &pin.version,
                ]
                .join("/"),
            });
        }
        if is_last {
            return Ok(());
        }
        // Keep the unread end, and some text before it for the pattern's look-behind.
        let keep = text.len() - OVERLAP;
        fresh = limit - keep;
        if counted <= keep {
            line += text[counted..keep].matches('\n').count();
        } else {
            line -= text[keep..counted].matches('\n').count();
        }
        text.drain(..keep);
    }
}

/// Turns a byte into one ASCII character. A control character ends a path as a space does, and so does a string's end.
const fn ascii(byte: u8) -> char {
    match byte {
        b'\n' | b'\r' | b'\t' | b' '..=b'~' => byte as char,
        0..=31 | 127 => ' ',
        128..=255 => '?',
    }
}
