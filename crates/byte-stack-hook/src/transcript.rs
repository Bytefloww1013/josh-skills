//! The size of the conversation, from the session's transcript.
//!
//! A transcript only grows, so a [`Cursor`] in the session's state holds what the lines before an offset said. The next
//! event reads only the lines after it.

use std::fs::File;
use std::io::{Read as _, Seek as _, SeekFrom};
use std::os::unix::fs::MetadataExt as _;
use std::path::Path;

use byte_stack_core::fs_safe::sha256_hex;
use serde_json::{Value, json};

use crate::clock::parse_iso;

/// How much of the end of a transcript a first read looks at.
const TAIL_BYTES: u64 = 4_000_000;

/// How many bytes before the offset show that a file is still the one that the cursor belongs to.
const PROOF_BYTES: u64 = 256;

/// What the newest reply and the newest compaction say.
#[derive(Clone, Debug, Default, PartialEq)]
pub(crate) struct Reading {
    /// The context size and the model of the last reply after the newest compaction.
    reply: Option<(i64, String)>,
    /// The model of the last reply, whether or not a compaction came after it.
    last_model: Option<String>,
    boundary: Option<Boundary>,
}

#[derive(Clone, Debug, PartialEq)]
struct Boundary {
    at: Option<f64>,
    /// The context size at an automatic compaction.
    auto_pre_tokens: Option<i64>,
    model_before: Option<String>,
}

impl Reading {
    pub(crate) fn tokens(&self) -> i64 {
        self.reply.as_ref().map_or(0, |(tokens, _)| *tokens)
    }

    pub(crate) fn model(&self) -> &str {
        self.reply.as_ref().map_or("", |(_, model)| model)
    }

    /// Returns when the newest compaction ran.
    pub(crate) fn compacted_at(&self) -> Option<f64> {
        self.boundary.as_ref()?.at
    }

    /// Returns the size at which this model's context was last compacted automatically. A window that this program can't
    /// read, such as one from a command-line flag, shows up there.
    pub(crate) fn ceiling(&self) -> Option<i64> {
        let boundary = self.boundary.as_ref()?;
        let (_, model) = self.reply.as_ref()?;
        boundary
            .auto_pre_tokens
            .filter(|_| !model.is_empty() && boundary.model_before.as_ref() == Some(model))
    }

    fn add_line(&mut self, line: &str) {
        // Most lines are neither a reply nor a compaction, and parsing them is most of the cost.
        if !line.contains("\"usage\"") && !line.contains("compact_boundary") {
            return;
        }
        let Ok(entry) = serde_json::from_str::<Value>(line) else {
            return;
        };
        if entry["subtype"] == "compact_boundary" {
            let meta = &entry["compactMetadata"];
            self.reply = None;
            self.boundary = Some(Boundary {
                at: entry["timestamp"].as_str().and_then(parse_iso),
                auto_pre_tokens: meta["preTokens"]
                    .as_i64()
                    .filter(|_| meta["trigger"] == "auto"),
                model_before: self.last_model.clone(),
            });
            return;
        }
        let usage = &entry["message"]["usage"];
        // A subagent's replies have their own context.
        if entry["type"] != "assistant"
            || entry["isSidechain"] == true
            || usage.as_object().is_none_or(serde_json::Map::is_empty)
        {
            return;
        }
        let model = entry["message"]["model"]
            .as_str()
            .unwrap_or_default()
            .to_owned();
        self.last_model = Some(model.clone());
        self.reply = Some((usage_tokens(usage), model));
    }

    fn to_json(&self) -> Value {
        json!({
            "tokens": self.reply.as_ref().map(|(tokens, _)| tokens),
            "model": self.reply.as_ref().map(|(_, model)| model),
            "last_model": self.last_model,
            "boundary": self.boundary.as_ref().map(|boundary| json!({
                "at": boundary.at,
                "pre": boundary.auto_pre_tokens,
                "before": boundary.model_before,
            })),
        })
    }

    fn from_json(value: &Value) -> Self {
        let text = |value: &Value| value.as_str().map(str::to_owned);
        let boundary = &value["boundary"];
        Self {
            reply: value["tokens"].as_i64().zip(text(&value["model"])),
            last_model: text(&value["last_model"]),
            boundary: boundary.is_object().then(|| Boundary {
                at: boundary["at"].as_f64(),
                auto_pre_tokens: boundary["pre"].as_i64(),
                model_before: text(&boundary["before"]),
            }),
        }
    }
}

/// Adds up the context of one reply.
///
/// A reply that called a server tool, such as the advisor, has several model iterations, and its top-level numbers add
/// them all up. The context is the last `message` iteration's. The reply's own output is in the next request, so it
/// counts too.
fn usage_tokens(usage: &Value) -> i64 {
    let iterations = usage["iterations"].as_array();
    let last = iterations.and_then(|all| all.iter().rfind(|one| one["type"] == "message"));
    let usage = last.unwrap_or(usage);
    [
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
    ]
    .iter()
    .map(|name| usage[*name].as_i64().unwrap_or(0))
    .fold(0, i64::saturating_add)
}

/// How far a transcript is read.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct Cursor {
    inode: u64,
    size: u64,
    /// The end of the last complete line that `reading` holds.
    pub(crate) offset: u64,
    /// The hash of the bytes just before `offset`.
    proof: String,
    reading: Reading,
}

impl Cursor {
    pub(crate) fn save_to(&self, state: &mut serde_json::Map<String, Value>) {
        state.insert("tr_ino".to_owned(), self.inode.into());
        state.insert("tr_size".to_owned(), self.size.into());
        state.insert("tr_offset".to_owned(), self.offset.into());
        state.insert("tr_proof".to_owned(), self.proof.clone().into());
        state.insert("tr_reading".to_owned(), self.reading.to_json());
    }

    pub(crate) fn load_from(state: &Value) -> Option<Self> {
        Some(Self {
            inode: state["tr_ino"].as_u64()?,
            size: state["tr_size"].as_u64()?,
            offset: state["tr_offset"].as_u64()?,
            proof: state["tr_proof"].as_str()?.to_owned(),
            reading: Reading::from_json(&state["tr_reading"]),
        })
    }

    /// Reports whether `file` still starts with the bytes that this cursor was made from.
    fn fits(&self, file: &mut File, inode: u64, size: u64) -> bool {
        self.inode == inode
            && self.offset <= self.size
            && self.size <= size
            && size - self.offset <= TAIL_BYTES
            && proof(file, self.offset).is_some_and(|proof| proof == self.proof)
    }
}

/// Hashes the bytes just before an offset. A program that rewrites a file in place keeps the inode.
fn proof(file: &mut File, offset: u64) -> Option<String> {
    let length = offset.min(PROOF_BYTES);
    file.seek(SeekFrom::Start(offset - length)).ok()?;
    let mut bytes = Vec::new();
    file.take(length).read_to_end(&mut bytes).ok()?;
    Some(sha256_hex(&bytes))
}

/// Reads what is new in a transcript. Returns what it says now, and the cursor for the next read.
///
/// An unreadable transcript gives an empty reading.
pub(crate) fn read(path: &Path, before: Option<&Cursor>) -> (Reading, Option<Cursor>) {
    read_from(path, before).unwrap_or_default()
}

fn read_from(path: &Path, before: Option<&Cursor>) -> Option<(Reading, Option<Cursor>)> {
    if !path.metadata().ok()?.is_file() {
        return None;
    }
    let mut file = File::open(path).ok()?;
    let meta = file.metadata().ok()?;
    let (inode, size) = (meta.ino(), meta.size());
    let before = before.filter(|cursor| cursor.fits(&mut file, inode, size));
    let start = before.map_or(size.saturating_sub(TAIL_BYTES), |cursor| cursor.offset);
    let mut reading = before
        .map(|cursor| cursor.reading.clone())
        .unwrap_or_default();

    file.seek(SeekFrom::Start(start)).ok()?;
    let mut bytes = Vec::new();
    (&mut file)
        .take(size - start)
        .read_to_end(&mut bytes)
        .ok()?;
    let complete = bytes
        .iter()
        .rposition(|&byte| byte == b'\n')
        .map_or(0, |end| end + 1);
    let (lines, rest) = bytes.split_at(complete);
    for line in String::from_utf8_lossy(lines).lines() {
        reading.add_line(line);
    }
    let offset = start + u64::try_from(complete).ok()?;
    let cursor = proof(&mut file, offset).map(|proof| Cursor {
        inode,
        size,
        offset,
        proof,
        reading: reading.clone(),
    });
    // The last line may still be growing, so it counts now and is read again the next time.
    reading.add_line(&String::from_utf8_lossy(rest));
    Some((reading, cursor))
}
