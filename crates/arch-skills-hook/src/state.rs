//! Remembers which commits a conversation was reminded about.

use std::fs::{self, DirBuilder, Metadata, OpenOptions};
use std::io;
use std::os::unix::fs::{DirBuilderExt as _, MetadataExt as _, OpenOptionsExt as _};
use std::path::{Path, PathBuf};
use std::time::Duration;

use byte_stack_core::fs_safe::sha256_hex;
use byte_stack_core::proc::EnvMap;
use rustix::process::getuid;

/// How long a reminder counts. A conversation that goes on for longer gets it again.
const KEPT_FOR: Duration = Duration::from_secs(24 * 60 * 60);

/// The permission bits that let the group or everyone write.
const WRITABLE_BY_OTHERS: u32 = 0o022;

/// What is known about one commit in one conversation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Mark {
    /// This is the first time, and it is now on record.
    New,
    /// The conversation was reminded before.
    Seen,
    /// There is no place to keep a record.
    NotKept,
}

/// A folder with one empty file for each reminder.
#[derive(Debug)]
pub(crate) struct State {
    folder: Option<PathBuf>,
}

impl State {
    /// Opens the folder below `$PLUGIN_DATA`, or a private one in the temporary folder, and drops old records.
    pub(crate) fn open(env: &EnvMap) -> Self {
        let (data, is_data_ready) = if let Some(data) = crate::folder(env, "PLUGIN_DATA") {
            // The host makes this one, with the permissions of its own umask.
            let is_ready = own_folder(&data).is_ok();
            (data, is_ready)
        } else {
            let data = crate::folder(env, "TMPDIR")
                .unwrap_or_else(|| PathBuf::from("/tmp"))
                .join(format!("arch-skills-{}", getuid().as_raw()));
            let is_ready = private_folder(&data).is_ok();
            (data, is_ready)
        };
        let folder = data.join("pr-reminders");
        let is_ready = is_data_ready && private_folder(&folder).is_ok();
        if is_ready {
            drop_old(&folder);
        }
        Self {
            folder: is_ready.then_some(folder),
        }
    }

    /// Records a reminder, and tells whether it is the first one.
    pub(crate) fn mark(&self, conversation: &str, commit: &str) -> Mark {
        let Some(folder) = &self.folder else {
            return Mark::NotKept;
        };
        // A digest is a safe file name for any ID that a host sends.
        let name = sha256_hex(format!("{conversation}\0{commit}").as_bytes());
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(folder.join(name));
        match file {
            Ok(_) => Mark::New,
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => Mark::Seen,
            Err(_) => Mark::NotKept,
        }
    }
}

/// Makes a folder, or checks that the one there is no symlink and belongs to this user. Others can write to `/tmp`.
fn own_folder(path: &Path) -> io::Result<Metadata> {
    DirBuilder::new().recursive(true).mode(0o700).create(path)?;
    let found = fs::symlink_metadata(path)?;
    if found.is_dir() && found.uid() == getuid().as_raw() {
        Ok(found)
    } else {
        Err(io::ErrorKind::PermissionDenied.into())
    }
}

/// Does the same as [`own_folder`], and refuses a folder in which another user can add or delete records.
fn private_folder(path: &Path) -> io::Result<()> {
    if own_folder(path)?.mode() & WRITABLE_BY_OTHERS == 0 {
        Ok(())
    } else {
        Err(io::ErrorKind::PermissionDenied.into())
    }
}

fn drop_old(folder: &Path) {
    for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
        let age = entry
            .metadata()
            .and_then(|file| file.modified())
            .map(|time| time.elapsed().unwrap_or_default());
        if age.is_ok_and(|age| age > KEPT_FOR) {
            // Another hook can have removed it first.
            let _ = fs::remove_file(entry.path());
        }
    }
}
