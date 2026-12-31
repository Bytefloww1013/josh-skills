//! The summary block and the checks of a delegate's report.

use std::collections::BTreeSet;
use std::path::Path;

use byte_stack_core::report::{
    ReportSpec, SUMMARY_MAX, SummaryBlock, SummaryProblem, check_report, report_summary,
    summary_block,
};

use crate::common::Temp;
use crate::cpu::is_fast;

const MARKER: &str = "SYNTHETICMARKERQX";
const TEMPLATE: &str = "# Brief

````markdown
# Implementation report

**Status:** DONE | BLOCKED

## Summary

- **Memory:** searched \"<query>\" in <project>: <ids used, or no match> | tools unavailable

## 1. Files changed

## 4. Principles, only the ones you read

````
";
const REPORT: &str = "# Implementation report

**Status:** DONE

## Summary

- Changed the pool in src/db.rs:4.
- **Memory:** searched \"pool\" in cache: no match

## 1. Files changed

src/db.rs

## 4. Principles

principle-laziness-protocol
";

fn check(role: &str, report: &str) -> Vec<String> {
    let installed = BTreeSet::from(["principle-laziness-protocol".to_owned()]);
    check_report(
        role,
        report,
        &ReportSpec::parse(TEMPLATE).expect("a template"),
        &installed,
    )
}

#[test]
fn a_block_is_found_outside_fences_only() {
    let report = [
        "````markdown",
        "## Summary",
        "quoted",
        "```",
        "## Summary",
        "````",
        "## Summary",
        "real",
        "## Next",
    ];
    assert_eq!(
        summary_block(&report),
        Ok(SummaryBlock { first: 7, last: 8 })
    );
    assert_eq!(summary_block(&report[..6]), Err(SummaryProblem::Missing));
    assert_eq!(
        summary_block(&["## Summary of it", "x"]),
        Err(SummaryProblem::Missing)
    );
    let sized = |lines: usize| {
        let mut report = vec!["## Summary".to_owned(), String::new()];
        report.extend((0..lines).map(|line| format!("line {line}")));
        report.extend([String::new(), "## Next".to_owned()]);
        summary_block(&report)
    };
    sized(SUMMARY_MAX).unwrap();
    assert_eq!(
        sized(SUMMARY_MAX + 1),
        Err(SummaryProblem::TooLong(SUMMARY_MAX + 1))
    );
    sized(0).unwrap_err();
}

#[test]
fn only_a_report_file_has_a_summary() {
    let folder = Temp::new();
    let text = "# R\n\n## Summary\n\nDone.\r\n\n## Files\n";
    folder.write("runs/a/report.md", text);
    folder.write("notes/report.md", text);
    folder.write("runs/a/report.txt", text);
    folder.write(
        "runs/a/huge.md",
        format!("{text}{}", "x\n".repeat(1_000_001)),
    );
    let found = report_summary(Path::new("runs/a/report.md"), folder.path()).expect("a summary");
    assert_eq!(
        found.lines[found.block.first - 1..found.block.last],
        ["## Summary", "", "Done."]
    );
    for other in [
        "notes/report.md",
        "runs/a/report.txt",
        "runs/a/huge.md",
        "runs/a/absent.md",
    ] {
        assert_eq!(
            report_summary(Path::new(other), folder.path()),
            None,
            "{other}"
        );
    }
}

#[test]
fn a_whole_report_passes_and_each_fault_is_named() {
    assert_eq!(check("implementor", REPORT), Vec::<String>::new());
    for (from, to, expected) in [
        (
            "## 1. Files changed",
            "## Files",
            "missing heading: ## 1. Files changed",
        ),
        ("## Summary", "## Overview", "missing heading: ## Summary"),
        ("**Status:** DONE", "Status: DONE", "no **Status:** line"),
        (
            "**Status:** DONE",
            "**Status:** SYNTHETICMARKERQX",
            "Status is not one of DONE, BLOCKED",
        ),
        (
            "src/db.rs:4",
            "the pool",
            "no path:line place anywhere in the report",
        ),
        (
            "principle-laziness-protocol",
            "principle-made-up",
            "unknown principle principle-made-up",
        ),
        (
            "- **Memory:** searched \"pool\" in cache: no match\n",
            "",
            "no **Memory:** line",
        ),
        (
            "searched \"pool\" in cache: no match",
            "searched \"<query>\" in cache: no match",
            "no valid answer",
        ),
        (
            "searched \"pool\" in cache: no match",
            "SYNTHETICMARKERQX",
            "no valid answer",
        ),
    ] {
        let problems = check("implementor", &REPORT.replacen(from, to, 1));
        assert_eq!(problems.len(), 1, "{to}: {problems:?}");
        assert!(problems[0].contains(expected), "{problems:?}");
        assert!(!problems[0].contains(MARKER), "{problems:?}");
    }
}

#[test]
fn a_blocked_report_needs_no_place() {
    let blocked = REPORT
        .replace("**Status:** DONE", "**Status:** BLOCKED")
        .replace("src/db.rs:4", "it");
    assert_eq!(check("implementor", &blocked), Vec::<String>::new());
}

#[test]
fn a_docs_refuter_answers_every_finding_in_order() {
    let with = |list: &str| {
        check(
            "docs-review-refuter",
            &format!("{REPORT}\n```json\n{list}\n```\n"),
        )
    };
    let good = r#"{"index": 0, "verdict": "upheld", "evidence": "src/db.rs:4"}"#;
    assert_eq!(with(&format!("[{good}]")), Vec::<String>::new());
    for bad in [
        "{".to_owned(),
        "{}".to_owned(),
        format!("[{good}, {good}]"),
        format!("[{}]", good.replace("upheld", "maybe")),
        format!("[{}]", good.replace(":4", "")),
    ] {
        assert_eq!(with(&bad).len(), 1, "{bad}");
    }
}

#[test]
fn the_shipped_templates_can_be_read() {
    let folder = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../plugins/byte-stack/skills/bmode/references/briefs");
    for role in [
        "scout",
        "reviewer",
        "implementor",
        "gen-issue-decider",
        "docs-review-finder",
        "docs-review-refuter",
    ] {
        let text = std::fs::read_to_string(folder.join(role).with_extension("md")).expect(role);
        let spec = ReportSpec::parse(&text).expect(role);
        assert!(
            !spec.headings.is_empty() && spec.values.len() > 1,
            "{role}: {spec:?}"
        );
    }
    ReportSpec::parse("no template").unwrap_err();
}

#[test]
fn long_text_takes_linear_time() {
    for piece in [
        "a",
        "a.",
        "a/",
        "principle-a",
        "principle-",
        "- **Memory:** ",
        "\n",
        "```\n",
        "searched \"",
    ] {
        let text = format!("{REPORT}{}", piece.repeat(200_000 / piece.len()));
        is_fast(piece, || check("scout", &text));
    }
}

#[test]
fn a_reviewer_names_a_place_also_when_nothing_was_found() {
    let template = TEMPLATE.replace("DONE | BLOCKED", "PASS | FAIL");
    let spec = ReportSpec::parse(&template).expect("a template");
    let installed = BTreeSet::from(["principle-laziness-protocol".to_owned()]);
    let report = REPORT.replace("DONE", "PASS");
    let empty = report.replace("src/db.rs:4", "the pool") + "\nNo findings.\n";
    assert_eq!(
        check_report("reviewer", &report, &spec, &installed),
        Vec::<String>::new()
    );
    assert_eq!(check_report("reviewer", &empty, &spec, &installed).len(), 1);
}
