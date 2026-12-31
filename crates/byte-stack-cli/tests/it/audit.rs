//! `audit` from the plan to the end of a removal, in a small copy of the plugin's source.

use std::fs;
use std::path::PathBuf;

use byte_stack_cli::Context;
use serde_json::{Value, json};

use crate::harness::{bmode, context, tool};
use crate::temp::{Temp, git};

const ORPHAN: &str = "plugins/byte-stack/skills/alpha/references/orphan.md";

struct Audit {
    repo: Temp,
    context: Context,
    /// The run folder, outside the repository.
    run: Temp,
}

impl Audit {
    /// Plans an audit of a skill with one reference that nothing uses.
    fn plan() -> Self {
        let repo = Temp::new();
        let plugin = "plugins/byte-stack";
        repo.write(
            &format!("{plugin}/.claude-plugin/plugin.json"),
            r#"{"name": "byte-stack", "version": "0.1.0"}"#,
        );
        for skill in ["audit", "bmode"] {
            repo.write(
                &format!("{plugin}/skills/{skill}/SKILL.md"),
                format!("---\nname: {skill}\ndescription: Helper.\n---\nA skill.\n"),
            );
        }
        for name in ["reviewer.md", "refuter.md"] {
            let text = fs::read_to_string(bmode().join("../audit/references").join(name));
            repo.write(
                &format!("{plugin}/skills/audit/references/{name}"),
                text.expect("a brief of the audit skill"),
            );
        }
        repo.write(
            &format!("{plugin}/skills/alpha/SKILL.md"),
            "---\nname: alpha\ndescription: Alpha skill.\n---\nDo the work.\n",
        );
        repo.write(ORPHAN, "# Orphan\n");
        repo.write("tests/test_byte_stack_routing.py", "");
        repo.write("tests/test_sample.py", PASSING);
        repo.write("scripts/verify.sh", "echo tests/test_sample.py\n");
        repo.commit_all();
        let mut context = context(repo.path());
        context.bmode_dir = Some(repo.path().join(plugin).join("skills/bmode"));
        let run = Temp::new();
        let audit = Self { repo, context, run };
        let out = audit.folder();
        audit.tool(0, &["plan", "alpha", "--approve", "--out", &out]);
        audit.run.write(
            "out/tests-before.log",
            "Ran 1 test in 0.001s\n\nOK\n=== end of the log, 25 bytes ===\n",
        );
        audit
    }

    fn folder(&self) -> String {
        let folder: PathBuf = self.run.path().join("out");
        folder.to_str().expect("a plain path").to_owned()
    }

    fn tool(&self, code: i32, args: &[&str]) -> String {
        let args = [&["audit"], args].concat();
        tool(&self.context, code, &args).err
    }

    fn json(&self, name: &str) -> Value {
        let bytes = fs::read(self.run.path().join("out").join(name)).expect("a state file");
        serde_json::from_slice(&bytes).expect("JSON")
    }

    fn has_orphan(&self) -> bool {
        self.repo.path().join(ORPHAN).exists()
    }
}

const PASSING: &str =
    "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n";

#[test]
fn an_approved_removal_that_keeps_the_tests_green_stays() {
    let audit = Audit::plan();
    let run = audit.folder();
    audit.tool(0, &["report", &run]);
    audit.tool(0, &["apply", &run]);
    assert!(!audit.has_orphan());
    audit.tool(0, &["settle", &run]);
    assert!(!audit.has_orphan());
    assert_eq!(audit.json("apply.json")["reverted"], false);
}

#[test]
fn a_removal_that_breaks_a_test_is_put_back() {
    let audit = Audit::plan();
    let run = audit.folder();
    audit.tool(0, &["report", &run]);
    audit.tool(0, &["apply", &run]);
    audit.repo.write(
        "tests/test_sample.py",
        PASSING.replace("pass", "self.fail()"),
    );
    audit.tool(0, &["settle", &run]);
    assert!(audit.has_orphan());
    assert_eq!(audit.json("apply.json")["reverted"], true);
}

#[test]
fn a_removal_is_put_back_when_the_tests_can_not_run() {
    let audit = Audit::plan();
    let run = audit.folder();
    audit.tool(0, &["report", &run]);
    let verify = audit.repo.write("scripts/verify.sh", "exit 0\n");
    let refusal = audit.tool(2, &["apply", &run]);
    assert!(refusal.contains("tests could not run"), "{refusal}");
    assert!(audit.has_orphan());

    fs::write(&verify, "echo tests/test_sample.py\n").expect("the script");
    audit.tool(0, &["apply", &run]);
    fs::write(&verify, "exit 0\n").expect("the script");
    audit.tool(0, &["settle", &run]);
    let state = audit.json("apply.json");
    assert_eq!(state["tests_could_not_run"], true);
    assert_eq!(state["reverted"], true);
    assert!(audit.has_orphan());
}

#[test]
fn a_target_that_changed_after_the_audit_is_not_removed() {
    let audit = Audit::plan();
    let run = audit.folder();
    audit.tool(0, &["report", &run]);
    audit
        .repo
        .write(ORPHAN, "# Orphan\n\nSomebody needs this now.\n");
    git(audit.repo.path(), &["commit", "-qam", "use it"]);
    audit.tool(2, &["apply", &run]);
    assert!(audit.has_orphan());
}

#[test]
fn a_finding_counts_only_with_a_quote_that_is_at_its_line() {
    let finding = |quote: &str, line: i64| {
        json!({
            "group": 1, "status": "COMPLETE",
            "findings": [{
                "kind": "broken flow", "severity": "Medium", "confidence": "high",
                "path": "skills/alpha/SKILL.md", "line": line, "quote": quote,
                "claim": "The step has no result.", "proposed": "Name the result.",
            }],
        })
    };
    let audit = Audit::plan();
    let run = audit.folder();
    let is_proven = |quote: &str, line: i64| {
        let name = "out/findings-1.json";
        audit.run.write(name, finding(quote, line).to_string());
        audit.tool(0, &["report", &run]);
        let found = audit.json("findings.json");
        let found = found["findings"].as_array().expect("a list");
        let judged = found.iter().find(|one| one["evidence"] == "judgment");
        judged.expect("the finding")["status"] != "unverified"
    };
    assert!(is_proven("Do the work.", 5));
    assert!(!is_proven("Do the work.", 4));
    // Almost every line has a quote this short, so it shows nothing.
    assert!(!is_proven("work.", 5));
}

#[test]
fn a_plan_reports_how_hosts_invoke_the_skill() {
    let audit = Audit::plan();
    let checks = audit.json("static.json");
    assert_eq!(
        checks["model_invocable_description_chars"],
        checks["total_description_chars"]
    );
    let found: Vec<_> = checks["findings"]
        .as_array()
        .expect("a list")
        .iter()
        .filter(|item| item["kind"] == "invocation")
        .map(|item| (item["path"].as_str(), item["severity"].as_str()))
        .collect();
    // `alpha` says nothing about its invocation and has no Codex metadata.
    assert_eq!(found, [(Some("skills/alpha/SKILL.md"), Some("Low")); 2]);
}
