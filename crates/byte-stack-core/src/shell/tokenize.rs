//! Splits a Bash command into words, operators, redirections and heredocs, and keeps what the quotes meant.

use std::fmt;
use std::ops::Range;

/// How deep `$(...)` may nest. A deeper command is refused, because each level uses stack space.
const MAX_NESTING: usize = 32;

/// A command that Bash would reject too, or that nests too deep to read.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ShellError {
    /// A quote, a `$(...)`, a `${...}` or a backquote has no end.
    Unbalanced,
    /// A redirection or a heredoc has no target.
    NoTarget,
    /// The command nests too deep.
    TooDeep,
}

impl fmt::Display for ShellError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::Unbalanced => "a quote or a substitution has no end",
            Self::NoTarget => "a redirection has no target",
            Self::TooDeep => "the command nests too deep",
        })
    }
}

impl std::error::Error for ShellError {}

/// One part of a word.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Piece {
    /// Text that the shell passes on as it is.
    Text {
        /// The text after quote removal.
        text: String,
        /// Whether quotes or a backslash protect the text from globbing and splitting.
        quoted: bool,
    },
    /// A plain `$NAME` or `${NAME}`.
    Var {
        /// The variable's name.
        name: String,
        /// Whether it stands in double quotes, which keep its value one word.
        quoted: bool,
    },
    /// A `$(...)`, a backquoted command, or a process substitution.
    Command {
        /// The source text, with its delimiters.
        raw: String,
        /// What the command holds.
        tokens: Vec<Token>,
        /// Whether it stands in double quotes.
        quoted: bool,
        /// Whether it is a `<(...)` or `>(...)`, which gives a file name.
        process: bool,
    },
    /// Any other expansion, such as `${NAME:-text}`, `$1` or `$((1 + 2))`.
    Computed {
        /// The source text.
        raw: String,
    },
}

/// A shell word with its quotes read.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Word {
    /// The parts in order. An empty quoted word has one empty text part.
    pub pieces: Vec<Piece>,
    /// Where the word is in the command. Inside a `$(...)` it counts from the same start.
    pub span: Range<usize>,
}

impl Word {
    /// Returns the word without its quotes. An expansion keeps its source text, so this can hold a `$`.
    #[must_use]
    pub fn text(&self) -> String {
        let mut out = String::new();
        for piece in &self.pieces {
            match piece {
                Piece::Text { text, .. } => out.push_str(text),
                Piece::Var { name, .. } => {
                    out.push('$');
                    out.push_str(name);
                }
                Piece::Command { raw, .. } | Piece::Computed { raw } => out.push_str(raw),
            }
        }
        out
    }

    /// Returns the text when the shell expands nothing in the word but a leading `~`.
    #[must_use]
    pub fn literal(&self) -> Option<String> {
        let plain = |piece: &Piece| matches!(piece, Piece::Text { .. });
        (self.pieces.iter().all(plain) && !self.has_glob()).then(|| self.text())
    }

    /// Reports an unquoted `*`, `?`, `[` or a brace list, which the shell can turn into other words.
    #[must_use]
    pub fn has_glob(&self) -> bool {
        self.unquoted().any(|text| {
            text.contains(['*', '?', '['])
                || (text.contains('{')
                    && text.contains('}')
                    && (text.contains(',') || text.contains("..")))
        })
    }

    /// Reports a leading `~` that the shell expands.
    #[must_use]
    pub fn has_tilde(&self) -> bool {
        matches!(self.pieces.first(), Some(Piece::Text { text, quoted: false }) if text.starts_with('~'))
    }

    /// Returns the word when no part of it is quoted or expanded, as a reserved word or an operator name must be.
    pub(super) fn bare(&self) -> Option<&str> {
        match self.pieces.as_slice() {
            [
                Piece::Text {
                    text,
                    quoted: false,
                },
            ] => Some(text),
            _ => None,
        }
    }

    fn unquoted(&self) -> impl Iterator<Item = &str> {
        self.pieces.iter().filter_map(|piece| match piece {
            Piece::Text {
                text,
                quoted: false,
            } => Some(text.as_str()),
            _ => None,
        })
    }
}

/// An operator between commands.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Op {
    /// `;` or a line break.
    Semi,
    /// `&`
    Background,
    /// `&&`
    And,
    /// `||`
    Or,
    /// `|`
    Pipe,
    /// `|&`
    PipeAll,
    /// `;;`, `;&` or `;;&`
    CaseEnd,
    /// `(`
    Open,
    /// `)`
    Close,
}

/// A redirection of a file descriptor to or from a word.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Redirect {
    /// The number before the operator.
    pub fd: Option<u32>,
    /// The operator, such as `>>` or `&>`.
    pub op: &'static str,
    /// The file, the descriptor or, for `<<<`, the text.
    pub target: Word,
}

impl Redirect {
    /// Reports a redirection that opens its target for writing.
    #[must_use]
    pub fn writes(&self) -> bool {
        match self.op {
            ">" | ">>" | ">|" | "&>" | "&>>" | "<>" => true,
            // `>&2` and `>&-` copy or close a descriptor.
            ">&" => {
                let target = self.target.text();
                target != "-" && !target.bytes().all(|b| b.is_ascii_digit())
            }
            _ => false,
        }
    }
}

/// The lines after a `<<`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Heredoc {
    /// The line that ends it.
    pub delimiter: String,
    /// The lines, joined by newlines, without the last newline.
    pub body: String,
    /// Whether the delimiter was quoted, so the shell expands nothing in the body.
    pub literal: bool,
}

impl Heredoc {
    /// Returns what the command reads, or `None` when the shell expands something in the body.
    #[must_use]
    pub fn text(&self) -> Option<String> {
        if self.literal {
            return Some(self.body.clone());
        }
        let mut out = String::with_capacity(self.body.len());
        let mut chars = self.body.chars().peekable();
        while let Some(ch) = chars.next() {
            match ch {
                '$' if chars.peek().is_some_and(|&next| starts_expansion(next)) => return None,
                '`' => return None,
                '\\' => match chars.next_if(|next| matches!(next, '$' | '`' | '\\' | '\n')) {
                    Some('\n') => {}
                    Some(next) => out.push(next),
                    None => out.push('\\'),
                },
                _ => out.push(ch),
            }
        }
        Some(out)
    }
}

/// Reports a character that makes the `$` before it an expansion.
fn starts_expansion(next: char) -> bool {
    next.is_ascii_alphanumeric() || "_({@*#?-$!".contains(next)
}

/// A piece of shell syntax.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Token {
    /// A word.
    Word(Word),
    /// An operator.
    Op(Op),
    /// A redirection with its target.
    Redirect(Redirect),
    /// A heredoc with its body.
    Heredoc(Heredoc),
}

/// Splits a command.
///
/// # Errors
///
/// Returns a [`ShellError`] for a command that has an open quote or substitution, or that nests too deep.
pub fn tokenize(cmd: &str) -> Result<Vec<Token>, ShellError> {
    let mut lexer = Lexer { src: cmd, at: 0 };
    lexer.tokens(false, 0)
}

struct Lexer<'a> {
    src: &'a str,
    at: usize,
}

/// A word that is being read.
#[derive(Default)]
struct Draft {
    word: Option<Word>,
}

impl Draft {
    fn text(&mut self, start: usize, text: &str, quoted: bool) {
        let pieces = &mut self.open(start).pieces;
        if let Some(Piece::Text {
            text: last,
            quoted: same,
        }) = pieces.last_mut()
            && *same == quoted
        {
            last.push_str(text);
        } else {
            pieces.push(Piece::Text {
                text: text.to_owned(),
                quoted,
            });
        }
    }

    fn open(&mut self, start: usize) -> &mut Word {
        self.word.get_or_insert_with(|| Word {
            pieces: Vec::new(),
            span: start..start,
        })
    }

    fn take(&mut self, end: usize) -> Option<Word> {
        let mut word = self.word.take()?;
        word.span.end = end;
        Some(word)
    }
}

const REDIRECTS: [&str; 11] = [
    "<<<", "<<-", "<<", "<>", "<&", "&>>", "&>", ">>", ">&", ">|", "<",
];
const OPERATORS: [(&str, Op); 11] = [
    (";;&", Op::CaseEnd),
    (";;", Op::CaseEnd),
    (";&", Op::CaseEnd),
    ("&&", Op::And),
    ("||", Op::Or),
    ("|&", Op::PipeAll),
    (";", Op::Semi),
    ("&", Op::Background),
    ("|", Op::Pipe),
    ("(", Op::Open),
    (")", Op::Close),
];

impl<'a> Lexer<'a> {
    fn rest(&self) -> &'a str {
        &self.src[self.at..]
    }

    fn peek(&self) -> Option<char> {
        self.rest().chars().next()
    }

    fn eat(&mut self, text: &str) -> bool {
        let found = self.rest().starts_with(text);
        if found {
            self.at += text.len();
        }
        found
    }

    /// Takes the text up to a character, and the character.
    fn until(&mut self, close: char) -> Result<&'a str, ShellError> {
        let rest = self.rest();
        let len = rest.find(close).ok_or(ShellError::Unbalanced)?;
        self.at += len + close.len_utf8();
        Ok(&rest[..len])
    }

    /// Reads tokens to the end of the text, or in a substitution to its `)`.
    fn tokens(&mut self, nested: bool, depth: usize) -> Result<Vec<Token>, ShellError> {
        if depth > MAX_NESTING {
            return Err(ShellError::TooDeep);
        }
        let mut tokens: Vec<Token> = Vec::new();
        // Heredocs whose bodies start on the next line: their token, their end and whether tabs are cut.
        let mut pending: Vec<(usize, bool)> = Vec::new();
        let mut open_parens = 0_usize;
        // Inside `[[ ... ]]`, `<`, `>`, `&&`, `||` and parentheses are part of the test.
        let mut in_test = false;
        loop {
            while self.eat(" ") || self.eat("\t") || self.eat("\\\n") {}
            let Some(ch) = self.peek() else {
                if nested {
                    return Err(ShellError::Unbalanced);
                }
                return Ok(tokens);
            };
            if ch == '\n' {
                self.at += 1;
                for (index, strip_tabs) in pending.drain(..) {
                    if let Token::Heredoc(heredoc) = &mut tokens[index] {
                        heredoc.body = self.heredoc_body(&heredoc.delimiter, strip_tabs);
                    }
                }
                if !in_test {
                    tokens.push(Token::Op(Op::Semi));
                }
                continue;
            }
            if ch == '#' {
                let rest = self.rest();
                self.at += rest.find('\n').unwrap_or(rest.len());
                continue;
            }
            if in_test {
                let word = self.test_word(depth)?;
                in_test = word.bare() != Some("]]");
                tokens.push(Token::Word(word));
                continue;
            }
            if !self.at_process_substitution()
                && let Some(op) = REDIRECTS
                    .into_iter()
                    .chain([">"])
                    .find(|op| self.rest().starts_with(op))
            {
                self.redirect(None, op, &mut tokens, &mut pending, depth)?;
                continue;
            }
            if self.rest().starts_with("((") && starts_command(&tokens) {
                let start = self.at;
                if let Some(end) = balanced_end(self.rest()) {
                    self.at += end;
                    tokens.push(Token::Word(Word {
                        pieces: vec![Piece::Computed {
                            raw: self.src[start..self.at].to_owned(),
                        }],
                        span: start..self.at,
                    }));
                    continue;
                }
            }
            if let Some((text, op)) = OPERATORS
                .into_iter()
                .find(|(text, _)| self.rest().starts_with(text))
            {
                self.at += text.len();
                match op {
                    Op::Close if nested && open_parens == 0 => return Ok(tokens),
                    Op::Close => open_parens = open_parens.saturating_sub(1),
                    Op::Open => open_parens += 1,
                    _ => {}
                }
                tokens.push(Token::Op(op));
                continue;
            }
            let word = self.word(depth, |ch| " \t\n;&|()<>".contains(ch))?;
            if let Some(digits) = word.bare().and_then(|text| text.parse().ok())
                && let Some(op) = REDIRECTS
                    .into_iter()
                    .chain([">"])
                    .find(|op| !op.starts_with('&') && self.rest().starts_with(op))
            {
                self.redirect(Some(digits), op, &mut tokens, &mut pending, depth)?;
                continue;
            }
            in_test = word.bare() == Some("[[") && starts_command(&tokens);
            tokens.push(Token::Word(word));
        }
    }

    fn at_process_substitution(&self) -> bool {
        self.rest().starts_with("<(") || self.rest().starts_with(">(")
    }

    fn redirect(
        &mut self,
        fd: Option<u32>,
        op: &'static str,
        tokens: &mut Vec<Token>,
        pending: &mut Vec<(usize, bool)>,
        depth: usize,
    ) -> Result<(), ShellError> {
        self.at += op.len();
        while self.eat(" ") || self.eat("\t") || self.eat("\\\n") {}
        let start = self.at;
        let target = self.word(depth, |ch| " \t\n;&|()<>".contains(ch))?;
        if target.pieces.is_empty() {
            return Err(ShellError::NoTarget);
        }
        if op == "<<" || op == "<<-" {
            pending.push((tokens.len(), op == "<<-"));
            let source = &self.src[start..self.at];
            tokens.push(Token::Heredoc(Heredoc {
                delimiter: target.text(),
                body: String::new(),
                literal: source.contains(['\'', '"', '\\']),
            }));
        } else {
            tokens.push(Token::Redirect(Redirect { fd, op, target }));
        }
        Ok(())
    }

    /// Reads lines up to the delimiter. Bash accepts a heredoc that ends with the text.
    fn heredoc_body(&mut self, delimiter: &str, strip_tabs: bool) -> String {
        let mut lines = Vec::new();
        while !self.rest().is_empty() {
            let rest = self.rest();
            let (line, taken) = rest
                .find('\n')
                .map_or((rest, rest.len()), |end| (&rest[..end], end + 1));
            let line = if strip_tabs {
                line.trim_start_matches('\t')
            } else {
                line
            };
            self.at += taken;
            if line == delimiter {
                break;
            }
            lines.push(line);
        }
        lines.join("\n")
    }

    /// Reads one word of a `[[ ... ]]` test, where only blanks end a word.
    fn test_word(&mut self, depth: usize) -> Result<Word, ShellError> {
        self.word(depth, |ch| " \t\n".contains(ch))
    }

    fn word(&mut self, depth: usize, ends: impl Fn(char) -> bool) -> Result<Word, ShellError> {
        let first = self.at;
        let mut draft = Draft::default();
        while let Some(ch) = self.peek() {
            let start = self.at;
            if self.at_process_substitution() {
                self.at += 2;
                let tokens = self.tokens(true, depth + 1)?;
                draft.open(start).pieces.push(Piece::Command {
                    raw: self.src[start..self.at].to_owned(),
                    tokens,
                    quoted: false,
                    process: true,
                });
                continue;
            }
            if ends(ch) {
                break;
            }
            self.at += ch.len_utf8();
            match ch {
                '\'' => {
                    let text = self.until('\'')?;
                    draft.text(start, text, true);
                }
                '"' => self.double_quoted(&mut draft, start, depth)?,
                '\\' => match self.peek() {
                    Some('\n') => self.at += 1,
                    Some(next) => {
                        self.at += next.len_utf8();
                        draft.text(start, next.encode_utf8(&mut [0; 4]), true);
                    }
                    None => draft.text(start, "\\", true),
                },
                '$' if self.eat("'") => {
                    let text = self.ansi_quoted()?;
                    draft.text(start, &text, true);
                }
                '$' if self.eat("\"") => self.double_quoted(&mut draft, start, depth)?,
                '$' | '`' => self.expansion(&mut draft, start, ch, false, depth)?,
                _ => draft.text(start, ch.encode_utf8(&mut [0; 4]), false),
            }
        }
        Ok(draft.take(self.at).unwrap_or(Word {
            pieces: Vec::new(),
            span: first..self.at,
        }))
    }

    fn double_quoted(
        &mut self,
        draft: &mut Draft,
        start: usize,
        depth: usize,
    ) -> Result<(), ShellError> {
        draft.text(start, "", true);
        loop {
            let at = self.at;
            let ch = self.peek().ok_or(ShellError::Unbalanced)?;
            self.at += ch.len_utf8();
            match ch {
                '"' => return Ok(()),
                '\\' => {
                    let next = self.peek().ok_or(ShellError::Unbalanced)?;
                    self.at += next.len_utf8();
                    match next {
                        '\n' => {}
                        '$' | '`' | '"' | '\\' => {
                            draft.text(at, next.encode_utf8(&mut [0; 4]), true);
                        }
                        _ => draft.text(at, &self.src[at..self.at], true),
                    }
                }
                '$' | '`' => self.expansion(draft, at, ch, true, depth)?,
                _ => draft.text(at, ch.encode_utf8(&mut [0; 4]), true),
            }
        }
    }

    /// Reads what follows a `$` or a backquote.
    fn expansion(
        &mut self,
        draft: &mut Draft,
        start: usize,
        ch: char,
        quoted: bool,
        depth: usize,
    ) -> Result<(), ShellError> {
        let piece = if ch == '`' {
            let inner = self.backquoted()?;
            Piece::Command {
                raw: self.src[start..self.at].to_owned(),
                tokens: Lexer { src: &inner, at: 0 }.tokens(false, depth + 1)?,
                quoted,
                process: false,
            }
        } else if self.rest().starts_with("((")
            && let Some(end) = balanced_end(self.rest())
        {
            self.at += end;
            Piece::Computed {
                raw: self.src[start..self.at].to_owned(),
            }
        } else if self.eat("(") {
            let tokens = self.tokens(true, depth + 1)?;
            Piece::Command {
                raw: self.src[start..self.at].to_owned(),
                tokens,
                quoted,
                process: false,
            }
        } else if self.eat("{") {
            let inner = self.until_brace(quoted, depth + 1)?;
            if is_name(inner) {
                Piece::Var {
                    name: inner.to_owned(),
                    quoted,
                }
            } else {
                Piece::Computed {
                    raw: self.src[start..self.at].to_owned(),
                }
            }
        } else {
            let rest = self.rest();
            let len = rest
                .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
                .unwrap_or(rest.len());
            match rest.chars().next() {
                Some(first) if first.is_ascii_alphabetic() || first == '_' => {
                    self.at += len;
                    Piece::Var {
                        name: rest[..len].to_owned(),
                        quoted,
                    }
                }
                Some(first) if starts_expansion(first) => {
                    self.at += first.len_utf8();
                    Piece::Computed {
                        raw: self.src[start..self.at].to_owned(),
                    }
                }
                _ => {
                    draft.text(start, "$", true);
                    return Ok(());
                }
            }
        };
        draft.open(start).pieces.push(piece);
        Ok(())
    }

    /// Takes the text of a backquoted command, without the backslashes that protect it.
    fn backquoted(&mut self) -> Result<String, ShellError> {
        let mut inner = String::new();
        loop {
            let ch = self.peek().ok_or(ShellError::Unbalanced)?;
            self.at += ch.len_utf8();
            match ch {
                '`' => return Ok(inner),
                '\\' => {
                    let next = self.peek().ok_or(ShellError::Unbalanced)?;
                    self.at += next.len_utf8();
                    if !matches!(next, '`' | '\\' | '$') {
                        inner.push('\\');
                    }
                    inner.push(next);
                }
                _ => inner.push(ch),
            }
        }
    }

    /// Takes the text of a `${...}`, and its `}`.
    ///
    /// A `}` in quotes or in a nested expansion does not end it. A plain `{` opens nothing, as in Bash.
    fn until_brace(&mut self, in_quotes: bool, depth: usize) -> Result<&'a str, ShellError> {
        if depth > MAX_NESTING {
            return Err(ShellError::TooDeep);
        }
        let start = self.at;
        // Only the end of each nested part counts here, so its pieces are dropped.
        let mut nested = Draft::default();
        loop {
            if !in_quotes && self.at_process_substitution() {
                self.at += 2;
                self.tokens(true, depth + 1)?;
                continue;
            }
            let at = self.at;
            let ch = self.peek().ok_or(ShellError::Unbalanced)?;
            self.at += ch.len_utf8();
            match ch {
                '}' => return Ok(&self.src[start..at]),
                '\\' => self.at += self.peek().map_or(0, char::len_utf8),
                '"' => self.double_quoted(&mut nested, at, depth)?,
                '\'' => {
                    let text = self.until('\'')?;
                    // In double quotes, Bash reads a quoted text here, and `sh` reads a plain `'`. When the two
                    // would end the expansion at different places, neither answer is safe.
                    if in_quotes
                        && (text.contains(['}', '"', '`'])
                            || text.contains("$(")
                            || text.contains("${"))
                    {
                        return Err(ShellError::Unbalanced);
                    }
                }
                '$' if !in_quotes && self.eat("'") => {
                    self.ansi_quoted()?;
                }
                '$' | '`' => self.expansion(&mut nested, at, ch, in_quotes, depth)?,
                _ => {}
            }
        }
    }

    /// Reads the text of a `$'...'` with its escapes.
    fn ansi_quoted(&mut self) -> Result<String, ShellError> {
        let mut out = String::new();
        loop {
            let ch = self.peek().ok_or(ShellError::Unbalanced)?;
            self.at += ch.len_utf8();
            if ch == '\'' {
                return Ok(out);
            }
            if ch != '\\' {
                out.push(ch);
                continue;
            }
            let next = self.peek().ok_or(ShellError::Unbalanced)?;
            self.at += next.len_utf8();
            let code = match next {
                'a' => 7,
                'b' => 8,
                'e' | 'E' => 27,
                'f' => 12,
                'n' => 10,
                'r' => 13,
                't' => 9,
                'v' => 11,
                '\\' | '\'' | '"' | '?' => next.into(),
                'x' => {
                    if let Some(code) = self.digits(16, 2) {
                        code
                    } else {
                        out.push_str("\\x");
                        continue;
                    }
                }
                'u' | 'U' => {
                    if let Some(code) = self.digits(16, if next == 'u' { 4 } else { 8 }) {
                        code
                    } else {
                        out.push('\\');
                        out.push(next);
                        continue;
                    }
                }
                '0'..='7' => {
                    self.at -= 1;
                    self.digits(8, 3).unwrap_or(0) & 0xff
                }
                'c' => {
                    let control = self.peek().ok_or(ShellError::Unbalanced)?;
                    self.at += control.len_utf8();
                    u32::from(control) & 0x1f
                }
                _ => {
                    out.push('\\');
                    next.into()
                }
            };
            out.push(char::from_u32(code).unwrap_or(char::REPLACEMENT_CHARACTER));
        }
    }

    fn digits(&mut self, radix: u32, most: usize) -> Option<u32> {
        let rest = self.rest();
        let len = rest
            .chars()
            .take(most)
            .take_while(|ch| ch.is_digit(radix))
            .count();
        self.at += len;
        u32::from_str_radix(&rest[..len], radix).ok()
    }
}

/// Reports whether the next word is the first of a command.
fn starts_command(tokens: &[Token]) -> bool {
    match tokens.last() {
        None => true,
        Some(Token::Op(op)) => *op != Op::Close,
        Some(Token::Word(word)) => word.bare().is_some_and(|text| {
            matches!(
                text,
                "if" | "then" | "else" | "elif" | "while" | "until" | "do" | "!" | "{" | "for"
            )
        }),
        Some(Token::Redirect(_) | Token::Heredoc(_)) => false,
    }
}

/// Returns the length of a `((...))` at the start of the text, or `None` when it is no arithmetic.
///
/// Bash reads arithmetic only when the inner parenthesis closes right before the outer one. So
/// `((a) | (b))` is a group in a group, and its commands run. Very long text is read as a group too, so that a row of
/// parentheses takes linear time.
fn balanced_end(text: &str) -> Option<usize> {
    const LONGEST: usize = 1_000;
    let mut open = 0_usize;
    for (at, ch) in text.char_indices().take(LONGEST) {
        match ch {
            '(' => open += 1,
            ')' if open == 2 => return text[at + 1..].starts_with(')').then_some(at + 2),
            ')' => open -= 1,
            // Text with one of these is read as a group, so that no command in it is missed.
            '\'' | '"' | '`' | ';' | '\n' => return None,
            _ => {}
        }
    }
    None
}

/// Reports a name that a shell variable can have.
pub(super) fn is_name(text: &str) -> bool {
    text.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
        && text.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
}
