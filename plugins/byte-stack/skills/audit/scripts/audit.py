#!/usr/bin/env python3
"""Plan, report, and apply audits for byte-stack skills and agents.

Python 3.9+ standard library only. Prints fixed-text errors that never echo
untrusted input.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import Any, Optional

HELP_TEXT = """Usage: /byte-stack:audit <skill> | --full [--paid] [--approve] | --help

Argument:
  <skill>       Bare name of one byte-stack skill (audit playbooks with bmode).

Options:
  --full        Audit every skill and agent in the plugin; takes no skill name.
  --paid        Allow the opt-in measured eval step (off by default).
  --approve     Approve all findings and apply changes without a y/n prompt (source checkout only).
  --help, -h    Print this help text and exit.
"""

SKILL_NAME_RE = re.compile(r"\A[a-z0-9]+(?:-[a-z0-9]+)*\Z")
ASSET_REF_RE = re.compile(r"(?<![A-Za-z0-9_./:-])(?:references|scripts)/([A-Za-z0-9_./-]+)")
BYTE_STACK_REF_RE = re.compile(r"`byte-stack:([a-z0-9][a-z0-9-]*)`")
OPTIONAL_RE = re.compile(r"\boptional\b", re.IGNORECASE)
CONTENTS_RE = re.compile(r"(?im)^(?:##+\s+(?:table of\s+)?contents\b|contents:)")
FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
TEST_FAIL_RE = re.compile(
    r"^(?:FAIL|ERROR):\s+(?:([A-Za-z0-9_]+)\s+\(unittest\.loader\._FailedTest|[^\s]+\s+\(([A-Za-z0-9_]+)\.)"
)
UNITTEST_SECTION_RE = re.compile(r"^=== (test_[a-z0-9_]+) \(exit ([1-9][0-9]*)\) ===$")
COLLISION_WARN_RE = re.compile(r"(?i).*collision.*|.*similarity.*")
TOKEN_RE = re.compile(r"\{\{([A-Z_]+)\}\}")

MANIFEST_CANDIDATES = (
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    ".antigravity-plugin/plugin.json",
)
SKIP_DIRS = {"__pycache__", ".git"}
SKIP_SUFFIXES = {".pyc", ".pyo"}
NON_REFERRERS = {"CHANGELOG.md", "NOTICE"}
GLOB_LOADED_PREFIXES = (
    "skills/bmode/references/briefs/",
    "skills/bmode/playbooks/",
)

VALID_KINDS = (
    "contradiction",
    "broken flow",
    "unsatisfiable instruction",
    "undefined term",
    "wasted work",
    "unused content",
)
VALID_SEVERITIES = ("High", "Medium", "Low", "Info")
VALID_CONFIDENCES = ("high", "medium", "low")
VALID_STATUSES = ("COMPLETE", "GAPS")
VALID_VERDICTS = ("upheld", "refuted")
SEVERITY_RANK = {"High": 0, "Medium": 1, "Low": 2, "Info": 3}
CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}

DESCRIPTION_CHAR_LIMIT = 1024
TOTAL_DESCRIPTION_BUDGET = 8000
SKILL_BODY_LINE_LIMIT = 500
REFERENCE_LINE_LIMIT = 100
MAX_GROUPS = 4

ALL_TUNING_FIRES = ("pr35-fires", "pr85-fires", "pr87-fires", "pr95-fires")
DEFAULT_ATTEMPTS = 3
DEFAULT_CAP_USD = 1.0

CLEAN_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")

UNREF_WORDING = (
    "No plugin file names this file. Callers outside the plugin and repo overrides are not checked."
)
REMOVED_WORDING = (
    "Removed. Offline tests unchanged; they check structure, not what an agent does."
)
CANDIDATE_WORDING = "A reviewer found no task that uses this. Unproven."


def fail(message: str, code: int = 2) -> None:
    sys.stderr.write(message.rstrip("\n") + "\n")
    raise SystemExit(code)


def clean_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in CLEAN_GIT_ENV_DROP:
        env.pop(key, None)
    return env


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=clean_git_env(),
        check=False,
    )


def load_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def read_manifest(plugin_root: Path) -> Optional[dict[str, Any]]:
    for rel in MANIFEST_CANDIDATES:
        candidate = plugin_root / rel
        if candidate.is_file() and not candidate.is_symlink():
            try:
                data = load_json_file(candidate)
            except (OSError, ValueError):
                return None
            if isinstance(data, dict):
                return data
    return None


def locate_plugin_root() -> tuple[Path, dict[str, Any]]:
    script_path = Path(__file__).resolve()
    try:
        plugin_root = script_path.parents[3]
    except IndexError:
        fail("audit needs the byte-stack plugin around it")
    manifest = read_manifest(plugin_root)
    if (
        manifest is None
        or manifest.get("name") != "byte-stack"
        or not (plugin_root / "skills").is_dir()
    ):
        fail("audit needs the byte-stack plugin around it")
    return plugin_root, manifest


def detect_mode(plugin_root: Path) -> tuple[str, Optional[Path], str, str]:
    """Return (mode, repo_root, head, cleanliness)."""
    if plugin_root.name == "byte-stack" and plugin_root.parent.name == "plugins":
        repo_root = plugin_root.parents[1]
        routing_test = repo_root / "tests/test_byte_stack_routing.py"
        workflow = repo_root / ".github/workflows/byte-stack-release.yml"
        if routing_test.is_file() and workflow.is_file():
            top = run_git(repo_root, "rev-parse", "--show-toplevel")
            if top.returncode == 0 and Path(top.stdout.strip()).resolve() == repo_root.resolve():
                head_res = run_git(repo_root, "rev-parse", "--short", "HEAD")
                head = head_res.stdout.strip() if head_res.returncode == 0 else "unknown"
                status_res = run_git(repo_root, "status", "--porcelain", "--", "plugins/byte-stack")
                cleanliness = "clean" if status_res.returncode == 0 and not status_res.stdout.strip() else "dirty"
                return "source", repo_root, head, cleanliness
    return "installed", None, "", ""


def is_inside_git_checkout(path: Path) -> bool:
    current = path.resolve()
    while not current.exists():
        parent = current.parent
        if parent == current:
            return False
        current = parent
    if current.is_file():
        current = current.parent
    probe = run_git(current, "rev-parse", "--is-inside-work-tree", "--is-inside-git-dir")
    if probe.returncode == 0:
        lines = [line.strip() for line in probe.stdout.splitlines()]
        if "true" in lines:
            return True
    return False


def validate_out_dir(raw: str) -> Path:
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        fail("invalid --out directory")
    candidate = Path(raw)
    if candidate.is_symlink():
        fail("RUN_DIR must not be a symlink")
    if candidate.exists() and not candidate.is_dir():
        fail("RUN_DIR must be a directory path")
    if is_inside_git_checkout(candidate):
        fail("RUN_DIR must be outside any Git checkout")
    if candidate.exists() and any(candidate.iterdir()):
        fail("RUN_DIR must be new or empty")
    return candidate.resolve()


def validate_existing_run_dir(raw: str) -> Path:
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        fail("invalid RUN_DIR argument")
    candidate = Path(raw)
    if candidate.is_symlink() or not candidate.is_dir():
        fail("RUN_DIR must be an existing directory")
    return candidate.resolve()


def list_skills(plugin_root: Path) -> list[str]:
    return sorted(
        p.parent.name
        for p in (plugin_root / "skills").glob("*/SKILL.md")
        if p.is_file() and not p.is_symlink()
    )


def list_playbooks(plugin_root: Path) -> list[str]:
    playbooks_dir = plugin_root / "skills/bmode/playbooks"
    if not playbooks_dir.is_dir():
        return []
    return sorted(p.stem for p in playbooks_dir.glob("*.md") if p.is_file())


def copy_snapshot(src: Path, dst: Path) -> None:
    def ignore(_dir: str, names: list[str]) -> list[str]:
        ignored: list[str] = []
        base = Path(_dir)
        for name in names:
            entry = base / name
            if name in SKIP_DIRS or any(name.endswith(sfx) for sfx in SKIP_SUFFIXES):
                ignored.append(name)
            elif entry.is_symlink():
                ignored.append(name)
        return ignored

    shutil.copytree(src, dst, ignore=ignore, symlinks=False)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" not in line or line.startswith((" ", "\t", "#")):
            continue
        key, _, val = line.partition(":")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        meta[key.strip()] = val
    return meta, "\n".join(lines[end_idx + 1 :])


def walk_shipped_files(snap: Path) -> list[Path]:
    files: list[Path] = []
    for root, dirs, names in os.walk(snap):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        root_path = Path(root)
        for name in sorted(names):
            if any(name.endswith(sfx) for sfx in SKIP_SUFFIXES):
                continue
            full = root_path / name
            if full.is_symlink() or not full.is_file():
                continue
            files.append(full)
    return files


def read_text_if_utf8(path: Path) -> Optional[str]:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def is_glob_loaded(rel: str) -> bool:
    return any(rel.startswith(prefix) for prefix in GLOB_LOADED_PREFIXES)


def is_named_in(rel: str, text: str) -> bool:
    parts = rel.split("/")
    # rel is skills/<skill>/<kind>/<rest...>
    local_path = "/".join(parts[2:])
    filename = parts[-1]
    stem = Path(filename).stem

    patterns = [
        rf"(?<![A-Za-z0-9_-]){re.escape(local_path)}(?![A-Za-z0-9_.-])",
        rf"(?<![A-Za-z0-9_.-]){re.escape(filename)}(?![A-Za-z0-9_.-])",
    ]
    if parts[2] == "references" and filename.endswith(".md"):
        key_no_ext = local_path[:-3]
        patterns.append(rf"(?<![A-Za-z0-9_.-]){re.escape(key_no_ext)}(?![A-Za-z0-9_.-])")
    if "-" in stem or "_" in stem:
        patterns.append(rf"(?<![A-Za-z0-9_-]){re.escape(stem)}(?![A-Za-z0-9_-])")

    return any(re.search(pat, text) for pat in patterns)


def is_placeholder_ref(ref_path: str) -> bool:
    if not ref_path or ref_path.endswith("/"):
        return True
    if any(tok in ref_path for tok in ("*", "<", ">", "...")):
        return True
    for part in ref_path.split("/"):
        if not part:
            return True
        if part.isupper() and len(part) >= 2:
            return True
    return False


def asset_exists(snap: Path, owner_skill: str, full_ref: str) -> bool:
    roots = [snap / "skills" / owner_skill]
    if owner_skill != "bmode":
        roots.append(snap / "skills/bmode")
    for base in roots:
        candidate = (base / full_ref).resolve()
        try:
            candidate.relative_to(snap.resolve())
        except ValueError:
            continue
        if candidate.is_file() or candidate.is_dir():
            return True
        if full_ref.startswith("references/") and "." not in Path(full_ref).name:
            md_candidate = (base / (full_ref + ".md")).resolve()
            try:
                md_candidate.relative_to(snap.resolve())
            except ValueError:
                continue
            if md_candidate.is_file():
                return True
    return False


def run_static_checks(snap: Path, target_skills: list[str], full: bool) -> dict[str, Any]:
    all_files = walk_shipped_files(snap)
    all_skills = set(list_skills(snap))
    referrer_texts: dict[str, str] = {}
    for path in all_files:
        rel = path.relative_to(snap).as_posix()
        if rel in NON_REFERRERS:
            continue
        content = read_text_if_utf8(path)
        if content is not None:
            referrer_texts[rel] = content

    findings: list[dict[str, Any]] = []
    target_set = set(target_skills)

    # 1. Unreferenced asset files under skills/<skill>/{references,scripts}/
    for path in all_files:
        rel = path.relative_to(snap).as_posix()
        parts = rel.split("/")
        if len(parts) < 4 or parts[0] != "skills" or parts[1] not in target_set:
            continue
        if parts[2] not in ("references", "scripts"):
            continue
        if is_glob_loaded(rel):
            continue
        named = any(
            other_rel != rel and is_named_in(rel, text)
            for other_rel, text in referrer_texts.items()
        )
        if not named:
            findings.append({
                "evidence": "static",
                "kind": "unreferenced file",
                "severity": "Low",
                "path": rel,
                "line": 1,
                "quote": "",
                "problem": UNREF_WORDING,
                "proposed": f"Remove `{rel}` after confirming no external caller uses it.",
                "removal_label": "unreferenced",
            })

    # 2. Dangling references and size checks on audited skills
    total_desc_chars = 0
    for skill in sorted(all_skills):
        skill_md = snap / "skills" / skill / "SKILL.md"
        text = read_text_if_utf8(skill_md) or ""
        meta, _ = parse_frontmatter(text)
        total_desc_chars += len(meta.get("description", ""))

    for skill in sorted(target_set):
        skill_dir = snap / "skills" / skill
        skill_md = skill_dir / "SKILL.md"
        skill_text = read_text_if_utf8(skill_md)
        if skill_text is not None:
            meta, body = parse_frontmatter(skill_text)
            desc_len = len(meta.get("description", ""))
            if desc_len > DESCRIPTION_CHAR_LIMIT:
                findings.append({
                    "evidence": "static",
                    "kind": "size",
                    "severity": "Info",
                    "path": f"skills/{skill}/SKILL.md",
                    "line": 1,
                    "quote": "",
                    "problem": f"Description is {desc_len} characters (limit {DESCRIPTION_CHAR_LIMIT}).",
                    "proposed": "Trim description text.",
                    "removal_label": "",
                })
            body_lines = body.splitlines()
            if len(body_lines) > SKILL_BODY_LINE_LIMIT:
                findings.append({
                    "evidence": "static",
                    "kind": "size",
                    "severity": "Info",
                    "path": f"skills/{skill}/SKILL.md",
                    "line": 1,
                    "quote": "",
                    "problem": f"SKILL.md body is {len(body_lines)} lines (limit {SKILL_BODY_LINE_LIMIT}).",
                    "proposed": "Move detail into references/ files.",
                    "removal_label": "",
                })

        for md_path in sorted(skill_dir.rglob("*.md")):
            if any(part in SKIP_DIRS for part in md_path.parts) or md_path.is_symlink():
                continue
            rel = md_path.relative_to(snap).as_posix()
            text = read_text_if_utf8(md_path)
            if text is None:
                continue
            lines = text.splitlines()
            parts = rel.split("/")
            if len(parts) >= 4 and parts[2] == "references" and len(lines) > REFERENCE_LINE_LIMIT:
                head_text = "\n".join(lines[:40])
                if not CONTENTS_RE.search(head_text):
                    findings.append({
                        "evidence": "static",
                        "kind": "size",
                        "severity": "Info",
                        "path": rel,
                        "line": 1,
                        "quote": "",
                        "problem": f"Reference is {len(lines)} lines with no contents list.",
                        "proposed": "Add a short contents list near the top.",
                        "removal_label": "",
                    })

            in_fence = False
            for line_no, line in enumerate(lines, start=1):
                if FENCE_RE.match(line):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                is_opt = bool(OPTIONAL_RE.search(line))
                seen_refs: set[str] = set()
                for match in ASSET_REF_RE.finditer(line):
                    full_match = match.group(0).rstrip(".,:;)")
                    prefix, _, rest = full_match.partition("/")
                    if is_placeholder_ref(rest):
                        continue
                    norm_ref = f"{prefix}/{rest}"
                    if norm_ref in seen_refs:
                        continue
                    seen_refs.add(norm_ref)
                    if not asset_exists(snap, skill, norm_ref):
                        findings.append({
                            "evidence": "static",
                            "kind": "dangling reference",
                            "severity": "Info" if is_opt else "Low",
                            "path": rel,
                            "line": line_no,
                            "quote": line.strip(),
                            "problem": f"Referenced asset `{norm_ref}` is not bundled.",
                            "proposed": "None: marked optional." if is_opt else f"Add `{norm_ref}` or fix the reference.",
                            "removal_label": "",
                        })
                for match in BYTE_STACK_REF_RE.finditer(line):
                    name = match.group(1)
                    if name not in all_skills:
                        findings.append({
                            "evidence": "static",
                            "kind": "dangling reference",
                            "severity": "Info" if is_opt else "Low",
                            "path": rel,
                            "line": line_no,
                            "quote": line.strip(),
                            "problem": f"Referenced skill `byte-stack:{name}` does not exist.",
                            "proposed": "None: marked optional." if is_opt else "Fix or remove the skill name.",
                            "removal_label": "",
                        })

    if full and total_desc_chars > TOTAL_DESCRIPTION_BUDGET:
        findings.append({
            "evidence": "static",
            "kind": "size",
            "severity": "Info",
            "path": "skills",
            "line": 1,
            "quote": "",
            "problem": (
                f"Total description text is {total_desc_chars} characters across "
                f"{len(all_skills)} skills (listing budget {TOTAL_DESCRIPTION_BUDGET})."
            ),
            "proposed": "Trim skill descriptions if listings truncate.",
            "removal_label": "",
        })

    findings.sort(key=lambda f: (SEVERITY_RANK[f["severity"]], f["path"], f["line"], f["kind"], f["problem"]))
    return {
        "total_skills": len(all_skills),
        "total_description_chars": total_desc_chars,
        "findings": findings,
    }


def collect_md_units(snap: Path, target_skills: list[str], full: bool) -> list[tuple[str, list[dict[str, Any]]]]:
    units: list[tuple[str, list[dict[str, Any]]]] = []
    for skill in sorted(target_skills):
        skill_dir = snap / "skills" / skill
        files: list[dict[str, Any]] = []
        for md_path in sorted(skill_dir.rglob("*.md")):
            if any(part in SKIP_DIRS for part in md_path.parts) or md_path.is_symlink():
                continue
            rel = md_path.relative_to(snap).as_posix()
            text = read_text_if_utf8(md_path) or ""
            files.append({"path": rel, "lines": len(text.splitlines())})
        if files:
            units.append((f"skill:{skill}", files))
    if full:
        agents_dir = snap / "agents"
        if agents_dir.is_dir():
            agent_files: list[dict[str, Any]] = []
            for md_path in sorted(agents_dir.glob("*.md")):
                if md_path.is_symlink() or not md_path.is_file():
                    continue
                rel = md_path.relative_to(snap).as_posix()
                text = read_text_if_utf8(md_path) or ""
                agent_files.append({"path": rel, "lines": len(text.splitlines())})
            if agent_files:
                units.append(("agents", agent_files))
    return units


def pack_groups(units: list[tuple[str, list[dict[str, Any]]]]) -> list[list[dict[str, Any]]]:
    if not units:
        return []
    count = min(MAX_GROUPS, len(units))
    bins: list[list[dict[str, Any]]] = [[] for _ in range(count)]
    totals = [0] * count
    ordered = sorted(
        units,
        key=lambda u: (-sum(item["lines"] for item in u[1]), u[0]),
    )
    for _unit_name, files in ordered:
        idx = min(range(count), key=lambda i: (totals[i], i))
        bins[idx].extend(files)
        totals[idx] += sum(item["lines"] for item in files)
    for group in bins:
        group.sort(key=lambda item: item["path"])
    return bins


def fill_template(template: str, values: dict[str, str]) -> str:
    rendered = template
    for key, val in values.items():
        rendered = rendered.replace("{{" + key + "}}", val)
    leftover = TOKEN_RE.findall(rendered)
    if leftover:
        fail("template placeholder left unfilled")
    return rendered


def write_briefs(plugin_root: Path, run_dir: Path, groups: list[list[dict[str, Any]]]) -> list[str]:
    template = (plugin_root / "skills/audit/references/reviewer.md").read_text(encoding="utf-8")
    snap = run_dir / "plugin"
    brief_paths: list[str] = []
    total = len(groups)
    for idx, files in enumerate(groups, start=1):
        file_list = "\n".join(f"  - `{item['path']}` ({item['lines']} lines)" for item in files)
        content = fill_template(
            template,
            {
                "GROUP": f"{idx} of {total}",
                "GROUP_NUMBER": str(idx),
                "SNAPSHOT_DIR": str(snap),
                "FINDINGS_OUT": str(run_dir / f"findings-{idx}.json"),
                "FILE_LIST": file_list,
            },
        )
        out = run_dir / f"brief-{idx}.md"
        out.write_text(content, encoding="utf-8")
        brief_paths.append(out.name)
    return brief_paths


def eval_coverage_for(target: str, full: bool) -> dict[str, Any]:
    if full or target == "bmode":
        return {
            "reachable": True,
            "cases": list(ALL_TUNING_FIRES),
            "note": (
                "Reaches feature.md, bug-fix.md, and refactoring.md tuning cases "
                "(other playbooks have no case)."
            ),
            "attempts": DEFAULT_ATTEMPTS,
            "cap_usd": DEFAULT_CAP_USD,
            "worst_case_usd": round(2 * DEFAULT_ATTEMPTS * len(ALL_TUNING_FIRES) * DEFAULT_CAP_USD, 2),
        }
    return {
        "reachable": False,
        "cases": [],
        "note": "no eval coverage",
        "attempts": 0,
        "cap_usd": 0.0,
        "worst_case_usd": 0.0,
    }


def validate_rel_snapshot_path(snap: Path, raw_path: Any) -> Optional[str]:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        return None
    if raw_path.startswith("/") or "\\" in raw_path:
        return None
    parts = raw_path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    candidate = (snap / raw_path).resolve()
    try:
        candidate.relative_to(snap.resolve())
    except ValueError:
        return None
    if not candidate.is_file() or candidate.is_symlink():
        return None
    return raw_path


def validate_findings_file(path: Path, snap: Path, expected_group: int) -> tuple[str, bool, list[dict[str, Any]], str]:
    """Return (status, inline, findings, reason)."""
    if not path.is_file() or path.is_symlink():
        return "not run", False, [], "findings file missing"
    try:
        data = load_json_file(path)
    except (OSError, ValueError):
        return "not run", False, [], "findings file invalid JSON"
    if not isinstance(data, dict):
        return "not run", False, [], "findings file must be an object"
    status = data.get("status")
    if status not in VALID_STATUSES:
        return "not run", False, [], "findings status invalid"
    inline = data.get("inline", False)
    if not isinstance(inline, bool):
        return "not run", False, [], "findings inline flag invalid"
    group = data.get("group", expected_group)
    if isinstance(group, bool) or not isinstance(group, int) or group != expected_group:
        return "not run", False, [], "findings group mismatch"
    items = data.get("findings")
    if not isinstance(items, list):
        return "not run", False, [], "findings list missing"

    validated: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            return "not run", False, [], "finding entry must be an object"
        kind = item.get("kind")
        severity = item.get("severity")
        confidence = item.get("confidence")
        rel_path = validate_rel_snapshot_path(snap, item.get("path"))
        line = item.get("line")
        quote = item.get("quote")
        claim = item.get("claim")
        proposed = item.get("proposed", "")
        removal_candidate = item.get("removal_candidate", False)
        if kind not in VALID_KINDS or severity not in VALID_SEVERITIES or confidence not in VALID_CONFIDENCES:
            return "not run", False, [], "finding enum invalid"
        if rel_path is None:
            return "not run", False, [], "finding path invalid"
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            return "not run", False, [], "finding line invalid"
        if not isinstance(quote, str) or not quote.strip():
            return "not run", False, [], "finding quote missing"
        if not isinstance(claim, str) or not claim.strip():
            return "not run", False, [], "finding claim missing"
        if not isinstance(proposed, str):
            return "not run", False, [], "finding proposed field invalid"
        if not isinstance(removal_candidate, bool):
            return "not run", False, [], "finding removal_candidate flag invalid"
        validated.append({
            "evidence": "judgment",
            "kind": kind,
            "severity": severity,
            "confidence": confidence,
            "path": rel_path,
            "line": line,
            "quote": quote,
            "claim": claim.strip(),
            "proposed": proposed.strip(),
            "removal_candidate": removal_candidate,
        })
    return status, inline, validated, ""


def verify_quote(snap: Path, rel_path: str, line: int, quote: str) -> bool:
    text = read_text_if_utf8(snap / rel_path)
    if text is None:
        return False
    norm_text = text.replace("\r\n", "\n")
    norm_quote = quote.replace("\r\n", "\n")
    lines = norm_text.split("\n")
    if line < 1 or line > len(lines):
        return False
    return norm_quote in norm_text


def dedup_judgment(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    best: dict[tuple[str, int, str], dict[str, Any]] = {}
    for item in findings:
        key = (item["path"], item["line"], item["kind"])
        prev = best.get(key)
        if prev is None:
            best[key] = item
            continue
        score = (SEVERITY_RANK[item["severity"]], CONFIDENCE_RANK[item["confidence"]])
        prev_score = (SEVERITY_RANK[prev["severity"]], CONFIDENCE_RANK[prev["confidence"]])
        if score < prev_score:
            best[key] = item
    out = list(best.values())
    out.sort(key=lambda f: (SEVERITY_RANK[f["severity"]], f["path"], f["line"], f["kind"], f["claim"]))
    return out


def load_refute_file(path: Path) -> tuple[str, bool, dict[str, dict[str, str]]]:
    """Return (status, inline, verdicts_by_id)."""
    if not path.exists():
        return "not run", False, {}
    if path.is_symlink() or not path.is_file():
        return "invalid", False, {}
    try:
        data = load_json_file(path)
    except (OSError, ValueError):
        return "invalid", False, {}
    if not isinstance(data, dict):
        return "invalid", False, {}
    status = data.get("status")
    inline = data.get("inline", False)
    verdicts = data.get("verdicts")
    if status not in VALID_STATUSES or not isinstance(inline, bool) or not isinstance(verdicts, list):
        return "invalid", False, {}
    mapped: dict[str, dict[str, str]] = {}
    for entry in verdicts:
        if not isinstance(entry, dict):
            return "invalid", False, {}
        fid = entry.get("id")
        verdict = entry.get("verdict")
        where = entry.get("where")
        evidence = entry.get("evidence")
        if (
            not isinstance(fid, str)
            or not fid
            or verdict not in VALID_VERDICTS
            or not isinstance(where, str)
            or not where.strip()
            or not isinstance(evidence, str)
            or not evidence.strip()
        ):
            return "invalid", False, {}
        mapped[fid] = {
            "verdict": verdict,
            "where": where.strip(),
            "evidence": evidence.strip(),
        }
    return status, inline, mapped


def write_refute_brief(plugin_root: Path, run_dir: Path, verified_judgment: list[dict[str, Any]]) -> Optional[str]:
    if not verified_judgment:
        return None
    template = (plugin_root / "skills/audit/references/refuter.md").read_text(encoding="utf-8")
    claims_only = [
        {
            "id": item["id"],
            "path": item["path"],
            "line": item["line"],
            "quote": item["quote"],
            "claim": item["problem"],
        }
        for item in verified_judgment
    ]
    out = run_dir / "refute-brief.md"
    rendered = fill_template(
        template,
        {
            "SNAPSHOT_DIR": str(run_dir / "plugin"),
            "REFUTE_OUT": str(run_dir / "refute.json"),
            "CLAIMS_JSON": json.dumps(claims_only, indent=2),
        },
    )
    out.write_text(rendered, encoding="utf-8")
    return out.name


def git_blob_sha1(raw: bytes) -> str:
    header = f"blob {len(raw)}\0".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def generate_delete_patch(snap: Path, rel_path: str) -> Optional[str]:
    full = snap / rel_path
    if not full.is_file() or full.is_symlink():
        return None
    raw = full.read_bytes()
    if b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    mode = "100755" if (full.stat().st_mode & stat.S_IXUSR) else "100644"
    old_hash = git_blob_sha1(raw)
    lines = [
        f"diff --git a/plugins/byte-stack/{rel_path} b/plugins/byte-stack/{rel_path}",
        f"deleted file mode {mode}",
        f"index {old_hash}..0000000000000000000000000000000000000000",
        f"--- a/plugins/byte-stack/{rel_path}",
        "+++ /dev/null",
    ]
    if raw:
        no_trailing_nl = not text.endswith("\n")
        body = text.split("\n")
        if text.endswith("\n"):
            body = body[:-1]
        lines.append(f"@@ -1,{len(body)} +0,0 @@")
        for idx, entry in enumerate(body):
            lines.append(f"-{entry}")
            if no_trailing_nl and idx == len(body) - 1:
                lines.append("\\ No newline at end of file")
    return "\n".join(lines) + "\n"


def parse_failed_modules(log_text: str) -> list[str]:
    failed: set[str] = set()
    for line in log_text.splitlines():
        stripped = line.strip()
        sec = UNITTEST_SECTION_RE.match(stripped)
        if sec:
            failed.add(sec.group(1))
            continue
        match = TEST_FAIL_RE.match(stripped)
        if match:
            mod = match.group(1) or match.group(2)
            if mod:
                failed.add(mod)
    return sorted(failed)


def parse_collision_warnings(log_text: str) -> list[str]:
    hits: list[str] = []
    for line in log_text.splitlines():
        if "warning" in line.lower() and COLLISION_WARN_RE.search(line):
            hits.append(line.strip())
    return hits


def parse_release_modules(workflow_path: Path) -> list[str]:
    modules: list[str] = []
    for line in workflow_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("test_") and re.fullmatch(r"test_[a-z0-9_]+", stripped):
            modules.append(stripped)
    return modules


def escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def build_report_markdown(
    plan: dict[str, Any],
    findings: list[dict[str, Any]],
    group_reports: list[dict[str, Any]],
    refute_status: str,
    refute_inline: bool,
    static_data: dict[str, Any],
    tests_before_failed: Optional[list[str]],
    tests_after_failed: Optional[list[str]],
    collision_warnings: list[str],
    apply_data: Optional[dict[str, Any]],
    paid: bool,
    approve: bool,
    inline_any: bool,
) -> str:
    mode = plan["mode"]
    target = "--full" if plan["full"] else plan["target"]
    header_parts = [mode, f"byte-stack {plan['version']}"]
    if mode == "source":
        header_parts.append(plan["head"])
        header_parts.append(plan["cleanliness"])
    header = f"# Audit: {target} ({', '.join(header_parts)})"

    refuted = [f for f in findings if f["status"] == "refuted"]
    unverified = [f for f in findings if f["status"] == "unverified"]
    active = [f for f in findings if f["status"] not in ("refuted", "unverified")]
    approval_items = [
        f for f in active
        if f.get("proposed") and not f["proposed"].startswith("None:")
    ]
    removals = [f for f in active if f.get("removal_label")]

    sev_counts = {sev: sum(1 for f in active if f["severity"] == sev) for sev in VALID_SEVERITIES}
    sev_summary = ", ".join(f"{n} {sev}" for sev, n in sev_counts.items() if n) or "none"

    if mode != "source":
        tests_line = "Tests: not run (the installed copy has no tests or harness)."
    elif tests_after_failed is not None:
        tests_line = f"Tests: before {len(tests_before_failed or [])} failed, after {len(tests_after_failed)} failed."
    elif tests_before_failed is not None:
        tests_line = f"Tests: before {len(tests_before_failed)} failed."
    else:
        tests_line = "Tests: not run."

    if refute_status == "not run":
        refuter_line = "Refuter: not run."
    elif refute_status == "invalid":
        refuter_line = "Refuter: invalid output (findings left unrefuted)."
    elif refute_inline:
        refuter_line = "Refuter: inline, not independent."
    else:
        refuter_line = f"Refuter: {refute_status} ({len(refuted)} refuted)."

    cov = plan["eval_coverage"]
    if mode != "source":
        measured_line = "Measured: not run (the installed copy has no tests or harness)."
    elif not paid:
        measured_line = "Measured: not run (pass --paid)."
    elif not cov["reachable"]:
        measured_line = "Measured: no eval coverage."
    else:
        cases_str = ", ".join(cov["cases"])
        measured_line = (
            f"Measured (--paid): eligible cases {cases_str}; "
            f"{cov['attempts']} attempts, ${cov['cap_usd']:.2f} cap, worst case ${cov['worst_case_usd']:.2f}."
        )

    summary_lines = [
        f"- {len(active)} active findings ({sev_summary}). Removal candidates: {len(removals)}. Refuted: {len(refuted)}. Unverified: {len(unverified)}.",
        f"- {tests_line}",
        f"- {refuter_line}",
        f"- {measured_line}",
    ]
    if inline_any:
        summary_lines.append("- Auditor: inline, not independent.")
    if apply_data is not None:
        if apply_data.get("reverted"):
            summary_lines.append(f"- Apply: reverted ({apply_data.get('reason', 'test failure')}).")
        else:
            summary_lines.append(f"- Apply: {len(apply_data.get('applied', []))} removal patch(es) applied uncommitted.")
    elif mode != "source":
        summary_lines.append("- Approval: installed copy is read-only; nothing applied.")
    elif approve:
        summary_lines.append(f"- Approval: --approve set for {len(approval_items)} actionable finding(s).")
    else:
        summary_lines.append(f"- Approval: awaiting y/n for {len(approval_items)} actionable finding(s).")
    summary_lines = summary_lines[:12]

    # Scope
    file_count = sum(len(g) for g in plan["groups"])
    group_lines = []
    for g in group_reports:
        tag = " (inline, not independent)" if g["inline"] else ""
        note = f": {g['reason']}" if g["reason"] else ""
        group_lines.append(f"- Group {g['group']}: {g['status']}{tag}{note}")

    scope_lines = [
        f"- Mode: {mode}",
        f"- Version: {plan['version']}",
    ]
    if mode == "source":
        scope_lines.append(f"- Commit: {plan['head']} ({plan['cleanliness']})")
    scope_lines.append(f"- Markdown files assigned: {file_count} in {len(plan['groups'])} group(s)")
    scope_lines.extend(group_lines)

    # Findings table
    finding_rows = []
    for item in findings:
        ev = item["evidence"]
        if ev == "judgment":
            ev = f"judgment, {item['confidence']}"
        where = f"{item['path']}:{item['line']}"
        problem = item["problem"]
        if item.get("quote"):
            problem = f"\"{item['quote']}\": {problem}"
        finding_rows.append(
            f"| {item['id']} | {escape_cell(ev)} | {escape_cell(item['kind'])} | "
            f"{item['severity']} | {escape_cell(where)} | {escape_cell(problem)} | "
            f"{escape_cell(item.get('proposed', ''))} | {item['status']} |"
        )

    # Approval list
    approval_lines = [
        f"- {item['id']} ({item['path']}:{item['line']}): {item['proposed']}"
        for item in approval_items
    ]
    if not approval_lines:
        approval_lines = ["(none)"]
    approval_note = (
        "Installed copy is read-only; nothing is applied even with `--approve`."
        if mode != "source"
        else "Refuted and unverified findings are excluded from this list."
    )

    # Refuted findings
    refuted_rows = [
        f"| {item['id']} | {escape_cell(item['path'] + ':' + str(item['line']))} | "
        f"{escape_cell(item.get('refuter_where', ''))} | {escape_cell(item.get('refuter_evidence', ''))} |"
        for item in refuted
    ]

    # Removal candidates
    removal_rows = []
    for item in removals:
        patch_val = item.get("patch") or "none"
        eval_val = cov["note"] if not cov["reachable"] else (
            "not run (pass --paid)" if not paid else "pending approved run"
        )
        tests_val = "unchanged" if item["removal_label"] == "removed" else (
            "not run" if mode != "source" or tests_before_failed is None else "before recorded"
        )
        static_val = UNREF_WORDING if item["kind"] == "unreferenced file" else "judgment only"
        if item["removal_label"] == "removed":
            static_val = REMOVED_WORDING
        elif item["removal_label"] == "keep" and item.get("keep_reason"):
            static_val = item["keep_reason"]
        elif item["removal_label"] == "candidate":
            static_val = CANDIDATE_WORDING
        removal_rows.append(
            f"| {item['id']} | {escape_cell(item['path'])} | {item['removal_label']} | "
            f"{escape_cell(static_val)} | {tests_val} | {escape_cell(eval_val)} | {escape_cell(patch_val)} |"
        )

    # Coverage and passes not run
    cov_lines = []
    if mode != "source":
        cov_lines.append("- Tests, measured, apply: not run (the installed copy has no tests or harness).")
    if not paid and mode == "source":
        cov_lines.append("- measured: not run (pass --paid).")
    if cov["reachable"] and paid and mode == "source":
        cov_lines.append(
            f"- Eval slice: {', '.join(cov['cases'])}; worst case ${cov['worst_case_usd']:.2f} "
            f"({cov['attempts']} attempts, ${cov['cap_usd']:.2f} cap). Held-out cases stay out of tuning; "
            "use `--held-out` per `bmode`'s `references/plugin-evals.md` before a decision."
        )
    else:
        cov_lines.append(f"- Eval coverage: {cov['note']}")
    if plan["full"]:
        cov_lines.append(
            f"- Total description characters: {static_data['total_description_chars']} "
            f"across {static_data['total_skills']} skills (budget {TOTAL_DESCRIPTION_BUDGET})."
        )
        if collision_warnings:
            cov_lines.append("- Routing collision warnings:")
            cov_lines.extend(f"  - {w}" for w in collision_warnings)
    if refute_status in ("not run", "invalid"):
        cov_lines.append(f"- Refuter: {refute_status}.")
    for g in group_reports:
        if g["status"] == "not run":
            cov_lines.append(f"- Reviewer group {g['group']}: not run ({g['reason']}).")
    if inline_any or refute_inline:
        cov_lines.append("- Independence: inline, not independent.")

    sections = [
        header,
        "",
        "## Summary",
        *summary_lines,
        "",
        "## Scope",
        *scope_lines,
        "",
        "## Findings",
        "| ID | Evidence | Kind | Sev | Where | Problem | Proposed | Status |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        *(finding_rows if finding_rows else ["(none)"]),
        "",
        "## Approval list",
        approval_note,
        "",
        *approval_lines,
        "",
        "## Refuted findings",
        "| ID | Finding | Refuter where | Evidence |",
        "| --- | --- | --- | --- |",
        *(refuted_rows if refuted_rows else ["(none)"]),
        "",
        "## Removal candidates",
        "| ID | Target | Label | Static | Tests | Eval | Patch |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        *(removal_rows if removal_rows else ["(none)"]),
        "",
        "## Coverage and passes not run",
        *cov_lines,
        "",
    ]
    return "\n".join(sections)


def cmd_plan(argv: list[str]) -> int:
    plugin_root, manifest = locate_plugin_root()
    full = False
    paid = False
    approve = False
    out_raw: Optional[str] = None
    targets: list[str] = []

    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--full":
            full = True
        elif arg == "--paid":
            paid = True
        elif arg == "--approve":
            approve = True
        elif arg == "--out":
            if idx + 1 >= len(argv):
                fail("missing value for --out")
            idx += 1
            out_raw = argv[idx]
        elif arg.startswith("--out="):
            out_raw = arg[len("--out=") :]
        elif arg.startswith("-"):
            fail("unknown option")
        else:
            targets.append(arg)
        idx += 1

    valid_skills = list_skills(plugin_root)
    if full and targets:
        fail("usage error: --full takes no skill name")
    if len(targets) > 1:
        fail("usage error: expected one skill name or --full")
    if not full and not targets:
        fail("usage error: pass a skill name or --full\nValid skills: " + ", ".join(valid_skills))
    if out_raw is None:
        fail("usage error: --out RUN_DIR is required")

    target = ""
    if not full:
        target = targets[0]
        if not SKILL_NAME_RE.fullmatch(target):
            fail("invalid skill name; expected a bare lowercase kebab-case name")
        if target not in valid_skills:
            if target in list_playbooks(plugin_root):
                fail(
                    "unknown skill; audit playbooks with /byte-stack:audit bmode\n"
                    "Valid skills: " + ", ".join(valid_skills)
                )
            close = difflib.get_close_matches(target, valid_skills, n=3, cutoff=0.6)
            msg = "unknown skill"
            if close:
                msg += "\nClose matches: " + ", ".join(close)
            msg += "\nValid skills: " + ", ".join(valid_skills)
            fail(msg)

    run_dir = validate_out_dir(out_raw)
    run_dir.mkdir(parents=True, exist_ok=True)
    snap = run_dir / "plugin"
    copy_snapshot(plugin_root, snap)

    mode, repo_root, head, cleanliness = detect_mode(plugin_root)
    target_skills = list_skills(snap) if full else [target]
    static_data = run_static_checks(snap, target_skills, full)
    write_json(run_dir / "static.json", static_data)

    units = collect_md_units(snap, target_skills, full)
    groups = pack_groups(units)
    briefs = write_briefs(plugin_root, run_dir, groups)

    plan = {
        "mode": mode,
        "repo_root": str(repo_root) if repo_root else "",
        "version": str(manifest.get("version", "unknown")),
        "head": head,
        "cleanliness": cleanliness,
        "full": full,
        "target": target,
        "paid": paid,
        "approve": approve,
        "groups": groups,
        "briefs": briefs,
        "eval_coverage": eval_coverage_for(target, full),
    }
    write_json(run_dir / "plan.json", plan)
    return 0


def cmd_report(argv: list[str]) -> int:
    plugin_root, _manifest = locate_plugin_root()
    run_raw: Optional[str] = None
    tests_before_raw: Optional[str] = None
    tests_after_raw: Optional[str] = None
    paid_override: Optional[bool] = None
    approve_override: Optional[bool] = None
    inline_flag = False

    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--tests-before":
            if idx + 1 >= len(argv):
                fail("missing value for --tests-before")
            idx += 1
            tests_before_raw = argv[idx]
        elif arg == "--tests-after":
            if idx + 1 >= len(argv):
                fail("missing value for --tests-after")
            idx += 1
            tests_after_raw = argv[idx]
        elif arg == "--paid":
            paid_override = True
        elif arg == "--approve":
            approve_override = True
        elif arg == "--inline":
            inline_flag = True
        elif arg.startswith("-"):
            fail("unknown option")
        elif run_raw is None:
            run_raw = arg
        else:
            fail("usage error: expected one RUN_DIR")
        idx += 1

    if run_raw is None:
        fail("usage error: RUN_DIR is required")
    run_dir = validate_existing_run_dir(run_raw)
    plan_path = run_dir / "plan.json"
    static_path = run_dir / "static.json"
    snap = run_dir / "plugin"
    if not plan_path.is_file() or not static_path.is_file() or not snap.is_dir():
        fail("RUN_DIR is missing plan output")

    try:
        plan = load_json_file(plan_path)
        static_data = load_json_file(static_path)
    except (OSError, ValueError):
        fail("RUN_DIR contains unreadable plan output")
    if not isinstance(plan, dict) or not isinstance(static_data, dict):
        fail("RUN_DIR contains invalid plan output")
    paid = bool(plan.get("paid", False)) if paid_override is None else paid_override
    approve = bool(plan.get("approve", False)) if approve_override is None else approve_override

    tests_before_path = Path(tests_before_raw) if tests_before_raw else (run_dir / "tests-before.log")
    tests_after_path = Path(tests_after_raw) if tests_after_raw else (run_dir / "tests-after.log")
    tests_before_failed: Optional[list[str]] = None
    tests_after_failed: Optional[list[str]] = None
    collision_warnings: list[str] = []
    if tests_before_path.is_file() and not tests_before_path.is_symlink():
        before_text = tests_before_path.read_text(encoding="utf-8", errors="replace")
        tests_before_failed = parse_failed_modules(before_text)
        collision_warnings = parse_collision_warnings(before_text)
    if tests_after_path.is_file() and not tests_after_path.is_symlink():
        after_text = tests_after_path.read_text(encoding="utf-8", errors="replace")
        tests_after_failed = parse_failed_modules(after_text)

    findings: list[dict[str, Any]] = []
    for idx_s, item in enumerate(static_data.get("findings", []), start=1):
        entry = {
            "id": f"S-{idx_s:02d}",
            "evidence": "static",
            "kind": item["kind"],
            "severity": item["severity"],
            "confidence": "high",
            "path": item["path"],
            "line": item["line"],
            "quote": item.get("quote", ""),
            "problem": item["problem"],
            "proposed": item.get("proposed", ""),
            "removal_label": item.get("removal_label", ""),
            "status": "static",
            "patch": "",
        }
        findings.append(entry)

    if tests_before_failed:
        for idx_t, mod in enumerate(tests_before_failed, start=1):
            findings.append({
                "id": f"T-{idx_t:02d}",
                "evidence": "test",
                "kind": "test failure",
                "severity": "High",
                "confidence": "high",
                "path": f"tests/{mod}.py",
                "line": 1,
                "quote": "",
                "problem": f"Test module `{mod}` failed before apply.",
                "proposed": f"Fix failing test module `{mod}`.",
                "removal_label": "",
                "status": "test",
                "patch": "",
            })

    group_reports: list[dict[str, Any]] = []
    raw_judgment: list[dict[str, Any]] = []
    inline_any = inline_flag
    for g_idx in range(1, len(plan.get("groups", [])) + 1):
        g_status, g_inline, g_findings, g_reason = validate_findings_file(
            run_dir / f"findings-{g_idx}.json", snap, g_idx
        )
        inline_any = inline_any or g_inline
        group_reports.append({
            "group": g_idx,
            "status": g_status,
            "inline": g_inline,
            "reason": g_reason,
        })
        raw_judgment.extend(g_findings)

    deduped_judgment = dedup_judgment(raw_judgment)
    judgment_entries: list[dict[str, Any]] = []
    verified_judgment: list[dict[str, Any]] = []
    for idx_j, item in enumerate(deduped_judgment, start=1):
        quote_ok = verify_quote(snap, item["path"], item["line"], item["quote"])
        entry = {
            "id": f"J-{idx_j:02d}",
            "evidence": "judgment",
            "kind": item["kind"],
            "severity": item["severity"],
            "confidence": item["confidence"],
            "path": item["path"],
            "line": item["line"],
            "quote": item["quote"],
            "problem": item["claim"],
            "proposed": item["proposed"],
            "removal_label": "candidate" if (quote_ok and item["removal_candidate"]) else "",
            "status": "not run" if quote_ok else "unverified",
            "patch": "",
        }
        judgment_entries.append(entry)
        if quote_ok:
            verified_judgment.append(entry)

    refute_status, refute_inline, verdicts = load_refute_file(run_dir / "refute.json")
    for entry in verified_judgment:
        verdict_obj = verdicts.get(entry["id"])
        if verdict_obj is not None:
            entry["status"] = verdict_obj["verdict"]
            entry["refuter_where"] = verdict_obj["where"]
            entry["refuter_evidence"] = verdict_obj["evidence"]
            if verdict_obj["verdict"] == "refuted":
                entry["removal_label"] = ""

    refute_brief_path = run_dir / "refute-brief.md"
    if verified_judgment and (
        refute_status in ("not run", "invalid")
        or any(e["status"] == "not run" for e in verified_judgment)
    ):
        write_refute_brief(plugin_root, run_dir, verified_judgment)
    elif not verified_judgment and refute_brief_path.exists():
        refute_brief_path.unlink()

    findings.extend(judgment_entries)

    # Apply metadata from a previous `audit.py apply` run, if present.
    apply_data: Optional[dict[str, Any]] = None
    apply_path = run_dir / "apply.json"
    if apply_path.is_file() and not apply_path.is_symlink():
        try:
            loaded = load_json_file(apply_path)
            if isinstance(loaded, dict):
                apply_data = loaded
        except (OSError, ValueError):
            apply_data = None

    patches_dir = run_dir / "patches"
    if patches_dir.exists():
        shutil.rmtree(patches_dir)
    patches_dir.mkdir(parents=True, exist_ok=True)
    for entry in findings:
        if entry["kind"] == "unreferenced file" and entry["status"] not in ("refuted", "unverified"):
            patch_text = generate_delete_patch(snap, entry["path"])
            if patch_text is not None:
                patch_name = f"{entry['id'].lower()}-{Path(entry['path']).name}.patch"
                patch_file = patches_dir / patch_name
                patch_file.write_text(patch_text, encoding="utf-8")
                entry["patch"] = f"patches/{patch_name}"
        if apply_data is not None and entry["id"] in apply_data.get("outcomes", {}):
            outcome = apply_data["outcomes"][entry["id"]]
            if isinstance(outcome, dict) and outcome.get("label"):
                entry["removal_label"] = outcome["label"]
                if outcome.get("reason"):
                    entry["keep_reason"] = outcome["reason"]

    out_findings = {
        "mode": plan["mode"],
        "version": plan["version"],
        "target": "--full" if plan["full"] else plan["target"],
        "paid": paid,
        "approve": approve,
        "groups": group_reports,
        "refuter_status": refute_status,
        "refuter_inline": refute_inline,
        "findings": findings,
    }
    write_json(run_dir / "findings.json", out_findings)

    report_md = build_report_markdown(
        plan=plan,
        findings=findings,
        group_reports=group_reports,
        refute_status=refute_status,
        refute_inline=refute_inline,
        static_data=static_data,
        tests_before_failed=tests_before_failed,
        tests_after_failed=tests_after_failed,
        collision_warnings=collision_warnings,
        apply_data=apply_data,
        paid=paid,
        approve=approve,
        inline_any=inline_any,
    )
    (run_dir / "report.md").write_text(report_md, encoding="utf-8")
    return 0


def run_unittest_modules(repo_root: Path, modules: list[str], log_path: Path) -> list[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = "tests"
    failed: list[str] = []
    chunks: list[str] = []
    for mod in modules:
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", mod],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        chunks.append(f"=== {mod} (exit {proc.returncode}) ===\n{proc.stdout}{proc.stderr}\n")
        if proc.returncode != 0:
            failed.append(mod)
    log_path.write_text("".join(chunks), encoding="utf-8")
    return failed


def cmd_apply(argv: list[str]) -> int:
    plugin_root, _manifest = locate_plugin_root()
    if len(argv) != 1 or argv[0].startswith("-"):
        fail("usage error: apply takes one RUN_DIR")
    run_dir = validate_existing_run_dir(argv[0])
    plan_path = run_dir / "plan.json"
    findings_path = run_dir / "findings.json"
    if not plan_path.is_file() or not findings_path.is_file():
        fail("RUN_DIR is missing plan or report output")
    plan = load_json_file(plan_path)
    mode, repo_root, _head, _clean = detect_mode(plugin_root)
    if plan.get("mode") != "source" or mode != "source" or repo_root is None:
        fail("nothing applied: the installed copy is read-only")

    findings_data = load_json_file(findings_path)
    patch_items = [
        item for item in findings_data.get("findings", [])
        if item.get("patch") and item.get("status") not in ("refuted", "unverified")
    ]
    if not patch_items:
        write_json(
            run_dir / "apply.json",
            {"applied": [], "reverted": False, "reason": "no removal patches to apply", "outcomes": {}},
        )
        return cmd_report([str(run_dir)])

    patch_paths = [str((run_dir / item["patch"]).resolve()) for item in patch_items]
    for pp in patch_paths:
        if not Path(pp).is_file():
            fail("removal patch file is missing")

    check_res = run_git(repo_root, "apply", "--check", *patch_paths)
    if check_res.returncode != 0:
        outcomes = {
            item["id"]: {"label": "keep", "reason": "patch does not apply"}
            for item in patch_items
        }
        write_json(
            run_dir / "apply.json",
            {"applied": [], "reverted": False, "reason": "patch does not apply", "outcomes": outcomes},
        )
        return cmd_report([str(run_dir)])

    modules = parse_release_modules(repo_root / ".github/workflows/byte-stack-release.yml")
    before_log = run_dir / "tests-before.log"
    if before_log.is_file() and not before_log.is_symlink():
        before_failed = set(parse_failed_modules(before_log.read_text(encoding="utf-8", errors="replace")))
    else:
        before_failed = set(run_unittest_modules(repo_root, modules, before_log))

    apply_res = run_git(repo_root, "apply", *patch_paths)
    if apply_res.returncode != 0:
        fail("git apply failed")

    after_failed = set(run_unittest_modules(repo_root, modules, run_dir / "tests-after.log"))
    newly_failed = sorted(after_failed - before_failed)
    if newly_failed:
        rev_res = run_git(repo_root, "apply", "-R", *patch_paths)
        if rev_res.returncode != 0:
            fail("git apply -R failed after test failure")
        reason = "reverted: newly failing module(s): " + ", ".join(newly_failed)
        outcomes = {
            item["id"]: {"label": "keep", "reason": reason}
            for item in patch_items
        }
        write_json(
            run_dir / "apply.json",
            {
                "applied": [item["patch"] for item in patch_items],
                "reverted": True,
                "reason": reason,
                "newly_failed": newly_failed,
                "outcomes": outcomes,
            },
        )
    else:
        outcomes = {}
        for item in patch_items:
            if item.get("removal_label") == "unreferenced":
                outcomes[item["id"]] = {"label": "removed", "reason": REMOVED_WORDING}
            else:
                outcomes[item["id"]] = {"label": item.get("removal_label") or "candidate", "reason": ""}
        write_json(
            run_dir / "apply.json",
            {
                "applied": [item["patch"] for item in patch_items],
                "reverted": False,
                "reason": "",
                "newly_failed": [],
                "outcomes": outcomes,
            },
        )
    return cmd_report([str(run_dir)])


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--help" in args or "-h" in args:
        sys.stdout.write(HELP_TEXT)
        return 0
    plugin_root, _manifest = locate_plugin_root()
    if not args:
        fail("usage error: pass plan, report, or apply\nValid skills: " + ", ".join(list_skills(plugin_root)))
    subcmd, rest = args[0], args[1:]
    if subcmd == "plan":
        return cmd_plan(rest)
    if subcmd == "report":
        return cmd_report(rest)
    if subcmd == "apply":
        return cmd_apply(rest)
    fail("unknown subcommand; expected plan, report, or apply")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
