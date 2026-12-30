//! The shell command of a tool call, read once for every guard.

use std::cell::OnceCell;

use byte_stack_core::shell::{
    ShellAnalysis, ShellContext, ShellError, Token, parse_simple_commands, tokenize,
};

/// A command line. The guards share one reading of it, and most events need none.
#[derive(Debug)]
pub(crate) struct Command<'a> {
    pub(crate) text: &'a str,
    context: ShellContext,
    tokens: OnceCell<Result<Vec<Token>, ShellError>>,
    analysis: OnceCell<Option<ShellAnalysis>>,
}

impl<'a> Command<'a> {
    pub(crate) const fn new(text: &'a str, context: ShellContext) -> Self {
        Self {
            text,
            context,
            tokens: OnceCell::new(),
            analysis: OnceCell::new(),
        }
    }

    /// Returns the tokens, or `None` when the text is no complete command.
    pub(crate) fn tokens(&self) -> Option<&[Token]> {
        self.tokens
            .get_or_init(|| tokenize(self.text))
            .as_deref()
            .ok()
    }

    /// Returns every command that the line runs, or `None` when the text is no complete command.
    pub(crate) fn analysis(&self) -> Option<&ShellAnalysis> {
        self.analysis
            .get_or_init(|| parse_simple_commands(self.text, &self.context).ok())
            .as_ref()
    }
}
