//! Asset keys, and the flat frontmatter and Markdown rules of an asset file.

use std::collections::BTreeMap;

use crate::rx::{is_printable, lines, strip};
use crate::safety::FixedError;

use super::scalar::{BadScalar, Scalar, parse_scalar};

/// A folder of assets in a skill or a repo.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Kind {
    /// Markdown playbooks. Each one says when to use it.
    Playbooks,
    /// Markdown workflows.
    Workflows,
    /// Reference files of any type.
    References,
    /// Scripts. Their content is never read as Markdown.
    Scripts,
}

/// Every asset kind, in the order that reports use.
pub const KINDS: [Kind; 4] = [
    Kind::Playbooks,
    Kind::Workflows,
    Kind::References,
    Kind::Scripts,
];

impl Kind {
    /// Finds a kind by its folder name.
    #[must_use]
    pub fn parse(name: &str) -> Option<Self> {
        KINDS.into_iter().find(|kind| kind.as_str() == name)
    }

    /// Returns the folder name.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Playbooks => "playbooks",
            Self::Workflows => "workflows",
            Self::References => "references",
            Self::Scripts => "scripts",
        }
    }

    /// Reports a kind whose keys all end in `.md`.
    #[must_use]
    pub const fn is_markdown_only(self) -> bool {
        matches!(self, Self::Playbooks | Self::Workflows)
    }
}

/// Checks an asset key and returns its path parts.
///
/// # Errors
///
/// Returns a [`FixedError`] for an empty part, `.`, `..`, a backslash, a colon or a character that does not print,
/// and for a playbook or workflow key without `.md`.
pub fn validate_key(kind: Kind, key: &str) -> Result<Vec<&str>, FixedError> {
    let parts: Vec<&str> = key.split('/').collect();
    let bad = |part: &&str| {
        matches!(*part, "" | "." | "..") || part.contains(['\\', ':']) || !is_printable(part)
    };
    if parts.iter().any(bad) {
        return Err(FixedError::new("invalid asset key"));
    }
    if kind.is_markdown_only() && !has_md_suffix(key) {
        return Err(FixedError::new("expected a Markdown key"));
    }
    Ok(parts)
}

/// Returns the key to look up: a playbook or workflow named without its `.md` gets it added.
///
/// # Errors
///
/// Returns a [`FixedError`] when the key as given is not valid, so the added suffix can't hide an unsafe part.
pub fn lookup_key(kind: Kind, key: &str) -> Result<String, FixedError> {
    if !kind.is_markdown_only() || has_md_suffix(key) {
        return Ok(key.to_owned());
    }
    validate_key(Kind::References, key)?;
    Ok(if has_suffix(key) {
        key.to_owned()
    } else {
        format!("{key}.md")
    })
}

/// Reports the lowercase suffix only, because a file system can tell `A.MD` from `A.md`.
fn has_md_suffix(key: &str) -> bool {
    key.strip_suffix(".md").is_some()
}

pub(super) fn has_suffix(key: &str) -> bool {
    key.rsplit('/')
        .next()
        .is_some_and(|name| name.contains('.'))
}

/// The frontmatter of a Markdown file, and the text after it.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Frontmatter {
    /// Each key with its text. The map is empty when the file has no frontmatter.
    pub meta: BTreeMap<String, String>,
    /// The text after the frontmatter.
    pub body: String,
}

impl Frontmatter {
    /// Returns the text of a key.
    #[must_use]
    pub fn get(&self, key: &str) -> Option<&str> {
        self.meta.get(key).map(String::as_str)
    }
}

/// Reads flat `key: value` frontmatter. A value can be plain, or in single or double quotes.
///
/// # Errors
///
/// Returns a [`FixedError`] for frontmatter without an end, a nested or repeated key, or a broken quoted text.
pub fn parse_frontmatter(content: &str) -> Result<Frontmatter, FixedError> {
    let rows = lines(content);
    if rows.first() != Some(&"---") {
        return Ok(Frontmatter {
            meta: BTreeMap::new(),
            body: content.to_owned(),
        });
    }
    let end = rows[1..]
        .iter()
        .position(|row| *row == "---")
        .ok_or(FixedError::new("unterminated frontmatter"))?;
    let mut meta = BTreeMap::new();
    for row in rows[1..=end].iter().filter(|row| !row.is_empty()) {
        let (key, value) = row
            .split_once(':')
            .filter(|_| !row.starts_with([' ', '\t', '-']))
            .ok_or(FixedError::new("invalid frontmatter line"))?;
        let key = strip(key);
        if !is_slug(key) {
            return Err(FixedError::new("invalid frontmatter key"));
        }
        let value = flat_value(value).ok_or(FixedError::new("invalid frontmatter string"))?;
        if meta.insert(key.to_owned(), value).is_some() {
            return Err(FixedError::new("duplicate frontmatter key"));
        }
    }
    Ok(Frontmatter {
        meta,
        body: rows[end + 2..].join("\n"),
    })
}

/// Reads one value. `None` means a broken quoted text.
///
/// Repos write these files, and no reader ever asked them for strict YAML. So a value without quotes keeps all its text,
/// also a ` # note`, a value between two `'` can hold a lone `'`, and only the escapes of JSON work between two `"`.
fn flat_value(value: &str) -> Option<String> {
    let value = strip(value);
    if let Some(text) = value
        .strip_prefix('\'')
        .and_then(|rest| rest.strip_suffix('\''))
    {
        return Some(text.replace("''", "'"));
    }
    match parse_scalar(value) {
        Ok(Scalar::Plain(_)) | Err(BadScalar::NotPlain) => Some(value.to_owned()),
        Ok(Scalar::Quoted(text)) => Some(text),
        Ok(Scalar::YamlQuoted(_)) | Err(BadScalar::Broken) => None,
    }
}

/// Matches `[a-z0-9][a-z0-9-]*`, the form of a frontmatter key, a plugin name and a skill name.
pub(super) fn is_slug(text: &str) -> bool {
    !text.starts_with('-')
        && !text.is_empty()
        && text
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

/// What a catalog shows of a Markdown asset. A text is empty when the file has none.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Summary {
    /// When to use the asset, from `use-when` or a `Use when: ` line.
    pub trigger: String,
    /// The first `# ` heading.
    pub title: String,
}

/// Reads the trigger and the title of a Markdown asset.
///
/// # Errors
///
/// Returns a [`FixedError`] for an asset without text, bad frontmatter, or two triggers that differ.
pub fn parse_markdown(content: &str) -> Result<Summary, FixedError> {
    const EMPTY: FixedError = FixedError::new("empty asset");
    if strip(content).is_empty() {
        return Err(EMPTY);
    }
    let front = parse_frontmatter(content)?;
    if strip(&front.body).is_empty() {
        return Err(EMPTY);
    }
    let rows = lines(&front.body);
    let after = |prefix: &str| {
        rows.iter()
            .find_map(|row| row.strip_prefix(prefix))
            .map_or("", strip)
    };
    let (meta, body) = (
        strip(front.get("use-when").unwrap_or("")),
        after("Use when: "),
    );
    if !meta.is_empty() && !body.is_empty() && meta != body {
        return Err(FixedError::new("conflicting trigger descriptions"));
    }
    Ok(Summary {
        trigger: if meta.is_empty() { body } else { meta }.to_owned(),
        title: after("# ").to_owned(),
    })
}

/// A skill that a playbook names: `slug`, or `plugin:slug`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SkillRef {
    /// The plugin before the colon.
    pub plugin: Option<String>,
    /// The skill's folder name.
    pub slug: String,
}

impl std::fmt::Display for SkillRef {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if let Some(plugin) = &self.plugin {
            write!(f, "{plugin}:")?;
        }
        f.write_str(&self.slug)
    }
}

impl SkillRef {
    /// Reports whether a name in a playbook of `plugin` means a skill of that same plugin.
    #[must_use]
    pub fn is_in(&self, plugin: Option<&str>) -> bool {
        self.plugin.is_none() || self.plugin.as_deref() == plugin
    }
}

/// Reads a comma-separated list of skills, without repeats.
///
/// # Errors
///
/// Returns a [`FixedError`] for an entry that is not a skill name.
pub fn parse_skill_list(value: &str) -> Result<Vec<SkillRef>, FixedError> {
    let mut refs: Vec<SkillRef> = Vec::new();
    if strip(value).is_empty() {
        return Ok(refs);
    }
    for part in value.split(',').map(strip) {
        let (plugin, slug) = part
            .split_once(':')
            .map_or((None, part), |(plugin, slug)| (Some(plugin), slug));
        if !is_slug(slug) || !plugin.is_none_or(is_slug) {
            return Err(FixedError::new("invalid skill name in frontmatter"));
        }
        let found = SkillRef {
            plugin: plugin.map(str::to_owned),
            slug: slug.to_owned(),
        };
        if !refs.contains(&found) {
            refs.push(found);
        }
    }
    Ok(refs)
}
