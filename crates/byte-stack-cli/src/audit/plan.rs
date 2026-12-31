//! `plan`: copies the plugin, runs the static checks, and writes a brief for each group of files.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use byte_stack_core::fs_safe::{resolve_lenient, write_json_atomic};
use byte_stack_core::git::clean_git_env;
use byte_stack_core::proc::Call;
use byte_stack_core::rx::{lines, rx};

use super::checks::{self, Files, Scope, declared_skills, playbook_path};
use super::state::{Assigned, Coverage, Plan};
use super::{
    Done, PLUGIN_DIR, Plugin, SKIP_DIRS, check_folder_text, is_name, list_playbooks, list_skills,
    shown, write_text,
};
use crate::context::Context;

rx!(TOKEN = r"\{\{([^{}\n]+)\}\}");

/// The most reviewers that one audit starts.
const MAX_GROUPS: usize = 4;

/// The playbooks that eval cases reach, with those cases. A playbook that a case's PR adds is left out:
/// it is not in the case's base, so a change to it can't be measured there.
const TUNING_CASES: [(&str, &[&str]); 6] = [
    ("feature", &["pr35-fires", "pr95-fires"]),
    ("bug-fix", &["pr85-fires", "pr252-fires"]),
    ("refactoring", &["pr87-fires", "pr271-fires"]),
    ("opening-a-pr", &["pr223-fires"]),
    ("autopilot-full", &["pr88-fires"]),
    ("code-review", &["pr277-fires"]),
];

/// Attempts of each eval case.
const ATTEMPTS: u8 = 3;
/// The price limit of one attempt, in US dollars.
const CAP_USD: f64 = 1.0;

/// The time limit for `scripts/verify.sh` to list its tests, which takes about a second.
const LIST_TIMEOUT: Duration = Duration::from_secs(2 * 60);

#[derive(Default)]
struct Options<'a> {
    full: bool,
    paid: bool,
    approve: bool,
    out: Option<&'a str>,
    targets: Vec<&'a str>,
}

impl<'a> Options<'a> {
    fn parse(args: &'a [String]) -> Done<Self> {
        let mut options = Self::default();
        let mut args = args.iter();
        while let Some(arg) = args.next() {
            match arg.as_str() {
                "--full" => options.full = true,
                "--paid" => options.paid = true,
                "--approve" => options.approve = true,
                "--out" => options.out = Some(args.next().ok_or("missing value for --out")?),
                word => match word.strip_prefix("--out=") {
                    Some(value) => options.out = Some(value),
                    None if word.starts_with('-') => return Err("unknown option".into()),
                    None => options.targets.push(word),
                },
            }
        }
        Ok(options)
    }

    /// Checks the names against the plugin, and returns the skill and the playbook. Each can be empty.
    fn target(&self, root: &Path) -> Done<(&'a str, &'a str)> {
        let skills = list_skills(root);
        let (skill, playbook) = match (self.full, (&*self.targets)) {
            (true, []) => return Ok(("", "")),
            (true, _) => return Err("usage error: --full takes no skill name".into()),
            (false, []) => {
                return Err(format!(
                    "usage error: pass a skill name, bmode [<playbook>], or --full\nValid skills: {}",
                    shown(&skills)
                )
                .into());
            }
            (false, [skill]) => (*skill, None),
            (false, [skill, playbook]) => (*skill, Some(*playbook)),
            (false, _) => {
                return Err("usage error: expected <skill>, bmode [<playbook>], or --full".into());
            }
        };
        if !is_name(skill) {
            return Err("invalid skill name; expected a bare lowercase kebab-case name".into());
        }
        let playbooks = list_playbooks(root);
        if !skills.contains(skill) {
            if playbooks.contains(skill) {
                return Err(format!(
                    "unknown skill; audit playbooks with /byte-stack:audit bmode [<playbook>]\nValid skills: {}",
                    shown(&skills)
                )
                .into());
            }
            return Err(unknown("skill", skill, &skills).into());
        }
        let Some(playbook) = playbook else {
            return Ok((skill, ""));
        };
        if skill != "bmode" {
            return Err("usage error: only bmode accepts a playbook name".into());
        }
        if !is_name(playbook) {
            return Err("invalid playbook name; expected a bare lowercase kebab-case name".into());
        }
        if !playbooks.contains(playbook) {
            return Err(unknown("playbook", playbook, &playbooks).into());
        }
        Ok((skill, playbook))
    }
}

fn unknown(what: &str, name: &str, valid: &BTreeSet<String>) -> String {
    let close = close_names(name, valid);
    let hint = if close.is_empty() {
        String::new()
    } else {
        format!("\nClose matches: {}", shown(close))
    };
    format!("unknown {what}{hint}\nValid {what}s: {}", shown(valid))
}

/// Returns up to three names that look like `name`, the closest first. It picks what Python's `difflib` picks.
fn close_names<'n>(name: &str, valid: &'n BTreeSet<String>) -> Vec<&'n String> {
    let mut close: Vec<(usize, usize, &String)> = valid
        .iter()
        .map(|known| {
            let same = matching(known.as_bytes(), name.as_bytes());
            (2 * same, known.len() + name.len(), known)
        })
        // A ratio of 0.6 or more.
        .filter(|(same, total, _)| 5 * same >= 3 * total)
        .collect();
    close.sort_by(|(a, a_total, a_name), (b, b_total, b_name)| {
        (b * a_total, b_name).cmp(&(a * b_total, a_name))
    });
    close.into_iter().take(3).map(|(_, _, name)| name).collect()
}

/// Counts the bytes in the matching blocks of two names: the longest one, and then those on each side of it.
fn matching(a: &[u8], b: &[u8]) -> usize {
    let (mut size, mut at) = (0, (0, 0));
    for i in 0..a.len() {
        for j in 0..b.len() {
            let same = a[i..].iter().zip(&b[j..]).take_while(|(x, y)| x == y);
            let len = same.count();
            if len > size {
                (size, at) = (len, (i, j));
            }
        }
    }
    if size == 0 {
        return 0;
    }
    let (i, j) = at;
    size + matching(&a[..i], &b[..j]) + matching(&a[i + size..], &b[j + size..])
}

pub(super) fn run(context: &Context, plugin: &Plugin, args: &[String]) -> Done {
    let options = Options::parse(args)?;
    let (target, playbook) = options.target(&plugin.root)?;
    let out = options
        .out
        .ok_or("usage error: --out RUN_DIR is required")?;
    let repo = plugin.checkout(context);
    if let Some(repo) = &repo {
        test_modules(context, repo)
            .filter(|modules| !modules.is_empty())
            .ok_or(NO_TESTS)?;
    }
    let folder = new_run_dir(context, out)?;
    fs::create_dir_all(&folder)?;
    let mut files = Files::default();
    copy(&plugin.root, &folder.join("plugin"), "", &mut files)?;

    let scope = Scope {
        skills: if options.full {
            files.skills().into_iter().collect()
        } else {
            vec![target.to_owned()]
        },
        full: options.full,
        playbook,
    };
    write_json_atomic(
        &folder.join("static.json"),
        &checks::run(&files, &scope).json(),
    )?;
    let groups = pack(units(&files, &scope));
    write_briefs(&plugin.root, &folder, &groups)?;

    let (head, cleanliness) = match &repo {
        Some(repo) => commit(context, repo),
        None => (String::new(), String::new()),
    };
    let plan = Plan {
        is_source: repo.is_some(),
        version: plugin.version.clone(),
        head,
        cleanliness,
        full: options.full,
        target: target.to_owned(),
        playbook: playbook.to_owned(),
        paid: options.paid,
        approve: options.approve,
        groups,
        coverage: coverage(&files, target, &scope),
    };
    Ok(write_json_atomic(&folder.join("plan.json"), &plan.json())?)
}

/// Returns the short commit ID, and whether the plugin has changes on top of it.
fn commit(context: &Context, repo: &Path) -> (String, String) {
    let git = context.git();
    let head = git.rev_parse(repo, &["--short", "HEAD"]);
    let changes = git.status_porcelain_z(repo, Some(Path::new(PLUGIN_DIR)), false);
    let is_clean = changes.is_ok_and(|changes| changes.is_empty());
    (
        head.unwrap_or_else(|_error| "unknown".to_owned()),
        if is_clean { "clean" } else { "dirty" }.to_owned(),
    )
}

pub(super) const NO_TESTS: &str =
    "tests could not run: scripts/verify.sh failed or lists no test modules";

/// Lists the unittest modules that `scripts/verify.sh` runs in CI, or `None` when the script fails.
///
/// The base is `HEAD`, because a source checkout may have no `origin/main`.
pub(super) fn test_modules(context: &Context, repo: &Path) -> Option<Vec<String>> {
    let args = ["scripts/verify.sh", "--ci", "--list", "--base", "HEAD"];
    let call = Call::new("bash", args, clean_git_env(&context.env), LIST_TIMEOUT).cwd(repo);
    let output = context
        .runner
        .run(&call)
        .ok()
        .filter(byte_stack_core::proc::Output::success)?;
    let module = |line: &str| {
        let name = line.strip_prefix("tests/")?.strip_suffix(".py")?;
        let plain = |byte: u8| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_';
        (name.len() > 5 && name.starts_with("test_") && name.bytes().all(plain))
            .then(|| name.to_owned())
    };
    Some(output.stdout_text().lines().filter_map(module).collect())
}

fn new_run_dir(context: &Context, raw: &str) -> Done<PathBuf> {
    check_folder_text(raw, "invalid --out directory")?;
    let path = context.path(raw);
    let meta = path.symlink_metadata();
    if meta.as_ref().is_ok_and(fs::Metadata::is_symlink) {
        return Err("RUN_DIR must not be a symlink".into());
    }
    if meta.as_ref().is_ok_and(|meta| !meta.is_dir()) {
        return Err("RUN_DIR must be a directory path".into());
    }
    let path = resolve_lenient(&path);
    let parent = path.ancestors().find(|folder| folder.is_dir());
    let probe = ["--is-inside-work-tree", "--is-inside-git-dir"];
    match context.git().rev_parse(parent.unwrap_or(&path), &probe) {
        Ok(answers) if answers.lines().any(|answer| answer == "true") => {
            return Err("RUN_DIR must be outside any Git checkout".into());
        }
        Ok(_) => {}
        Err(error) if error.is_not_a_repo() => {}
        // Git can refuse a checkout of another owner. Then the folder may be inside one.
        Err(error) => return Err(error.into()),
    }
    if meta.is_ok() && fs::read_dir(&path)?.next().is_some() {
        return Err("RUN_DIR must be new or empty".into());
    }
    Ok(path)
}

/// Copies the plugin without symlinks and caches, and collects each file's text on the way.
fn copy(from: &Path, to: &Path, prefix: &str, files: &mut Files) -> Done {
    fs::create_dir(to)?;
    for entry in fs::read_dir(from)? {
        let entry = entry?;
        let Ok(name) = entry.file_name().into_string() else {
            return Err("a file name in the plugin is not valid UTF-8".into());
        };
        let is_bytecode = Path::new(&name)
            .extension()
            .is_some_and(|kind| kind == "pyc" || kind == "pyo");
        if is_bytecode || SKIP_DIRS.contains(&name.as_str()) {
            continue;
        }
        let path = format!("{prefix}{name}");
        let (kind, target) = (entry.file_type()?, to.join(&name));
        if kind.is_dir() {
            copy(&entry.path(), &target, &format!("{path}/"), files)?;
        } else if kind.is_file() {
            fs::copy(entry.path(), &target)?;
            let text = String::from_utf8(fs::read(&target)?).ok();
            files
                .0
                .insert(path, text.filter(|text| !text.contains('\0')));
        }
    }
    Ok(())
}

/// Collects the Markdown files that belong together, so one reviewer gets all of them.
fn units(files: &Files, scope: &Scope<'_>) -> Vec<(String, Vec<Assigned>)> {
    let assigned = |path: &str| Assigned {
        path: path.to_owned(),
        lines: i64::try_from(lines(files.text(path).unwrap_or_default()).len()).unwrap_or(i64::MAX),
    };
    let mut units = Vec::new();
    if scope.playbook.is_empty() {
        for skill in &scope.skills {
            let folder = format!("skills/{skill}/");
            units.push((
                format!("skill:{skill}"),
                files.markdown(&folder).map(assigned).collect(),
            ));
        }
        if scope.full {
            let agents = files
                .markdown("agents/")
                .filter(|path| path.matches('/').count() == 1);
            units.push(("agents".to_owned(), agents.map(assigned).collect()));
        }
    } else {
        let paths = ["skills/bmode/SKILL.md", &playbook_path(scope.playbook)];
        let present = paths.into_iter().filter(|path| files.0.contains_key(*path));
        units.push((
            format!("playbook:{}", scope.playbook),
            present.map(assigned).collect(),
        ));
    }
    units.retain(|(_, files): &(String, Vec<Assigned>)| !files.is_empty());
    units
}

/// Spreads the units over at most [`MAX_GROUPS`] groups with about the same number of lines.
fn pack(mut units: Vec<(String, Vec<Assigned>)>) -> Vec<Vec<Assigned>> {
    let total = |files: &[Assigned]| -> i64 { files.iter().map(|file| file.lines).sum() };
    units.sort_by(|(a_name, a), (b_name, b)| (total(b), a_name).cmp(&(total(a), b_name)));
    let mut groups = vec![Vec::new(); units.len().min(MAX_GROUPS)];
    for (_, files) in units {
        if let Some(group) = groups.iter_mut().min_by_key(|group| total(group)) {
            group.extend(files);
        }
    }
    for group in &mut groups {
        group.sort();
    }
    groups
}

/// Fills each `{{NAME}}` of a template. Only the template is checked: a value may quote placeholder text.
pub(super) fn fill(template: &str, values: &BTreeMap<&str, String>) -> Done<String> {
    const UNFILLED: &str = "template placeholder left unfilled";
    let mut out = String::with_capacity(template.len());
    let mut start = 0;
    for groups in TOKEN.all_groups(template).ok_or(UNFILLED)? {
        let (Some(whole), Some(name)) = (groups[0].clone(), groups[1].clone()) else {
            return Err(UNFILLED.into());
        };
        out.push_str(&template[start..whole.start]);
        out.push_str(values.get(&template[name]).ok_or(UNFILLED)?);
        start = whole.end;
    }
    out.push_str(&template[start..]);
    Ok(out)
}

/// Reads a brief template of the audit skill.
pub(super) fn template(root: &Path, name: &str) -> Done<String> {
    let path = root.join("skills/audit/references").join(name);
    Ok(crate::context::read_text(&path)?)
}

fn write_briefs(root: &Path, folder: &Path, groups: &[Vec<Assigned>]) -> Done {
    let template = template(root, "reviewer.md")?;
    for (files, number) in groups.iter().zip(1..) {
        let list: Vec<String> = files
            .iter()
            .map(|file| format!("  - `{}` ({} lines)", file.path, file.lines))
            .collect();
        let findings = folder.join(format!("findings-{number}.json"));
        let values = BTreeMap::from([
            ("GROUP", format!("{number} of {}", groups.len())),
            ("GROUP_NUMBER", number.to_string()),
            ("SNAPSHOT_DIR", folder.join("plugin").display().to_string()),
            ("FINDINGS_OUT", findings.display().to_string()),
            ("FILE_LIST", list.join("\n")),
        ]);
        write_text(
            &folder.join(format!("brief-{number}.md")),
            &fill(&template, &values)?,
        )?;
    }
    Ok(())
}

/// Finds the eval cases that show an effect of the target.
fn coverage(files: &Files, target: &str, scope: &Scope<'_>) -> Coverage {
    let whole_router = scope.full || (target == "bmode" && scope.playbook.is_empty());
    let reached: Vec<(&str, &[&str])> = TUNING_CASES
        .into_iter()
        .filter(|(playbook, _)| {
            whole_router
                || *playbook == scope.playbook
                || (scope.playbook.is_empty() && declared_skills(files, playbook).contains(target))
        })
        .collect();
    let cases: BTreeSet<&str> = reached
        .iter()
        .flat_map(|(_, cases)| *cases)
        .copied()
        .collect();
    let Ok(count @ 1..) = u8::try_from(cases.len()) else {
        return Coverage {
            note: "no eval coverage".to_owned(),
            ..Coverage::default()
        };
    };
    let weak = !whole_router && scope.playbook.is_empty();
    let names: Vec<String> = reached
        .iter()
        .map(|(name, _)| format!("{name}.md"))
        .collect();
    let names = names.join(", ");
    let note = if whole_router {
        format!("Reaches the tuning cases of {names} (other playbooks have no case).")
    } else if weak {
        format!("Weak coverage: declared by {names}; bmode reads it only as needed.")
    } else {
        format!("Reaches {}.md tuning cases.", scope.playbook)
    };
    Coverage {
        reachable: true,
        weak,
        cases: cases.into_iter().map(str::to_owned).collect(),
        note,
        model: "selected by bmode's eval playbook".to_owned(),
        attempts: ATTEMPTS.into(),
        cap_usd: CAP_USD,
        // An A/B run makes every attempt twice.
        worst_case_usd: 2.0 * f64::from(ATTEMPTS) * f64::from(count) * CAP_USD,
    }
}

#[cfg(test)]
mod tests {
    use std::collections::{BTreeMap, BTreeSet};

    use super::{close_names, fill};

    #[test]
    fn close_names_are_the_ones_that_difflib_picks() {
        let valid: BTreeSet<String> = ["sharpen", "sharper", "how", "audit", "sharp"]
            .map(str::to_owned)
            .into();
        assert_eq!(
            close_names("sharpn", &valid),
            ["sharpen", "sharp", "sharper"]
        );
        assert_eq!(close_names("zzz", &valid), [] as [&std::string::String; 0]);
    }

    #[test]
    fn a_value_does_not_fill_a_placeholder_in_another_value() {
        let values = BTreeMap::from([("A", "{{B}}".to_owned()), ("B", "b".to_owned())]);
        assert_eq!(fill("{{A}} {{B}}", &values).expect("filled"), "{{B}} b");
        fill("{{a b}}", &values).unwrap_err();
    }
}
