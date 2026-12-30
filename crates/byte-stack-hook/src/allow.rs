//! Which shell commands may run while the handoff is due.

use byte_stack_core::shell::{Arg, Op, Piece, SimpleCommand, Token, Word};

use crate::command::Command;

const PROGRAMS: [&str; 14] = [
    "git", "mkdir", "date", "ls", "pwd", "cat", "head", "tail", "wc", "echo", "true", "test",
    "stat", "grep",
];

const GIT_COMMANDS: [&str; 9] = [
    "status",
    "log",
    "diff",
    "add",
    "commit",
    "rev-parse",
    "show",
    "branch",
    "check-ignore",
];

/// The starts of Git options that write a file or run a program.
const GIT_REFUSED: [&str; 4] = [
    "--output",
    "--ext-diff",
    "--textconv",
    "--open-files-in-pager",
];

/// Reports whether a command line only does what a handoff needs: read, make its folder and commit it.
///
/// A redirect, a `&` and a substitution could each write a file or run a program out of sight, so none of them passes.
/// The same signs inside quotes are text.
pub(crate) fn is_allowed(command: &Command<'_>) -> bool {
    let (Some(tokens), Some(analysis)) = (command.tokens(), command.analysis()) else {
        return false;
    };
    let is_plain = tokens.iter().all(|token| match token {
        Token::Word(word) => !has_substitution(word) && !is_assignment(word),
        Token::Op(op) => *op != Op::Background,
        Token::Redirect(_) | Token::Heredoc(_) => false,
    });
    is_plain && analysis.complete && analysis.commands.iter().all(is_allowed_program)
}

fn has_substitution(word: &Word) -> bool {
    word.pieces.iter().any(|piece| match piece {
        Piece::Text { .. } | Piece::Var { .. } => false,
        Piece::Command { .. } | Piece::Computed { .. } => true,
    })
}

/// Reports a word such as `NAME=value`. In front of a command it can change which program runs, so it never passes.
fn is_assignment(word: &Word) -> bool {
    let Some(Piece::Text {
        text,
        quoted: false,
    }) = word.pieces.first()
    else {
        return false;
    };
    let name = text.split_once('=').map_or("", |(name, _)| name);
    !name.is_empty()
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
}

fn is_allowed_program(command: &SimpleCommand) -> bool {
    let Some(name) = command.name() else {
        return false;
    };
    // The analysis takes wrappers such as `sudo` off. Only `rtk` may stand in front.
    let mut words = command.raw_argv.iter().map(Word::literal);
    let mut first = words.next().flatten();
    if first.as_deref() == Some("rtk") {
        first = words.next().flatten();
    }
    first.as_deref() == Some(name)
        && PROGRAMS.contains(&name)
        && (name != "git" || is_allowed_git(command.args()))
}

fn is_allowed_git(args: &[Arg]) -> bool {
    let args = match args {
        [flag, _, rest @ ..] if flag.known() == Some("-C") => rest,
        args => args,
    };
    let args = match args {
        [flag, rest @ ..] if flag.known() == Some("--no-pager") => rest,
        args => args,
    };
    let Some((subcommand, rest)) = args.split_first() else {
        return false;
    };
    let is_refused = |arg: &Arg| {
        GIT_REFUSED
            .iter()
            .any(|option| arg.text.starts_with(option))
    };
    subcommand
        .known()
        .is_some_and(|name| GIT_COMMANDS.contains(&name))
        && !rest.iter().any(is_refused)
}
