//! What the handoff guard keeps between the events of one session, in `~/.claude/handoff-state/<session>.json`.

use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::thread;
use std::time::{Duration, Instant};

use byte_stack_core::fs_safe::write_json_atomic;
use byte_stack_core::hook::JsonObject;
use serde_json::Value;

use crate::settings::read_json;
use crate::transcript::Cursor;

/// How long an event waits for another event of the same session.
const LOCK_WAIT: Duration = Duration::from_secs(2);

/// How far the cursor moves before that alone is worth a write to the disk.
const CURSOR_STEP: u64 = 65_536;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) enum Status {
    /// The context is below the point.
    #[default]
    Off,
    /// The handoff is due, and only work on it is allowed.
    Pending,
    /// The handoff is saved.
    Done,
}

impl Status {
    const fn name(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::Pending => "pending",
            Self::Done => "done",
        }
    }
}

/// One session's state. Everything but the two caches belongs to one round, from one compaction to the next.
#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct State {
    pub(crate) round: Round,
    pub(crate) cursor: Option<Cursor>,
    pub(crate) project: Option<ProjectCache>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct Round {
    pub(crate) status: Status,
    /// When the handoff became due.
    pub(crate) since: f64,
    pub(crate) root: Option<PathBuf>,
    /// The context size that the refusals name.
    pub(crate) at: i64,
    /// The file that the notices name.
    pub(crate) path: Option<PathBuf>,
    /// How often the compaction was put off.
    pub(crate) defers: i64,
    /// The context size when the compaction was first put off.
    pub(crate) deferred_at: Option<i64>,
    /// Whether the model knows that the compaction waits.
    pub(crate) told: bool,
    /// When a compaction started.
    pub(crate) compacting: Option<f64>,
    /// Whether that compaction's summary stands in for the handoff.
    pub(crate) standin: bool,
    /// The last handoff that this session's own Write or Edit made.
    pub(crate) wrote: Option<PathBuf>,
    /// The saved handoff.
    pub(crate) handoff: Option<PathBuf>,
}

/// What a folder's project said, and the files that would change the answer.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ProjectCache {
    pub(crate) cwd: PathBuf,
    pub(crate) root: PathBuf,
    /// The events for which the project runs its own copy of the guard.
    pub(crate) own_copy: Vec<String>,
    /// When each file that `own_copy` depends on last changed.
    pub(crate) settings_mtimes: Vec<Option<f64>>,
}

impl State {
    pub(crate) fn load(file: &Path) -> Self {
        read_json(file)
            .map(|value| Self::from_json(&value))
            .unwrap_or_default()
    }

    fn from_json(value: &Value) -> Self {
        let path = |name: &str| value[name].as_str().map(PathBuf::from);
        let status = match value["status"].as_str() {
            Some("pending") => Status::Pending,
            Some("done") => Status::Done,
            _ => Status::Off,
        };
        let project = || {
            Some(ProjectCache {
                cwd: path("cwd")?,
                root: path("cwd_root")?,
                own_copy: value["own_copy"]
                    .as_array()?
                    .iter()
                    .filter_map(|event| event.as_str().map(str::to_owned))
                    .collect(),
                settings_mtimes: value["settings_mtimes"]
                    .as_array()?
                    .iter()
                    .map(Value::as_f64)
                    .collect(),
            })
        };
        Self {
            round: Round {
                status,
                since: value["since"].as_f64().unwrap_or_default(),
                root: path("root"),
                at: value["at"].as_i64().unwrap_or_default(),
                path: path("path"),
                defers: value["defers"].as_i64().unwrap_or_default(),
                deferred_at: value["deferred_at"].as_i64(),
                told: value["told"] == true,
                compacting: value["compacting"].as_f64(),
                standin: value["standin"] == true,
                wrote: path("wrote"),
                handoff: path("handoff"),
            },
            cursor: Cursor::load_from(value),
            project: project(),
        }
    }

    fn to_json(&self) -> Value {
        let mut all = JsonObject::new();
        let round = &self.round;
        let mut put = |name: &str, value: Value| {
            if !value.is_null() && value != false {
                all.insert(name.to_owned(), value);
            }
        };
        let path = |path: &Option<PathBuf>| path.as_ref().and_then(|path| path.to_str()).into();
        put("status", round.status.name().into());
        if round.status != Status::Off {
            put("since", round.since.into());
            put("at", round.at.into());
        }
        put("root", path(&round.root));
        put("path", path(&round.path));
        put(
            "defers",
            Some(round.defers).filter(|&defers| defers > 0).into(),
        );
        put("deferred_at", round.deferred_at.into());
        put("told", round.told.into());
        put("compacting", round.compacting.into());
        put("standin", round.standin.into());
        put("wrote", path(&round.wrote));
        put("handoff", path(&round.handoff));
        if let Some(project) = &self.project
            && let (Some(cwd), Some(root)) = (project.cwd.to_str(), project.root.to_str())
        {
            put("cwd", cwd.into());
            put("cwd_root", root.into());
            put("own_copy", project.own_copy.clone().into());
            put("settings_mtimes", project.settings_mtimes.clone().into());
        }
        if let Some(cursor) = &self.cursor {
            cursor.save_to(&mut all);
        }
        all.into()
    }

    /// Writes the state when it differs enough from what the file holds.
    ///
    /// Returns `false` when the file can't be written.
    pub(crate) fn save(&self, file: &Path, before: &Self) -> bool {
        let moved = match (&self.cursor, &before.cursor) {
            (Some(now), Some(then)) => {
                now.offset < then.offset || now.offset - then.offset >= CURSOR_STEP
            }
            (now, then) => now.is_some() != then.is_some(),
        };
        if !moved && self.round == before.round && self.project == before.project {
            return true;
        }
        write_json_atomic(file, &self.to_json()).is_ok()
    }
}

/// Returns the folder that holds every session's state.
pub(crate) fn folder(home: &Path) -> PathBuf {
    home.join(".claude").join("handoff-state")
}

/// Keeps the parallel events of one session apart. Dropping it lets the next one in.
///
/// Claude Code can run several tools at once, and each has its own `PostToolUse`. Without the lock one of them could put
/// back the state that another one just changed.
#[derive(Debug)]
pub(crate) struct Lock {
    _file: File,
}

impl Lock {
    /// Waits for the session's lock for a short time. After that the event goes on without it, because a guard must not
    /// hold up the user's work.
    pub(crate) fn take(state_file: &Path) -> Option<Self> {
        let file = File::options()
            .create(true)
            .truncate(false)
            .write(true)
            .open(state_file.with_extension("lock"))
            .ok()?;
        let end = Instant::now() + LOCK_WAIT;
        loop {
            match file.try_lock() {
                Ok(()) => return Some(Self { _file: file }),
                Err(fs::TryLockError::WouldBlock) if Instant::now() < end => {
                    thread::sleep(Duration::from_millis(5));
                }
                Err(_) => return None,
            }
        }
    }
}
