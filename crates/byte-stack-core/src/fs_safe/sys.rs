//! The system calls behind a write. Tests can make each one fail or run code just before it.

use std::ffi::{OsStr, OsString};
use std::fs::{self, File, OpenOptions};
use std::hash::{BuildHasher as _, RandomState};
use std::io;
use std::os::fd::OwnedFd;
use std::os::unix::fs::OpenOptionsExt as _;
use std::path::{Path, PathBuf};

use rustix::fs::OFlags;
use rustix::io::Errno;

use super::AssetError;
use crate::safety::FixedError;

/// How often a staged name may be taken before the write gives up.
const NAME_TRIES: u32 = 100;

/// Errors of a file system or a host that has no folder locks. The write goes on without one.
const LOCK_UNSUPPORTED: [Errno; 6] = [
    Errno::NOSYS,
    Errno::OPNOTSUPP,
    Errno::NOTSUP,
    Errno::INVAL,
    Errno::NOLCK,
    Errno::BADF,
];

/// Access to the file system.
#[derive(Clone, Debug, Default)]
pub struct Fs {
    #[cfg(feature = "test-util")]
    mock: Option<FsMock>,
}

/// Runs the test hook of a call. Without `test-util` it is nothing.
macro_rules! seam {
    ($fs:expr, $call:ident) => {
        #[cfg(feature = "test-util")]
        if let Some(mock) = &$fs.mock {
            mock.enter(FsCall::$call)?;
        }
    };
}

#[cfg_attr(
    not(feature = "test-util"),
    expect(
        clippy::unused_self,
        clippy::unnecessary_wraps,
        reason = "only the mock reads `self` and makes `close` fail"
    )
)]
impl Fs {
    /// Uses the real file system.
    #[must_use]
    pub fn native() -> Self {
        Self::default()
    }

    /// Uses the real file system through a control that can make calls fail.
    #[cfg(feature = "test-util")]
    #[must_use]
    pub fn new_mocked() -> (Self, FsMock) {
        let mock = FsMock::default();
        let fs = Self {
            mock: Some(mock.clone()),
        };
        (fs, mock)
    }

    /// Creates a file with a new name in a folder.
    pub(super) fn create_unique(
        &self,
        folder: &Path,
        prefix: &str,
        suffix: &OsStr,
        mode: u32,
    ) -> io::Result<(PathBuf, File)> {
        seam!(self, Stage);
        let mut tries = 0;
        loop {
            // The name only has to be new. Exclusive creation is what makes it safe.
            let mut name = OsString::from(prefix);
            name.push(format!("{:016x}", RandomState::new().hash_one(tries)));
            name.push(suffix);
            let path = folder.join(name);
            match open_new(&path, mode) {
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                    tries += 1;
                    if tries == NAME_TRIES {
                        return Err(error);
                    }
                }
                opened => return opened.map(|file| (path, file)),
            }
        }
    }

    pub(super) fn create_new(&self, path: &Path, mode: u32) -> io::Result<File> {
        seam!(self, Open);
        open_new(path, mode)
    }

    pub(super) fn close(&self, file: File) -> io::Result<()> {
        seam!(self, Close);
        drop(file);
        Ok(())
    }

    pub(super) fn read(&self, path: &Path) -> io::Result<Vec<u8>> {
        seam!(self, Read);
        fs::read(path)
    }

    pub(super) fn link(&self, from: &Path, to: &Path) -> io::Result<()> {
        seam!(self, Link);
        fs::hard_link(from, to)
    }

    pub(super) fn replace(&self, from: &Path, to: &Path) -> io::Result<()> {
        seam!(self, Replace);
        fs::rename(from, to)
    }

    /// Holds a file's inode number without opening the file.
    pub(super) fn pin(&self, path: &Path) -> io::Result<OwnedFd> {
        seam!(self, Pin);
        #[cfg(target_os = "linux")]
        {
            let flags = OFlags::PATH | OFlags::NOFOLLOW | OFlags::CLOEXEC;
            Ok(rustix::fs::open(path, flags, rustix::fs::Mode::empty())?)
        }
        #[cfg(not(target_os = "linux"))]
        {
            let _ = path;
            Err(io::ErrorKind::Unsupported.into())
        }
    }

    /// Takes the advisory lock of a folder. The lock ends when the returned file is dropped.
    pub(super) fn lock_dir(&self, folder: &Path) -> Result<File, AssetError> {
        let refused = |_: Errno| {
            let reason = FixedError::new("cannot lock the target directory");
            AssetError::invalid(reason, Some(folder))
        };
        let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        let dir = rustix::fs::open(folder, flags, rustix::fs::Mode::empty())
            .map(File::from)
            .map_err(refused)?;
        loop {
            match self.flock(&dir) {
                Err(Errno::INTR) => {}
                Err(error) if !LOCK_UNSUPPORTED.contains(&error) => return Err(refused(error)),
                Ok(()) | Err(_) => return Ok(dir),
            }
        }
    }

    #[cfg_attr(
        not(feature = "test-util"),
        expect(clippy::unused_self, reason = "the test hook needs it")
    )]
    fn flock(&self, dir: &File) -> Result<(), Errno> {
        #[cfg(feature = "test-util")]
        if let Some(mock) = &self.mock {
            mock.enter(FsCall::Flock)
                .map_err(|error| Errno::from_io_error(&error).unwrap_or(Errno::IO))?;
        }
        rustix::fs::flock(dir, rustix::fs::FlockOperation::LockExclusive)
    }
}

fn open_new(path: &Path, mode: u32) -> io::Result<File> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .open(path)
}

#[cfg(feature = "test-util")]
mod mock {
    use std::fmt;
    use std::io;
    use std::sync::{Arc, Mutex, PoisonError};

    /// A system call that a test can control.
    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    pub enum FsCall {
        /// Creates the staged file.
        Stage,
        /// Creates the target as an empty claim.
        Open,
        /// Closes a written file.
        Close,
        /// Reads the target.
        Read,
        /// Links the staged file to the target.
        Link,
        /// Renames the staged file over the target.
        Replace,
        /// Pins the claim's inode.
        Pin,
        /// Locks the target's folder.
        Flock,
    }

    type Action = Box<dyn FnMut() -> io::Result<()> + Send>;

    /// Controls the calls of a mocked [`Fs`](super::Fs).
    #[derive(Clone, Default)]
    pub struct FsMock(Arc<Mutex<Vec<(FsCall, Action)>>>);

    impl fmt::Debug for FsMock {
        fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.debug_struct("FsMock").finish_non_exhaustive()
        }
    }

    impl FsMock {
        /// Makes every use of a call fail with an OS error code.
        pub fn fail(&self, call: FsCall, code: i32) {
            self.before(call, move || Err(io::Error::from_raw_os_error(code)));
        }

        /// Runs an action before every use of a call. An error from it replaces the call.
        pub fn before(
            &self,
            call: FsCall,
            action: impl FnMut() -> io::Result<()> + Send + 'static,
        ) {
            self.0
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .push((call, Box::new(action)));
        }

        pub(super) fn enter(&self, call: FsCall) -> io::Result<()> {
            let mut actions = self.0.lock().unwrap_or_else(PoisonError::into_inner);
            actions
                .iter_mut()
                .filter(|(on, _)| *on == call)
                .try_for_each(|(_, action)| action())
        }
    }
}
#[cfg(feature = "test-util")]
pub use mock::{FsCall, FsMock};
