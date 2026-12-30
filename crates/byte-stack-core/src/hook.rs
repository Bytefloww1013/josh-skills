//! Reads what a host sends to a hook, and writes the hook's answer in the host's form.
//!
//! One process can run several guards for one event. Each guard returns a [`HookOutput`], [`HookOutput::merge`] puts them
//! together, and [`render`] writes the one answer. A denial wins over everything else.

use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt as _;
use std::path::{Path, PathBuf};

use serde_json::{Map, Value, json};

use crate::json::{Layout, Style, dumps};
use crate::launcher::PLUGIN_ROOT_VAR;
use crate::proc::EnvMap;

/// The tools that run another MCP tool: T3 Code's `tool_call`, and the two names of Antigravity's.
const DISPATCHERS: [&str; 3] = ["tool_call", "call_mcp_tool", "mcp_tool"];
/// Where a dispatcher's arguments name the tool.
const TOOL_KEYS: [&str; 5] = ["name", "tool", "toolName", "tool_name", "ToolName"];
/// Where a dispatcher's arguments hold those of the tool.
const ARGUMENT_KEYS: [&str; 5] = ["arguments", "args", "input", "params", "Arguments"];
/// How many dispatchers may call each other. Antigravity's calls T3 Code's, so two are common.
const MAX_DISPATCHERS: usize = 4;

/// A JSON object. Unknown keys stay, in their order.
pub type JsonObject = Map<String, Value>;

/// The program that runs the hook.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Host {
    /// Claude Code, and other hosts with its hook format.
    ClaudeCode,
    /// Antigravity.
    Antigravity,
}

/// What happened in the host.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Event {
    /// A session starts.
    SessionStart {
        /// Why, such as `startup` or `compact`.
        source: String,
    },
    /// The user sends a prompt.
    UserPromptSubmit,
    /// A tool is about to run.
    PreToolUse,
    /// A tool has run.
    PostToolUse,
    /// The host is about to shorten the conversation.
    PreCompact {
        /// `auto` or `manual`.
        trigger: String,
        /// What the user asked the summary to hold.
        custom_instructions: String,
    },
    /// Antigravity is about to call the model.
    PreInvocation,
    /// An event that this crate doesn't know.
    Unknown(String),
}

impl Event {
    /// Returns the event's name in the host's JSON.
    #[must_use]
    pub fn name(&self) -> &str {
        match self {
            Self::SessionStart { .. } => "SessionStart",
            Self::UserPromptSubmit => "UserPromptSubmit",
            Self::PreToolUse => "PreToolUse",
            Self::PostToolUse => "PostToolUse",
            Self::PreCompact { .. } => "PreCompact",
            Self::PreInvocation => "PreInvocation",
            Self::Unknown(name) => name,
        }
    }
}

/// What the host sent.
#[derive(Clone, Debug, PartialEq)]
pub struct HookInput {
    /// The host.
    pub host: Host,
    /// The event.
    pub event: Event,
    /// The session, or Antigravity's conversation.
    pub session_id: Option<String>,
    /// The session's folder.
    pub cwd: Option<PathBuf>,
    /// The session's transcript.
    pub transcript_path: Option<PathBuf>,
    /// The tool, for the two tool events.
    pub tool_name: Option<String>,
    /// The tool's arguments.
    pub tool_input: JsonObject,
    /// The tool's result. It keeps every key, so that a guard can change one and return the rest.
    pub tool_response: Option<JsonObject>,
    /// The subagent that calls the tool.
    pub agent_id: Option<String>,
    /// The open folders in Antigravity.
    pub workspace_paths: Vec<PathBuf>,
    /// The folder of the plugin that the hook belongs to.
    pub plugin_root: Option<PathBuf>,
}

impl HookInput {
    /// Reads the JSON object that a host writes to a hook.
    ///
    /// Returns `None` when the input is empty, is no JSON or is no object. A hook then does nothing, because a fault in
    /// the host must not stop the user's work.
    ///
    /// # Examples
    ///
    /// ```
    /// use byte_stack_core::hook::{Event, HookInput};
    ///
    /// let input = br#"{"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}"#;
    /// let input = HookInput::parse(input, &Default::default()).expect("an object");
    /// assert_eq!(input.event, Event::PreToolUse);
    /// assert_eq!(input.tool_command(), Some("ls"));
    /// ```
    #[must_use]
    pub fn parse(bytes: &[u8], env: &EnvMap) -> Option<Self> {
        let Value::Object(mut data) = serde_json::from_slice(bytes).ok()? else {
            return None;
        };
        let call = match data.remove("toolCall") {
            Some(Value::Object(call)) => Some(call),
            _ => None,
        };
        let is_antigravity = call.is_some()
            || data.contains_key("hookEventName")
            || data.contains_key("conversationId");
        let text = |name: &str| text_at(&data, name);
        let name = text("hook_event_name").or_else(|| text("hookEventName"));
        let event = match name.as_deref() {
            Some("SessionStart") => Event::SessionStart {
                source: text("source").unwrap_or_default(),
            },
            Some("UserPromptSubmit") => Event::UserPromptSubmit,
            Some("PreToolUse") => Event::PreToolUse,
            Some("PostToolUse") => Event::PostToolUse,
            Some("PreCompact") => Event::PreCompact {
                trigger: text("trigger").unwrap_or_default(),
                custom_instructions: text("custom_instructions").unwrap_or_default(),
            },
            Some("PreInvocation") => Event::PreInvocation,
            // Antigravity may leave the name out. Only a tool event has a call.
            None if call.is_some() => Event::PreToolUse,
            other => Event::Unknown(other.unwrap_or_default().to_owned()),
        };
        let workspace_paths: Vec<PathBuf> = data
            .get("workspacePaths")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(|path| usable_path(path.as_str()?))
            .collect();
        let (tool_name, mut tool_input) = match &call {
            Some(call) => (text_at(call, "name"), object_at(call, "args")),
            None => (text("tool_name"), object_at(&data, "tool_input")),
        };
        let path = |name: &str| usable_path(&text(name)?);
        // Claude Code names the plugin's folder itself. For the other hosts, `launch.sh` does.
        let root = |name: &str| {
            env.get(OsStr::new(name))
                .filter(|root| !root.is_empty() && !root.as_bytes().contains(&0))
                .map(PathBuf::from)
        };
        Some(Self {
            host: if is_antigravity {
                Host::Antigravity
            } else {
                Host::ClaudeCode
            },
            event,
            session_id: text("session_id").or_else(|| text("conversationId")),
            cwd: path("cwd").or_else(|| workspace_paths.first().cloned()),
            transcript_path: path("transcript_path").or_else(|| path("transcriptPath")),
            tool_name,
            tool_input: tool_input.take().unwrap_or_default(),
            tool_response: object_at(&data, "tool_response"),
            agent_id: text("agent_id"),
            workspace_paths,
            plugin_root: root("CLAUDE_PLUGIN_ROOT").or_else(|| root(PLUGIN_ROOT_VAR)),
        })
    }

    /// Returns the shell command that the tool runs.
    #[must_use]
    pub fn tool_command(&self) -> Option<&str> {
        self.tool_text(&["command", "CommandLine"])
    }

    /// Returns the file that the tool reads or writes.
    #[must_use]
    pub fn tool_file_path(&self) -> Option<&Path> {
        self.tool_text(&["file_path", "notebook_path", "TargetFile", "AbsolutePath"])
            .map(Path::new)
    }

    /// Returns the folder that the tool runs in. Antigravity can name one for each call.
    #[must_use]
    pub fn tool_cwd(&self) -> Option<PathBuf> {
        let named = match self.host {
            Host::Antigravity => self.tool_text(&["Cwd", "cwd"]).and_then(usable_path),
            Host::ClaudeCode => None,
        };
        named.or_else(|| self.cwd.clone())
    }

    /// Returns the arguments of an MCP tool, or `None` when this event does not call it.
    ///
    /// The event can call the tool directly or through a tool that calls others.
    ///
    /// Hosts put the server before the name, as in `mcp__t3-code__pull_request_create`. A name inside any other text is
    /// no call.
    ///
    /// # Examples
    ///
    /// ```
    /// use byte_stack_core::hook::{HookInput, McpArgs};
    ///
    /// let event = br#"{"hook_event_name": "PreToolUse", "tool_name": "mcp__t3-code__tool_call",
    ///     "tool_input": {"name": "pull_request_create", "arguments": {"base": "main"}}}"#;
    /// let input = HookInput::parse(event, &Default::default()).expect("an object");
    /// let args = input.mcp_tool_args("pull_request_create").expect("the call");
    /// assert!(matches!(args, McpArgs::Known(args) if args["base"] == "main"));
    /// ```
    #[must_use]
    pub fn mcp_tool_args(&self, tool: &str) -> Option<McpArgs> {
        let mut name = self.tool_name.clone()?;
        let mut args = McpArgs::Known(self.tool_input.clone());
        for _ in 0..=MAX_DISPATCHERS {
            if is_mcp_tool(&name, tool) {
                return Some(args);
            }
            if !DISPATCHERS
                .iter()
                .any(|dispatcher| is_mcp_tool(&name, dispatcher))
            {
                return None;
            }
            // Without readable arguments, the dispatcher names no tool.
            let McpArgs::Known(outer) = args else {
                return None;
            };
            name = TOOL_KEYS.iter().find_map(|key| text_at(&outer, key))?;
            args = McpArgs::inside(&outer);
        }
        None
    }

    /// Reports whether a subagent calls the tool.
    #[must_use]
    pub const fn is_subagent(&self) -> bool {
        self.agent_id.is_some()
    }

    fn tool_text(&self, names: &[&str]) -> Option<&str> {
        names
            .iter()
            .filter_map(|name| self.tool_input.get(*name)?.as_str())
            .find(|text| !text.is_empty())
    }
}

/// The arguments of an MCP tool.
#[derive(Clone, Debug, PartialEq)]
pub enum McpArgs {
    /// The arguments. The object is empty when the call has none.
    Known(JsonObject),
    /// The call has arguments, but they are no JSON object and no text of one.
    Unreadable,
}

impl McpArgs {
    /// Reads the arguments that a dispatcher passes on. The first key that holds a value decides.
    fn inside(outer: &JsonObject) -> Self {
        let inner = ARGUMENT_KEYS
            .iter()
            .filter_map(|key| outer.get(*key))
            .find(|value| !value.is_null());
        match inner {
            None => Self::Known(JsonObject::new()),
            Some(Value::Object(inner)) => Self::Known(inner.clone()),
            // Some hosts send the inner arguments as JSON text.
            Some(Value::String(text)) => {
                serde_json::from_str(text).map_or(Self::Unreadable, Self::Known)
            }
            Some(_) => Self::Unreadable,
        }
    }
}

/// Reports a tool's own name, or that name after a server's.
fn is_mcp_tool(name: &str, tool: &str) -> bool {
    name.strip_suffix(tool)
        .is_some_and(|server| server.is_empty() || server.ends_with(['_', '/', '.', ':']))
}

/// Returns a text that is there and not empty.
fn text_at(data: &JsonObject, name: &str) -> Option<String> {
    data.get(name)?
        .as_str()
        .filter(|text| !text.is_empty())
        .map(str::to_owned)
}

fn object_at(data: &JsonObject, name: &str) -> Option<JsonObject> {
    data.get(name)?.as_object().cloned()
}

/// No path has a NUL, and a system call with one fails.
fn usable_path(text: &str) -> Option<PathBuf> {
    (!text.is_empty() && !text.contains('\0')).then(|| PathBuf::from(text))
}

/// What one guard, or all of them together, answer.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct HookOutput {
    /// Text for the model.
    pub additional_context: Vec<String>,
    /// Why the tool must not run. Any reason here is a denial.
    pub deny: Vec<String>,
    /// New arguments for the tool.
    pub updated_input: Option<JsonObject>,
    /// A new result for the tool.
    pub updated_tool_output: Option<JsonObject>,
    /// Text that goes to standard output as it is.
    pub plain_stdout: Vec<String>,
    /// Text for standard error.
    pub stderr: Vec<String>,
    /// The exit code. Claude Code reads 2 as "stop".
    pub exit_code: i32,
}

impl HookOutput {
    /// Makes an answer that only gives the model some text.
    pub fn context(text: impl Into<String>) -> Self {
        Self {
            additional_context: vec![text.into()],
            ..Self::default()
        }
    }

    /// Makes an answer that stops the tool.
    pub fn denial(reason: impl Into<String>) -> Self {
        Self {
            deny: vec![reason.into()],
            ..Self::default()
        }
    }

    /// Puts the answers of several guards together, in their order.
    ///
    /// The first guard with new arguments or a new result wins, and an exit code of 2 wins over any other.
    #[must_use]
    pub fn merge(outputs: impl IntoIterator<Item = Self>) -> Self {
        let mut all = Self::default();
        for output in outputs {
            all.additional_context.extend(output.additional_context);
            all.deny.extend(output.deny);
            all.updated_input = all.updated_input.or(output.updated_input);
            all.updated_tool_output = all.updated_tool_output.or(output.updated_tool_output);
            all.plain_stdout.extend(output.plain_stdout);
            all.stderr.extend(output.stderr);
            if all.exit_code != 2 && (output.exit_code == 2 || all.exit_code == 0) {
                all.exit_code = output.exit_code;
            }
        }
        all
    }
}

/// Writes an answer in the host's form. Returns the text for standard output. It is empty when there is nothing to say.
///
/// # Examples
///
/// ```
/// use byte_stack_core::hook::{Event, HookOutput, Host, render};
///
/// let answer = HookOutput::denial("not this file");
/// let text = render(Host::ClaudeCode, &Event::PreToolUse, &answer);
/// assert!(text.contains(r#""permissionDecision": "deny""#));
/// ```
#[must_use]
pub fn render(host: Host, event: &Event, output: &HookOutput) -> String {
    let reply = match host {
        Host::ClaudeCode => claude_reply(event, output),
        Host::Antigravity => Some(antigravity_reply(event, output)),
    };
    let text = match reply {
        Some(reply) => {
            let style = Style {
                layout: Layout::Spaced,
                sort_keys: false,
                unicode: false,
            };
            dumps(&reply, style)
        }
        None => output.plain_stdout.join("\n"),
    };
    if text.is_empty() { text } else { text + "\n" }
}

fn claude_reply(event: &Event, output: &HookOutput) -> Option<Value> {
    let mut reply = JsonObject::new();
    reply.insert("hookEventName".to_owned(), event.name().into());
    if !output.deny.is_empty() {
        reply.insert("permissionDecision".to_owned(), "deny".into());
        reply.insert(
            "permissionDecisionReason".to_owned(),
            output.deny.join("\n\n").into(),
        );
    }
    if let Some(input) = output
        .updated_input
        .as_ref()
        .filter(|_| output.deny.is_empty())
    {
        reply.insert("updatedInput".to_owned(), input.clone().into());
    }
    if let Some(result) = &output.updated_tool_output {
        reply.insert("updatedToolOutput".to_owned(), result.clone().into());
    }
    if reply.len() == 1 && output.additional_context.is_empty() {
        return None;
    }
    // Claude Code reads either plain text or one JSON object, so plain text joins the context here.
    let context: Vec<&str> = output
        .additional_context
        .iter()
        .chain(&output.plain_stdout)
        .map(String::as_str)
        .collect();
    if !context.is_empty() {
        reply.insert("additionalContext".to_owned(), context.join("\n\n").into());
    }
    Some(json!({"hookSpecificOutput": reply}))
}

fn antigravity_reply(event: &Event, output: &HookOutput) -> Value {
    let context: Vec<&str> = output
        .additional_context
        .iter()
        .chain(&output.plain_stdout)
        .map(String::as_str)
        .collect();
    let context = context.join("\n\n");
    if *event == Event::PreToolUse {
        return if !output.deny.is_empty() {
            json!({"decision": "deny", "reason": output.deny.join("\n\n")})
        } else if context.is_empty() {
            json!({"decision": "allow"})
        } else {
            json!({"decision": "allow", "reason": context})
        };
    }
    if context.is_empty() {
        json!({})
    } else {
        json!({"injectSteps": [{"systemMessage": {"systemMessage": context}}]})
    }
}
