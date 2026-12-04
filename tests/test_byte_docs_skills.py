"""Run from any directory with python3 tests/test_byte_docs_skills.py.

Covers the byte-docs-glossary, byte-docs-review and byte-docs-add skills: their shared helpers, the quote check and its path
guards, the review bundle, the glossary checks and harvests, and the overlap check. Each test copies the skill it runs into a
temporary folder, as `npx skills add --copy` does, so a script can reach only its own skill's files.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CUSTOM = ROOT / "skills/Custom"
SKILLS = ("byte-docs-glossary", "byte-docs-review", "byte-docs-add")

GLOSSARY = """# Widget Shop

A shop that sells widgets by the crate.

## Language

### Stock

**Crate**:
A sealed box of twelve **Widgets**, the only unit the
shop sells.
_Avoid_: box, carton (a carton holds six)

**Widget**:
One item inside a **Crate**, never sold alone.

### Orders

**Order**:
A request for one or more **Crates**, paid before it ships.
_Avoid_: purchase
"""


class SkillTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.repo = self.temp / "repo with spaces"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.skills = self.temp / "installed"
        for name in SKILLS:
            shutil.copytree(CUSTOM / name, self.skills / name)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True)

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def commit(self, message="change"):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def run_script(self, skill, script, *args, code=0, env=None):
        result = subprocess.run(
            [sys.executable, "-I", self.skills / skill / "scripts" / script, *map(str, args)],
            cwd=self.repo, capture_output=True, text=True, env=env,
        )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result


class SharedFilesTests(unittest.TestCase):
    def test_shared_helpers_are_identical_copies(self):
        common = {(CUSTOM / s / "scripts/docs_common.py").read_bytes() for s in SKILLS}
        self.assertEqual(len(common), 1)
        self.assertEqual(
            (CUSTOM / "byte-docs-review/scripts/quote_check.py").read_bytes(),
            (CUSTOM / "byte-docs-glossary/scripts/quote_check.py").read_bytes(),
        )

    def test_skill_files_name_only_files_that_exist(self):
        for skill in SKILLS:
            text = (CUSTOM / skill / "SKILL.md").read_text(encoding="utf-8")
            front = re.match(r"---\nname: (.+)\ndescription: (.+)\nargument-hint: (.+)\n---\n", text)
            self.assertIsNotNone(front, skill)
            self.assertEqual(front.group(1), skill)
            for ref in set(re.findall(r"(references/[\w.-]+\.md|scripts/[\w.-]+\.py)", text)):
                self.assertTrue((CUSTOM / skill / ref).is_file(), f"{skill}: {ref}")
            for ref in set(re.findall(r"`([\w.-]+\.md)`, beside this brief", "".join(
                    p.read_text() for p in (CUSTOM / skill).glob("references/*.md")))):
                self.assertTrue((CUSTOM / skill / "references" / ref).is_file(), f"{skill}: {ref}")


class HelpTests(SkillTest):
    def test_every_script_prints_usage_and_writes_no_bytecode(self):
        for skill in SKILLS:
            for script in sorted((self.skills / skill / "scripts").glob("*.py")):
                if script.name == "docs_common.py":
                    continue
                out = self.run_script(skill, script.name, "--help").stdout
                self.assertIn("usage", out.lower(), script.name)
        self.assertEqual(list(self.skills.rglob("__pycache__")), [])

    def test_bad_arguments_print_fixed_text(self):
        secret = "--token=hunter2\nINJECTED"
        result = self.run_script("byte-docs-review", "quote_check.py", secret, "x", "y", code=2)
        self.assertNotIn("hunter2", result.stderr)
        self.assertIn("bad arguments", result.stderr)


class QuoteCheckTests(SkillTest):
    def setUp(self):
        super().setUp()
        self.write("doc.md", "# Doc\n\nThe limit is 100 rows per page,\nand the default sort is by name.\n")
        self.write("code.py", "LIMIT = 100\nSORT = 'name'\n")
        (self.temp / "outside.txt").write_text("secret outside text\n")

    def check(self, items):
        path = self.temp / "findings.json"
        path.write_text(json.dumps(items))
        result = self.run_script("byte-docs-review", "quote_check.py", path)
        return json.loads(result.stdout), result.stderr

    def finding(self, doc_line, doc_quote, code_line=1, code_quote="LIMIT = 100", code_file="code.py"):
        return {"doc": {"file": "doc.md", "line": doc_line, "quote": doc_quote},
                "code": {"file": code_file, "line": code_line, "quote": code_quote}, "why": "w"}

    def test_quotes_found_word_for_word_from_their_line(self):
        kept, err = self.check([
            self.finding(3, "The limit is 100 rows per page,"),
            self.finding(3, "100 rows per page, and the default   sort"),  # starts mid-line, wraps, spacing aside
            self.finding(3, "the default sort is by name."),  # starts on line 4, not 3
            self.finding(4, "The limit is 100"),  # the wrong line
            self.finding(3, "   "),  # empty
            self.finding(3, "The limit is 100 rows", code_line=2),  # code quote on the wrong line
        ])
        self.assertEqual(len(kept), 2)
        self.assertIn("kept 2 of 6", err)
        self.assertIn("dropped item 5: code quote not found", err)

    def test_evidence_items_need_every_quote(self):
        good = {"file": "doc.md", "line": 1, "quote": "# Doc"}
        kept, err = self.check({"candidates": [
            {"term": "A", "evidence": [good]},
            {"term": "B", "evidence": [good, {"file": "doc.md", "line": 1, "quote": "nope"}]},
            {"term": "C", "evidence": []},
            {"term": "D", "evidence": [{"file": "doc.md", "line": True, "quote": "# Doc"}]},
        ]})
        self.assertEqual([k["term"] for k in kept], ["A"])
        self.assertIn("1 evidence quote not found", err)
        self.assertIn("2 malformed", err)

    def test_paths_outside_the_repo_are_never_read(self):
        os.symlink(self.temp / "outside.txt", self.repo / "link.txt")
        (self.repo / "dir").mkdir()
        quote = "secret outside text"
        for file in ("../outside.txt", str(self.temp / "outside.txt"), "link.txt", "dir/../../outside.txt",
                     "dir", "doc.md\0", "", "./../outside.txt"):
            kept, _ = self.check([self.finding(1, "# Doc", code_line=1, code_quote=quote, code_file=file)])
            self.assertEqual(kept, [], file)
        # The neighbour that stays inside the repo is still read.
        kept, _ = self.check([self.finding(1, "# Doc", code_file="dir/../code.py")])
        self.assertEqual(len(kept), 1)

    def test_unreadable_or_non_list_file_fails(self):
        path = self.temp / "bad.json"
        path.write_text('{"x": 1}')
        err = self.run_script("byte-docs-review", "quote_check.py", path, code=1).stderr
        self.assertNotIn(str(path), err)
        self.run_script("byte-docs-review", "quote_check.py", self.temp / "missing.json", code=1)


class ReviewBundleTests(SkillTest):
    def setUp(self):
        super().setUp()
        self.write("docs/howto.md", "---\ndescription: How to export\nsources: [src/export.py]\nenforced-by: []\n---\n\n"
                                    "# Export\n\n1. Run `python3 src/export.py`.\n")
        self.write("docs/other.md", "# Other\n\nSee `src/other.py` and [the howto](howto.md).\n")
        self.write("docs/directives/rules.md", "# Rules\n\n- A rule that wraps\n  onto two lines. [judgment]\n")
        self.write("src/export.py", "print('export')\n")
        self.write("src/other.py", "print('other')\n")
        self.write(".claude/skills/copied/SKILL.md", "# A copied skill\n")
        self.write("AGENTS.md", "# Agents\n")
        self.commit()

    def bundle(self, *args):
        return json.loads(self.run_script("byte-docs-review", "review_bundle.py", *args).stdout)

    def test_all_lists_every_repo_doc_with_its_sources(self):
        b = self.bundle("--all")
        docs = {d["doc"]: d for d in b["docs"]}
        self.assertNotIn(".claude/skills/copied/SKILL.md", docs)
        self.assertEqual(docs["docs/howto.md"]["source_files"], ["src/export.py"])
        self.assertEqual(docs["docs/other.md"]["source_files"], ["docs/howto.md", "src/other.py"])
        self.assertTrue(docs["docs/howto.md"]["text"].startswith("1\t---"))
        self.assertIn("docs/directives/rules.md:3: - A rule that wraps onto two lines. [judgment]", b["judgment_rules"])
        self.assertIn("AGENTS.md", b["conventions"])

    def test_base_keeps_only_docs_the_change_touches(self):
        self.git("switch", "-q", "-c", "feature")
        self.write("src/export.py", "print('export v2')\n")
        self.commit("feat: export v2 (#12)")
        b = self.bundle("--base", "main")
        self.assertEqual([d["doc"] for d in b["docs"]], ["docs/howto.md"])
        self.assertEqual(b["docs"][0]["changed_sources"], ["src/export.py"])
        self.assertEqual(b["docs"][0]["changes"][0]["pr"], 12)
        self.write("src/unrelated.py", "x = 1\n")  # untracked: in the change, described by no doc
        self.assertEqual(len(self.bundle("--base", "main")["docs"]), 1)

    def test_folder_narrows_and_a_bad_ref_fails(self):
        self.assertEqual([d["doc"] for d in self.bundle("--all", "--folder", "docs/directives")["docs"]], ["docs/directives/rules.md"])
        self.run_script("byte-docs-review", "review_bundle.py", "--base", "no-such-ref", code=1)


class GlossaryCheckTests(SkillTest):
    def check(self, text, code=0, *flags):
        path = self.temp / "GLOSSARY.md"
        path.write_text(text)
        return self.run_script("byte-docs-glossary", "glossary_check.py", *flags, path, code=code)

    def test_a_glossary_in_shape_parses(self):
        self.assertIn("in shape (3 terms)", self.check(GLOSSARY).stdout)
        entries = json.loads(self.check(GLOSSARY, 0, "--json").stdout)
        crate = entries[0]
        self.assertEqual(crate["group"], "Stock")
        self.assertEqual(crate["avoid"], ["box", "carton"])
        self.assertIn("the only unit the shop sells", crate["definition"])
        self.assertEqual(entries[1]["avoid"], [])

    def test_out_of_shape_glossaries_name_each_problem(self):
        cases = {
            "no title": (GLOSSARY.replace("# Widget Shop", "Widget Shop"), "must start with a `# ` title"),
            "no language": (GLOSSARY.replace("## Language", "## Words"), "no `## Language` section"),
            "twice": (GLOSSARY + "\n**crate**:\nAgain.\n", "already defined on line 9"),
            "no definition": (GLOSSARY.replace("A request for one or more **Crates**, paid before it ships.\n", ""), "has no definition"),
            "empty avoid": (GLOSSARY.replace("_Avoid_: purchase", "_Avoid_: (none)"), "names no word"),
            "avoid alone": (GLOSSARY.replace("### Orders\n", "### Orders\n\n_Avoid_: stray\n"), "outside an entry"),
            "empty group": (GLOSSARY.replace("### Orders", "### Empty\n\n### Orders"), "the group `Empty` has no entries"),
        }
        for name, (text, problem) in cases.items():
            self.assertIn(problem, self.check(text, 1).stderr, name)

    def test_an_intro_under_language_and_later_sections_are_allowed(self):
        text = GLOSSARY.replace("## Language\n", "## Language\n\nTerms in use.\n").replace(
            "### Stock", "**Shop**:\nThe one store.\n\n### Stock") + "\n## Relationships\n\n- A **Crate** holds **Widgets**.\n"
        self.assertIn("in shape (4 terms)", self.check(text).stdout)


class GlossaryHarvestTests(SkillTest):
    def setUp(self):
        super().setUp()
        self.write("GLOSSARY.md", GLOSSARY)
        self.write("README.md", "# Shop\n\nShip a box today. A carton is fine. `box` in code is fine.\n\n```\nbox\n```\n")
        self.write("web/index.html", "<button aria-label=\"Open the box\">Buy a box</button>\n<script>\nlet x = '<b>no</b>';\n</script>\n")
        self.write("src/lib.rs", "pub struct CrateLine {}\npub(crate) enum Status {}\nfn hidden() {}\nlet r = \"/api/v1/orders\";\n")
        self.write("src/api.ts", "export interface OrderRow {}\nexport default class Shop {}\n")
        self.write("db/schema.sql", "CREATE TABLE IF NOT EXISTS crates (id INTEGER);\n")
        self.write(".claude/skills/x/SKILL.md", "# Box\n\nbox box\n")
        self.commit()

    def test_names_cover_code_routes_docs_and_ui(self):
        out = json.loads(self.run_script("byte-docs-glossary", "glossary_names.py").stdout)
        names = {(n["name"], n["kind"]) for n in out["names"]}
        for expected in [("CrateLine", "struct"), ("Status", "enum"), ("/api/v1/orders", "route"), ("OrderRow", "interface"),
                         ("Shop", "class"), ("crates", "table"), ("Shop", "heading")]:
            self.assertIn(expected, names)
        self.assertNotIn(("hidden", "fn"), names)
        self.assertFalse(any(n["file"].startswith(".claude/") for n in out["names"]))
        ui = {s["text"] for s in out["ui_strings"]}
        self.assertEqual(ui, {"Buy a box", "Open the box"})

    def test_avoid_words_found_in_prose_and_ui_apart(self):
        out = json.loads(self.run_script("byte-docs-glossary", "glossary_terms.py", "--json").stdout)
        docs = {r["word"]: r["at"] for r in out["docs"]}
        self.assertEqual(docs, {"box": ["README.md:3"], "carton": ["README.md:3"]})
        self.assertEqual({r["word"] for r in out["ui"]}, {"box"})
        self.run_script("byte-docs-glossary", "glossary_terms.py", "--strict", code=1)

    def test_glossary_map_names_the_glossaries(self):
        self.write("shop/GLOSSARY.md", GLOSSARY)
        (self.repo / "GLOSSARY.md").unlink()
        self.write("GLOSSARY-MAP.md", "# Map\n\n- [Shop](shop/GLOSSARY.md)\n")
        out = json.loads(self.run_script("byte-docs-glossary", "glossary_terms.py", "--json").stdout)
        self.assertIn("box", {r["word"] for r in out["docs"]})


class UserMessagesTests(SkillTest):
    def test_claude_and_codex_typed_messages_only(self):
        home = self.temp / "home"
        repo = str(self.repo.resolve())
        claude = home / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", repo)
        claude.mkdir(parents=True)
        rows = [
            {"type": "user", "message": {"content": "call it a Crate,\nnot a box"}},
            {"type": "user", "message": {"content": [{"type": "text", "text": "list form"}]}},
            {"type": "user", "isMeta": True, "message": {"content": "meta"}},
            {"type": "user", "toolUseResult": {}, "message": {"content": "tool"}},
            {"type": "user", "message": {"content": "<system-reminder>x</system-reminder>"}},
            {"type": "assistant", "message": {"content": "assistant"}},
        ]
        (claude / "s.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
        codex = home / ".codex/sessions/2026/01/01"
        codex.mkdir(parents=True)

        def session(cwd, text):
            return "\n".join(json.dumps(r) for r in [
                {"type": "session_meta", "payload": {"cwd": cwd}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "# AGENTS.md instructions for x"},
                    {"type": "input_text", "text": text}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [
                    {"type": "input_text", "text": "dev"}]}},
            ])

        (codex / "a.jsonl").write_text(session(repo + "/sub", "codex words"))
        (codex / "b.jsonl").write_text(session(str(self.temp / "elsewhere"), "other repo"))
        env = {**os.environ, "HOME": str(home)}
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.pop("CODEX_HOME", None)
        out = self.run_script("byte-docs-glossary", "user_messages.py", env=env).stdout.splitlines()
        self.assertEqual(out, ["call it a Crate, not a box", "list form", "codex words"])


class OverlapTests(SkillTest):
    def test_shared_commands_and_near_copies_are_reported(self):
        self.write("docs/a.md", "# A\n\nRun `bash scripts/verify.sh` before a PR.\n\n"
                               "Every fact rule or procedure has exactly one home in these docs.\n")
        self.commit()
        draft = self.temp / "draft.md"
        draft.write_text("# Draft\n\n```sh\nbash scripts/verify.sh\n```\n\n"
                         "Every fact, rule or procedure has exactly one home in these docs!\n\n"
                         "A brand new sentence about something nobody wrote down before now.\n")
        hits = json.loads(self.run_script("byte-docs-add", "overlap_check.py", "--json", draft).stdout)
        self.assertEqual({(h["kind"], h["draft_line"], h["file"]) for h in hits},
                         {("command", 4, "docs/a.md"), ("sentence", 7, "docs/a.md")})


if __name__ == "__main__":
    unittest.main()
