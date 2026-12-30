//! Where the compiled tools are, in the order that `launch.sh` uses.

use std::ffi::OsStr;
use std::path::{Path, PathBuf};

use crate::fs_safe::resolve_lenient;
use crate::proc::{EnvMap, find_program, is_executable};
use crate::safety::FixedError;

/// The variable in which `launch.sh` passes the plugin's folder.
pub const PLUGIN_ROOT_VAR: &str = "BYTE_STACK_PLUGIN_ROOT";
/// The variable in which `launch.sh` passes the folder of the bmode skill.
pub const BMODE_DIR_VAR: &str = "BYTE_STACK_BMODE_DIR";

/// A file that only this repository's checkout has.
const CHECKOUT_MARK: &str = "crates/byte-stack-core/Cargo.toml";

/// One of the compiled programs.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Tool {
    /// The command-line tool, `byte-stack`.
    Cli,
    /// The hook, `byte-stack-hook`.
    Hook,
}

impl Tool {
    /// Returns the program's file name.
    #[must_use]
    pub const fn name(self) -> &'static str {
        match self {
            Self::Cli => "byte-stack",
            Self::Hook => "byte-stack-hook",
        }
    }

    /// Returns the variable that names another copy of the program.
    #[must_use]
    pub const fn override_var(self) -> &'static str {
        match self {
            Self::Cli => "BYTE_STACK_BIN",
            Self::Hook => "BYTE_STACK_HOOK_BIN",
        }
    }
}

/// Returns the folder name of this platform's committed programs, or `None` when there is no name for it.
#[must_use]
pub const fn platform() -> Option<&'static str> {
    if cfg!(all(target_os = "linux", target_arch = "x86_64")) {
        Some("linux-x86_64")
    } else if cfg!(all(target_os = "linux", target_arch = "aarch64")) {
        Some("linux-aarch64")
    } else if cfg!(all(target_os = "macos", target_arch = "x86_64")) {
        Some("darwin-x86_64")
    } else if cfg!(all(target_os = "macos", target_arch = "aarch64")) {
        Some("darwin-aarch64")
    } else {
        None
    }
}

/// Finds a program. `Ok(None)` means that it is nowhere.
///
/// The override comes first, then the program beside the bmode skill, a build in this repository's checkout, and `PATH`.
///
/// # Errors
///
/// Returns fixed text when the override is set and is not the absolute path of an executable file. A wrong override
/// never falls back, because the caller would run another program than the one that was asked for.
pub fn find_tool(
    tool: Tool,
    bmode_dir: Option<&Path>,
    env: &EnvMap,
) -> Result<Option<PathBuf>, FixedError> {
    let value = |name: &str| env.get(OsStr::new(name)).filter(|value| !value.is_empty());
    if let Some(path) = value(tool.override_var()).map(PathBuf::from) {
        return if path.is_absolute() && is_executable(&path) {
            Ok(Some(path))
        } else {
            Err(FixedError::new(match tool {
                Tool::Cli => "BYTE_STACK_BIN is not the absolute path of an executable file",
                Tool::Hook => "BYTE_STACK_HOOK_BIN is not the absolute path of an executable file",
            }))
        };
    }
    let mut places = Vec::new();
    if let Some(bmode) = bmode_dir.map(resolve_lenient) {
        places.extend(platform().map(|name| bmode.join("bin").join(name)));
        if let Some(repo) = bmode
            .ancestors()
            .nth(4)
            .filter(|repo| repo.join(CHECKOUT_MARK).is_file())
        {
            places.extend(["release", "debug"].map(|profile| repo.join("target").join(profile)));
        }
    }
    let found = places
        .into_iter()
        .map(|folder| folder.join(tool.name()))
        .find(|path| is_executable(path));
    Ok(found.or_else(|| find_program(tool.name(), value("PATH")?)))
}

/// Finds the bmode skill for a program that is running from `exe`.
///
/// `launch.sh` passes the folder. A program that was started directly finds it from its own place, either beside the
/// skill or in the checkout's `target/`.
#[must_use]
pub fn find_bmode_dir(env: &EnvMap, exe: &Path) -> Option<PathBuf> {
    let passed = env.get(OsStr::new(BMODE_DIR_VAR)).map(PathBuf::from);
    let exe = resolve_lenient(exe);
    let beside = exe.ancestors().nth(3).map(Path::to_path_buf);
    let checkout = beside
        .as_deref()
        .filter(|repo| repo.join(CHECKOUT_MARK).is_file())
        .map(|repo| repo.join("plugins/byte-stack/skills/bmode"));
    [passed, beside, checkout]
        .into_iter()
        .flatten()
        .find(|dir| dir.is_absolute() && dir.join("SKILL.md").is_file())
}
