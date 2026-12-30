//! The form of the changelog: a heading, a one-line intro, and one section of bullets for each version.

use std::fmt;

use byte_stack_core::rx::{is_line_break, lines, rx, strip};
use byte_stack_core::safety::FixedError;
use serde_json::{Value, json};

/// The most bullets that one version can have.
pub(crate) const MAX_BULLETS: usize = 10;

const NEW_PREAMBLE: &str =
    "# Changelog\n\nEach version lists user-visible changes to Byte Stack, newest first.";

rx!(MARKER = r"\s+<!--\s*(#[1-9][0-9]*(?:\s+#[1-9][0-9]*)*)\s*-->\z");
rx!(CONVENTIONAL = r"^[A-Za-z]+(?:\([^)]+\))?!?:\s*(.*)\z");
rx!(PR_SUFFIX = r"\s*\(#[0-9]+\)\z");
rx!(LINK = r"(?i)https?://|\[[^\]]+\]\([^)]*\)|\[[^\]]+\]\[[^\]]*\]");
rx!(TWO_SENTENCES = r"[.!?]\s+\S");

/// A version as `MAJOR.MINOR.PATCH`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) struct Version([u32; 3]);

impl Version {
    /// Reads a version. A part has no leading zero and at most nine digits.
    pub(crate) fn parse(text: &str) -> Option<Self> {
        let mut parts = text.split('.').map(|part| {
            let plain = part.len() <= 9
                && part.bytes().all(|byte| byte.is_ascii_digit())
                && (part == "0" || !part.starts_with('0'));
            plain.then(|| part.parse().ok()).flatten()
        });
        let version = [parts.next()??, parts.next()??, parts.next()??];
        parts.next().is_none().then_some(Self(version))
    }
}

impl fmt::Display for Version {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let [major, minor, patch] = self.0;
        write!(f, "{major}.{minor}.{patch}")
    }
}

/// One change, with the pull requests that made it.
#[derive(Clone, Debug)]
struct Bullet {
    /// The whole line. It stays as it is, because its marker can have other white space.
    line: String,
    sentence: String,
    /// The numbers without `#`.
    prs: Vec<String>,
}

impl Bullet {
    fn parse(line: &str) -> Result<Self, FixedError> {
        let groups = MARKER.groups(line);
        let (Some(marker), Some(numbers)) = groups.map_or((None, None), |g| (g[0], g[1])) else {
            return Err(FixedError::new(
                "existing changelog bullet must end with a PR comment",
            ));
        };
        let sentence = &line[2..line.len() - marker.len()];
        if sentence.is_empty() || sentence != strip(sentence) {
            return Err(FixedError::new(
                "existing changelog has an empty or padded bullet",
            ));
        }
        if has_comment(sentence) {
            return Err(FixedError::new(
                "existing changelog has an invalid HTML comment",
            ));
        }
        if !is_plain_sentence(sentence) {
            return Err(FixedError::new(
                "existing changelog bullet must be one plain sentence with no links",
            ));
        }
        if !sentence.ends_with('.') || sentence.ends_with("..") || !has_words(sentence) {
            return Err(FixedError::new(
                "existing changelog bullet must end with a single period",
            ));
        }
        Ok(Self {
            line: line.to_owned(),
            sentence: sentence.to_owned(),
            prs: numbers
                .split_whitespace()
                .map(|number| number.trim_start_matches('#').to_owned())
                .collect(),
        })
    }
}

fn has_comment(text: &str) -> bool {
    text.contains("<!--") || text.contains("-->")
}

/// Reports a text without a link and without a second sentence. When the engine gives up, the text is refused.
fn is_plain_sentence(text: &str) -> bool {
    !LINK.is_match(text, true) && !TWO_SENTENCES.is_match(text, true)
}

fn has_words(text: &str) -> bool {
    text.chars().any(char::is_alphanumeric)
}

#[derive(Debug)]
struct Section {
    version: Version,
    bullets: Vec<Bullet>,
}

/// What [`Changelog::add`] did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Added {
    Yes,
    /// The pull request is in the changelog already.
    Recorded,
    /// The version has [`MAX_BULLETS`] bullets.
    Full,
}

/// A whole changelog.
#[derive(Debug)]
pub(crate) struct Changelog {
    preamble: String,
    /// The sections, the newest first.
    sections: Vec<Section>,
}

impl Changelog {
    /// Starts a changelog without a version.
    pub(crate) fn new() -> Self {
        Self {
            preamble: NEW_PREAMBLE.to_owned(),
            sections: Vec::new(),
        }
    }

    pub(crate) fn parse(text: &str) -> Result<Self, FixedError> {
        if strip(text).is_empty() {
            return Err(FixedError::new("existing changelog is empty"));
        }
        let mut preamble = Vec::new();
        let mut sections: Vec<Section> = Vec::new();
        for line in lines(text) {
            if let Some(version) = line.strip_prefix("## ") {
                let version = Version::parse(strip(version)).ok_or(FixedError::new(
                    "existing changelog has an invalid version heading",
                ))?;
                check_order(&sections, version)?;
                sections.push(Section {
                    version,
                    bullets: Vec::new(),
                });
                continue;
            }
            let Some(section) = sections.last_mut() else {
                preamble.push(line);
                continue;
            };
            if strip(line).is_empty() {
                continue;
            }
            if !line.starts_with("- ") {
                return Err(FixedError::new(
                    "existing changelog has unexpected content outside version bullets",
                ));
            }
            section.bullets.push(Bullet::parse(line)?);
            if section.bullets.len() > MAX_BULLETS {
                return Err(FixedError::new(
                    "existing changelog version has more than 10 bullets",
                ));
            }
        }
        if sections.is_empty() {
            return Err(FixedError::new("existing changelog has no version entry"));
        }
        check_filled(&sections)?;
        let mut shown = preamble.iter().filter(|line| !strip(line).is_empty());
        let has_heading = shown.next().is_some_and(|line| line.starts_with("# "));
        if !has_heading || shown.count() != 1 {
            return Err(FixedError::new(
                "existing changelog must start with a # heading and a one-line intro",
            ));
        }
        Ok(Self {
            preamble: strip(&preamble.join("\n")).to_owned(),
            sections,
        })
    }

    /// Puts a sentence at the top of a version. A version that is not there yet has to be the newest one.
    pub(crate) fn add(
        &mut self,
        pr: &str,
        version: Version,
        sentence: &str,
    ) -> Result<Added, FixedError> {
        let mut bullets = self.sections.iter().flat_map(|section| &section.bullets);
        if bullets.any(|bullet| bullet.prs.iter().any(|known| known == pr)) {
            return Ok(Added::Recorded);
        }
        let bullet = Bullet {
            line: format!("- {sentence} <!-- #{pr} -->"),
            sentence: sentence.to_owned(),
            prs: vec![pr.to_owned()],
        };
        if let Some(section) = self.sections.iter_mut().find(|s| s.version == version) {
            if section.bullets.len() >= MAX_BULLETS {
                return Ok(Added::Full);
            }
            section.bullets.insert(0, bullet);
            return Ok(Added::Yes);
        }
        if self
            .sections
            .first()
            .is_some_and(|newest| version < newest.version)
        {
            return Err(FixedError::new(
                "version must not be older than the newest entry",
            ));
        }
        self.sections.insert(
            0,
            Section {
                version,
                bullets: vec![bullet],
            },
        );
        Ok(Added::Yes)
    }

    pub(crate) fn render(&self) -> String {
        let mut blocks = vec![self.preamble.clone()];
        for section in &self.sections {
            let bullets: Vec<&str> = section.bullets.iter().map(|b| b.line.as_str()).collect();
            blocks.push(format!("## {}\n\n{}", section.version, bullets.join("\n")));
        }
        blocks.join("\n\n") + "\n"
    }

    /// Returns the sections as the JSON that the release script reads.
    pub(crate) fn json(&self) -> Value {
        let bullet = |bullet: &Bullet| {
            json!({
                "line": bullet.line,
                "sentence": bullet.sentence,
                "prs": bullet.prs,
            })
        };
        let section = |section: &Section| {
            json!({
                "version": section.version.to_string(),
                "bullets": section.bullets.iter().map(bullet).collect::<Value>(),
            })
        };
        json!({
            "sections": self.sections.iter().map(section).collect::<Value>(),
        })
    }
}

fn check_filled(sections: &[Section]) -> Result<(), FixedError> {
    if sections.last().is_some_and(|last| last.bullets.is_empty()) {
        return Err(FixedError::new(
            "existing changelog has an empty version entry",
        ));
    }
    Ok(())
}

/// Checks that a new heading can follow the sections before it.
fn check_order(sections: &[Section], version: Version) -> Result<(), FixedError> {
    check_filled(sections)?;
    if sections.iter().any(|section| section.version == version) {
        return Err(FixedError::new(
            "existing changelog has duplicate version headings",
        ));
    }
    if sections.last().is_some_and(|last| last.version < version) {
        return Err(FixedError::new(
            "existing changelog versions must be ordered newest-first",
        ));
    }
    Ok(())
}

/// Turns the title of a pull request into one sentence, without its Conventional Commits prefix.
pub(crate) fn sentence(title: &str) -> Result<String, FixedError> {
    const NOT_PLAIN: FixedError = FixedError::new("PR title must be a single line of plain text");
    const NOT_ONE: FixedError =
        FixedError::new("PR title must produce one plain sentence with no links");
    let title_text = strip(title);
    if title
        .chars()
        .any(|ch| ch.is_ascii_control() || is_line_break(ch))
    {
        return Err(NOT_PLAIN);
    }
    if title_text.is_empty() {
        return Err(FixedError::new("PR title must not be empty"));
    }
    if has_comment(title_text) {
        return Err(FixedError::new("PR title must not contain HTML comments"));
    }
    let subject = match CONVENTIONAL.groups(title_text) {
        Some(groups) => strip(groups[1].unwrap_or_default()),
        None => title_text,
    };
    let suffix = PR_SUFFIX.groups(subject).and_then(|groups| groups[0]);
    let subject = strip(&subject[..subject.len() - suffix.map_or(0, str::len)]);
    let subject = strip(subject.strip_suffix('.').unwrap_or(subject));
    let mut rest = subject.chars();
    let first = rest.next().ok_or(NOT_ONE)?;
    let sentence: String = first.to_uppercase().chain(rest).chain(['.']).collect();
    if subject.ends_with(['.', '!', '?']) || !is_plain_sentence(&sentence) || !has_words(&sentence)
    {
        return Err(NOT_ONE);
    }
    Ok(sentence)
}

#[cfg(test)]
mod tests {
    use super::{Version, sentence};

    #[test]
    fn a_title_becomes_one_sentence() {
        for (title, expected) in [
            ("feat(byte-stack): add x (#12)", "Add x."),
            ("fix!: repair y.", "Repair y."),
            ("plain title", "Plain title."),
            ("fix(cli): Usage: (#2)", "Usage:."),
        ] {
            assert_eq!(sentence(title).expect("a valid title"), expected);
        }
        for title in [
            "",
            "feat: ",
            "feat: a\nb",
            "feat: a\u{2028}b",
            "feat: add x!",
            "feat: a. B",
            "feat: see https://example.invalid",
            "feat: [a](b)",
            "feat: a <!-- #1 -->",
            "feat: ---",
        ] {
            assert!(sentence(title).is_err(), "{title:?}");
        }
    }

    #[test]
    fn versions_compare_as_numbers() {
        assert!(Version::parse("1.10.0") > Version::parse("1.9.9"));
        for text in [
            "1.0",
            "1.0.0.0",
            "01.0.0",
            "1.0.x",
            "v1.0.0",
            "1..0",
            "1.0.1111111111",
            "1.0.+1",
        ] {
            assert_eq!(Version::parse(text), None, "{text}");
        }
    }
}
