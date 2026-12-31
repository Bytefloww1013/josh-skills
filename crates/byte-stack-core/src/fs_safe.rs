//! File access that refuses symlinks, and writes that never lose another program's change.

use std::backtrace::Backtrace;
use std::ffi::OsString;
use std::fmt;
use std::fs::{self, File, Metadata, Permissions};
use std::io::{self, Read as _, Write as _};
use std::os::unix::fs::{MetadataExt as _, PermissionsExt as _};
use std::path::{Component, Path, PathBuf};

use serde_json::Value;
use sha2::{Digest as _, Sha256};

use crate::json::{Style, dumps};
use crate::safety::FixedError;

mod sys;
pub use sys::Fs;
#[cfg(feature = "test-util")]
pub use sys::{FsCall, FsMock};

const HEX: &[u8; 16] = b"0123456789abcdef";

/// A file or asset that can't be used.
///
/// The text it prints is fixed and holds no path. A caller that may show the path reads it from [`Self::path`].
#[derive(Debug)]
pub struct AssetError {
    kind: ErrorKind,
    reason: FixedError,
    path: Option<PathBuf>,
    backtrace: Backtrace,
}

#[derive(Debug)]
enum ErrorKind {
    Invalid,
    Place,
    Changed(Option<Vec<u8>>),
    Io(io::Error),
}

impl AssetError {
    fn build(kind: ErrorKind, reason: FixedError, path: Option<&Path>) -> Self {
        Self {
            kind,
            reason,
            path: path.map(Path::to_path_buf),
            backtrace: Backtrace::capture(),
        }
    }

    /// Makes an error for a path or a content that breaks a rule.
    #[must_use]
    pub fn invalid(reason: FixedError, path: Option<&Path>) -> Self {
        Self::build(ErrorKind::Invalid, reason, path)
    }

    /// Makes an error for a name or a folder that hides or blocks other assets.
    pub(crate) fn place(reason: FixedError, path: &Path) -> Self {
        Self::build(ErrorKind::Place, reason, Some(path))
    }

    /// Makes an error for a failed system call on a path.
    pub(crate) fn io(error: io::Error, path: &Path) -> Self {
        let reason = FixedError::from_io(&error);
        Self::build(ErrorKind::Io(error), reason, Some(path))
    }

    fn changed(current: Option<Vec<u8>>, path: &Path) -> Self {
        let reason = FixedError::new("target modified concurrently after preflight");
        Self::build(ErrorKind::Changed(current), reason, Some(path))
    }

    /// Returns the fixed text of the error.
    #[must_use]
    pub const fn reason(&self) -> &FixedError {
        &self.reason
    }

    /// Returns the path that caused the error. It can hold a home path, so sanitize it before you print it.
    #[must_use]
    pub fn path(&self) -> Option<&Path> {
        self.path.as_deref()
    }

    /// Returns where the error was made, when `RUST_BACKTRACE` asks for it.
    pub const fn backtrace(&self) -> &Backtrace {
        &self.backtrace
    }

    /// Reports a file that does not exist.
    #[must_use]
    pub fn is_not_found(&self) -> bool {
        matches!(&self.kind, ErrorKind::Io(error) if error.kind() == io::ErrorKind::NotFound)
    }

    /// Reports a failed system call.
    #[must_use]
    pub const fn is_io(&self) -> bool {
        matches!(self.kind, ErrorKind::Io(_))
    }

    /// Reports a name or a folder that hides or blocks assets.
    #[must_use]
    pub const fn is_place_fault(&self) -> bool {
        matches!(self.kind, ErrorKind::Place)
    }

    /// Reports a target that no longer holds the bytes the caller planned against.
    #[must_use]
    pub const fn is_changed(&self) -> bool {
        matches!(self.kind, ErrorKind::Changed(_))
    }

    /// Returns what a changed target holds now, or `None` when it is gone or not a regular file.
    #[must_use]
    pub fn current(&self) -> Option<&[u8]> {
        match &self.kind {
            ErrorKind::Changed(current) => current.as_deref(),
            ErrorKind::Invalid | ErrorKind::Place | ErrorKind::Io(_) => None,
        }
    }
}

impl fmt::Display for AssetError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.reason.fmt(f)
    }
}

impl std::error::Error for AssetError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match &self.kind {
            ErrorKind::Io(error) => Some(error),
            ErrorKind::Invalid | ErrorKind::Place | ErrorKind::Changed(_) => None,
        }
    }
}

const SYMLINK: FixedError = FixedError::new("symlink in asset path");
const NOT_REGULAR: FixedError = FixedError::new("expected regular file");
const NOT_DIRECTORY: FixedError = FixedError::new("expected directory");

/// Fails when the path exists and is a symlink or anything else but a regular file.
///
/// # Errors
///
/// Returns an [`AssetError`] for such a path, and for one whose state can't be read.
pub fn check_regular(path: &Path) -> Result<(), AssetError> {
    match lstat(path)? {
        Some(meta) if meta.is_symlink() => Err(AssetError::invalid(SYMLINK, Some(path))),
        Some(meta) if !meta.is_file() => Err(AssetError::invalid(NOT_REGULAR, Some(path))),
        Some(_) | None => Ok(()),
    }
}

/// Joins the parts below `base`. No joined part may be a symlink, and each part but the last must be a folder or absent.
///
/// # Errors
///
/// Returns an [`AssetError`] for a symlink, a file in the place of a folder, or a part that is not one plain name.
pub fn checked<P: AsRef<Path>>(base: &Path, parts: &[P]) -> Result<PathBuf, AssetError> {
    let mut path = base.to_path_buf();
    for part in parts {
        let part = part.as_ref();
        let mut names = part.components();
        if !matches!(
            (names.next(), names.next()),
            (Some(Component::Normal(_)), None)
        ) {
            let reason = FixedError::new("invalid part in asset path");
            return Err(AssetError::invalid(reason, Some(&path)));
        }
        if path.exists() && !path.is_dir() {
            return Err(AssetError::invalid(NOT_DIRECTORY, Some(&path)));
        }
        path.push(part);
        if path.is_symlink() {
            return Err(AssetError::invalid(SYMLINK, Some(&path)));
        }
    }
    Ok(path)
}

/// Returns the lowercase SHA-256 hex digest of some bytes.
#[must_use]
pub fn sha256_hex(bytes: &[u8]) -> String {
    hex(&Sha256::digest(bytes))
}

pub(crate) fn hex(bytes: &[u8]) -> String {
    bytes
        .iter()
        .flat_map(|byte| [byte >> 4, byte & 15])
        .map(|nibble| char::from(HEX[usize::from(nibble)]))
        .collect()
}

/// Returns the lowercase SHA-256 hex digest of a regular file. It follows a symlink.
///
/// # Errors
///
/// Returns an [`AssetError`] when the path is not a regular file or can't be read.
pub fn sha256_file(path: &Path) -> Result<String, AssetError> {
    let io_error = |error| AssetError::io(error, path);
    // Look before opening: an open of a named pipe with no writer never returns.
    if !fs::metadata(path).map_err(io_error)?.is_file() {
        return Err(AssetError::invalid(NOT_REGULAR, Some(path)));
    }
    let mut file = File::open(path).map_err(io_error)?;
    let mut hasher = Sha256::new();
    let mut chunk = vec![0; 65536];
    loop {
        match file.read(&mut chunk).map_err(io_error)? {
            0 => return Ok(hex(&hasher.finalize())),
            read => hasher.update(&chunk[..read]),
        }
    }
}

/// Reads at most `limit` bytes of a regular file, and reports whether the file holds more.
///
/// # Errors
///
/// Returns an [`AssetError`] when the path is not a regular file or can't be read.
pub fn read_bounded(path: &Path, limit: u64) -> Result<(Vec<u8>, bool), AssetError> {
    let io_error = |error| AssetError::io(error, path);
    if !fs::metadata(path).map_err(io_error)?.is_file() {
        return Err(AssetError::invalid(NOT_REGULAR, Some(path)));
    }
    let mut content = Vec::new();
    let file = File::open(path).map_err(io_error)?;
    file.take(limit.saturating_add(1))
        .read_to_end(&mut content)
        .map_err(io_error)?;
    let keep = usize::try_from(limit).unwrap_or(usize::MAX);
    let more = content.len() > keep;
    content.truncate(keep);
    Ok((content, more))
}

/// Makes a path absolute and removes `.` and `..` like Python's `os.path.abspath`, without looking at the disk.
///
/// A symlink stays in the path. Use [`resolve_lenient`] to follow it.
#[must_use]
pub fn absolute(path: &Path) -> PathBuf {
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

/// Resolves symlinks and `..` like Python's `Path.resolve()`: parts that do not exist stay as they are.
#[must_use]
pub fn resolve_lenient(path: &Path) -> PathBuf {
    let absolute = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let mut known = absolute.clone();
    let mut rest: Vec<OsString> = Vec::new();
    let mut out = loop {
        if let Ok(real) = known.canonicalize() {
            break real;
        }
        match known.components().next_back() {
            Some(Component::Normal(name)) => rest.push(name.to_owned()),
            Some(Component::ParentDir) => rest.push("..".into()),
            _ => return absolute,
        }
        known.pop();
    };
    for name in rest.into_iter().rev() {
        if name == ".." {
            out.pop();
        } else {
            out.push(name);
        }
    }
    out
}

/// Reports whether a path is an ancestor or lies below it, with symlinks resolved.
#[must_use]
pub fn is_under(path: &Path, ancestor: &Path) -> bool {
    resolve_lenient(path).starts_with(resolve_lenient(ancestor))
}

/// Writes sorted, indented JSON and a newline to a file, as [`write_text_atomic`] does.
///
/// # Errors
///
/// Returns an [`AssetError`] in the same cases as [`write_text_atomic`].
pub fn write_json_atomic(path: &Path, value: &Value) -> Result<(), AssetError> {
    write_text_atomic(path, &(dumps(value, Style::SORTED) + "\n"))
}

/// Writes text to a file, in one step that leaves either the old or the new content.
///
/// # Errors
///
/// Returns an [`AssetError`] when the path is a symlink or not a regular file, or when a system call fails.
pub fn write_text_atomic(path: &Path, text: &str) -> Result<(), AssetError> {
    check_regular(path)?;
    let fs = Fs::native();
    let parent = parent_of(path)?;
    fs::create_dir_all(parent).map_err(|error| AssetError::io(error, parent))?;
    let staged = Staged::create(&fs, parent, ".assets-manifest-", ".tmp", text.as_bytes())?;
    check_regular(path)?;
    fs.replace(&staged.path, path)
        .map_err(|error| AssetError::io(error, path))
}

/// The bytes to put at a target, and what the caller knows about that target.
#[derive(Clone, Copy, Debug)]
pub struct AssetWrite<'a> {
    /// The new content.
    pub content: &'a [u8],
    /// The bytes that the caller read from the target, or `None` when it was absent.
    pub expected: Option<&'a [u8]>,
    /// Adds the executable bits that the umask allows.
    pub executable: bool,
}

/// Writes bytes to `repo` joined with `parts`, unless the target changed since the caller read it.
///
/// `check` gets the path of the staged file, which has the target's suffix. An error from it stops the write.
/// A lock on the target's folder keeps two of these writes apart. A program that ignores the lock can still save
/// the target between the last comparison and the replacement, and that save is lost: no portable call replaces
/// a file only when its content is unchanged.
///
/// # Errors
///
/// Returns an [`AssetError`] when the target holds other bytes than `expected` ([`AssetError::is_changed`]), when
/// a symlink or a non-regular file is on the path, when `check` fails, or when a system call fails. The target
/// keeps its old content in each case, and no staged file is left behind.
pub fn write_asset<P: AsRef<Path>>(
    fs: &Fs,
    repo: &Path,
    parts: &[P],
    write: AssetWrite<'_>,
    check: impl FnOnce(&Path) -> Result<(), AssetError>,
) -> Result<PathBuf, AssetError> {
    let target = checked(repo, parts)?;
    let parent = parent_of(&target)?;
    fs::create_dir_all(parent).map_err(|error| AssetError::io(error, parent))?;
    checked(repo, parts)?;
    let _lock = fs.lock_dir(parent)?;
    checked(repo, parts)?;
    check_regular(&target)?;
    let old = lstat(&target)?;
    if old.is_some() != write.expected.is_some() {
        return Err(AssetError::changed(read_if_file(fs, &target), &target));
    }
    let mode = target_mode(fs, parent, old.as_ref(), write.executable)?;
    let mut suffix = OsString::from(".tmp");
    if let Some(extension) = target.extension() {
        suffix.push(".");
        suffix.push(extension);
    }
    let staged = Staged::create(fs, parent, ".asset-", suffix, write.content)?;
    fs::set_permissions(&staged.path, Permissions::from_mode(mode))
        .map_err(|error| AssetError::io(error, &staged.path))?;
    check(&staged.path)?;
    if let Some(expected) = write.expected {
        replace(fs, &staged.path, &target, expected)?;
    } else {
        match fs.link(&staged.path, &target) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                return Err(appeared(fs, &target));
            }
            // The file system has no hard links.
            Err(_) => claim_and_replace(fs, &staged.path, &target, mode)?,
        }
    }
    Ok(target)
}

/// A file next to a target that goes away with this value.
struct Staged {
    path: PathBuf,
}

impl Staged {
    /// Writes and syncs a new file that only its owner can read.
    fn create(
        fs: &Fs,
        folder: &Path,
        prefix: &str,
        suffix: impl Into<OsString>,
        content: &[u8],
    ) -> Result<Self, AssetError> {
        let (path, mut file) = fs
            .create_unique(folder, prefix, &suffix.into(), 0o600)
            .map_err(|error| AssetError::io(error, folder))?;
        let staged = Self { path };
        file.write_all(content)
            .and_then(|()| file.sync_all())
            .and_then(|()| fs.close(file))
            .map_err(|error| AssetError::io(error, &staged.path))?;
        Ok(staged)
    }
}

impl Drop for Staged {
    fn drop(&mut self) {
        // After a replacement the name is gone already, and nothing else can be done about a failure.
        let _ = fs::remove_file(&self.path);
    }
}

fn parent_of(path: &Path) -> Result<&Path, AssetError> {
    match path.parent() {
        Some(parent) if parent.as_os_str().is_empty() => Ok(Path::new(".")),
        Some(parent) => Ok(parent),
        None => Err(AssetError::invalid(NOT_REGULAR, Some(path))),
    }
}

/// Reads a path's own state, without following a symlink. An absent path is `None`.
fn lstat(path: &Path) -> Result<Option<Metadata>, AssetError> {
    match fs::symlink_metadata(path) {
        Ok(meta) => Ok(Some(meta)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(AssetError::io(error, path)),
    }
}

fn read_if_file(fs: &Fs, path: &Path) -> Option<Vec<u8>> {
    path.is_file().then(|| fs.read(path).ok()).flatten()
}

/// An existing file keeps its mode, and a new one gets the default. `executable` adds the bits that the umask allows.
fn target_mode(
    fs: &Fs,
    folder: &Path,
    old: Option<&Metadata>,
    executable: bool,
) -> Result<u32, AssetError> {
    // Reading the umask means setting it for the whole process, so an empty file shows it instead.
    let allowed = || {
        let (path, file) = fs
            .create_unique(folder, ".asset-", ".mode".as_ref(), 0o777)
            .map_err(|error| AssetError::io(error, folder))?;
        let _probe = Staged { path };
        let meta = file
            .metadata()
            .map_err(|error| AssetError::io(error, folder))?;
        Ok(meta.mode() & 0o777)
    };
    match old.map(|meta| meta.mode() & 0o7777) {
        Some(mode) if executable => Ok((mode | 0o111) & (allowed()? | 0o7000)),
        Some(mode) => Ok(mode),
        None if executable => allowed(),
        None => Ok(allowed()? & 0o666),
    }
}

/// Replaces the target if it still holds the expected bytes.
fn replace(fs: &Fs, staged: &Path, target: &Path, expected: &[u8]) -> Result<(), AssetError> {
    check_regular(target)?;
    let current = read_if_file(fs, target);
    if current.as_deref() != Some(expected) {
        return Err(AssetError::changed(current, target));
    }
    fs.replace(staged, target)
        .map_err(|error| AssetError::io(error, target))
}

/// Creates the target without a hard link: claims the name with an empty file, then replaces that file.
///
/// A process that is killed between the two steps leaves the empty file, never a part of the content.
fn claim_and_replace(fs: &Fs, staged: &Path, target: &Path, mode: u32) -> Result<(), AssetError> {
    let file = match fs.create_new(target, mode) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
            return Err(appeared(fs, target));
        }
        Err(error) => return Err(AssetError::io(error, target)),
    };
    let claim = file
        .metadata()
        .map_err(|error| AssetError::io(error, target))?;
    // The pin keeps the claim's inode number taken after the close. Without one, this is as safe as a system
    // that has no such call.
    let pin = fs.pin(target).ok();
    let is_claim = |meta: &Metadata| meta.dev() == claim.dev() && meta.ino() == claim.ino();
    let swap = || {
        fs.close(file)
            .map_err(|error| AssetError::io(error, target))?;
        check_regular(target)?;
        if !lstat(target)?.as_ref().is_some_and(is_claim) {
            return Err(AssetError::changed(read_if_file(fs, target), target));
        }
        replace(fs, staged, target, b"")
    };
    let result = swap();
    if result.is_err()
        && let Ok(Some(left)) = lstat(target)
        && is_claim(&left)
        && left.len() == 0
    {
        // Nobody saved into the claim, so it is still this function's to remove.
        let _ = fs::remove_file(target);
    }
    drop(pin);
    result
}

fn appeared(fs: &Fs, target: &Path) -> AssetError {
    if target.is_symlink() {
        AssetError::invalid(SYMLINK, Some(target))
    } else {
        AssetError::changed(read_if_file(fs, target), target)
    }
}
