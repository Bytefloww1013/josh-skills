//! Reads Bash commands without running them.
//!
//! [`tokenize`] splits the text, [`pipelines`] groups it, and [`parse_simple_commands`] finds each program call. The
//! other parts read what one program would do: [`parse_gh_post`], [`sed_written_text`] and [`check_argv`].
//!
//! A hook uses these to judge a command before it runs. So a part that can't be read is reported as unknown, never
//! left out.

mod analyze;
mod check;
mod gh;
mod sed;
mod tokenize;

#[doc(inline)]
pub use analyze::{
    Arg, ArgKind, Input, ShellAnalysis, ShellContext, ShellIssue, SimpleCommand, Vars, WriteTarget,
    expand_literal, mutated_paths, parse_simple_commands,
};
#[doc(inline)]
pub use check::{CHECK_FORMS, CheckArgv, CheckForm, check_argv, check_env, split_words};
#[doc(inline)]
pub use gh::{
    GhApiCommand, GhPost, GhReadings, MAX_GH_READINGS, gh_readings, parse_gh_api, parse_gh_post,
};
#[doc(inline)]
pub use sed::{sed_in_place, sed_written_text};
#[doc(inline)]
pub use tokenize::{Heredoc, Op, Piece, Redirect, ShellError, Token, Word, tokenize};

/// Targets that keep nothing.
const NULL_TARGETS: [&str; 4] = ["/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"];

/// One command of a pipeline, before any wrapper is taken off.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Stage {
    /// The words, assignments and wrappers included.
    pub words: Vec<Word>,
    /// The files that its standard output goes to.
    pub outs: Vec<Word>,
    /// The texts of its heredocs and `<<<` strings.
    pub stdin: Vec<String>,
    /// Whether a heredoc's delimiter is quoted, so that the shell expands nothing in the body.
    pub literal: bool,
    /// Whether another command writes into it.
    pub piped: bool,
}

/// Groups tokens into pipelines. Every operator other than `|` and `|&` ends one.
#[must_use]
pub fn pipelines(tokens: &[Token]) -> Vec<Vec<Stage>> {
    let mut groups = Vec::new();
    let mut stages = Vec::new();
    let mut stage = Stage::default();
    for token in tokens {
        match token {
            Token::Word(word) => stage.words.push(word.clone()),
            Token::Heredoc(heredoc) => {
                stage.stdin.push(heredoc.body.clone());
                stage.literal |= heredoc.literal;
            }
            Token::Redirect(redirect) if redirect.op == "<<<" => {
                stage.stdin.push(redirect.target.text());
            }
            Token::Redirect(redirect) => {
                let is_stdout = redirect.fd.is_none_or(|fd| fd == 1);
                if redirect.writes()
                    && is_stdout
                    && !NULL_TARGETS.contains(&redirect.target.text().as_str())
                {
                    stage.outs.push(redirect.target.clone());
                }
            }
            Token::Op(Op::Pipe | Op::PipeAll) => {
                stages.push(std::mem::take(&mut stage));
                stage.piped = true;
            }
            Token::Op(_) => {
                stages.push(std::mem::take(&mut stage));
                groups.push(std::mem::take(&mut stages));
            }
        }
    }
    stages.push(stage);
    groups.push(stages);
    groups.retain(|stages| stages.iter().any(|stage| *stage != Stage::default()));
    groups
}
