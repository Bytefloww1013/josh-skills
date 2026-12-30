//! What a tool gets from outside.

use std::ffi::OsStr;
use std::io::{self, Read};
use std::path::{Path, PathBuf};

use byte_stack_core::fs_safe::{AssetError, Fs, read_bounded};
use byte_stack_core::git::Git;
use byte_stack_core::launcher::find_bmode_dir;
use byte_stack_core::proc::{EnvMap, MAX_OUTPUT, Runner, current_env};
use byte_stack_core::safety::FixedError;

/// Where standard input comes from.
#[derive(Clone, Debug)]
pub enum Input {
    /// The input of this process.
    Process,
    /// These bytes.
    Bytes(Vec<u8>),
}

/// The surroundings of one run.
#[derive(Clone, Debug)]
pub struct Context {
    /// The environment variables.
    pub env: EnvMap,
    /// The working folder. A relative path in an argument starts here.
    pub cwd: PathBuf,
    /// The folder of the bmode skill, when there is one.
    pub bmode_dir: Option<PathBuf>,
    /// Runs programs.
    pub runner: Runner,
    /// Makes the file system calls that a test can break.
    pub fs: Fs,
    /// Standard input.
    pub input: Input,
}

impl Context {
    /// Reads the surroundings of this process.
    ///
    /// # Errors
    ///
    /// Returns the system's error when the working folder or the program's own path can't be read.
    pub fn from_process() -> io::Result<Self> {
        let env = current_env();
        let bmode_dir = find_bmode_dir(&env, &std::env::current_exe()?);
        Ok(Self {
            cwd: std::env::current_dir()?,
            bmode_dir,
            env,
            runner: Runner::native(),
            fs: Fs::native(),
            input: Input::Process,
        })
    }

    pub(crate) fn git(&self) -> Git {
        Git::new(self.runner.clone(), &self.env)
    }

    /// Returns a variable that is set, not empty and valid UTF-8.
    pub(crate) fn var(&self, name: &str) -> Option<&str> {
        let value = self.env.get(OsStr::new(name))?.to_str()?.trim();
        (!value.is_empty()).then_some(value)
    }

    /// Starts a relative path in the working folder.
    pub(crate) fn path(&self, given: &str) -> PathBuf {
        self.cwd.join(given)
    }

    /// The installed bmode skill, or the reason that a tool can't work without it.
    pub(crate) fn bmode(&self) -> Result<&Path, FixedError> {
        self.bmode_dir.as_deref().ok_or(FixedError::new(
            "the installed bmode skill was not found; start the tool with the skill's bin/launch.sh",
        ))
    }

    pub(crate) fn stdin(&self) -> Result<Vec<u8>, FixedError> {
        match &self.input {
            Input::Bytes(bytes) => Ok(bytes.clone()),
            Input::Process => {
                let limit = MAX_OUTPUT as u64;
                let mut bytes = Vec::new();
                io::stdin()
                    .lock()
                    .take(limit + 1)
                    .read_to_end(&mut bytes)
                    .map_err(|error| FixedError::from_io(&error))?;
                if bytes.len() as u64 > limit {
                    return Err(FixedError::new("standard input is too large"));
                }
                Ok(bytes)
            }
        }
    }
}

/// Reads a whole file, and refuses one that is too large to be an input of a tool.
pub(crate) fn read_file(path: &Path) -> Result<Vec<u8>, FixedError> {
    let (bytes, truncated) =
        read_bounded(path, MAX_OUTPUT as u64).map_err(|error| reason(&error))?;
    if truncated {
        return Err(FixedError::new("the file is too large"));
    }
    Ok(bytes)
}

/// Reads a whole UTF-8 file with `\n` line ends, as Python's text mode does.
pub(crate) fn read_text(path: &Path) -> Result<String, FixedError> {
    let bytes = read_file(path)?;
    let text = String::from_utf8(bytes).map_err(|_error| NOT_UTF8)?;
    Ok(byte_stack_core::rx::unix_line_ends(text))
}

pub(crate) const NOT_UTF8: FixedError = FixedError::new("the file is not valid UTF-8");

pub(crate) fn reason(error: &AssetError) -> FixedError {
    error.reason().clone()
}
