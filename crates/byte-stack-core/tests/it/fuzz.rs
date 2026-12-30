//! A guard that panics lets everything through, so no text may make a reader panic.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

use byte_stack_core::assets::{
    Kind, find_pinned_cache_matches, lookup_key, parse_frontmatter, parse_markdown,
    parse_skill_list, unified_diff, validate_playbook_text, version_sort_key,
};
use byte_stack_core::claims::{FactKind, facts, parse_claims, parse_verdicts, quote_found};
use byte_stack_core::hook::HookInput;
use byte_stack_core::proc::EnvMap;
use byte_stack_core::report::{ReportSpec, check_report, summary_block};
use byte_stack_core::safety::Sanitizer;
use byte_stack_core::shell::{
    ShellContext, check_argv, mutated_paths, parse_gh_api, parse_gh_post, parse_simple_commands,
    pipelines, sed_written_text, tokenize,
};

const PIECES: &[&str] = &[
    " ",
    " ",
    " ",
    "\n",
    "\t",
    "\r\n",
    "'",
    "\"",
    "\\",
    "`",
    "$",
    "$(",
    "${",
    "}",
    ")",
    "(",
    "|",
    "||",
    "&",
    "&&",
    ";",
    ";;",
    "<",
    "<<",
    "<<-EOF\n",
    "EOF\n",
    ">",
    ">|",
    "2>&1",
    "=",
    "-",
    "--",
    "-e",
    "-X",
    "-é",
    "--body",
    "--body-file",
    "gh",
    "api",
    "issue",
    "create",
    "git",
    "grep",
    "jq",
    "rg",
    "sed",
    "s/a/b/w x",
    "tee",
    "bash",
    "-c",
    "env",
    "xargs",
    "sudo",
    "cd",
    "mv",
    "x",
    "é",
    "٢",
    "\u{1f600}",
    "\u{0}",
    "\u{2028}",
    "1.2.3",
    "1.5 ms",
    "#",
    "#12",
    "a/b#3",
    "src/a.rs:4",
    "8ae0bf3",
    "https://a.b/c",
    "/",
    "~",
    "..",
    "plugins/cache/",
    "CLAIM",
    "CHECK",
    "QUOTE",
    "TEXT",
    "PROPOSED",
    "JUDGEMENT",
    "NO CLAIMS",
    "---\n",
    ":",
    ",",
    "[",
    "]",
    "{",
    "## Summary\n",
    "```json\n",
    "```\n",
    "````markdown\n",
    "**Status:** ",
    "-----BEGIN PRIVATE KEY-----",
    "+",
    "@@ ",
    "*",
    "?",
    "!",
    "if",
    "then",
    "fi",
    "for",
    "do",
    "done",
];

/// A fixed sequence, so that a failure repeats.
struct Random(u64);

impl Random {
    fn below(&mut self, limit: usize) -> usize {
        self.0 = self
            .0
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        let high = usize::try_from(self.0 >> 33).expect("31 bits");
        high % limit
    }

    fn text(&mut self) -> String {
        (0..self.below(14))
            .map(|_| PIECES[self.below(PIECES.len())])
            .collect()
    }
}

fn read_everything(text: &str, other: &str) {
    let context = ShellContext {
        cwd: Some("/work".into()),
        home: Some(PathBuf::from("/h")),
    };
    if let Ok(tokens) = tokenize(text) {
        drop(pipelines(&tokens));
    }
    if let Ok(analysis) = parse_simple_commands(text, &context) {
        drop(mutated_paths(&analysis));
        for command in &analysis.commands {
            for skip in 0..command.argv.len().min(3) {
                let args = &command.argv[skip..];
                drop((
                    parse_gh_post(args),
                    parse_gh_api(args),
                    sed_written_text(args),
                ));
            }
        }
    }
    for form in [
        "",
        "git grep ",
        "rg ",
        "jq ",
        "gh api ",
        "git merge-base --is-ancestor ",
    ] {
        if let Ok(check) = check_argv(&format!("{form}{text}")) {
            drop(check.without_files(Path::new("/work"), &[Path::new("/work/x")]));
        }
    }
    let names = BTreeSet::from(["x".to_owned()]);
    drop(facts(text, &FactKind::FILE, &names));
    drop((
        parse_claims(text, &names),
        parse_verdicts(text),
        quote_found(text, 1, other),
    ));
    drop((
        parse_frontmatter(text),
        parse_markdown(text),
        parse_skill_list(text),
        find_pinned_cache_matches(text),
    ));
    drop((
        lookup_key(Kind::References, text),
        version_sort_key(text),
        validate_playbook_text(text, None, None),
    ));
    drop(unified_diff(text, other, "a", "b"));
    drop(HookInput::parse(text.as_bytes(), &EnvMap::new()));
    let _ = summary_block(&text.lines().collect::<Vec<_>>());
    if let Ok(spec) = ReportSpec::parse(text) {
        drop(check_report("scout", other, &spec, &names));
    }
    let clean = Sanitizer::new(Some(Path::new("/work")), None, &[]);
    drop(clean.redact_diff(text));
    let out = clean.clean(text);
    assert!(!clean.is_sensitive(&out), "{out:?}");
}

#[test]
fn no_text_makes_a_reader_panic() {
    let threads: Vec<_> = (0..8)
        .map(|seed| {
            std::thread::spawn(move || {
                let mut random = Random(seed);
                for round in 0..600 {
                    let (text, other) = (random.text(), random.text());
                    let run = || read_everything(&text, &other);
                    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(run));
                    assert!(
                        result.is_ok(),
                        "seed {seed}, round {round}: {text:?} and {other:?}"
                    );
                }
            })
        })
        .collect();
    for thread in threads {
        thread.join().expect("no panic");
    }
}
