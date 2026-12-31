//! Finding, listing and hashing assets, and telling which installed copy applies.

use std::collections::BTreeMap;
use std::fs;
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use byte_stack_core::assets::{
    CheckRequest, DriftReport, Hosts, InstallHost, Kind, Manifest, Owner, RecordRequest, Recorded,
    Scalar, Source, WriteStatus, byte_stack_pins, cache_path_components, catalog, check_drift,
    collect_skill_hashes, diff_hashes, expand_playbook, find_pinned_cache_matches, is_capture_key,
    parse_frontmatter, parse_markdown, parse_scalar, parse_skill_list, plan_write,
    plugin_source_dir, record_manifest, render_playbook, resolve, scan_paths, unified_diff,
    validate_payload, validate_playbook_text, version_sort_key,
};
use byte_stack_core::fs_safe::AssetError;
use byte_stack_core::git::Git;
use byte_stack_core::proc::{EnvMap, Runner};
use byte_stack_core::safety::FixedError;
use serde_json::{Value, json};

use crate::common::{self, Temp};
use crate::cpu::is_fast;

const OLD: &str = "ba7edf0e1622";
const NEW: &str = "171f80800625";
const MARKER: &str = "SYNTHETICMARKERQX";

/// A versioned path of the plugin's cache, joined here so that no scanner takes this file for a pinned one.
fn pin(version: &str) -> String {
    ["plugins", "cache", "josh-skills", "byte-stack", version].join("/")
}

/// A home folder with Claude Code's and Codex's plugin folders, and a repo.
struct World(Temp);

impl World {
    fn new() -> Self {
        let temp = Temp::new();
        temp.write("repo/x", "");
        temp.write("home/x", "");
        common::git(&temp.path().join("repo"), &["init", "-q", "-b", "main"]);
        Self(temp)
    }

    fn at(&self, name: &str) -> PathBuf {
        self.0.path().join(name)
    }

    fn env(&self) -> EnvMap {
        let mut env = common::env();
        for name in [
            "CLAUDE_CONFIG_DIR",
            "CODEX_HOME",
            "GEMINI_HOME",
            "T3CODE_HOME",
        ] {
            env.remove(std::ffi::OsStr::new(name));
        }
        env.insert("HOME".into(), self.at("home").into());
        env
    }

    fn hosts(&self) -> Hosts {
        Hosts::new(&Runner::native(), &self.env(), Some(&self.at("repo")))
    }

    /// Installs a copy of the plugin and returns its bmode folder.
    fn install(&self, host: &str, version: &str, rule: &str) -> PathBuf {
        let root = format!("home/{host}/{}", pin(version));
        let name = json!({"name": "byte-stack", "version": version}).to_string();
        self.0
            .write(&format!("{root}/.claude-plugin/plugin.json"), &name);
        self.0
            .write(&format!("{root}/.codex-plugin/plugin.json"), &name);
        self.0.write(
            &format!("{root}/skills/how/SKILL.md"),
            "---\nname: how\n---\n# How\n\nHow text.\n",
        );
        self.0.write(
            &format!("{root}/skills/bmode/references/principles/principle-a.md"),
            "---\nuse-when: Now.\n---\n# A\n\nRule text.\n",
        );
        let skill = format!("{root}/skills/bmode");
        self.0.write(&format!("{skill}/SKILL.md"), "# bmode\n");
        self.0.write(
            &format!("{skill}/playbooks/shipping.md"),
            format!("# Shipping\n\nUse when: Land a change.\n\n{rule}\n"),
        );
        self.0
            .write(&format!("{skill}/references/brief.md"), "# Brief\n");
        self.0
            .write(&format!("{skill}/scripts/tool.py"), "print()\n");
        self.at(&skill)
    }

    fn register(&self, records: &Value) {
        let registry = json!({"version": 2, "plugins": {"byte-stack@josh-skills": records}});
        self.0.write(
            "home/.claude/plugins/installed_plugins.json",
            registry.to_string(),
        );
    }

    fn register_version(&self, version: &str) {
        let path = self.at(&format!("home/.claude/{}", pin(version)));
        self.register(&json!([{"scope": "user", "installPath": path, "version": version, "gitCommitSha": version}]));
    }

    fn check(
        &self,
        loaded: &Path,
        manifest: Option<&Path>,
        scan: Option<&[PathBuf]>,
    ) -> Result<DriftReport, AssetError> {
        let repo = self.at("repo");
        check_drift(
            &self.hosts(),
            &CheckRequest {
                cwd: &repo,
                loaded_root: loaded,
                manifest,
                scan,
                project: &repo,
            },
        )
    }

    fn record(&self, loaded: &Path, watch: &[PathBuf]) -> Result<Recorded, AssetError> {
        let repo = self.at("repo");
        let out = self.at("run/manifest.json");
        let request = RecordRequest {
            cwd: &repo,
            loaded_root: loaded,
            out: &out,
            watch,
            project: &repo,
            now: SystemTime::UNIX_EPOCH,
        };
        record_manifest(&self.hosts(), &request)
    }
}

fn find(
    world: &World,
    kind: Kind,
    key: &str,
    owner: &Path,
    bmode: &Path,
) -> Result<Option<(Source, PathBuf)>, AssetError> {
    let git = Git::new(Runner::native(), &world.env());
    resolve(
        &git,
        Some(&world.at("repo")),
        kind,
        key,
        &Owner::new(owner, bmode),
    )
}

#[test]
fn a_repo_file_wins_and_a_broken_one_never_falls_back() {
    let world = World::new();
    let bmode = world.install(".claude", OLD, "rule");
    let how = bmode.with_file_name("how");
    let source = |key| {
        find(&world, Kind::Playbooks, key, &bmode, &bmode)
            .map(|found| found.map(|(source, _)| source))
    };
    assert_eq!(source("shipping").unwrap(), Some(Source::Bundled));
    assert_eq!(source("absent").unwrap(), None);
    let repo_copy = world.0.write(
        "repo/.byte-stack/playbooks/shipping.md",
        "# Ours\n\nUse when: Ours.\n",
    );
    assert_eq!(source("shipping.md").unwrap(), Some(Source::Repo));
    // Another skill's assets sit one folder deeper.
    assert_eq!(
        find(&world, Kind::Playbooks, "shipping", &how, &bmode).unwrap(),
        None
    );
    world
        .0
        .write("repo/.byte-stack/references/how/guide.md", "# Guide\n");
    assert_eq!(
        find(&world, Kind::References, "guide", &how, &bmode)
            .unwrap()
            .unwrap()
            .0,
        Source::Repo
    );
    fs::remove_file(&repo_copy).unwrap();
    symlink("/etc/hostname", &repo_copy).unwrap();
    source("shipping").unwrap_err();
    fs::remove_file(&repo_copy).unwrap();
    fs::create_dir(&repo_copy).unwrap();
    source("shipping").unwrap_err();
}

#[test]
fn a_key_can_not_leave_its_folder() {
    let world = World::new();
    let bmode = world.install(".claude", OLD, "rule");
    for key in [
        "../SKILL.md",
        "/etc/passwd",
        "a//b.md",
        "./shipping.md",
        "a/../shipping.md",
        "",
        "a\\b.md",
        "a\0b",
    ] {
        for kind in [
            Kind::Playbooks,
            Kind::References,
            Kind::Scripts,
            Kind::Workflows,
        ] {
            let found = find(&world, kind, key, &bmode, &bmode);
            assert!(!matches!(found, Ok(Some(_))), "{key:?}");
        }
    }
}

#[test]
fn the_list_shows_what_works_and_names_what_does_not() {
    let world = World::new();
    let bmode = world.install(".claude", OLD, "rule");
    world.0.write(
        "repo/.byte-stack/playbooks/ours.md",
        "# Ours\n\nUse when: Ours.\n",
    );
    world
        .0
        .write("repo/.byte-stack/playbooks/broken.md", b"\xff\xfe");
    symlink(
        "/etc/hostname",
        world.at("repo/.byte-stack/playbooks/shipping.md"),
    )
    .unwrap();
    let git = Git::new(Runner::native(), &world.env());
    let list = catalog(
        &git,
        Some(&world.at("repo")),
        Kind::Playbooks,
        &Owner::new(&bmode, &bmode),
        None,
    )
    .unwrap();
    let entries: Vec<&str> = list.entries.keys().map(String::as_str).collect();
    assert_eq!(
        entries,
        ["ours.md"],
        "the broken repo file hides the bundled one"
    );
    assert_eq!(list.entries["ours.md"].trigger, "Ours.");
    let mut broken: Vec<&str> = list
        .broken
        .iter()
        .map(|broken| broken.key.as_str())
        .collect();
    broken.sort_unstable();
    assert_eq!(broken, ["broken.md", "shipping.md"]);
}

#[test]
fn frontmatter_is_flat_and_closed() {
    let front = parse_frontmatter("---\nname: x\nuse-when: \"Do: it\"\n---\nbody\n").unwrap();
    assert_eq!(
        (front.get("name"), front.body.as_str()),
        (Some("x"), "body")
    );
    assert_eq!(
        parse_markdown("# Title\n\nUse when: Now.\n").unwrap().title,
        "Title"
    );
    parse_frontmatter("---\nname: x\nbody\n").unwrap_err();
    let error = parse_frontmatter(&format!("---\n{MARKER}\n---\n")).unwrap_err();
    assert!(!error.message().contains(MARKER));
}

#[test]
fn a_scalar_is_one_value_on_one_line() {
    for (value, text) in [
        ("", ""),
        ("# note", ""),
        ("Sort files.", "Sort files."),
        ("Sort files. # note", "Sort files."),
        ("Sort files.\t# note", "Sort files."),
        ("issue#12 and C#", "issue#12 and C#"),
        ("it''s \"so\" 'odd' a:b -x", "it''s \"so\" 'odd' a:b -x"),
        ("''", ""),
        ("''''", "'"),
        ("'it''s #1: C:\\n'", "it's #1: C:\\n"),
        ("'Sort ''all'' # files' # don't", "Sort 'all' # files"),
        ("\"\"", ""),
        ("\"Fix #1: all\" # say \"when\"", "Fix #1: all"),
        ("\"Fix all\"\t#", "Fix all"),
        (r#""a \"b\" \\" # \"#, "a \"b\" \\"),
        (r#""\x41\u00e9\U0001F600\uD83D\uDE00""#, "Aé😀😀"),
        (
            r#""\0\a\b\t\n\v\f\r\e\ \/\N\_\L\P""#,
            "\0\x07\x08\t\n\x0b\x0c\r\x1b /\u{85}\u{a0}\u{2028}\u{2029}",
        ),
        ("\"a\tb\\\tc\"", "a\tb\tc"),
    ] {
        let found = parse_scalar(value);
        assert_eq!(found.as_ref().map(Scalar::as_str), Ok(text), "{value}");
    }
    for value in [
        "\"",
        "'",
        "\"no end",
        "'no end",
        "'it''s",
        "'it''",
        "\"no end\\\"",
        "\"no end\\",
        "\"no end # note",
        "\"a\" b",
        "\"a\"# note",
        "'a' b",
        "'a'# note",
        r#""\q""#,
        r#""\x4""#,
        r#""\x+4""#,
        r#""\xé""#,
        r#""\uD83D""#,
        r#""\uD83Dx""#,
        r#""\uD83D\u0041""#,
        r#""\uDE00""#,
        r#""\U00110000""#,
        "\"a\u{1}b\"",
        "|",
        ">-",
        "[a, b]",
        "{a: b}",
        "&a b",
        "*a",
        "!!str a",
        "@a",
        "`a`",
        "%a",
        "- a",
        "? a",
        "a: b",
        "a:",
    ] {
        assert!(parse_scalar(value).is_err(), "{value}");
    }
}

#[test]
fn a_repo_playbook_can_hold_a_value_that_yaml_refuses() {
    let world = World::new();
    let bmode = world.install(".claude", OLD, "rule");
    let owner = Owner::new(&bmode, &bmode);
    let repo = world.at("repo");
    let hosts = world.hosts();
    let load = |key: &str, value: &str| {
        let other = if key == "use-when" {
            ""
        } else {
            "use-when: Now.\n"
        };
        world.0.write(
            "repo/.byte-stack/playbooks/p.md",
            format!("---\n{other}{key}: {value}\n---\n# P\n"),
        );
        let list = catalog(hosts.git(), Some(&repo), Kind::Playbooks, &owner, None).unwrap();
        let trigger = list.entries.get("p.md").map(|entry| entry.trigger.clone());
        let expansion = expand_playbook(&hosts, &repo, "p", &owner, &repo);
        assert_eq!(trigger.is_some(), expansion.is_ok(), "{key}: {value}");
        trigger
    };
    for value in [
        "Deploy: ship the app",
        "Deploy:",
        "`deploy` the app",
        "@team deploys",
        ", deploy",
        "] deploy",
        "} deploy",
        "% deploy",
        "* deploy",
        "! deploy",
        "& deploy",
        "> deploy",
        ">-",
        "|",
        "- deploy",
        "? deploy",
        "[deploy, ship]",
        "{deploy: ship}",
        "Deploy the app # note",
        "# note",
    ] {
        for key in ["description", "trigger"] {
            assert_eq!(load(key, value).as_deref(), Some("Now."), "{key}: {value}");
        }
        assert_eq!(load("use-when", value).as_deref(), Some(value));
    }
    for (value, text) in [
        ("'it's'", "it's"),
        ("'''", "'"),
        ("''\t#''", "'\t#'"),
        ("'a' # it's'", "a' # it's"),
        ("'it''s' # note", "it's"),
        ("\"Deploy: \\u00e9\" # note", "Deploy: é"),
    ] {
        assert_eq!(load("use-when", value).as_deref(), Some(text));
    }
    for value in [
        "'",
        "'no end",
        "\"no end",
        "\"a\" b",
        r#""\x41""#,
        "\"a\tb\"",
    ] {
        assert_eq!(load("description", value), None, "{value}");
    }
}

#[test]
fn skill_names_are_plain_slugs() {
    let list = parse_skill_list("how, arch-skills:review").unwrap();
    assert_eq!(
        (list[0].plugin.as_deref(), list[0].slug.as_str()),
        (None, "how")
    );
    assert_eq!(
        (list[1].plugin.as_deref(), list[1].slug.as_str()),
        (Some("arch-skills"), "review")
    );
    for bad in ["../x", "a/b", "a:b:c", "A", "a b", "how,,x", ":x"] {
        parse_skill_list(bad).unwrap_err();
    }
}

#[test]
fn a_playbook_expands_to_its_skills() {
    let world = World::new();
    let bmode = world.install(".claude", OLD, "rule");
    world.register_version(OLD);
    let owner = Owner::new(&bmode, &bmode);
    let repo = world.at("repo");
    let expand = |key| expand_playbook(&world.hosts(), &repo, key, &owner, &repo);
    let playbook = |skills: &str| {
        world.0.write(
            "repo/.byte-stack/playbooks/p.md",
            format!("---\nuse-when: Now.\nskills: {skills}\nprinciples: principle-a\n---\n# P\n"),
        )
    };
    playbook("how, absent");
    let expansion = expand("p").unwrap().unwrap();
    assert_eq!(
        expansion.skills[0].path.as_deref(),
        Some(bmode.with_file_name("how").join("SKILL.md").as_path())
    );
    assert_eq!(expansion.skills[1].path, None);
    assert!(expansion.inline(u64::MAX).unwrap().contains("Rule text."));
    playbook("../how");
    expand("p").unwrap_err();
    assert!(expand("absent").unwrap().is_none());
}

#[test]
fn a_principle_is_a_reference_card_that_a_repo_can_override() {
    let world = World::new();
    let bmode = world.install(".claude", OLD, "rule");
    world.register_version(OLD);
    let owner = Owner::new(&bmode, &bmode);
    let repo = world.at("repo");
    let expand = |names: &str| {
        world.0.write(
            "repo/.byte-stack/playbooks/p.md",
            format!("---\nuse-when: Now.\nprinciples: {names}\n---\n# P\n"),
        );
        expand_playbook(&world.hosts(), &repo, "p", &owner, &repo).map(Option::unwrap)
    };
    let bundled = bmode.join("references/principles/principle-a.md");

    // Only the card counts: a skill folder of the same name is not a principle.
    world.0.write(
        &format!("home/.claude/{}/skills/principle-b/SKILL.md", pin(OLD)),
        "# B\n\nSkill text.\n",
    );
    let expansion = expand("principle-a, byte-stack:principle-a, principle-b, other:principle-a");
    let expansion = expansion.unwrap();
    let paths: Vec<_> = expansion.skills.iter().map(|it| it.path.clone()).collect();
    assert_eq!(paths, [Some(bundled.clone()), Some(bundled), None, None]);
    let text = expansion.inline(u64::MAX).unwrap();
    assert!(text.contains("Rule text.") && !text.contains("use-when: Now.\n---\n# A"));
    assert!(!text.contains("Skill text."));

    let card = world.0.write(
        "repo/.byte-stack/references/principles/principle-a.md",
        "# A\n\nRepo rule.\n",
    );
    let expansion = expand("principle-a").unwrap();
    assert_eq!(expansion.skills[0].path.as_deref(), Some(card.as_path()));
    let text = expansion.inline(u64::MAX).unwrap();
    assert!(text.contains("Repo rule.") && !text.contains("Rule text."));

    // A broken override is an error. The bundled card never hides it.
    fs::remove_file(&card).unwrap();
    symlink(world.at("repo/x"), &card).unwrap();
    expand("principle-a").unwrap_err();
}

#[test]
fn an_old_loaded_copy_and_its_pins_are_drift() {
    let world = World::new();
    let old = world.install(".claude", OLD, "Merge when checks pass.");
    let new = world.install(".claude", NEW, "Run the check first.");
    fs::write(new.join("scripts/pr_review_status.py"), "print()\n").unwrap();
    fs::write(old.ancestors().nth(2).unwrap().join(".orphaned_at"), "1").unwrap();
    world.register_version(NEW);
    world.0.write(
        "run/prep.sh",
        format!("#!/bin/sh\nA='{}/scripts/tool.py'\n", old.display()),
    );
    let report = world.check(&old, None, Some(&[world.at("run")])).unwrap();
    assert!(report.has_drift() && report.loaded.orphaned);
    assert_eq!(report.drifts.len(), 1);
    assert_eq!(report.drifts[0].files.changed, ["playbooks/shipping.md"]);
    assert_eq!(
        report.drifts[0].files.added,
        ["scripts/pr_review_status.py"]
    );
    assert_eq!((report.pins.hits.len(), report.pins.hits[0].line), (1, 2));
    assert_eq!(report.to_json()["status"], "drift");
    // The copy that applies is clean.
    let report = world.check(&new, None, None).unwrap();
    assert!(!report.has_drift(), "{}", report.describe(true));
    assert_eq!(report.to_json()["status"], "ok");
}

#[test]
fn a_recorded_run_survives_the_cleanup_of_its_copy() {
    let world = World::new();
    let old = world.install(".claude", OLD, "Old.");
    world.register_version(OLD);
    let rules = world.0.write("AGENTS.md", "v1\n");
    let recorded = world.record(&old, std::slice::from_ref(&rules)).unwrap();
    assert!(matches!(recorded, Recorded::Written(..)));
    let manifest = world.at("run/manifest.json");
    assert_eq!(Manifest::load(&manifest).unwrap().host, InstallHost::Claude);
    assert!(
        !world
            .check(&old, Some(&manifest), None)
            .unwrap()
            .has_drift()
    );
    fs::write(&rules, "v2\n").unwrap();
    assert_eq!(
        world
            .check(&old, Some(&manifest), None)
            .unwrap()
            .watched
            .len(),
        1
    );
    fs::write(&rules, "v1\n").unwrap();
    world.install(".claude", NEW, "New.");
    world.register_version(NEW);
    fs::remove_dir_all(old.ancestors().nth(2).unwrap()).unwrap();
    let report = world.check(&old, Some(&manifest), None).unwrap();
    assert!(report.loaded.missing);
    assert_eq!(report.drifts[0].files.changed, ["playbooks/shipping.md"]);
}

#[test]
fn a_replaced_copy_can_not_be_recorded() {
    let world = World::new();
    let old = world.install(".claude", OLD, "Old.");
    world.install(".claude", NEW, "New.");
    world.register_version(NEW);
    assert!(matches!(
        world.record(&old, &[]).unwrap(),
        Recorded::Superseded(_)
    ));
    assert!(!world.at("run/manifest.json").exists());
}

#[test]
fn a_hostile_manifest_is_refused_without_an_echo() {
    let world = World::new();
    let old = world.install(".claude", OLD, "Old.");
    world.register_version(OLD);
    world.record(&old, &[]).unwrap();
    let path = world.at("run/manifest.json");
    let good: Value = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
    let keys: Vec<String> = good.as_object().unwrap().keys().cloned().collect();
    assert!(keys.len() > 5);
    for key in keys {
        let mut bad = good.clone();
        bad[&key] = json!([[MARKER]]);
        fs::write(&path, bad.to_string()).unwrap();
        let error = Manifest::load(&path).unwrap_err();
        assert!(!error.to_string().contains(MARKER), "{key}");
    }
    for bytes in [&b"{"[..], b"[]", b"\xff", b""] {
        fs::write(&path, bytes).unwrap();
        Manifest::load(&path).unwrap_err();
    }
}

#[test]
fn an_unreadable_registry_is_never_no_install() {
    let world = World::new();
    let old = world.install(".claude", OLD, "Old.");
    for text in ["{", "[]", "{\"version\": 2, \"plugins\": []}"] {
        world
            .0
            .write("home/.claude/plugins/installed_plugins.json", text);
        world.check(&old, None, None).unwrap_err();
    }
}

#[test]
fn a_project_install_wins_only_inside_its_project() {
    let world = World::new();
    let user = world.install(".claude", OLD, "User.");
    let project = world.install(".claude", NEW, "Project.");
    let root = |skill: &Path| skill.ancestors().nth(2).unwrap().to_path_buf();
    let records = |folder: PathBuf| {
        json!([
            {"scope": "user", "installPath": root(&user), "version": OLD},
            {"scope": "project", "projectPath": folder, "installPath": root(&project), "version": NEW},
        ])
    };
    world.register(&records(world.at("repo")));
    assert!(matches!(
        world.record(&user, &[]).unwrap(),
        Recorded::Superseded(_)
    ));
    world.register(&records(world.at("rep")));
    // The name of the other project only starts the same.
    assert!(matches!(
        world.record(&user, &[]).unwrap(),
        Recorded::Written(..)
    ));
}

#[test]
fn hashes_leave_out_made_files_and_name_every_change() {
    let folder = Temp::new();
    folder.write("SKILL.md", "x");
    folder.write("scripts/__pycache__/a.pyc", "x");
    let before = collect_skill_hashes(folder.path()).unwrap();
    assert_eq!(before.keys().collect::<Vec<_>>(), ["SKILL.md"]);
    folder.write("SKILL.md", "y");
    folder.write("references/a.md", "x");
    let diff = diff_hashes(&before, &collect_skill_hashes(folder.path()).unwrap());
    assert_eq!(
        (diff.changed, diff.added, diff.removed),
        (
            vec!["SKILL.md".to_owned()],
            vec!["references/a.md".to_owned()],
            vec![]
        )
    );
    collect_skill_hashes(&folder.path().join("references")).unwrap_err();
}

#[test]
fn pins_are_found_in_every_spelling() {
    let path = pin(OLD);
    for text in [
        format!("~/.claude/{path}/skills"),
        format!("X={path}"),
        path.replace('/', "\\"),
        path.replace('/', "\\\\"),
        path.replace('/', "//"),
        path.replace('/', "%2F"),
        path.replace('/', "\\/"),
    ] {
        let found = find_pinned_cache_matches(&text).unwrap();
        assert_eq!(found.len(), 1, "{text}");
        assert_eq!(
            (found[0].plugin.as_str(), found[0].version.as_str()),
            ("byte-stack", OLD),
            "{text}"
        );
    }
    for version in ["<version>", "*", "$VERSION", "${VERSION}"] {
        assert_eq!(
            find_pinned_cache_matches(&pin(version)).unwrap(),
            [],
            "{version}"
        );
    }
    assert_eq!(find_pinned_cache_matches(&format!("my{path}")).unwrap(), []);
    assert_eq!(
        cache_path_components(Path::new(&format!("/h/{path}/skills")))
            .unwrap()
            .2,
        OLD
    );
}

#[test]
fn a_pin_of_this_machine_is_told_from_another() {
    let world = World::new();
    let path = pin(OLD);
    let local = |text: String| byte_stack_pins(&world.hosts(), &text).unwrap();
    assert_eq!(
        local(format!("cat ~/.claude/{path}/x")),
        [(OLD.to_owned(), true)]
    );
    assert_eq!(
        local(format!("scp host:/srv/.claude/{path}/x .")),
        [(OLD.to_owned(), false)]
    );
    assert_eq!(
        local(format!(
            "ls ~/.claude/{}",
            path.replace("byte-stack", "byte-st*")
        ))
        .len(),
        1
    );
    assert_eq!(
        local(format!(
            "ls ~/.claude/{}",
            path.replace("byte-stack", "other")
        )),
        []
    );
}

#[test]
fn a_scan_reads_every_byte_and_counts_what_it_skips() {
    const CHUNK: usize = 1024 * 1024;
    let folder = Temp::new();
    let path = pin(OLD);
    let scan = || scan_paths(&[folder.path().to_path_buf()], None).unwrap();
    let outside = Temp::new();
    symlink(outside.write("o.sh", &path), folder.path().join("link.sh")).unwrap();
    folder.write("placeholder.md", pin("<version>"));
    folder.write("exact.bin", vec![b'a'; CHUNK]);
    let clean = scan();
    assert_eq!((clean.hits.len(), clean.skipped_unscannable), (0, 1));
    // Files that are binary, huge or logs hide nothing, and neither does the border between two chunks.
    folder.write("blob.bin", [b"\0\xff\n", path.as_bytes()].concat());
    folder.write("run.log", &path);
    for shift in [0, 1, path.len() / 2, path.len() - 1, path.len()] {
        let mut text = vec![b'a'; CHUNK - shift - 1];
        text.push(b'\n');
        text.extend(path.as_bytes());
        folder.write(&format!("border-{shift}"), text);
    }
    let lines: BTreeMap<String, usize> = scan()
        .hits
        .into_iter()
        .map(|hit| {
            (
                hit.path.file_name().unwrap().to_string_lossy().into_owned(),
                hit.line,
            )
        })
        .collect();
    let expected = [
        ("blob.bin", 2),
        ("border-0", 2),
        ("border-1", 2),
        ("border-24", 2),
        ("border-48", 2),
        ("border-49", 2),
        ("run.log", 1),
    ];
    assert_eq!(path.len(), 49);
    assert_eq!(
        lines,
        expected.map(|(name, line)| (name.to_owned(), line)).into()
    );
    scan_paths(&[folder.path().join("absent")], None).unwrap_err();
}

#[test]
fn versions_sort_by_number() {
    let mut versions = ["1.10.0", "unknown", "1.9.2", "1.9"];
    versions.sort_by_key(|version| version_sort_key(version));
    assert_eq!(versions, ["unknown", "1.9", "1.9.2", "1.10.0"]);
}

#[test]
fn a_plugin_source_stays_below_the_clone() {
    let clone = Temp::new();
    let list = json!({"plugins": [
        {"name": "good", "source": "./plugins/good"},
        {"name": "up", "source": "../x"},
        {"name": "url", "source": {"source": "github"}},
    ]});
    clone.write(".claude-plugin/marketplace.json", list.to_string());
    assert_eq!(
        plugin_source_dir(clone.path(), "good").unwrap(),
        PathBuf::from("plugins/good")
    );
    for name in ["up", "url", "absent"] {
        assert_eq!(plugin_source_dir(clone.path(), name), None);
    }
}

fn payload(changes: &Value) -> Value {
    let mut data = json!({
        "schema_version": 1,
        "kind": "playbooks",
        "key": "release-notes.md",
        "title": "Release notes",
        "use_when": "Prepare release notes for a tagged version.",
        "prerequisites": ["Clean working tree on main"],
        "steps": [
            "Find the previous annotated tag with git describe --tags --abbrev=0",
            "Group commits since that tag into features and fixes",
        ],
        "verification": ["Confirm every cited commit exists in git log"],
        "guardrails": ["Never push tags without maintainer confirmation"],
    });
    for (key, value) in changes.as_object().unwrap() {
        if value.is_null() {
            data.as_object_mut().unwrap().shift_remove(key);
        } else {
            data[key] = value.clone();
        }
    }
    data
}

#[test]
fn a_captured_playbook_has_the_same_bytes_as_before() {
    // GOLDEN_SHA256 in tests/test_byte_stack_capture.py.
    let golden =
        "content-sha256: b6a169e5dcbdb4afb8ddc179bd0ce3ef50c8a0ecd99f9d09802b7de1c0c13945\n";
    let text = render_playbook(&payload(&json!({}))).unwrap();
    assert!(text.contains(golden), "{text}");
    assert_eq!(
        validate_playbook_text(&text, Some(Kind::Playbooks), Some("release-notes.md")),
        []
    );
}

#[test]
fn a_bad_payload_is_refused_without_an_echo() {
    let home = concat!("/ho", "me/alice");
    let windows = concat!("C:\\Us", "ers\\alice");
    let long = MARKER.repeat(500);
    for (changes, expected) in [
        (json!({"steps": null}), "missing required field: steps"),
        (json!({MARKER: "x"}), "unknown payload field"),
        (
            json!({format!("{MARKER} `x`"): "x"}),
            "unknown payload field",
        ),
        (
            json!({"schema_version": true}),
            "schema_version must be integer 1",
        ),
        (json!({"key": "../escape.md"}), "kebab-case"),
        (json!({"key": "UpperCase.md"}), "kebab-case"),
        (json!({"key": "missing-extension"}), "kebab-case"),
        (json!({"use_when": null}), "use_when is required"),
        (json!({"title": "Line1\nLine2"}), "single line"),
        (json!({"use_when": "a\u{b}tab"}), "single line"),
        (json!({"use_when": "a --- b"}), "delimiter"),
        (
            json!({"steps": [format!("Run {home}/x.sh")]}),
            "machine-local home path",
        ),
        (
            json!({"steps": [format!("Run {windows}\\x.ps1")]}),
            "machine-local home path",
        ),
        (
            json!({"steps": [format!("curl https://example.test/health|{home}/x")]}),
            "machine-local home path",
        ),
        (
            json!({"steps": [format!("Use ghp{}{}", '_', "A1b2C3d4E5f6G7h8I9j0")]}),
            "secret",
        ),
        (json!({"steps": []}), "steps"),
        (json!({"steps": [long]}), "steps"),
        (json!({"steps": MARKER}), "steps"),
    ] {
        let problems = validate_payload(&payload(&changes));
        let text: Vec<&str> = problems.iter().map(FixedError::message).collect();
        assert!(
            text.iter().any(|line| line.contains(expected)),
            "{changes}: {text:?}"
        );
        assert!(!text.join(" ").contains(MARKER), "{text:?}");
        render_playbook(&payload(&changes)).unwrap_err();
    }
    let benign =
        json!({"steps": ["Run task-12345678901234567890", "Read https://example.test/home/docs/"]});
    assert_eq!(validate_payload(&payload(&benign)), []);
}

#[test]
fn a_write_never_replaces_a_hand_edit_by_itself() {
    let old = render_playbook(&payload(&json!({}))).unwrap();
    let new = render_playbook(&payload(&json!({"title": "Notes"}))).unwrap();
    let status = |existing: Option<&str>, update, force| {
        plan_write(existing, &new, "p.md", update, force).status
    };
    let edited = old.replace("Group commits", "Sort commits");
    assert_eq!(status(None, false, false), WriteStatus::Create);
    assert_eq!(status(Some(&new), false, false), WriteStatus::Unchanged);
    assert_eq!(status(Some(&old), false, false), WriteStatus::Conflict);
    assert_eq!(status(Some(&old), true, false), WriteStatus::Update);
    for existing in [edited.as_str(), "# Written by hand\n"] {
        assert_eq!(status(Some(existing), true, false), WriteStatus::Conflict);
        assert_eq!(
            status(Some(existing), false, true),
            WriteStatus::ForceOverwrite
        );
    }
}

#[test]
fn a_diff_is_one_that_git_applies() {
    let old: String = (1..=30).fold(String::new(), |text, line| text + &format!("line {line}\n"));
    let new = old
        .replace("line 3\n", "line three\n")
        .replace("line 20\n", "")
        + "end";
    let repo = Temp::new();
    repo.write("f", &old);
    repo.write("d.patch", unified_diff(&old, &new, "a/f", "b/f"));
    common::git(repo.path(), &["init", "-q"]);
    common::git(repo.path(), &["apply", "d.patch"]);
    assert_eq!(fs::read_to_string(repo.path().join("f")).unwrap(), new);
    assert_eq!(unified_diff(&old, &old, "a", "b"), "");
}

#[test]
fn long_text_takes_linear_time() {
    for piece in [
        "plugins/cache/",
        "/",
        "\\",
        "a/",
        "plugins/cache/a/b",
        "%2F",
        "$HOME/",
    ] {
        let text = piece.repeat(100_000 / piece.len());
        is_fast(piece, || find_pinned_cache_matches(&text).unwrap());
    }
    let (old, new) = ("a\nb\n".repeat(3000), "b\nc\na\n".repeat(2000));
    is_fast("diff", || unified_diff(&old, &new, "a", "b"));
    is_fast("frontmatter", || {
        parse_frontmatter(&format!("---\n{}", "a: b\n".repeat(20_000))).unwrap_err()
    });
}

#[test]
fn a_frontmatter_key_is_never_repeated() {
    let marker = MARKER.to_lowercase();
    let golden = render_playbook(&payload(&json!({}))).unwrap();
    for name in [marker.clone(), format!("{marker}-key")] {
        let text = golden.replacen("---\n", &format!("---\n{name}: 1\n"), 1);
        let problems = validate_playbook_text(&text, None, None);
        let lines: Vec<&str> = problems.iter().map(FixedError::message).collect();
        assert!(lines.contains(&"unknown frontmatter key"), "{lines:?}");
        assert!(!lines.join(" ").contains(&marker), "{lines:?}");

        let twice = format!("---\n{name}: 1\n{name}: 2\n---\nbody\n");
        let error = parse_frontmatter(&twice).unwrap_err();
        assert_eq!(error.message(), "duplicate frontmatter key");
        let problems = validate_playbook_text(&twice, None, None);
        assert!(!format!("{problems:?}").contains(&marker), "{problems:?}");
    }
}

#[test]
fn a_captured_key_is_a_kebab_case_markdown_path() {
    for key in ["a.md", "deploy/release-notes.md"] {
        assert!(is_capture_key(key), "{key}");
    }
    let long = format!("{}.md", "a".repeat(118));
    for key in [
        "", ".md", "A.md", "a.txt", "../a.md", "/a.md", "a b.md", "a.md\n", &long,
    ] {
        assert!(!is_capture_key(key), "{key}");
    }
}
