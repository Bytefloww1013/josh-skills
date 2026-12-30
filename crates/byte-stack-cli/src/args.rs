//! Reads a command line as Python's `argparse` does, with errors that never repeat an argument.

use crate::outcome::Outcome;

/// The options that a command knows.
#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct Spec {
    /// Options without a value.
    pub(crate) flags: &'static [&'static str],
    /// Options with one value.
    pub(crate) values: &'static [&'static str],
    /// Options with one or more values.
    pub(crate) lists: &'static [&'static str],
}

/// Why a command line gives no arguments.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Stop {
    /// It asks for the help text.
    Help,
    /// It is wrong.
    Usage,
}

impl Stop {
    /// Answers with the help text, or with the fixed usage error.
    pub(crate) fn outcome(self, tool: &str, help: &str) -> Outcome {
        match self {
            Self::Help => Outcome::printed(help),
            Self::Usage => Outcome::usage(&format!(
                "{tool}: usage error (run with --help for usage)\n"
            )),
        }
    }
}

/// The arguments of one command.
#[derive(Debug, Default)]
pub(crate) struct Args {
    /// The arguments that belong to no option, in order.
    pub(crate) words: Vec<String>,
    options: Vec<(&'static str, String)>,
}

/// Reports an argument that `argparse` takes for an option: it starts with `-`, and is no lone dash, number or phrase.
fn looks_like_option(word: &str) -> bool {
    word.len() > 1 && word.starts_with('-') && !word.contains(' ') && word.parse::<f64>().is_err()
}

impl Spec {
    /// Finds an option by its name or by a prefix that only one option has.
    fn find(&self, name: &str) -> Result<&'static str, Stop> {
        let known = || self.flags.iter().chain(self.values).chain(self.lists);
        if let Some(exact) = known().find(|known| **known == name) {
            return Ok(exact);
        }
        let mut close = known().filter(|known| name.len() > 2 && known.starts_with(name));
        match (close.next(), close.next()) {
            (Some(only), None) => Ok(only),
            _ => Err(Stop::Usage),
        }
    }

    /// Reads a command line. With `stop_at_word`, everything from the first word on stays in [`Args::words`], so that
    /// a subcommand can read it.
    pub(crate) fn parse(&self, args: &[String], stop_at_word: bool) -> Result<Args, Stop> {
        let mut parsed = Args::default();
        let mut rest = args.iter().peekable();
        while let Some(word) = rest.next() {
            if word == "--" {
                parsed.words.extend(rest.cloned());
                break;
            }
            if matches!(word.as_str(), "-h" | "--help") {
                return Err(Stop::Help);
            }
            if !looks_like_option(word) {
                parsed.words.push(word.clone());
                if stop_at_word {
                    parsed.words.extend(rest.cloned());
                    break;
                }
                continue;
            }
            let (name, joined) = match word.split_once('=') {
                Some((name, value)) => (name, Some(value.to_owned())),
                None => (word.as_str(), None),
            };
            let name = self.find(name)?;
            if self.flags.contains(&name) {
                if joined.is_some() {
                    return Err(Stop::Usage);
                }
                parsed.options.push((name, String::new()));
                continue;
            }
            let is_joined = joined.is_some();
            let first = joined
                .or_else(|| rest.next_if(|next| !looks_like_option(next)).cloned())
                .ok_or(Stop::Usage)?;
            parsed.options.push((name, first));
            if self.lists.contains(&name) && !is_joined {
                while let Some(next) = rest.next_if(|next| !looks_like_option(next)) {
                    parsed.options.push((name, next.clone()));
                }
            }
        }
        Ok(parsed)
    }
}

impl Args {
    pub(crate) fn has(&self, name: &str) -> bool {
        self.options.iter().any(|(known, _)| *known == name)
    }

    /// Returns the last value of an option, as `argparse` does.
    pub(crate) fn value(&self, name: &str) -> Option<&str> {
        self.all(name).last()
    }

    /// Returns every value of an option.
    pub(crate) fn all<'a>(&'a self, name: &str) -> impl DoubleEndedIterator<Item = &'a str> {
        self.options
            .iter()
            .filter(move |(known, _)| *known == name)
            .map(|(_, value)| value.as_str())
    }

    /// Accepts a command line without words.
    pub(crate) fn no_words(&self) -> Result<(), Stop> {
        self.exactly().map(|[]| ())
    }

    /// Returns exactly `N` words.
    pub(crate) fn exactly<const N: usize>(&self) -> Result<[&str; N], Stop> {
        let words: Vec<&str> = self.words.iter().map(String::as_str).collect();
        words.try_into().map_err(|_words| Stop::Usage)
    }
}
