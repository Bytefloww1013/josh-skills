//! Finds the simple commands that Bash would run, with their wrappers peeled off and their literal values filled in.
//!
//! Nothing here runs a command. A value that only the shell can compute stays unknown, and a part that this reader
//! does not understand clears [`ShellAnalysis::complete`].

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::iter::Peekable;
use std::ops::Range;
use std::path::{Path, PathBuf};
use std::slice::Iter;

use super::tokenize::{Heredoc, Op, Piece, Redirect, ShellError, Token, Word, is_name, tokenize};
use super::{NULL_TARGETS, sed};
use crate::fs_safe::resolve_lenient;

/// How deep `sh -c` scripts are read.
const MAX_SHELLS: usize = 3;
/// How deep groups, `if` and loops may nest.
const MAX_BLOCKS: usize = 64;

const SHELLS: [&str; 5] = ["sh", "bash", "zsh", "dash", "ksh"];

/// The variables whose value is known. `None` marks one that is set to a value this reader can't know.
pub type Vars = BTreeMap<String, Option<String>>;

/// Where a command starts.
#[derive(Clone, Debug, Default)]
pub struct ShellContext {
    /// The working folder, or `None` when it is unknown.
    pub cwd: Option<PathBuf>,
    /// The home folder, for `~` and `$HOME`.
    pub home: Option<PathBuf>,
}

/// What a command's word becomes.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ArgKind {
    /// The text is what the program gets.
    Literal,
    /// The shell puts the content of this file in: `$(cat <path>)` or `$(<path)`.
    File(String),
    /// Only the shell knows the value. The text is the source text without quotes.
    Computed,
}

/// One word of a command, after expansion.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Arg {
    /// The value, or the source text when the value is unknown.
    pub text: String,
    /// Whether the value is known.
    pub kind: ArgKind,
    /// Whether the shell can make several words of it, or none, because an expansion in it is not quoted.
    pub splits: bool,
}

impl Arg {
    /// Makes a word with a known value.
    pub fn literal(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            kind: ArgKind::Literal,
            splits: false,
        }
    }

    /// Returns the value when it is known.
    #[must_use]
    pub fn known(&self) -> Option<&str> {
        (self.kind == ArgKind::Literal).then_some(self.text.as_str())
    }

    /// Returns the text after a prefix, with the same certainty.
    pub(super) fn after(&self, len: usize) -> Self {
        Self {
            text: self.text[len..].to_owned(),
            kind: self.kind.clone(),
            splits: self.splits,
        }
    }
}

/// What a command reads.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub enum Input {
    /// The input of the whole command line.
    #[default]
    Inherited,
    /// This text, from a heredoc, a `<<<`, or an `echo`, `printf` or `cat` before the pipe.
    Text(String),
    /// A file or another command's output.
    Unknown,
}

/// A file that a command may write.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WriteTarget {
    /// The target as the command names it.
    pub text: String,
    /// The target from the root, or `None` when the command does not show it.
    pub path: Option<PathBuf>,
    /// What writes it: a redirection operator or a program's name.
    pub via: String,
    /// Whether this is a guess, such as a path in a script for an interpreter.
    pub uncertain: bool,
}

/// One program call.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SimpleCommand {
    /// The program and its arguments, without wrappers and assignments.
    pub argv: Vec<Arg>,
    /// The words before expansion, wrappers and assignments included.
    pub raw_argv: Vec<Word>,
    /// The variables that the command line sets for this call. `None` marks an unknown value.
    pub env: Vars,
    /// The folder the command runs in, or `None` when it is unknown.
    pub cwd: Option<PathBuf>,
    /// What the command reads.
    pub input: Input,
    /// The redirections, in order.
    pub redirects: Vec<Redirect>,
    /// The files that the command may write.
    pub writes: Vec<WriteTarget>,
    /// Where the command is in the outermost command line.
    pub span: Range<usize>,
}

impl SimpleCommand {
    /// Returns the program's name without its folder, when it is known.
    #[must_use]
    pub fn name(&self) -> Option<&str> {
        self.argv.first()?.known()?.rsplit('/').next()
    }

    /// Returns the arguments after the program.
    #[must_use]
    pub fn args(&self) -> &[Arg] {
        self.argv.get(1..).unwrap_or_default()
    }

    /// Returns the script file that a shell such as `bash` runs, and the script's own arguments.
    ///
    /// Returns `None` for another program, and for a shell that reads its script from `-c` or from its input. The
    /// commands of such a script are in [`ShellAnalysis::commands`].
    ///
    /// # Examples
    ///
    /// ```
    /// use byte_stack_core::shell::{ShellContext, parse_simple_commands};
    ///
    /// let analysis = parse_simple_commands("bash -e run.sh --fast", &ShellContext::default())?;
    /// let (script, args) = analysis.commands[0].script().expect("a script file");
    /// assert_eq!((script.text.as_str(), args.len()), ("run.sh", 1));
    /// # Ok::<(), byte_stack_core::shell::ShellError>(())
    /// ```
    #[must_use]
    pub fn script(&self) -> Option<(&Arg, &[Arg])> {
        if !SHELLS.contains(&self.name()?) {
            return None;
        }
        let call = ShellCall::read(self.args());
        if call.has_script || call.reads_input {
            return None;
        }
        call.words.split_first()
    }
}

/// Why a part of a command is not read.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ShellIssue {
    /// The program's name is computed.
    ComputedProgram,
    /// The script of a `sh -c` or an `eval` is computed.
    ComputedScript,
    /// Scripts, groups or substitutions nest too deep.
    TooDeep,
    /// A block has another form than Bash's grammar.
    Syntax,
    /// A wrapper, such as `env -S` or `xargs`, adds words that this reader can't see.
    Wrapper,
    /// A command stands inside an expansion such as `${NAME:-$(...)}`.
    HiddenCommand,
}

impl fmt::Display for ShellIssue {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::ComputedProgram => "a program's name is computed",
            Self::ComputedScript => "a script for a shell is computed",
            Self::TooDeep => "the command nests too deep",
            Self::Syntax => "a part of the command has an unknown form",
            Self::Wrapper => "a wrapper adds words that are not in the command",
            Self::HiddenCommand => "a command stands inside another expansion",
        })
    }
}

/// The simple commands of a command line.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ShellAnalysis {
    /// Every command that can run, in the order of the text. Both branches of an `if` are there.
    pub commands: Vec<SimpleCommand>,
    /// Whether the list holds every command.
    pub complete: bool,
    /// What the reader did not understand, each once.
    pub warnings: Vec<ShellIssue>,
    /// The stages of each pipeline with a `|` or `|&`, as ranges of `commands`. An inner pipeline comes before the one
    /// around it.
    pub pipes: Vec<Vec<Range<usize>>>,
    /// Whether a loop or a `&` can run a later command before an earlier one, or run one again.
    pub reorders: bool,
    /// The bodies of functions and process substitutions, as ranges of `commands`. They can run after what follows them.
    pub late: Vec<Range<usize>>,
}

impl ShellAnalysis {
    /// Reports whether the command at `later` can run before the one at `earlier` ends. Both count in `commands`.
    ///
    /// # Examples
    ///
    /// ```
    /// use byte_stack_core::shell::{ShellContext, parse_simple_commands};
    ///
    /// let read = |cmd| parse_simple_commands(cmd, &ShellContext::default());
    /// assert!(read("make |& tee log")?.may_overlap(0, 1));
    /// assert!(!read("make && rm log")?.may_overlap(0, 1));
    /// # Ok::<(), byte_stack_core::shell::ShellError>(())
    /// ```
    #[must_use]
    pub fn may_overlap(&self, earlier: usize, later: usize) -> bool {
        // Bash starts every stage of a pipeline at the same time.
        let is_beside = |stages: &Vec<Range<usize>>| {
            let stage = |at: usize| stages.iter().position(|stage| stage.contains(&at));
            matches!((stage(earlier), stage(later)), (Some(a), Some(b)) if a != b)
        };
        self.reorders
            || self
                .late
                .iter()
                .any(|body| body.contains(&earlier) && later >= body.end)
            || self.pipes.iter().any(is_beside)
    }
}

/// Reads a command line.
///
/// # Errors
///
/// Returns a [`ShellError`] when the text can't be split, for example at an open quote. Bash rejects most such
/// commands too, but a caller that guards a command should treat the error as an unread command.
pub fn parse_simple_commands(
    cmd: &str,
    context: &ShellContext,
) -> Result<ShellAnalysis, ShellError> {
    let mut reader = Reader {
        home: context
            .home
            .as_ref()
            .and_then(|home| home.to_str().map(str::to_owned)),
        out: ShellAnalysis {
            complete: true,
            ..ShellAnalysis::default()
        },
        shells: 0,
        blocks: 0,
        functions: BTreeMap::new(),
        rehearses: false,
    };
    let mut scope = Scope {
        cwd: context.cwd.clone(),
        ..Scope::default()
    };
    if let Some(home) = &reader.home {
        scope.vars.insert("HOME".to_owned(), Some(home.clone()));
        scope.exported.insert("HOME".to_owned());
    }
    reader.script(&tokenize(cmd)?, &mut scope, &Input::Inherited);
    Ok(reader.out)
}

/// Returns each file that the commands may write, once, when its path is known.
#[must_use]
pub fn mutated_paths(analysis: &ShellAnalysis) -> Vec<PathBuf> {
    let mut paths = Vec::new();
    for path in analysis
        .commands
        .iter()
        .flat_map(|command| &command.writes)
        .filter_map(|write| write.path.as_ref())
    {
        if !paths.contains(path) {
            paths.push(path.clone());
        }
    }
    paths
}

/// Returns the text of a word when every variable in it has a known value.
///
/// An unquoted value that the shell would split or glob counts as unknown.
#[must_use]
pub fn expand_literal(word: &Word, vars: &Vars) -> Option<String> {
    if word.has_glob() {
        return None;
    }
    let mut out = String::new();
    for piece in &word.pieces {
        match piece {
            Piece::Text { text, .. } => out.push_str(text),
            Piece::Var { name, quoted } => {
                let value = vars.get(name)?.as_ref()?;
                if !quoted && value.contains([' ', '\t', '\n', '*', '?', '[']) {
                    return None;
                }
                out.push_str(value);
            }
            Piece::Command {
                tokens,
                process: false,
                ..
            } => out.push_str(heredoc_text(tokens)?.trim_end_matches('\n')),
            Piece::Command { .. } | Piece::Computed { .. } => return None,
        }
    }
    Some(out)
}

/// Returns the text of a `cat <<EOF` with nothing else around it.
fn heredoc_text(tokens: &[Token]) -> Option<String> {
    let mut tokens = tokens.iter().filter(|token| **token != Token::Op(Op::Semi));
    match (tokens.next(), tokens.next(), tokens.next()) {
        (Some(Token::Word(cat)), Some(Token::Heredoc(heredoc)), None)
            if cat.bare() == Some("cat") =>
        {
            heredoc.text()
        }
        _ => None,
    }
}

/// Returns the path word of a `$(cat <path>)` or `$(<path)`.
fn cat_path(tokens: &[Token]) -> Option<&Word> {
    match tokens {
        [Token::Word(cat), Token::Word(path)] if cat.bare() == Some("cat") => Some(path),
        [Token::Redirect(redirect)] if redirect.op == "<" && redirect.fd.is_none() => {
            Some(&redirect.target)
        }
        _ => None,
    }
}

/// The state of a shell. A subshell gets a copy.
#[derive(Clone, Debug, Default)]
struct Scope {
    vars: Vars,
    exported: BTreeSet<String>,
    cwd: Option<PathBuf>,
    changes: Changes,
}

/// What a part of a script may have changed.
#[derive(Clone, Debug, Default)]
struct Changes {
    vars: BTreeSet<String>,
    cwd: bool,
}

impl Scope {
    fn set(&mut self, name: &str, value: Option<String>) {
        self.changes.vars.insert(name.to_owned());
        self.vars.insert(name.to_owned(), value);
    }

    fn move_to(&mut self, cwd: Option<PathBuf>) {
        self.changes.cwd = true;
        self.cwd = cwd;
    }

    /// Makes everything unknown that these changes may have set.
    fn forget(&mut self, changes: &Changes) {
        for name in &changes.vars {
            self.set(name, None);
        }
        if changes.cwd {
            self.move_to(None);
        }
    }

    /// Makes every variable and the folder unknown.
    fn forget_all(&mut self) {
        let vars = self.vars.keys().cloned().collect();
        self.forget(&Changes { vars, cwd: true });
    }

    /// Keeps only what holds in both states.
    fn merge(&mut self, other: &Self) {
        if self.cwd != other.cwd {
            self.cwd = None;
        }
        for (name, value) in &mut self.vars {
            if other.vars.get(name) != Some(value) {
                *value = None;
            }
        }
        for name in other.vars.keys() {
            self.vars.entry(name.clone()).or_insert(None);
        }
        self.exported.extend(other.exported.iter().cloned());
        self.changes.vars.extend(other.changes.vars.iter().cloned());
        self.changes.cwd |= other.changes.cwd;
    }

    /// Returns what a program started from here sees.
    fn child(&self, env: &Vars) -> Self {
        let mut vars: Vars = self
            .exported
            .iter()
            .filter_map(|name| Some((name.clone(), self.vars.get(name)?.clone())))
            .collect();
        vars.extend(env.clone());
        Self {
            exported: vars.keys().cloned().collect(),
            vars,
            cwd: self.cwd.clone(),
            changes: Changes::default(),
        }
    }
}

type Tokens<'a> = Peekable<Iter<'a, Token>>;

struct Reader {
    home: Option<String>,
    out: ShellAnalysis,
    shells: usize,
    blocks: usize,
    /// What each function changes when it is called.
    functions: BTreeMap<String, Changes>,
    /// Whether a loop is read only to learn what it changes.
    rehearses: bool,
}

/// The words and redirections of one command, before anything is expanded.
#[derive(Default)]
struct Parts {
    words: Vec<Word>,
    redirects: Vec<Redirect>,
    input: Option<Input>,
}

impl Parts {
    /// Returns where the words are in the command line.
    fn span(&self) -> Range<usize> {
        self.words.first().map_or(0, |word| word.span.start)
            ..self.words.last().map_or(0, |word| word.span.end)
    }
}

/// Why a list of commands ended.
#[derive(Debug, PartialEq, Eq)]
enum End {
    /// No token is left.
    Done,
    /// This reserved word was taken.
    Word(String),
    /// A `)` was taken.
    Close,
    /// A `;;` was taken.
    Case,
}

impl Reader {
    fn warn(&mut self, issue: ShellIssue) {
        self.out.complete = false;
        if !self.out.warnings.contains(&issue) {
            self.out.warnings.push(issue);
        }
    }

    fn script(&mut self, tokens: &[Token], scope: &mut Scope, input: &Input) {
        let mut tokens = tokens.iter().peekable();
        while self.list(&mut tokens, scope, input, &[]) != End::Done {
            // A stray `)` or `;;`. Read on, so that a command after it is not missed.
            self.warn(ShellIssue::Syntax);
        }
    }

    /// Reads commands up to one of the reserved words, a `)`, a `;;` or the end.
    fn list(
        &mut self,
        tokens: &mut Tokens<'_>,
        scope: &mut Scope,
        input: &Input,
        ends: &[&str],
    ) -> End {
        if self.blocks >= MAX_BLOCKS {
            self.warn(ShellIssue::TooDeep);
            tokens.by_ref().for_each(drop);
            return End::Done;
        }
        self.blocks += 1;
        let end = loop {
            match tokens.peek() {
                None => break End::Done,
                Some(Token::Op(Op::Close)) => {
                    tokens.next();
                    break End::Close;
                }
                Some(Token::Op(Op::CaseEnd)) => {
                    tokens.next();
                    break End::Case;
                }
                Some(Token::Op(op)) if *op != Op::Open => {
                    tokens.next();
                }
                Some(Token::Word(word)) if word.bare().is_some_and(|text| ends.contains(&text)) => {
                    let text = word.text();
                    tokens.next();
                    break End::Word(text);
                }
                Some(_) => self.and_or(tokens, scope, input),
            }
        };
        self.blocks -= 1;
        end
    }

    /// Reads pipelines joined by `&&` and `||`.
    fn and_or(&mut self, tokens: &mut Tokens<'_>, scope: &mut Scope, input: &Input) {
        let mut before = scope.clone();
        self.pipeline(tokens, scope, input);
        // The first pipeline always runs. The shell can stop after each later one.
        let mut stopped: Option<Scope> = None;
        while let Some(op) = tokens.next_if(|token| matches!(token, Token::Op(Op::And | Op::Or))) {
            skip_newlines(tokens);
            let kept = scope.clone();
            if *op == Token::Op(Op::Or) {
                // This one runs when one before it failed, and a failed `cd` changes nothing.
                scope.merge(&before);
                if let Some(stopped) = &stopped {
                    scope.merge(stopped);
                }
            }
            before.merge(scope);
            let may_exit = matches!(tokens.peek(), Some(Token::Word(word)) if matches!(word.bare(), Some("exit" | "return" | "{")));
            self.pipeline(tokens, scope, input);
            let exits = may_exit
                && self
                    .out
                    .commands
                    .last()
                    .is_some_and(|last| matches!(last.name(), Some("exit" | "return")));
            if exits && *op == Token::Op(Op::Or) {
                // After `cd x || exit`, the script goes on only in the new folder.
                *scope = kept;
                continue;
            }
            match &mut stopped {
                Some(stopped) => stopped.merge(&kept),
                None => stopped = Some(kept),
            }
        }
        if let Some(stopped) = &stopped {
            scope.merge(stopped);
        }
    }

    fn pipeline(&mut self, tokens: &mut Tokens<'_>, scope: &mut Scope, input: &Input) {
        while tokens
            .next_if(|token| matches!(token, Token::Word(word) if word.bare() == Some("!")))
            .is_some()
        {}
        let before = scope.clone();
        let mut input = input.clone();
        let mut own = scope.clone();
        let mut stages = Vec::new();
        loop {
            let first = self.out.commands.len();
            let has_command = self.command(tokens, &mut own, &input);
            stages.push(first..self.out.commands.len());
            let pipe = tokens.next_if(|token| matches!(token, Token::Op(Op::Pipe | Op::PipeAll)));
            if pipe.is_none() {
                break;
            }
            if !has_command {
                self.warn(ShellIssue::Syntax);
            }
            input = match &self.out.commands[first..] {
                [only] if pipe == Some(&Token::Op(Op::Pipe)) => printed_text(only),
                _ => Input::Unknown,
            };
            own = before.clone();
            skip_newlines(tokens);
        }
        // Each part of a pipeline runs in its own subshell.
        if stages.len() == 1 {
            *scope = own;
        } else {
            self.out.pipes.push(stages);
        }
        if tokens.peek() == Some(&&Token::Op(Op::Background)) {
            self.out.reorders = true;
            *scope = before;
        }
    }

    /// Reads one command or block. Returns false when there is none.
    fn command(&mut self, tokens: &mut Tokens<'_>, scope: &mut Scope, input: &Input) -> bool {
        if tokens
            .next_if(|token| **token == Token::Op(Op::Open))
            .is_some()
        {
            let mut inner = scope.clone();
            let end = self.block(tokens, &mut inner, input, &[]);
            self.expect(&end, &End::Close);
            return true;
        }
        let word = match tokens.peek() {
            Some(Token::Word(word)) => word.bare().unwrap_or_default().to_owned(),
            Some(Token::Redirect(_) | Token::Heredoc(_)) => String::new(),
            Some(Token::Op(_)) | None => return false,
        };
        match word.as_str() {
            "{" => {
                tokens.next();
                let end = self.block(tokens, scope, input, &["}"]);
                self.expect(&end, &End::Word("}".to_owned()));
            }
            "if" => {
                tokens.next();
                let first = self.out.commands.len();
                self.if_block(tokens, scope, input);
                self.block_redirects(first, tokens, scope);
            }
            "while" | "until" => {
                tokens.next();
                self.repeat(tokens, scope, input, true);
            }
            "for" | "select" => {
                tokens.next();
                self.for_head(tokens, scope);
                self.repeat(tokens, scope, input, false);
            }
            "[[" => {
                let first = self.out.commands.len();
                // `&&`, `||`, `(` and `<` inside a test are no shell operators.
                for token in tokens.by_ref() {
                    if let Token::Word(word) = token {
                        self.hidden(word, scope);
                        if word.bare() == Some("]]") {
                            break;
                        }
                    }
                }
                self.block_redirects(first, tokens, scope);
            }
            "case" => {
                tokens.next();
                let first = self.out.commands.len();
                self.case_block(tokens, scope, input);
                self.block_redirects(first, tokens, scope);
            }
            "function" => {
                tokens.next();
                let name = match tokens.next() {
                    Some(Token::Word(name)) => name.text(),
                    _ => String::new(),
                };
                self.function(name, tokens, scope, input);
            }
            _ => return self.simple(tokens, scope, input),
        }
        true
    }

    fn expect(&mut self, end: &End, wanted: &End) {
        if end != wanted {
            self.warn(ShellIssue::Syntax);
        }
    }

    /// Reads a block and the redirections after it, which hold for each command in it. The caller reads the ones after
    /// `fi`, because they hold for every branch.
    fn block(
        &mut self,
        tokens: &mut Tokens<'_>,
        scope: &mut Scope,
        input: &Input,
        ends: &[&str],
    ) -> End {
        let first = self.out.commands.len();
        let end = self.list(tokens, scope, input, ends);
        if matches!(end, End::Close | End::Word(_))
            && !matches!(&end, End::Word(word) if matches!(word.as_str(), "then" | "do" | "else" | "elif" | "fi"))
        {
            self.block_redirects(first, tokens, scope);
        }
        end
    }

    /// Reads the redirections after a block. They hold for each command from `first` on.
    fn block_redirects(&mut self, first: usize, tokens: &mut Tokens<'_>, scope: &Scope) {
        let mut parts = Parts::default();
        while let Some(token) =
            tokens.next_if(|token| matches!(token, Token::Redirect(_) | Token::Heredoc(_)))
        {
            self.part(token, &mut parts, scope);
        }
        if self.out.commands.len() == first {
            // The shell opens the files of an empty block too.
            let input = parts.input.take().unwrap_or(Input::Inherited);
            return self.only_redirects(parts, scope, &input);
        }
        let writes: Vec<WriteTarget> = self.redirect_writes(&parts.redirects, scope);
        for command in &mut self.out.commands[first..] {
            if let (Input::Inherited, Some(input)) = (&command.input, &parts.input) {
                command.input = input.clone();
            }
            command.redirects.extend(parts.redirects.iter().cloned());
            command.writes.extend(writes.iter().cloned());
        }
    }

    fn if_block(&mut self, tokens: &mut Tokens<'_>, scope: &mut Scope, input: &Input) {
        let mut outcomes = Vec::new();
        let mut has_else = false;
        let mut end = self.block(tokens, scope, input, &["then"]);
        loop {
            match end {
                End::Word(word) if word == "then" => {
                    let mut branch = scope.clone();
                    end = self.block(tokens, &mut branch, input, &["elif", "else", "fi"]);
                    outcomes.push(branch);
                }
                End::Word(word) if word == "elif" => {
                    end = self.block(tokens, scope, input, &["then"]);
                }
                End::Word(word) if word == "else" => {
                    has_else = true;
                    end = self.block(tokens, scope, input, &["fi"]);
                }
                End::Word(_) => break,
                End::Done | End::Close | End::Case => {
                    self.warn(ShellIssue::Syntax);
                    break;
                }
            }
        }
        let mut states = outcomes.iter();
        if has_else && let Some(first) = states.next() {
            // The `else` state is in `scope`, and one branch always runs.
            scope.merge(first);
        }
        for state in states {
            scope.merge(state);
        }
    }

    /// Reads the condition and the body of a loop.
    fn repeat(
        &mut self,
        tokens: &mut Tokens<'_>,
        scope: &mut Scope,
        input: &Input,
        condition: bool,
    ) {
        self.out.reorders = true;
        if self.rehearses {
            // The loop around this one only asks what can change.
            return self.round(tokens, scope, input, condition);
        }
        // A later round starts with what an earlier one set. So the first reading only shows what the loop changes,
        // and the second one keeps the commands.
        let kept = (
            self.out.commands.len(),
            self.out.complete,
            self.out.warnings.clone(),
            self.out.pipes.len(),
            self.out.late.len(),
        );
        let mut trial = Scope {
            changes: Changes::default(),
            ..scope.clone()
        };
        self.rehearses = true;
        self.round(&mut tokens.clone(), &mut trial, input, condition);
        self.rehearses = false;
        self.out.commands.truncate(kept.0);
        self.out.complete = kept.1;
        self.out.warnings = kept.2;
        self.out.pipes.truncate(kept.3);
        self.out.late.truncate(kept.4);
        scope.forget(&trial.changes);
        let before = scope.clone();
        self.round(tokens, scope, input, condition);
        scope.merge(&before);
    }

    fn round(
        &mut self,
        tokens: &mut Tokens<'_>,
        scope: &mut Scope,
        input: &Input,
        condition: bool,
    ) {
        if condition {
            let end = self.block(tokens, scope, input, &["do"]);
            self.expect(&end, &End::Word("do".to_owned()));
        } else {
            skip_newlines(tokens);
            if tokens
                .next_if(|token| matches!(token, Token::Word(word) if word.bare() == Some("do")))
                .is_none()
            {
                self.warn(ShellIssue::Syntax);
            }
        }
        let end = self.block(tokens, scope, input, &["done"]);
        self.expect(&end, &End::Word("done".to_owned()));
    }

    /// Reads `NAME in WORDS`, or the arithmetic of a C-style loop.
    fn for_head(&mut self, tokens: &mut Tokens<'_>, scope: &mut Scope) {
        let name = match tokens.next() {
            Some(Token::Word(word)) => word.text(),
            _ => return self.warn(ShellIssue::Syntax),
        };
        skip_newlines(tokens);
        let mut values = Vec::new();
        if tokens
            .next_if(|token| matches!(token, Token::Word(word) if word.bare() == Some("in")))
            .is_some()
        {
            while let Some(Token::Word(word)) =
                tokens.next_if(|token| matches!(token, Token::Word(_)))
            {
                self.hidden(word, scope);
                values.push(expand_literal(word, &scope.vars));
            }
        }
        if is_name(&name) {
            let only = match values.as_slice() {
                [only] => only.clone(),
                _ => None,
            };
            scope.set(&name, only);
        }
    }

    fn case_block(&mut self, tokens: &mut Tokens<'_>, scope: &mut Scope, input: &Input) {
        if let Some(Token::Word(word)) = tokens.next() {
            self.hidden(word, scope);
        }
        skip_newlines(tokens);
        if tokens
            .next_if(|token| matches!(token, Token::Word(word) if word.bare() == Some("in")))
            .is_none()
        {
            return self.warn(ShellIssue::Syntax);
        }
        let before = scope.clone();
        loop {
            skip_newlines(tokens);
            if tokens
                .next_if(|token| matches!(token, Token::Word(word) if word.bare() == Some("esac")))
                .is_some()
            {
                return;
            }
            // The pattern runs up to its `)`.
            loop {
                match tokens.next() {
                    Some(Token::Op(Op::Close)) => break,
                    Some(Token::Word(_) | Token::Op(Op::Pipe | Op::Open)) => {}
                    _ => return self.warn(ShellIssue::Syntax),
                }
            }
            let mut branch = before.clone();
            let end = self.list(tokens, &mut branch, input, &["esac"]);
            scope.merge(&branch);
            match end {
                End::Case => {}
                End::Word(_) => return,
                End::Done | End::Close => return self.warn(ShellIssue::Syntax),
            }
        }
    }

    /// Reads a function's body as if the function ran where it is defined.
    fn function(&mut self, name: String, tokens: &mut Tokens<'_>, scope: &Scope, input: &Input) {
        while tokens
            .next_if(|token| matches!(token, Token::Op(Op::Open | Op::Close | Op::Semi)))
            .is_some()
        {}
        // Its arguments are unknown here, and so is the state in which it is called.
        let mut state = scope.clone();
        state.forget_all();
        state.changes = Changes::default();
        let first = self.out.commands.len();
        self.command(tokens, &mut state, input);
        self.out.late.push(first..self.out.commands.len());
        self.functions.insert(name, state.changes);
    }

    /// Adds a redirection or a heredoc to a command's parts.
    fn part(&mut self, token: &Token, parts: &mut Parts, scope: &Scope) {
        match token {
            Token::Word(word) => {
                self.hidden(word, scope);
                parts.words.push(word.clone());
            }
            Token::Heredoc(heredoc) => {
                parts.input = Some(self.heredoc(heredoc, scope));
            }
            Token::Redirect(redirect) => {
                self.hidden(&redirect.target, scope);
                if redirect.op == "<<<" {
                    parts.input = Some(
                        expand_literal(&redirect.target, &scope.vars)
                            .map_or(Input::Unknown, Input::Text),
                    );
                } else if redirect.op.starts_with('<') && redirect.fd.is_none_or(|fd| fd == 0) {
                    parts.input = Some(Input::Unknown);
                }
                parts.redirects.push(redirect.clone());
            }
            Token::Op(_) => {}
        }
    }

    fn heredoc(&mut self, heredoc: &Heredoc, scope: &Scope) -> Input {
        if let Some(text) = heredoc.text() {
            return Input::Text(text);
        }
        // The shell runs a substitution in the body, so its commands count too.
        let quoted = format!("\"{}\"", heredoc.body.replace('"', "\\\""));
        if let Ok([Token::Word(word)]) = tokenize(&quoted).as_deref() {
            self.hidden(word, scope);
            expand_literal(word, &scope.vars).map_or(Input::Unknown, Input::Text)
        } else {
            self.warn(ShellIssue::HiddenCommand);
            Input::Unknown
        }
    }

    /// Reads the commands in a word's substitutions.
    fn hidden(&mut self, word: &Word, scope: &Scope) {
        for piece in &word.pieces {
            match piece {
                Piece::Command {
                    tokens, process, ..
                } => {
                    let first = self.out.commands.len();
                    self.script(tokens, &mut scope.clone(), &Input::Inherited);
                    if *process {
                        self.out.late.push(first..self.out.commands.len());
                    }
                }
                Piece::Computed { raw } if holds_command(raw) => {
                    self.warn(ShellIssue::HiddenCommand);
                }
                Piece::Computed { .. } | Piece::Text { .. } | Piece::Var { .. } => {}
            }
        }
    }

    fn simple(&mut self, tokens: &mut Tokens<'_>, scope: &mut Scope, input: &Input) -> bool {
        let mut parts = Parts::default();
        while let Some(token) = tokens.next_if(|token| !matches!(token, Token::Op(_))) {
            self.part(token, &mut parts, scope);
        }
        if parts.words.len() == 1
            && parts.redirects.is_empty()
            && tokens
                .next_if(|token| **token == Token::Op(Op::Open))
                .is_some()
        {
            self.function(parts.words[0].text(), tokens, scope, input);
            return true;
        }
        let input = parts.input.take().unwrap_or_else(|| input.clone());
        self.run(parts, scope, &input);
        true
    }

    fn arg(&self, word: &Word, vars: &Vars) -> Option<Arg> {
        if let [
            Piece::Command {
                tokens,
                process: false,
                ..
            },
        ] = bare_pieces(word).as_slice()
            && let Some(path) = cat_path(tokens)
            && let Some(path) = self.expand(path, vars)
        {
            return Some(Arg {
                text: word.text(),
                kind: ArgKind::File(path),
                splits: may_split(word),
            });
        }
        match self.expand(word, vars) {
            // An unquoted empty value leaves no word at all.
            Some(text) if text.is_empty() && !word.pieces.iter().any(is_quoted) => None,
            Some(text) => Some(Arg::literal(text)),
            None => Some(Arg {
                text: word.text(),
                kind: ArgKind::Computed,
                splits: may_split(word),
            }),
        }
    }

    fn expand(&self, word: &Word, vars: &Vars) -> Option<String> {
        let text = expand_literal(word, vars)?;
        if !word.has_tilde() {
            return Some(text);
        }
        // `~name` is another user's home.
        let rest = text.strip_prefix('~')?;
        (rest.is_empty() || rest.starts_with('/'))
            .then(|| Some(format!("{}{rest}", self.home.as_ref()?)))
            .flatten()
    }

    /// Records the files that redirections without a program write.
    fn only_redirects(&mut self, parts: Parts, scope: &Scope, input: &Input) {
        let writes = self.redirect_writes(&parts.redirects, scope);
        if !writes.is_empty() {
            self.out.commands.push(SimpleCommand {
                argv: Vec::new(),
                span: parts.span(),
                raw_argv: parts.words,
                env: Vars::new(),
                cwd: scope.cwd.clone(),
                input: input.clone(),
                redirects: parts.redirects,
                writes,
            });
        }
    }

    /// Peels one command and records it.
    fn run(&mut self, parts: Parts, scope: &mut Scope, input: &Input) {
        if let Some(raw) = arithmetic(&parts.words) {
            // `((n += 1))` runs no command, but it can set any variable that it names.
            for name in raw.split(|c: char| !(c.is_ascii_alphanumeric() || c == '_')) {
                if is_name(name) {
                    scope.set(name, None);
                }
            }
            return self.only_redirects(parts, scope, input);
        }
        let span = parts.span();
        let mut env = Vars::new();
        let mut words = parts.words.iter().peekable();
        while let Some((name, value)) = words.peek().and_then(|word| assignment(word)) {
            let value = self.expand(&value, &scope.vars);
            env.insert(name, value);
            words.next();
        }
        let argv: Vec<Arg> = words
            .filter_map(|word| self.arg(word, &scope.vars))
            .collect();
        if argv.is_empty() {
            self.only_redirects(parts, scope, input);
            // Without a program, the assignments stay in the shell.
            for (name, value) in env {
                scope.set(&name, value);
            }
            return;
        }
        let mut writes = self.redirect_writes(&parts.redirects, scope);
        let mut call = Peeled {
            argv,
            env,
            cwd: scope.cwd.clone(),
            issue: None,
        };
        call.peel();
        if let Some(issue) = call.issue {
            self.warn(issue);
        }
        let mut command = SimpleCommand {
            argv: call.argv,
            raw_argv: parts.words,
            env: call.env,
            cwd: call.cwd,
            input: input.clone(),
            redirects: parts.redirects,
            writes: Vec::new(),
            span,
        };
        writes.extend(program_writes(&command));
        command.writes = writes;
        if command
            .argv
            .first()
            .is_some_and(|program| program.known().is_none())
        {
            self.warn(ShellIssue::ComputedProgram);
        }
        self.out.commands.push(command.clone());
        self.effects(&command, scope);
    }

    /// Follows a builtin that changes the shell, and reads the script of an inner shell.
    fn effects(&mut self, command: &SimpleCommand, scope: &mut Scope) {
        let args = command.args();
        match command.name().unwrap_or_default() {
            "cd" => {
                let mut targets = args
                    .iter()
                    .filter(|arg| !matches!(arg.known(), Some("--" | "-P" | "-L" | "-e")));
                let cwd = match (targets.next(), targets.next()) {
                    (None, _) => self.home.as_ref().map(PathBuf::from),
                    (Some(target), None) => target
                        .known()
                        .filter(|text| !text.starts_with('-'))
                        .and_then(|text| join(scope.cwd.as_deref(), text)),
                    _ => None,
                };
                scope.move_to(cwd);
            }
            "pushd" | "popd" => scope.move_to(None),
            "export" | "declare" | "typeset" | "local" | "readonly" => {
                let exports = command.name() == Some("export")
                    || args
                        .iter()
                        .any(|arg| arg.text.starts_with('-') && arg.text.contains('x'));
                for arg in args {
                    let (name, value) = arg
                        .text
                        .split_once('=')
                        .map_or((arg.text.as_str(), None), |(name, value)| {
                            (name, Some(value))
                        });
                    if !is_name(name) {
                        continue;
                    }
                    if let Some(value) = value {
                        let value = arg.known().map(|_| value.to_owned());
                        scope.set(name, value);
                    }
                    if exports {
                        scope.exported.insert(name.to_owned());
                    }
                }
            }
            "unset" | "read" | "mapfile" | "readarray" | "getopts" | "printf" | "let" => {
                let sets = command.name() != Some("printf")
                    || args.first().is_some_and(|arg| arg.text.starts_with("-v"));
                if sets {
                    for arg in args {
                        let name = arg.text.trim_start_matches("-v");
                        let len = name
                            .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
                            .unwrap_or(name.len());
                        if is_name(&name[..len]) {
                            scope.set(&name[..len], None);
                        }
                    }
                }
            }
            "source" | "." => {
                // The file can change anything.
                scope.forget_all();
            }
            "eval" => {
                let args = match args {
                    [first, rest @ ..] if first.known() == Some("--") => rest,
                    _ => args,
                };
                let words: Option<Vec<&str>> = args.iter().map(Arg::known).collect();
                match words {
                    Some(words) => self.nested(&words.join(" "), scope, &command.input),
                    None => self.warn(ShellIssue::ComputedScript),
                }
            }
            name if SHELLS.contains(&name) => self.shell(command, scope),
            name => {
                if let Some(changes) = self.functions.get(name) {
                    scope.forget(changes);
                }
            }
        }
    }

    /// Reads the script that a shell gets after `-c` or on its input.
    fn shell(&mut self, command: &SimpleCommand, scope: &Scope) {
        let call = ShellCall::read(command.args());
        if call.unsure {
            self.warn(ShellIssue::ComputedScript);
        }
        let mut inner = scope.child(&command.env);
        inner.cwd.clone_from(&command.cwd);
        if call.has_script {
            match call.words.first() {
                Some(script) => match script.known() {
                    Some(text) => self.nested(text, &mut inner, &command.input),
                    None => self.warn(ShellIssue::ComputedScript),
                },
                None => self.warn(ShellIssue::Syntax),
            }
        } else if call.reads_input || call.words.is_empty() {
            match &command.input {
                Input::Text(text) => self.nested(&text.clone(), &mut inner, &Input::Unknown),
                Input::Unknown => self.warn(ShellIssue::ComputedScript),
                Input::Inherited => {}
            }
        }
    }

    fn nested(&mut self, script: &str, scope: &mut Scope, input: &Input) {
        if self.shells >= MAX_SHELLS {
            return self.warn(ShellIssue::TooDeep);
        }
        self.shells += 1;
        match tokenize(script) {
            Ok(tokens) => self.script(&tokens, scope, input),
            Err(ShellError::TooDeep) => self.warn(ShellIssue::TooDeep),
            Err(ShellError::Unbalanced | ShellError::NoTarget) => self.warn(ShellIssue::Syntax),
        }
        self.shells -= 1;
    }

    fn redirect_writes(&self, redirects: &[Redirect], scope: &Scope) -> Vec<WriteTarget> {
        redirects
            .iter()
            .filter(|redirect| redirect.writes())
            .map(
                |redirect| match self.expand(&redirect.target, &scope.vars) {
                    Some(text) => write_target(&text, redirect.op, scope.cwd.as_deref()),
                    None => WriteTarget {
                        text: redirect.target.text(),
                        path: None,
                        via: redirect.op.to_owned(),
                        uncertain: false,
                    },
                },
            )
            .filter(|write| !NULL_TARGETS.contains(&write.text.as_str()))
            .collect()
    }
}

/// Reports an expansion, such as `${NAME:-$(...)}`, that has a command inside it.
fn holds_command(raw: &str) -> bool {
    // In arithmetic, `<(` is a comparison with a group.
    let process = raw.starts_with("${") && (raw.contains("<(") || raw.contains(">("));
    process || raw.get(1..).is_some_and(|rest| rest.contains("$(")) || raw.contains('`')
}

/// Returns the parts of a word without the empty texts that its quotes leave.
fn bare_pieces(word: &Word) -> Vec<&Piece> {
    let is_empty = |piece: &&Piece| matches!(piece, Piece::Text { text, .. } if text.is_empty());
    word.pieces
        .iter()
        .filter(|piece| !is_empty(piece))
        .collect()
}

/// Returns the text of a `((...))` that stands alone.
fn arithmetic(words: &[Word]) -> Option<&str> {
    match words {
        [word] => match word.pieces.as_slice() {
            [Piece::Computed { raw }] => raw.strip_prefix("(("),
            _ => None,
        },
        _ => None,
    }
}

fn skip_newlines(tokens: &mut Tokens<'_>) {
    while tokens
        .next_if(|token| **token == Token::Op(Op::Semi))
        .is_some()
    {}
}

const fn is_quoted(piece: &Piece) -> bool {
    match piece {
        Piece::Text { quoted, .. } | Piece::Var { quoted, .. } | Piece::Command { quoted, .. } => {
            *quoted
        }
        Piece::Computed { .. } => false,
    }
}

/// Reports a word that can become several words. The quotes around a [`Piece::Computed`] are unknown, so it counts too.
fn may_split(word: &Word) -> bool {
    let is_open = |piece: &Piece| !matches!(piece, Piece::Text { .. }) && !is_quoted(piece);
    word.has_glob() || word.pieces.iter().any(is_open)
}

/// Splits `NAME=value`. The name and the `=` must be unquoted.
fn assignment(word: &Word) -> Option<(String, Word)> {
    let Some(Piece::Text {
        text,
        quoted: false,
    }) = word.pieces.first()
    else {
        return None;
    };
    let (name, value) = text.split_once('=')?;
    // `NAME+=value` adds to the old value.
    let (name, adds) = name
        .strip_suffix('+')
        .map_or((name, false), |name| (name, true));
    if !is_name(name) {
        return None;
    }
    // The shell does not glob or split an assigned value.
    let mut pieces = vec![Piece::Text {
        text: value.to_owned(),
        quoted: !value.starts_with('~'),
    }];
    if adds {
        pieces = vec![Piece::Computed { raw: String::new() }];
    }
    pieces.extend(word.pieces[1..].iter().cloned().map(|mut piece| {
        if let Piece::Text { quoted, .. } | Piece::Var { quoted, .. } = &mut piece {
            *quoted = true;
        }
        piece
    }));
    Some((
        name.to_owned(),
        Word {
            pieces,
            span: word.span.clone(),
        },
    ))
}

fn join(cwd: Option<&Path>, text: &str) -> Option<PathBuf> {
    let path = Path::new(text);
    if path.is_absolute() {
        Some(resolve_lenient(path))
    } else {
        Some(resolve_lenient(&cwd?.join(path)))
    }
}

fn write_target(text: &str, via: &str, cwd: Option<&Path>) -> WriteTarget {
    WriteTarget {
        text: text.to_owned(),
        path: join(cwd, text),
        via: via.to_owned(),
        uncertain: false,
    }
}

/// Returns what a program before a pipe prints, when the command shows it.
fn printed_text(command: &SimpleCommand) -> Input {
    if command.redirects.iter().any(Redirect::writes) {
        return Input::Unknown;
    }
    let known: Option<Vec<&str>> = command.args().iter().map(Arg::known).collect();
    let text = match (command.name(), known) {
        (Some("echo"), Some(args)) => {
            let from = args
                .iter()
                .position(|arg| !matches!(*arg, "-n" | "-e" | "-E"))
                .unwrap_or(args.len());
            // `echo -e` and some shells read escapes.
            let text = args[from..].join(" ");
            (!text.contains('\\')).then_some(text)
        }
        (Some("printf"), Some(args)) => match args.as_slice() {
            ["%s" | "%s\\n", text] => Some((*text).to_owned()),
            [text] if !text.contains(['%', '\\']) => Some((*text).to_owned()),
            _ => None,
        },
        (Some("cat"), Some(args)) if args.iter().all(|arg| arg.starts_with('-')) => {
            return match &command.input {
                Input::Text(text) => Input::Text(text.clone()),
                Input::Inherited | Input::Unknown => Input::Unknown,
            };
        }
        _ => None,
    };
    text.map_or(Input::Unknown, Input::Text)
}

/// Bash's long options without a value. Bash takes them with one `-` too.
const SHELL_LONG: [&str; 12] = [
    "debugger",
    "help",
    "login",
    "noediting",
    "noprofile",
    "norc",
    "posix",
    "pretty-print",
    "protected",
    "restricted",
    "verbose",
    "version",
];

/// The arguments of a `sh` or a `bash`.
#[derive(Default)]
struct ShellCall<'a> {
    /// Whether the first word is a script, because of `-c`.
    has_script: bool,
    /// Whether the script is on the input, because of `-s`, whatever words follow.
    reads_input: bool,
    /// Whether an option can't be read, so that the call may hold another script.
    unsure: bool,
    /// The words after the options.
    words: &'a [Arg],
}

impl<'a> ShellCall<'a> {
    fn read(args: &'a [Arg]) -> Self {
        let mut call = Self::default();
        let mut at = 0;
        while let Some(arg) = args.get(at)
            && let Some(letters) = arg.text.strip_prefix(['-', '+'])
        {
            at += 1;
            call.unsure |= arg.known().is_none();
            if matches!(arg.text.as_str(), "-" | "--") {
                break;
            }
            let long = letters.strip_prefix('-').unwrap_or(letters);
            if SHELL_LONG.contains(&long) {
                continue;
            }
            let values = if matches!(long, "rcfile" | "init-file") {
                1
            } else if letters.starts_with('-') {
                0
            } else {
                call.has_script |= letters.contains('c');
                call.reads_input |= letters.contains('s');
                letters.matches(['o', 'O']).count()
            };
            for value in args.iter().skip(at).take(values) {
                // The shell can split a computed value into more options. zsh also takes `-oNAME`, and then this
                // word is the next option and not a value.
                call.unsure |= value.known().is_none() || value.text.starts_with(['-', '+']);
            }
            at += values;
        }
        call.words = args.get(at..).unwrap_or_default();
        call
    }
}

/// A program that runs the command in its own arguments.
struct Wrapper {
    name: &'static str,
    /// The options that take the next word.
    values: &'static [&'static str],
    /// The options without a value.
    switches: &'static [&'static str],
    /// How many plain words stand before the command.
    skip: usize,
    /// Whether `NAME=value` words before the command set its environment.
    assigns: bool,
}

const fn wrapper(
    name: &'static str,
    values: &'static [&'static str],
    switches: &'static [&'static str],
    skip: usize,
) -> Wrapper {
    Wrapper {
        name,
        values,
        switches,
        skip,
        assigns: false,
    }
}

/// One word of options before a wrapped command.
enum Flags {
    /// Options without a value.
    Switches,
    /// An option with a value, and the value when the same word holds it.
    Value(&'static str, Option<Arg>),
    /// An option that this reader does not know, so that it can't tell where the command starts.
    Unknown,
}

impl Wrapper {
    /// Reads a long option, or a bundle of short ones such as `-iu`.
    fn flags(&self, arg: &Arg) -> Flags {
        let text = arg.text.as_str();
        let value = |name: &str| self.values.iter().find(|&&option| option == name);
        if text.starts_with("--") {
            let (name, attached) = match text.split_once('=') {
                Some((name, value)) => (name, Some(arg.after(text.len() - value.len()))),
                None => (text, None),
            };
            return match value(name) {
                Some(option) => Flags::Value(option, attached),
                None if self.switches.contains(&name) => Flags::Switches,
                None => Flags::Unknown,
            };
        }
        for (at, letter) in text.char_indices().skip(1) {
            let name = format!("-{letter}");
            if let Some(option) = value(&name) {
                // The first option with a value takes the rest of the word, as in `-uNAME`.
                let end = at + letter.len_utf8();
                return Flags::Value(option, (end < text.len()).then(|| arg.after(end)));
            }
            if !self.switches.contains(&name.as_str()) {
                return Flags::Unknown;
            }
        }
        Flags::Switches
    }
}

const TIMEOUT_VALUES: &[&str] = &["-k", "--kill-after", "-s", "--signal"];
const TIMEOUT_SWITCHES: &[&str] = &[
    "-f",
    "--foreground",
    "-p",
    "--preserve-status",
    "-v",
    "--verbose",
];

const WRAPPERS: [Wrapper; 18] = [
    Wrapper {
        assigns: true,
        ..wrapper(
            "env",
            &[
                "-u",
                "--unset",
                "-C",
                "--chdir",
                "-S",
                "--split-string",
                "-a",
                "--argv0",
                "-f",
                "--file",
            ],
            &[
                "-i",
                "--ignore-environment",
                "-0",
                "--null",
                "-v",
                "--debug",
                "--block-signal",
                "--default-signal",
                "--ignore-signal",
                "--list-signal-handling",
            ],
            0,
        )
    },
    Wrapper {
        assigns: true,
        ..wrapper(
            "sudo",
            &[
                "-u",
                "--user",
                "-g",
                "--group",
                "-h",
                "--host",
                "-p",
                "--prompt",
                "-C",
                "--close-from",
                "-r",
                "--role",
                "-t",
                "--type",
                "-T",
                "--command-timeout",
                "-U",
                "--other-user",
                "-D",
                "--chdir",
                "-R",
                "--chroot",
            ],
            &[
                "-A",
                "--askpass",
                "-B",
                "--bell",
                "-b",
                "--background",
                "-E",
                "--preserve-env",
                "-H",
                "--set-home",
                "-i",
                "--login",
                "-k",
                "--reset-timestamp",
                "-N",
                "--no-update",
                "-n",
                "--non-interactive",
                "-P",
                "--preserve-groups",
                "-S",
                "--stdin",
                "-s",
                "--shell",
            ],
            0,
        )
    },
    wrapper("doas", &["-u", "-C"], &["-L", "-n", "-s"], 0),
    wrapper("timeout", TIMEOUT_VALUES, TIMEOUT_SWITCHES, 1),
    wrapper("gtimeout", TIMEOUT_VALUES, TIMEOUT_SWITCHES, 1),
    wrapper("command", &[], &["-p"], 0),
    wrapper("builtin", &[], &[], 0),
    wrapper("nohup", &[], &[], 0),
    wrapper("exec", &["-a"], &["-c", "-l"], 0),
    wrapper(
        "time",
        &["-f", "--format", "-o", "--output"],
        &[
            "-a",
            "--append",
            "-p",
            "--portability",
            "-q",
            "--quiet",
            "-v",
            "--verbose",
        ],
        0,
    ),
    wrapper(
        "nice",
        &["-n", "--adjustment"],
        // `nice -10` is an old form of `nice -n 10`.
        &["-0", "-1", "-2", "-3", "-4", "-5", "-6", "-7", "-8", "-9"],
        0,
    ),
    wrapper(
        "ionice",
        &["-c", "--class", "-n", "--classdata"],
        &["-t", "--ignore"],
        0,
    ),
    wrapper(
        "stdbuf",
        &["-i", "--input", "-o", "--output", "-e", "--error"],
        &[],
        0,
    ),
    wrapper(
        "setsid",
        &[],
        &["-c", "--ctty", "-f", "--fork", "-w", "--wait"],
        0,
    ),
    wrapper("chronic", &[], &["-e", "-v"], 0),
    wrapper(
        "caffeinate",
        &["-t", "-w"],
        &["-d", "-i", "-m", "-s", "-u"],
        0,
    ),
    wrapper(
        "rtk",
        &[],
        &["-u", "--ultra-compact", "-v", "--verbose", "--skip-env"],
        0,
    ),
    wrapper(
        "xargs",
        &[
            "-I",
            "-n",
            "--max-args",
            "-P",
            "--max-procs",
            "-L",
            "--max-lines",
            "-d",
            "--delimiter",
            "-a",
            "--arg-file",
            "-s",
            "--max-chars",
            "-E",
        ],
        // The words from the input are unknown anyway, so every `xargs` is reported.
        &[],
        0,
    ),
];

struct Peeled {
    argv: Vec<Arg>,
    env: Vars,
    cwd: Option<PathBuf>,
    issue: Option<ShellIssue>,
}

impl Peeled {
    /// Takes wrappers off until the program itself is first.
    fn peel(&mut self) {
        while let Some(name) = self
            .argv
            .first()
            .and_then(Arg::known)
            .map(|program| program.rsplit('/').next().unwrap_or_default().to_owned())
            && let Some(wrapper) = WRAPPERS.iter().find(|wrapper| wrapper.name == name)
            && self.unwrap(wrapper)
        {}
    }

    /// Takes one wrapper off. Returns false when it runs no command.
    fn unwrap(&mut self, wrapper: &Wrapper) -> bool {
        let mut at = 1;
        let mut skip = wrapper.skip;
        let mut in_flags = true;
        let mut unknown = false;
        while let Some(arg) = self.argv.get(at).cloned() {
            let text = arg.text.as_str();
            if in_flags && text == "--" {
                // `timeout -- 5 cmd` and `env -- A=1 cmd` still have their plain words after this.
                in_flags = false;
                at += 1;
                continue;
            }
            if in_flags && text == "-" && wrapper.name == "env" {
                // `env -` means `env -i`.
                at += 1;
                continue;
            }
            if in_flags && text.starts_with('-') && text.len() > 1 {
                if wrapper.name == "command" && arg.known().is_some() && text.contains(['v', 'V']) {
                    return false;
                }
                at += 1;
                match wrapper.flags(&arg) {
                    Flags::Switches => {}
                    Flags::Unknown => unknown = true,
                    Flags::Value(option, attached) => {
                        let value = attached.or_else(|| {
                            at += 1;
                            self.argv.get(at - 1).cloned()
                        });
                        self.option(wrapper.name, option, value.as_ref());
                    }
                }
                continue;
            }
            if wrapper.assigns
                && let Some((name, value)) = text.split_once('=')
                && is_name(name)
            {
                let value = arg.known().map(|_| value.to_owned());
                self.env.insert(name.to_owned(), value);
                at += 1;
                continue;
            }
            if skip == 0 {
                break;
            }
            skip -= 1;
            at += 1;
        }
        // `rtk proxy cmd` runs the command as it is.
        if wrapper.name == "rtk" && self.argv.get(at).and_then(Arg::known) == Some("proxy") {
            at += 1;
        }
        if wrapper.name == "xargs" {
            self.issue = Some(ShellIssue::Wrapper);
        }
        let ends = at >= self.argv.len();
        // The shell can split a computed word, so without a program after it, that word can hold the command.
        if unknown || (ends && self.argv.iter().any(|arg| arg.known().is_none())) {
            self.issue = Some(ShellIssue::Wrapper);
        }
        if ends {
            return false;
        }
        self.argv.drain(..at);
        true
    }

    fn option(&mut self, wrapper: &str, option: &str, value: Option<&Arg>) {
        let known = value.and_then(Arg::known);
        match (wrapper, option) {
            ("env", "-u" | "--unset") => {
                if let Some(name) = known {
                    self.env.insert(name.to_owned(), None);
                }
            }
            ("env", "-C" | "--chdir") | ("sudo", "-D" | "--chdir") => {
                self.cwd = known.and_then(|text| join(self.cwd.as_deref(), text));
            }
            ("env", "-S" | "--split-string") => self.issue = Some(ShellIssue::Wrapper),
            _ => {}
        }
    }
}

/// Programs that run a script from their arguments or their input.
const INTERPRETERS: [&str; 6] = ["python", "python3", "node", "ruby", "perl", "osascript"];
/// Words in a script that show that it changes files.
const WRITE_WORDS: [&str; 9] = [
    "write", "unlink", "rename", "remove", "replace", "truncate", "copy", "move", "open(",
];

/// Returns the files that a program writes because of its arguments.
fn program_writes(command: &SimpleCommand) -> Vec<WriteTarget> {
    let name = command.name().unwrap_or_default();
    let args = command.args();
    let cwd = command.cwd.as_deref();
    let target = |arg: &Arg| match arg.known() {
        Some(text) => write_target(text, name, cwd),
        None => WriteTarget {
            text: arg.text.clone(),
            path: None,
            via: name.to_owned(),
            uncertain: false,
        },
    };
    let plain = |values: &[&str]| plain_args(args, values);
    let mut writes: Vec<WriteTarget> = match name {
        "tee" | "touch" | "unlink" | "shred" | "rm" | "rmdir" => {
            plain(&[]).into_iter().map(target).collect()
        }
        "truncate" => plain(&["-s", "--size", "-r", "--reference"])
            .into_iter()
            .map(target)
            .collect(),
        "cp" | "mv" | "ln" | "install" | "rsync" => {
            let values = [
                "-t",
                "--target-directory",
                "-S",
                "--suffix",
                "-m",
                "--mode",
                "-o",
                "-g",
            ];
            let files = plain(&values);
            let folder = args.iter().enumerate().find_map(|(at, arg)| {
                if matches!(arg.text.as_str(), "-t" | "--target-directory") {
                    return args.get(at + 1).cloned();
                }
                let long = "--target-directory=";
                arg.text.starts_with(long).then(|| arg.after(long.len()))
            });
            let (sources, dest) = match (&folder, files.split_last()) {
                (Some(folder), _) => (files.as_slice(), Some(folder)),
                (None, Some((dest, sources))) => (sources, Some(*dest)),
                (None, None) => (&[][..], None),
            };
            let mut out: Vec<WriteTarget> = dest.into_iter().map(target).collect();
            for source in sources {
                // A copy into a folder writes a file with the source's name there.
                if let Some(into) = out.first().and_then(|write| write.path.clone())
                    && let Some(file) = Path::new(&source.text).file_name()
                    && source.known().is_some()
                {
                    out.push(WriteTarget {
                        text: source.text.clone(),
                        path: Some(into.join(file)),
                        via: name.to_owned(),
                        uncertain: true,
                    });
                }
                if name == "mv" {
                    out.push(target(source));
                }
            }
            out
        }
        "dd" => args
            .iter()
            .filter(|arg| arg.text.starts_with("of="))
            .map(|arg| target(&arg.after(3)))
            .collect(),
        "sed" | "gsed" => sed::in_place_files(args)
            .iter()
            .flatten()
            .map(target)
            .collect(),
        "perl"
            if args.iter().any(|arg| {
                arg.text.starts_with('-') && !arg.text.starts_with("--") && arg.text.contains('i')
            }) =>
        {
            plain(&["-e", "-E"]).into_iter().map(target).collect()
        }
        _ if INTERPRETERS.contains(&name) => script_writes(command),
        _ => Vec::new(),
    };
    writes.retain(|write| !NULL_TARGETS.contains(&write.text.as_str()));
    writes
}

/// Returns the arguments that are no option and no option's value.
fn plain_args<'a>(args: &'a [Arg], values: &[&str]) -> Vec<&'a Arg> {
    let mut plain = Vec::new();
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        if arg.text == "--" {
            plain.extend(rest);
            break;
        }
        if values.contains(&arg.text.as_str()) {
            rest.next();
        } else if !arg.text.starts_with('-') || arg.text == "-" {
            plain.push(arg);
        }
    }
    plain
}

/// Guesses the files that an inline script writes: each quoted path in a script that changes files.
fn script_writes(command: &SimpleCommand) -> Vec<WriteTarget> {
    let mut scripts: Vec<&str> = command
        .args()
        .windows(2)
        .filter(|pair| {
            matches!(
                pair[0].text.as_str(),
                "-c" | "-e" | "-E" | "--eval" | "-pe" | "-ne"
            )
        })
        .map(|pair| pair[1].text.as_str())
        .collect();
    if let Input::Text(text) = &command.input {
        scripts.push(text);
    }
    let mut writes: Vec<WriteTarget> = Vec::new();
    for script in scripts {
        let lower = script.to_lowercase();
        if !WRITE_WORDS.iter().any(|word| lower.contains(word)) {
            continue;
        }
        // Every second part of a split at one quote character is inside a pair of them.
        for quote in ['\'', '"'] {
            for text in script.split(quote).skip(1).step_by(2) {
                let path_like = text.contains(['/', '.'])
                    && text.len() < 4096
                    && !text.contains(|c: char| c.is_whitespace() || "(){}<>;=".contains(c));
                if path_like && !writes.iter().any(|write| write.text == text) {
                    writes.push(WriteTarget {
                        uncertain: true,
                        ..write_target(
                            text,
                            command.name().unwrap_or_default(),
                            command.cwd.as_deref(),
                        )
                    });
                }
            }
        }
    }
    writes
}
