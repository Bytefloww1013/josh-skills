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

HELP_TEXT = """Usage: /byte-stack:audit <skill> | bmode [<playbook>] | --full [--paid] [--approve] | --help

Arguments:
  <skill>             Bare name of one byte-stack skill.
  bmode [<playbook>]  Audit all of bmode, or one bundled playbook (bare name, no .md).

Options:
  --full              Audit every skill and agent in the plugin; takes no skill or playbook name.
  --paid              Allow the opt-in measured eval step (off by default).
  --approve           Approve all findings and apply changes without a y/n prompt (source checkout only).
  --help, -h          Print this help text and exit.
"""

SKILL_NAME_RE = re.compile(r"\A[a-z0-9]+(?:-[a-z0-9]+)*\Z")
ASSET_REF_RE = re.compile(r"(?<![A-Za-z0-9_./:-])(?:references|scripts)/([A-Za-z0-9_./-]+)")
BYTE_STACK_REF_RE = re.compile(r"`byte-stack:([a-z0-9][a-z0-9-]*)`")
OPTIONAL_RE = re.compile(r"\boptional\b", re.IGNORECASE)
NOT_OPTIONAL_RE = re.compile(
    r"\b(?:(?:not|never|isn['’]t|aren['’]t|no\s+longer)\s+|non-)optional\b",
    re.IGNORECASE,
)
EXTERNAL_REPO_RE = re.compile(
    r"\b(?:home|target|other|external|consumer)\s+repo(?:sitory)?\b"
    r"|\b(?:in|of|from)\s+another\s+repo(?:sitory)?\b"
    r"|\brepo(?:sitory)?\s+has\b",
    re.IGNORECASE,
)
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
CONTENTS_RE = re.compile(r"(?im)^(?:##+\s+(?:table of\s+)?contents\b|contents:)")
FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
RAN_TESTS_RE = re.compile(r"^Ran ([1-9][0-9]*) tests? in ", re.M)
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
VALID_REMOVAL_SCOPES = ("", "file", "section")
VALID_APPLY_PHASES = ("applied", "settled", "revert_failed")
SEVERITY_RANK = {"High": 0, "Medium": 1, "Low": 2, "Info": 3}
CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}

DESCRIPTION_CHAR_LIMIT = 1024
TOTAL_DESCRIPTION_BUDGET = 8000
SKILL_BODY_LINE_LIMIT = 500
REFERENCE_LINE_LIMIT = 100
MAX_GROUPS = 4

# Single source of truth mapping covered bmode playbooks to their tuning fires cases.
PLAYBOOK_TUNING_FIRES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("feature", ("pr35-fires", "pr95-fires")),
    ("bug-fix", ("pr85-fires",)),
    ("refactoring", ("pr87-fires",)),
)
ALL_TUNING_FIRES = tuple(sorted({cid for _pb, cids in PLAYBOOK_TUNING_FIRES for cid in cids}))
EVAL_MODEL_NOTE = "selected by bmode's eval playbook"
DEFAULT_ATTEMPTS = 3
DEFAULT_CAP_USD = 1.0
PLUGIN_PREFIX = "plugins/byte-stack/"

CLEAN_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
GIT_OP_MARKERS = (
    "rebase-merge",
    "rebase-apply",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
)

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


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _is_str_list(val: Any) -> bool:
    return isinstance(val, list) and all(isinstance(x, str) for x in val)


def _bad_fields(
    d: dict[str, Any],
    strs: tuple[str, ...] = (),
    ints: tuple[str, ...] = (),
    bools: tuple[str, ...] = (),
    str_lists: tuple[str, ...] = (),
    opt_strs: tuple[str, ...] = (),
    opt_bools: tuple[str, ...] = (),
) -> bool:
    return (
        any(not isinstance(d.get(k), str) for k in strs)
        or any(not _is_int(d.get(k)) for k in ints)
        or any(not isinstance(d.get(k), bool) for k in bools)
        or any(not _is_str_list(d.get(k)) for k in str_lists)
        or any(k in d and not isinstance(d[k], str) for k in opt_strs)
        or any(k in d and not isinstance(d[k], bool) for k in opt_bools)
    )


def _check_plan(data: dict[str, Any]) -> str:
    if data.get("mode") not in ("source", "installed"):
        return "mode invalid"
    if _bad_fields(data, ("version", "target"), (), ("full",), (), ("playbook", "head", "cleanliness"), ("paid", "approve")):
        return "fields invalid"
    groups = data.get("groups")
    if not isinstance(groups, list) or not all(
        isinstance(g, list) and all(isinstance(i, dict) and not _bad_fields(i, ("path",), ("lines",)) for i in g)
        for g in groups
    ):
        return "groups invalid"
    cov = data.get("eval_coverage")
    if not isinstance(cov, dict) or _bad_fields(cov, ("note",), (), ("reachable",)):
        return "eval coverage invalid"
    if cov["reachable"] and (
        _bad_fields(cov, ("model",), ("attempts",), (), ("cases",))
        or not _is_num(cov.get("cap_usd"))
        or not _is_num(cov.get("worst_case_usd"))
    ):
        return "eval coverage fields invalid"
    return ""


def _check_static(data: dict[str, Any]) -> str:
    if _bad_fields(data, (), ("total_skills", "total_description_chars")):
        return "totals invalid"
    items = data.get("findings")
    if not isinstance(items, list) or not all(
        isinstance(i, dict)
        and i.get("severity") in VALID_SEVERITIES
        and not _bad_fields(i, ("kind", "path", "problem"), ("line",), (), (), ("quote", "proposed", "removal_label"))
        for i in items
    ):
        return "findings invalid"
    return ""


def _check_findings_report(data: dict[str, Any]) -> str:
    items = data.get("findings")
    if not isinstance(items, list) or not all(
        isinstance(i, dict)
        and not _bad_fields(i, ("id", "kind", "path", "status", "removal_label"), ("line",), (), (), ("proposed", "removal_scope", "patch"))
        and bool(i["id"])
        and i["line"] >= 1
        for i in items
    ):
        return "findings invalid"
    return ""


def _check_apply(data: dict[str, Any]) -> str:
    if data.get("phase") not in VALID_APPLY_PHASES:
        return "phase invalid"
    if _bad_fields(
        data,
        ("head", "reason"),
        (),
        ("reverted", "revert_failed"),
        ("applied", "applied_ids", "failed_ids", "patch_paths", "refactor_paths", "residual_paths", "newly_failed"),
        (),
        ("tests_could_not_run",),
    ) or not data["head"]:
        return "fields invalid"
    outcomes = data.get("outcomes")
    if not isinstance(outcomes, dict) or not all(
        isinstance(k, str) and isinstance(v, dict) and not _bad_fields(v, opt_strs=("label", "reason"))
        for k, v in outcomes.items()
    ):
        return "outcomes invalid"
    return ""


def load_state_json(
    path: Path,
    label: str,
    checker: Any = None,
    *,
    fail_on_error: bool = True,
) -> tuple[Optional[dict[str, Any]], str]:
    reason = ""
    if path.is_symlink():
        reason = "must not be a symlink"
    elif not path.exists():
        reason = "missing"
    elif not path.is_file():
        reason = "must be a regular file"
    else:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            reason = "invalid JSON"
        else:
            if not isinstance(data, dict):
                reason = "must be an object"
            else:
                if checker is not None:
                    reason = checker(data)
                if not reason:
                    return data, ""
    if fail_on_error:
        fail(f"{label} {reason}")
    return None, reason


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def read_manifest(plugin_root: Path) -> Optional[dict[str, Any]]:
    for rel in MANIFEST_CANDIDATES:
        candidate = plugin_root / rel
        if candidate.is_file() and not candidate.is_symlink():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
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
    return sorted(p.stem for p in playbooks_dir.glob("*.md") if p.is_file() and not p.is_symlink())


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


def porcelain_paths(repo_root: Path, scope: str, *, allow_fail: bool = False) -> list[str]:
    """Return sorted plugin-relative paths with staged, unstaged, or untracked changes."""
    res = run_git(repo_root, "status", "--porcelain", "-z", "--untracked-files=all", "--", scope)
    if res.returncode != 0:
        if allow_fail:
            return [scope]
        fail("git status failed")
    paths: set[str] = set()
    entries = res.stdout.split("\0")
    idx = 0
    while idx < len(entries):
        item = entries[idx]
        idx += 1
        if len(item) < 4:
            continue
        status_xy = item[:2]
        raw_path = item[3:]
        paths.add(raw_path[len(PLUGIN_PREFIX) :] if raw_path.startswith(PLUGIN_PREFIX) else raw_path)
        if status_xy[0] in ("R", "C") or status_xy[1] in ("R", "C"):
            if idx < len(entries) and entries[idx]:
                old_path = entries[idx]
                paths.add(old_path[len(PLUGIN_PREFIX) :] if old_path.startswith(PLUGIN_PREFIX) else old_path)
            idx += 1
    return sorted(paths)


def git_operation_in_progress(repo_root: Path) -> bool:
    for marker in GIT_OP_MARKERS:
        res = run_git(repo_root, "rev-parse", "--git-path", marker)
        if res.returncode != 0:
            fail("git state check failed")
        raw = res.stdout.strip()
        if not raw:
            continue
        marker_path = Path(raw)
        if not marker_path.is_absolute():
            marker_path = repo_root / marker_path
        if marker_path.exists():
            return True
    return False


def git_head_sha(repo_root: Path) -> str:
    res = run_git(repo_root, "rev-parse", "--verify", "HEAD")
    if res.returncode != 0 or not res.stdout.strip():
        fail("git HEAD could not be read")
    return res.stdout.strip()


def format_revert_reason(core: str, revert_ok: bool, residual: list[str]) -> str:
    if revert_ok:
        return f"reverted: {core}"
    return f"revert failed: {core}; residual: {', '.join(residual) or 'unknown'}"


def restore_plugin_tree(repo_root: Path) -> tuple[bool, list[str]]:
    # Safe only because cmd_apply verified plugins/byte-stack/ had no uncommitted or untracked files first.
    reset_res = run_git(repo_root, "reset", "--quiet", "HEAD", "--", "plugins/byte-stack")
    checkout_res = run_git(repo_root, "checkout", "HEAD", "--", "plugins/byte-stack")
    clean_res = run_git(repo_root, "clean", "-fd", "--", "plugins/byte-stack")
    residual = porcelain_paths(repo_root, "plugins/byte-stack", allow_fail=True)
    ok = (
        reset_res.returncode == 0
        and checkout_res.returncode == 0
        and clean_res.returncode == 0
        and residual == []
    )
    return ok, residual


def line_paragraphs(lines: list[str]) -> list[str]:
    """Map each 0-based line index to its enclosing prose paragraph or list item."""
    blocks: list[list[int]] = []
    current: list[int] = []
    in_fence = False
    for idx, line in enumerate(lines):
        if FENCE_RE.match(line):
            in_fence = not in_fence
            if current:
                blocks.append(current)
                current = []
            continue
        if in_fence or not line.strip():
            if current:
                blocks.append(current)
                current = []
            continue
        if LIST_ITEM_RE.match(line) and current:
            blocks.append(current)
            current = [idx]
        else:
            current.append(idx)
    if current:
        blocks.append(current)

    mapping = [""] * len(lines)
    for idxs in blocks:
        text = " ".join(lines[i].strip() for i in idxs)
        for i in idxs:
            mapping[i] = text
    return mapping


def is_optional_ref(sent: str) -> bool:
    prose = ASSET_REF_RE.sub("", BYTE_STACK_REF_RE.sub("", sent))
    return bool(OPTIONAL_RE.search(NOT_OPTIONAL_RE.sub("", prose)))


def sentence_for_ref(paragraph: str, ref: str) -> str:
    for sentence in SENTENCE_SPLIT_RE.split(paragraph):
        if ref in sentence:
            return sentence
    return paragraph


def make_finding(
    fid: str,
    evidence: str,
    kind: str,
    severity: str,
    path: str,
    line: int,
    problem: str,
    *,
    confidence: str = "high",
    quote: str = "",
    proposed: str = "",
    removal_label: str = "",
    removal_scope: str = "",
    status: str = "",
) -> dict[str, Any]:
    return {
        "id": fid,
        "evidence": evidence,
        "kind": kind,
        "severity": severity,
        "confidence": confidence,
        "path": path,
        "line": line,
        "quote": quote,
        "problem": problem,
        "proposed": proposed,
        "removal_label": removal_label,
        "removal_scope": removal_scope,
        "status": status or evidence,
        "patch": "",
    }


def make_apply_state(
    *,
    head: str,
    applied: list[str],
    applied_ids: list[str],
    failed_ids: list[str],
    patch_paths: list[str],
    reason: str,
    outcomes: dict[str, dict[str, str]],
    phase: str = "applied",
    reverted: bool = False,
    revert_failed: bool = False,
    residual_paths: Optional[list[str]] = None,
    tests_could_not_run: bool = False,
) -> dict[str, Any]:
    return {
        "phase": phase,
        "head": head,
        "applied": applied,
        "applied_ids": applied_ids,
        "failed_ids": failed_ids,
        "patch_paths": patch_paths,
        "refactor_paths": [],
        "reverted": reverted,
        "revert_failed": revert_failed,
        "residual_paths": list(residual_paths or []),
        "reason": reason,
        "newly_failed": [],
        "tests_could_not_run": tests_could_not_run,
        "outcomes": outcomes,
    }


def is_whole_file_candidate(entry: dict[str, Any]) -> bool:
    scope = entry.get("removal_scope", "")
    if scope == "file":
        return True
    if scope == "section":
        return False
    return entry["line"] == 1 and Path(entry["path"]).name != "SKILL.md"


def is_whole_file_removal(entry: dict[str, Any]) -> bool:
    return (
        entry.get("kind") == "unreferenced file"
        or (entry.get("removal_label") == "candidate" and is_whole_file_candidate(entry))
    )


def has_proposal_text(entry: dict[str, Any]) -> bool:
    proposed = entry.get("proposed", "")
    return isinstance(proposed, str) and bool(proposed.strip()) and not proposed.strip().startswith("None:")


def is_actionable(entry: dict[str, Any]) -> bool:
    if entry.get("status") in ("refuted", "unverified"):
        return False
    return has_proposal_text(entry) or is_whole_file_removal(entry)


def approval_action_text(entry: dict[str, Any]) -> str:
    if has_proposal_text(entry):
        return entry["proposed"].strip()
    return f"Remove `{entry['path']}`."


def iter_playbook_frontmatter_skills(text: str) -> list[tuple[int, str, bool]]:
    """Return (line_no, skill_name, is_optional) for bare names in playbook frontmatter."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    end_idx = next((idx for idx in range(1, len(lines)) if lines[idx].strip() == "---"), None)
    if end_idx is None:
        return []
    entries: list[tuple[int, str, bool]] = []
    for idx in range(1, end_idx):
        line = lines[idx]
        if ":" not in line or line.startswith((" ", "\t", "#")):
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        if key not in ("skills", "principles", "optional-companions"):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        is_opt = key == "optional-companions"
        for part in val.split(","):
            name = part.strip()
            if name and ":" not in name:
                entries.append((idx + 1, name, is_opt))
    return entries


def read_declared_skills(snap: Path, playbook: str) -> set[str]:
    pb_path = snap / "skills/bmode/playbooks" / f"{playbook}.md"
    text = read_text_if_utf8(pb_path)
    if text is None:
        return set()
    return {name for _line_no, name, _is_opt in iter_playbook_frontmatter_skills(text)}


def validate_delete_target(repo_root: Path, plugin_root: Path, raw_path: Any) -> tuple[str, Path]:
    if not isinstance(raw_path, str) or not raw_path or any(c in raw_path for c in ("\x00", "\n", "\r")):
        fail("invalid removal target path")
    if raw_path.startswith("/") or "\\" in raw_path:
        fail("invalid removal target path")
    parts = raw_path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        fail("invalid removal target path")
    cur = plugin_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            fail("removal target path must not be a symlink")
    try:
        cur.resolve().relative_to(plugin_root.resolve())
    except ValueError:
        fail("removal target path escapes plugins/byte-stack")
    try:
        st = cur.lstat()
    except OSError:
        fail("removal target file is missing")
    if not stat.S_ISREG(st.st_mode):
        fail("removal target must be a regular file")
    expected = f"{PLUGIN_PREFIX}{raw_path}"
    ls = run_git(repo_root, "ls-files", "-z", "-s", "--", f":(literal){expected}")
    if ls.returncode != 0:
        fail("git tracked-file check failed")
    entries = [e for e in ls.stdout.split("\0") if e]
    if len(entries) != 1 or "\t" not in entries[0]:
        fail("removal target must be a tracked regular file")
    meta, tracked_path = entries[0].split("\t", 1)
    fields = meta.split()
    if (
        len(fields) != 3
        or fields[0] not in ("100644", "100755")
        or fields[2] != "0"
        or tracked_path != expected
    ):
        fail("removal target must be a tracked regular file")
    return raw_path, cur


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


def run_static_checks(
    snap: Path,
    target_skills: list[str],
    full: bool,
    playbook: str = "",
) -> dict[str, Any]:
    all_files = walk_shipped_files(snap)
    all_skills = set(list_skills(snap))
    findings: list[dict[str, Any]] = []
    target_set = set(target_skills)

    # 1. Unreferenced asset files under skills/<skill>/{references,scripts}/
    # Skipped in playbook mode because one playbook cannot prove a shared file unused.
    if not playbook:
        referrer_texts: dict[str, str] = {}
        for path in all_files:
            rel = path.relative_to(snap).as_posix()
            if rel in NON_REFERRERS:
                continue
            content = read_text_if_utf8(path)
            if content is not None:
                referrer_texts[rel] = content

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

    # 2. Dangling references and size checks on audited skills (or bmode + one playbook)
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

    if playbook:
        target_md_paths = [
            p for p in (
                snap / "skills/bmode/SKILL.md",
                snap / "skills/bmode/playbooks" / f"{playbook}.md",
            )
            if p.is_file() and not p.is_symlink()
        ]
        pb_rel = f"skills/bmode/playbooks/{playbook}.md"
        pb_text = read_text_if_utf8(snap / pb_rel)
        if pb_text is not None:
            pb_lines = pb_text.splitlines()
            for line_no, name, is_opt in iter_playbook_frontmatter_skills(pb_text):
                if name not in all_skills:
                    findings.append({
                        "evidence": "static",
                        "kind": "dangling reference",
                        "severity": "Info" if is_opt else "Low",
                        "path": pb_rel,
                        "line": line_no,
                        "quote": pb_lines[line_no - 1].strip(),
                        "problem": f"Declared skill `{name}` is not bundled.",
                        "proposed": "None: marked optional." if is_opt else "Add the skill or fix the frontmatter name.",
                        "removal_label": "",
                    })
    else:
        target_md_paths = [
            md_path
            for skill in sorted(target_set)
            for md_path in sorted((snap / "skills" / skill).rglob("*.md"))
            if not any(part in SKIP_DIRS for part in md_path.parts) and not md_path.is_symlink()
        ]

    for md_path in target_md_paths:
        rel = md_path.relative_to(snap).as_posix()
        text = read_text_if_utf8(md_path)
        if text is None:
            continue
        lines = text.splitlines()
        parts = rel.split("/")
        skill = parts[1]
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

        paragraphs = line_paragraphs(lines)
        in_fence = False
        for line_no, line in enumerate(lines, start=1):
            if FENCE_RE.match(line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            paragraph = paragraphs[line_no - 1]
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
                sent = sentence_for_ref(paragraph, norm_ref)
                if prefix == "scripts" and EXTERNAL_REPO_RE.search(sent):
                    continue
                is_opt = is_optional_ref(sent)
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
                    is_opt = is_optional_ref(sentence_for_ref(paragraph, f"byte-stack:{name}"))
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


def collect_md_units(
    snap: Path,
    target_skills: list[str],
    full: bool,
    playbook: str = "",
) -> list[tuple[str, list[dict[str, Any]]]]:
    if playbook:
        files: list[dict[str, Any]] = []
        for rel in ("skills/bmode/SKILL.md", f"skills/bmode/playbooks/{playbook}.md"):
            md_path = snap / rel
            if md_path.is_file() and not md_path.is_symlink():
                text = read_text_if_utf8(md_path) or ""
                files.append({"path": rel, "lines": len(text.splitlines())})
        return [(f"playbook:{playbook}", files)] if files else []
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


def write_briefs(plugin_root: Path, run_dir: Path, groups: list[list[dict[str, Any]]]) -> None:
    template = (plugin_root / "skills/audit/references/reviewer.md").read_text(encoding="utf-8")
    snap = run_dir / "plugin"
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
        (run_dir / f"brief-{idx}.md").write_text(content, encoding="utf-8")


def eval_coverage_for(snap: Path, target: str, full: bool, playbook: str = "") -> dict[str, Any]:
    if playbook:
        cases_map = dict(PLAYBOOK_TUNING_FIRES)
        if playbook not in cases_map:
            return {
                "reachable": False, "weak": False, "playbooks": [], "cases": [],
                "note": "no eval coverage", "model": "", "attempts": 0, "cap_usd": 0.0, "worst_case_usd": 0.0,
            }
        cases = sorted(cases_map[playbook])
        return {
            "reachable": True, "weak": False, "playbooks": [playbook], "cases": cases,
            "note": f"Reaches {playbook}.md tuning cases.",
            "model": EVAL_MODEL_NOTE, "attempts": DEFAULT_ATTEMPTS, "cap_usd": DEFAULT_CAP_USD,
            "worst_case_usd": round(2 * DEFAULT_ATTEMPTS * len(cases) * DEFAULT_CAP_USD, 2),
        }
    if full or target == "bmode":
        playbooks = [pb for pb, _cids in PLAYBOOK_TUNING_FIRES]
        cases = list(ALL_TUNING_FIRES)
        weak = False
        note = "Reaches feature.md, bug-fix.md, and refactoring.md tuning cases (other playbooks have no case)."
    else:
        playbooks = []
        matched_cases: set[str] = set()
        for pb, cids in PLAYBOOK_TUNING_FIRES:
            if target in read_declared_skills(snap, pb):
                playbooks.append(pb)
                matched_cases.update(cids)
        if not matched_cases:
            return {
                "reachable": False, "weak": False, "playbooks": [], "cases": [],
                "note": "no eval coverage", "model": "", "attempts": 0, "cap_usd": 0.0, "worst_case_usd": 0.0,
            }
        cases = sorted(matched_cases)
        weak = True
        note = f"Weak coverage: declared by {', '.join(f'{pb}.md' for pb in playbooks)}; bmode reads it only as needed."
    return {
        "reachable": True, "weak": weak, "playbooks": playbooks, "cases": cases, "note": note,
        "model": EVAL_MODEL_NOTE, "attempts": DEFAULT_ATTEMPTS, "cap_usd": DEFAULT_CAP_USD,
        "worst_case_usd": round(2 * DEFAULT_ATTEMPTS * len(cases) * DEFAULT_CAP_USD, 2),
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
    data, reason = load_state_json(path, "findings file", fail_on_error=False)
    if data is None:
        return "not run", False, [], f"findings file {reason}"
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
        removal_scope = item.get("removal_scope", "")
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
        if removal_scope not in VALID_REMOVAL_SCOPES:
            return "not run", False, [], "finding removal_scope invalid"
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
            "removal_scope": removal_scope,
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
    line_start = sum(len(lines[idx]) + 1 for idx in range(line - 1))
    line_end = line_start + len(lines[line - 1])
    pos = norm_text.find(norm_quote, line_start)
    return pos != -1 and pos < line_end


def dedup_judgment(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    best: dict[tuple[str, int, str], dict[str, Any]] = {}
    for item in findings:
        key = (item["path"], item["line"], item["kind"])
        prev = best.get(key)
        if prev is None:
            best[key] = item
            continue
        score = (0 if item["quote_ok"] else 1, SEVERITY_RANK[item["severity"]], CONFIDENCE_RANK[item["confidence"]])
        prev_score = (0 if prev["quote_ok"] else 1, SEVERITY_RANK[prev["severity"]], CONFIDENCE_RANK[prev["confidence"]])
        if score < prev_score:
            best[key] = item
    out = list(best.values())
    out.sort(key=lambda f: (SEVERITY_RANK[f["severity"]], f["path"], f["line"], f["kind"], f["claim"]))
    return out


def load_refute_file(path: Path, expected_ids: set[str]) -> tuple[str, bool, dict[str, dict[str, str]], str]:
    """Return (status, inline, verdicts_by_id, invalid_reason)."""
    if not path.exists() and not path.is_symlink():
        return ("not needed" if not expected_ids else "not run"), False, {}, ""
    data, reason = load_state_json(path, "refute file", fail_on_error=False)
    if data is None:
        return "invalid", False, {}, f"refute file {reason}"
    if not expected_ids:
        return "not needed", False, {}, ""
    status = data.get("status")
    inline = data.get("inline", False)
    verdicts = data.get("verdicts")
    if status not in VALID_STATUSES or not isinstance(inline, bool) or not isinstance(verdicts, list):
        return "invalid", False, {}, "refute schema invalid"
    mapped: dict[str, dict[str, str]] = {}
    for entry in verdicts:
        if not isinstance(entry, dict):
            return "invalid", False, {}, "refute verdict must be an object"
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
            return "invalid", False, {}, "refute verdict fields invalid"
        if fid in mapped:
            return "invalid", False, {}, "duplicate verdict id"
        mapped[fid] = {
            "verdict": verdict,
            "where": where.strip(),
            "evidence": evidence.strip(),
        }
    if set(mapped.keys()) != expected_ids:
        return "invalid", False, {}, "missing or extra verdict id"
    return status, inline, mapped, ""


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


def parse_release_modules(workflow_path: Path) -> Optional[list[str]]:
    if workflow_path.is_symlink() or not workflow_path.is_file():
        return None
    try:
        text = workflow_path.read_text(encoding="utf-8")
    except OSError:
        return None
    modules: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("test_") and re.fullmatch(r"test_[a-z0-9_]+", stripped):
            modules.append(stripped)
    return modules


def escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def format_target(plan: dict[str, Any]) -> str:
    if plan["full"]:
        return "--full"
    playbook = plan.get("playbook", "")
    if playbook:
        return f"{plan['target']} {playbook}"
    return plan["target"]


def build_report_markdown(
    plan: dict[str, Any],
    findings: list[dict[str, Any]],
    group_reports: list[dict[str, Any]],
    refute_status: str,
    refute_inline: bool,
    refute_reason: str,
    static_data: dict[str, Any],
    tests_before_failed: Optional[list[str]],
    tests_after_failed: Optional[list[str]],
    before_ran: Optional[bool],
    after_ran: Optional[bool],
    collision_warnings: list[str],
    apply_data: Optional[dict[str, Any]],
    paid: bool,
    approve: bool,
    inline_any: bool,
) -> str:
    mode = plan["mode"]
    target = format_target(plan)
    header_parts = [mode, f"byte-stack {plan['version']}"]
    if mode == "source":
        header_parts.append(plan["head"])
        header_parts.append(plan["cleanliness"])
    header = f"# Audit: {target} ({', '.join(header_parts)})"

    refuted = [f for f in findings if f["status"] == "refuted"]
    unverified = [f for f in findings if f["status"] == "unverified"]
    active = [f for f in findings if f["status"] not in ("refuted", "unverified")]
    approval_items = [f for f in active if is_actionable(f)]
    no_proposal_count = len(active) - len(approval_items)
    removals = [f for f in active if f.get("removal_label")]

    sev_counts = {sev: sum(1 for f in active if f["severity"] == sev) for sev in VALID_SEVERITIES}
    sev_summary = ", ".join(f"{n} {sev}" for sev, n in sev_counts.items() if n) or "none"

    if mode != "source":
        tests_line = "Tests: not run (the installed copy has no tests or harness)."
    elif apply_data is not None and apply_data.get("tests_could_not_run"):
        tests_line = "Tests: tests could not run."
    elif tests_after_failed is not None:
        before_part = "could not run" if (before_ran is False and not tests_before_failed) else f"{len(tests_before_failed or [])} failed"
        after_part = "could not run" if (after_ran is False and not tests_after_failed) else f"{len(tests_after_failed)} failed"
        tests_line = f"Tests: before {before_part}, after {after_part}."
    elif tests_before_failed is not None:
        before_part = "could not run" if (before_ran is False and not tests_before_failed) else f"{len(tests_before_failed)} failed"
        tests_line = f"Tests: before {before_part}."
    else:
        tests_line = "Tests: not run."

    if refute_status == "not needed":
        refuter_line = "Refuter: not needed."
    elif refute_status == "not run":
        refuter_line = "Refuter: not run."
    elif refute_status == "invalid":
        detail = f": {refute_reason}" if refute_reason else ""
        refuter_line = f"Refuter: invalid{detail} (no judgment finding upheld or refuted)."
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
        weak_tag = " (weak coverage: bmode reads it only as needed)" if cov.get("weak") else ""
        measured_line = (
            f"Measured (--paid): eligible cases {cases_str}; "
            f"{cov['attempts']} attempts, model {cov['model']}, "
            f"${cov['cap_usd']:.2f} cap, worst case ${cov['worst_case_usd']:.2f}.{weak_tag}"
        )

    summary_lines = [
        (
            f"- {len(active)} active findings ({sev_summary}): {len(approval_items)} actionable, "
            f"{no_proposal_count} with no proposed change. Removal candidates: {len(removals)}. "
            f"Refuted: {len(refuted)}. Unverified: {len(unverified)}."
        ),
        f"- {tests_line}",
        f"- {refuter_line}",
        f"- {measured_line}",
    ]
    if inline_any:
        summary_lines.append("- Auditor: inline, not independent.")
    if apply_data is not None:
        phase = apply_data.get("phase", "settled")
        refactor_count = len(apply_data.get("refactor_paths", []))
        if phase == "applied":
            summary_lines.append(
                f"- Apply: {len(apply_data.get('applied', []))} removal patch(es) applied uncommitted; awaiting settle."
            )
        elif apply_data.get("revert_failed"):
            residual = ", ".join(apply_data.get("residual_paths", [])) or "unknown"
            summary_lines.append(
                f"- Apply: revert FAILED ({apply_data.get('reason', 'test failure')}); residual paths: {residual}."
            )
        elif apply_data.get("reverted"):
            rev_reason = apply_data.get("reason", "test failure")
            if rev_reason.startswith("reverted: "):
                rev_reason = rev_reason[len("reverted: ") :]
            summary_lines.append(
                f"- Apply: reverted ({rev_reason}); "
                f"{len(apply_data.get('applied', []))} removal patch(es), {refactor_count} refactor file(s)."
            )
        else:
            summary_lines.append(
                f"- Apply: settled ({len(apply_data.get('applied', []))} removal patch(es), "
                f"{refactor_count} refactor file(s) uncommitted)."
            )
    elif mode != "source":
        summary_lines.append("- Approval: installed copy is read-only; nothing applied.")
    elif approve:
        summary_lines.append(f"- Approval: --approve set for {len(approval_items)} actionable finding(s).")
    else:
        summary_lines.append(f"- Approval: awaiting y/n for {len(approval_items)} actionable finding(s).")
    summary_lines = summary_lines[:12]

    # Scope
    groups = plan["groups"]
    file_count = sum(len(g) for g in groups)
    group_lines = []
    for g in group_reports:
        tag = " (inline, not independent)" if g["inline"] else ""
        note = f": {g['reason']}" if g["reason"] else ""
        group_lines.append(f"- Group {g['group']}: {g['status']}{tag}{note}")
        g_idx = g["group"] - 1
        if 0 <= g_idx < len(groups):
            state = "assigned, not read" if g["status"] == "not run" else "read"
            for item in groups[g_idx]:
                group_lines.append(f"  - `{item['path']}` ({state})")

    scope_lines = [
        f"- Mode: {mode}",
        f"- Version: {plan['version']}",
    ]
    if mode == "source":
        scope_lines.append(f"- Commit: {plan['head']} ({plan['cleanliness']})")
    playbook = plan.get("playbook", "")
    if playbook:
        scope_lines.append(f"- Playbook: {playbook} (`skills/bmode/playbooks/{playbook}.md`)")
    scope_lines.append(f"- Markdown files assigned: {file_count} in {len(groups)} group(s)")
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
        f"- {item['id']} ({item['path']}:{item['line']}): {approval_action_text(item)}"
        for item in approval_items
    ]
    if not approval_lines:
        approval_lines = ["(none)"]
    exclusions = (
        "Refuted, unverified, and findings with no proposed change "
        "(empty or starting with `None:`) are excluded; whole-file removal "
        "candidates always propose removing the file."
    )
    approval_note = (
        f"Installed copy is read-only; nothing is applied even with `--approve`. {exclusions}"
        if mode != "source"
        else exclusions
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
    if cov["reachable"] and paid and mode == "source":
        held_out_cmd = (
            f"python3 -m evals.run ab --held-out --model <model-id> "
            f"--attempts {cov['attempts']} --max-budget-usd {cov['cap_usd']:g} --change <patch>"
        )
        weak_note = f" {cov['note']}" if cov.get("weak") else ""
        cov_lines.append(
            f"- Eval slice: {', '.join(cov['cases'])}; model {cov['model']}; worst case "
            f"${cov['worst_case_usd']:.2f} ({cov['attempts']} attempts, ${cov['cap_usd']:.2f} cap)."
            f"{weak_note} Run held-out cases once before a decision: `{held_out_cmd}`"
        )
    else:
        cov_lines.append(f"- Eval coverage: {cov['note']}")
    if plan.get("playbook"):
        cov_lines.append(
            "- Unreferenced-file checks: skipped in playbook mode "
            "(one playbook cannot prove a shared file unused)."
        )
    if plan["full"]:
        cov_lines.append(
            f"- Total description characters: {static_data['total_description_chars']} "
            f"across {static_data['total_skills']} skills (budget {TOTAL_DESCRIPTION_BUDGET})."
        )
        if collision_warnings:
            cov_lines.append("- Routing collision warnings:")
            cov_lines.extend(f"  - {w}" for w in collision_warnings)
    if apply_data is not None and apply_data.get("refactor_paths"):
        cov_lines.append("- Refactor files recorded: " + ", ".join(apply_data["refactor_paths"]) + ".")
    if apply_data is not None and apply_data.get("revert_failed"):
        cov_lines.append(
            "- Residual paths after failed revert: "
            + (", ".join(apply_data.get("residual_paths", [])) or "unknown")
            + "."
        )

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
    if len(targets) > 2:
        fail("usage error: expected <skill>, bmode [<playbook>], or --full")
    if not full and not targets:
        fail("usage error: pass a skill name, bmode [<playbook>], or --full\nValid skills: " + ", ".join(valid_skills))

    target = ""
    playbook = ""
    if not full:
        target = targets[0]
        if not SKILL_NAME_RE.fullmatch(target):
            fail("invalid skill name; expected a bare lowercase kebab-case name")
        if target not in valid_skills:
            if target in list_playbooks(plugin_root):
                fail(
                    "unknown skill; audit playbooks with /byte-stack:audit bmode [<playbook>]\n"
                    "Valid skills: " + ", ".join(valid_skills)
                )
            close = difflib.get_close_matches(target, valid_skills, n=3, cutoff=0.6)
            msg = "unknown skill"
            if close:
                msg += "\nClose matches: " + ", ".join(close)
            msg += "\nValid skills: " + ", ".join(valid_skills)
            fail(msg)
        if len(targets) == 2:
            if target != "bmode":
                fail("usage error: only bmode accepts a playbook name")
            playbook = targets[1]
            if not SKILL_NAME_RE.fullmatch(playbook):
                fail("invalid playbook name; expected a bare lowercase kebab-case name")
            valid_playbooks = list_playbooks(plugin_root)
            if playbook not in valid_playbooks:
                close = difflib.get_close_matches(playbook, valid_playbooks, n=3, cutoff=0.6)
                msg = "unknown playbook"
                if close:
                    msg += "\nClose matches: " + ", ".join(close)
                msg += "\nValid playbooks: " + ", ".join(valid_playbooks)
                fail(msg)

    if out_raw is None:
        fail("usage error: --out RUN_DIR is required")

    mode, repo_root, head, cleanliness = detect_mode(plugin_root)
    if mode == "source" and repo_root is not None:
        modules = parse_release_modules(repo_root / ".github/workflows/byte-stack-release.yml")
        if not modules:
            fail("tests could not run: release workflow unreadable or lists no test modules")

    run_dir = validate_out_dir(out_raw)
    run_dir.mkdir(parents=True, exist_ok=True)
    snap = run_dir / "plugin"
    copy_snapshot(plugin_root, snap)

    target_skills = list_skills(snap) if full else [target]
    static_data = run_static_checks(snap, target_skills, full, playbook)
    write_json(run_dir / "static.json", static_data)

    units = collect_md_units(snap, target_skills, full, playbook)
    groups = pack_groups(units)
    write_briefs(plugin_root, run_dir, groups)

    plan = {
        "mode": mode,
        "version": str(manifest.get("version", "unknown")),
        "head": head,
        "cleanliness": cleanliness,
        "full": full,
        "target": target,
        "playbook": playbook,
        "paid": paid,
        "approve": approve,
        "groups": groups,
        "eval_coverage": eval_coverage_for(snap, target, full, playbook),
    }
    write_json(run_dir / "plan.json", plan)
    return 0


def cmd_report(argv: list[str]) -> int:
    plugin_root, _manifest = locate_plugin_root()
    run_raw: Optional[str] = None
    paid_override: Optional[bool] = None
    approve_override: Optional[bool] = None

    for arg in argv:
        if arg == "--paid":
            paid_override = True
        elif arg == "--approve":
            approve_override = True
        elif arg.startswith("-"):
            fail("unknown option")
        elif run_raw is None:
            run_raw = arg
        else:
            fail("usage error: expected one RUN_DIR")

    if run_raw is None:
        fail("usage error: RUN_DIR is required")
    run_dir = validate_existing_run_dir(run_raw)
    plan_path = run_dir / "plan.json"
    static_path = run_dir / "static.json"
    snap = run_dir / "plugin"
    if snap.is_symlink() or not snap.is_dir():
        fail("RUN_DIR is missing plan output")

    plan, _ = load_state_json(plan_path, "plan.json", _check_plan)
    static_data, _ = load_state_json(static_path, "static.json", _check_static)
    assert plan is not None and static_data is not None
    paid = bool(plan.get("paid", False)) if paid_override is None else paid_override
    approve = bool(plan.get("approve", False)) if approve_override is None else approve_override

    tests_before_path = run_dir / "tests-before.log"
    tests_after_path = run_dir / "tests-after.log"
    tests_before_failed: Optional[list[str]] = None
    tests_after_failed: Optional[list[str]] = None
    before_ran: Optional[bool] = None
    after_ran: Optional[bool] = None
    collision_warnings: list[str] = []
    if tests_before_path.is_file() and not tests_before_path.is_symlink():
        before_text = tests_before_path.read_text(encoding="utf-8", errors="replace")
        tests_before_failed = parse_failed_modules(before_text)
        before_ran = bool(RAN_TESTS_RE.search(before_text))
        collision_warnings = parse_collision_warnings(before_text)
    if tests_after_path.is_file() and not tests_after_path.is_symlink():
        after_text = tests_after_path.read_text(encoding="utf-8", errors="replace")
        tests_after_failed = parse_failed_modules(after_text)
        after_ran = bool(RAN_TESTS_RE.search(after_text))

    findings: list[dict[str, Any]] = [
        make_finding(
            f"S-{idx_s:02d}",
            "static",
            item["kind"],
            item["severity"],
            item["path"],
            item["line"],
            item["problem"],
            quote=item.get("quote", ""),
            proposed=item.get("proposed", ""),
            removal_label=item.get("removal_label", ""),
        )
        for idx_s, item in enumerate(static_data.get("findings", []), start=1)
    ]

    if tests_before_failed:
        for idx_t, mod in enumerate(tests_before_failed, start=1):
            findings.append(
                make_finding(
                    f"T-{idx_t:02d}",
                    "test",
                    "test failure",
                    "High",
                    f"tests/{mod}.py",
                    1,
                    f"Test module `{mod}` failed before apply.",
                    proposed=f"Fix failing test module `{mod}`.",
                )
            )

    group_reports: list[dict[str, Any]] = []
    raw_judgment: list[dict[str, Any]] = []
    inline_any = False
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

    # Verify quotes before dedup so a higher-severity bad quote cannot evict a verified duplicate.
    for item in raw_judgment:
        item["quote_ok"] = verify_quote(snap, item["path"], item["line"], item["quote"])
    deduped_judgment = dedup_judgment(raw_judgment)

    judgment_entries: list[dict[str, Any]] = []
    verified_judgment: list[dict[str, Any]] = []
    for idx_j, item in enumerate(deduped_judgment, start=1):
        quote_ok = item["quote_ok"]
        entry = make_finding(
            f"J-{idx_j:02d}",
            "judgment",
            item["kind"],
            item["severity"],
            item["path"],
            item["line"],
            item["claim"],
            confidence=item["confidence"],
            quote=item["quote"],
            proposed=item["proposed"],
            removal_label="candidate" if (quote_ok and item["removal_candidate"]) else "",
            removal_scope=item["removal_scope"],
            status="not run" if quote_ok else "unverified",
        )
        judgment_entries.append(entry)
        if quote_ok:
            verified_judgment.append(entry)

    expected_ids = {entry["id"] for entry in verified_judgment}
    refute_status, refute_inline, verdicts, refute_reason = load_refute_file(
        run_dir / "refute.json", expected_ids
    )
    if refute_status not in ("not run", "invalid", "not needed"):
        for entry in verified_judgment:
            verdict_obj = verdicts[entry["id"]]
            entry["status"] = verdict_obj["verdict"]
            entry["refuter_where"] = verdict_obj["where"]
            entry["refuter_evidence"] = verdict_obj["evidence"]
            if verdict_obj["verdict"] == "refuted":
                entry["removal_label"] = ""

    refute_brief_path = run_dir / "refute-brief.md"
    if verified_judgment and refute_status in ("not run", "invalid"):
        write_refute_brief(plugin_root, run_dir, verified_judgment)
    elif refute_brief_path.is_symlink() or refute_brief_path.is_file():
        refute_brief_path.unlink()

    findings.extend(judgment_entries)

    apply_data: Optional[dict[str, Any]] = None
    apply_path = run_dir / "apply.json"
    if apply_path.exists() or apply_path.is_symlink():
        apply_data, _ = load_state_json(apply_path, "apply.json", _check_apply)

    patches_dir = run_dir / "patches"
    if patches_dir.is_symlink():
        fail("RUN_DIR patches path must not be a symlink")
    if patches_dir.exists() and not patches_dir.is_dir():
        fail("RUN_DIR patches path must be a directory")
    if apply_data is None:
        if patches_dir.exists():
            shutil.rmtree(patches_dir)
        patches_dir.mkdir(parents=True, exist_ok=True)
    for entry in findings:
        wants_patch = is_actionable(entry) and is_whole_file_removal(entry)
        if wants_patch:
            patch_name = f"{entry['id'].lower()}-{Path(entry['path']).name}.patch"
            patch_file = patches_dir / patch_name
            if apply_data is None:
                patch_text = generate_delete_patch(snap, entry["path"])
                if patch_text is not None:
                    patch_file.write_text(patch_text, encoding="utf-8")
                    entry["patch"] = f"patches/{patch_name}"
            elif patch_file.is_file() and not patch_file.is_symlink():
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
        "target": format_target(plan),
        "paid": paid,
        "approve": approve,
        "groups": group_reports,
        "refuter_status": refute_status,
        "refuter_inline": refute_inline,
        "refuter_reason": refute_reason,
        "findings": findings,
    }
    write_json(run_dir / "findings.json", out_findings)

    report_md = build_report_markdown(
        plan=plan,
        findings=findings,
        group_reports=group_reports,
        refute_status=refute_status,
        refute_inline=refute_inline,
        refute_reason=refute_reason,
        static_data=static_data,
        tests_before_failed=tests_before_failed,
        tests_after_failed=tests_after_failed,
        before_ran=before_ran,
        after_ran=after_ran,
        collision_warnings=collision_warnings,
        apply_data=apply_data,
        paid=paid,
        approve=approve,
        inline_any=inline_any,
    )
    (run_dir / "report.md").write_text(report_md, encoding="utf-8")
    return 0


def run_unittest_modules(repo_root: Path, modules: list[str], log_path: Path) -> tuple[list[str], list[str], str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = "tests"
    failed: list[str] = []
    passed: list[str] = []
    chunks: list[str] = []
    runner_error = ""
    for mod in modules:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", mod],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            chunks.append(f"=== {mod} (could not run) ===\ntest runner could not start\n")
            runner_error = "test runner could not start"
            break
        output = proc.stdout + proc.stderr
        chunks.append(f"=== {mod} (exit {proc.returncode}) ===\n{output}\n")
        if proc.returncode != 0:
            failed.append(mod)
        elif RAN_TESTS_RE.search(output):
            passed.append(mod)
    log_path.write_text("".join(chunks), encoding="utf-8")
    return failed, passed, runner_error


def cmd_apply(argv: list[str]) -> int:
    plugin_root, _manifest = locate_plugin_root()
    if len(argv) != 1 or argv[0].startswith("-"):
        fail("usage error: apply takes one RUN_DIR")
    run_dir = validate_existing_run_dir(argv[0])
    plan, _ = load_state_json(run_dir / "plan.json", "plan.json", _check_plan)
    findings_data, _ = load_state_json(run_dir / "findings.json", "findings.json", _check_findings_report)
    assert plan is not None and findings_data is not None

    mode, repo_root, _head, _clean = detect_mode(plugin_root)
    if plan["mode"] != "source" or mode != "source" or repo_root is None:
        fail("nothing applied: the installed copy is read-only")

    apply_path = run_dir / "apply.json"
    if apply_path.exists() or apply_path.is_symlink():
        fail("apply already ran for this RUN_DIR")

    if git_operation_in_progress(repo_root):
        fail("a Git operation is in progress; finish or abort it first")

    modules = parse_release_modules(repo_root / ".github/workflows/byte-stack-release.yml")
    if not modules:
        fail("tests could not run: release workflow unreadable or lists no test modules")

    before_log = run_dir / "tests-before.log"
    if before_log.is_symlink() or not before_log.is_file():
        fail("tests-before.log is missing")
    before_text = before_log.read_text(encoding="utf-8", errors="replace")
    if not RAN_TESTS_RE.search(before_text):
        fail("tests could not run: tests before apply did not run")

    # Precondition: settle restores the whole plugins/byte-stack/ tree to HEAD on a newly failing test,
    # which is safe only when plugins/byte-stack/ has no uncommitted or untracked files before apply runs.
    if porcelain_paths(repo_root, "plugins/byte-stack"):
        fail("plugins/byte-stack has uncommitted or untracked files")

    head_sha = git_head_sha(repo_root)
    removal_items = [
        item for item in findings_data["findings"]
        if is_actionable(item) and is_whole_file_removal(item)
    ]
    if not removal_items:
        write_json(
            apply_path,
            make_apply_state(
                head=head_sha,
                applied=[],
                applied_ids=[],
                failed_ids=[],
                patch_paths=[],
                reason="no removal targets to apply",
                outcomes={},
            ),
        )
        return cmd_report([str(run_dir)])

    # Validate every target path before deleting any file.
    unique_targets: dict[str, Path] = {}
    for item in removal_items:
        rel_path, abs_path = validate_delete_target(repo_root, plugin_root, item["path"])
        unique_targets[rel_path] = abs_path

    try:
        for abs_path in unique_targets.values():
            abs_path.unlink()
    except OSError:
        revert_ok, residual_paths = restore_plugin_tree(repo_root)
        reason = format_revert_reason("removal delete failed", revert_ok, residual_paths)
        outcomes = {item["id"]: {"label": "keep", "reason": reason} for item in removal_items}
        write_json(
            apply_path,
            make_apply_state(
                head=head_sha,
                applied=[],
                applied_ids=[],
                failed_ids=[item["id"] for item in removal_items],
                patch_paths=sorted(unique_targets),
                reason=reason,
                outcomes=outcomes,
                phase="settled" if revert_ok else "revert_failed",
                reverted=revert_ok,
                revert_failed=not revert_ok,
                residual_paths=residual_paths,
            ),
        )
        cmd_report([str(run_dir)])
        fail("removal delete failed" if revert_ok else "removal delete failed; revert failed")

    outcomes = {
        item["id"]: {"label": item.get("removal_label") or "candidate", "reason": "applied uncommitted; awaiting settle"}
        for item in removal_items
    }
    write_json(
        apply_path,
        make_apply_state(
            head=head_sha,
            applied=[item.get("patch") or item["path"] for item in removal_items],
            applied_ids=[item["id"] for item in removal_items],
            failed_ids=[],
            patch_paths=sorted(unique_targets),
            reason="",
            outcomes=outcomes,
        ),
    )
    return cmd_report([str(run_dir)])


def cmd_settle(argv: list[str]) -> int:
    plugin_root, _manifest = locate_plugin_root()
    if len(argv) != 1 or argv[0].startswith("-"):
        fail("usage error: settle takes one RUN_DIR")
    run_dir = validate_existing_run_dir(argv[0])
    plan, _ = load_state_json(run_dir / "plan.json", "plan.json", _check_plan)
    findings_data, _ = load_state_json(run_dir / "findings.json", "findings.json", _check_findings_report)
    assert plan is not None and findings_data is not None

    mode, repo_root, _head, _clean = detect_mode(plugin_root)
    if plan["mode"] != "source" or mode != "source" or repo_root is None:
        fail("nothing settled: the installed copy is read-only")

    apply_path = run_dir / "apply.json"
    if not apply_path.exists() and not apply_path.is_symlink():
        fail("RUN_DIR is missing apply state")
    apply_data, _ = load_state_json(apply_path, "apply.json", _check_apply)
    assert apply_data is not None

    if apply_data["phase"] == "settled" and not apply_data["revert_failed"]:
        return 0

    if git_operation_in_progress(repo_root):
        fail("a Git operation is in progress; finish or abort it first")

    if git_head_sha(repo_root) != apply_data["head"]:
        fail("HEAD changed since apply; settle refused")

    applied_ids = list(apply_data["applied_ids"])
    failed_ids = list(apply_data["failed_ids"])

    if apply_data["revert_failed"]:
        core = apply_data["reason"]
        if core.startswith("revert failed: "):
            core = core[len("revert failed: ") :]
        if "; residual: " in core:
            core = core.split("; residual: ", 1)[0]
        revert_ok, residual_paths = restore_plugin_tree(repo_root)
        reason = format_revert_reason(core, revert_ok, residual_paths)
        outcomes = {fid: {"label": "keep", "reason": reason} for fid in applied_ids + failed_ids}
        updated = dict(apply_data)
        updated.update({
            "phase": "settled" if revert_ok else "revert_failed",
            "reverted": revert_ok,
            "revert_failed": not revert_ok,
            "residual_paths": residual_paths,
            "reason": reason,
            "outcomes": outcomes,
        })
        write_json(apply_path, updated)
        return cmd_report([str(run_dir)])

    before_log = run_dir / "tests-before.log"
    if before_log.is_symlink() or not before_log.is_file():
        fail("tests-before.log is missing")

    patch_paths = set(apply_data["patch_paths"])
    changed_now = porcelain_paths(repo_root, "plugins/byte-stack")
    refactor_paths = sorted(p for p in changed_now if p not in patch_paths)

    modules = parse_release_modules(repo_root / ".github/workflows/byte-stack-release.yml")
    before_text = before_log.read_text(encoding="utf-8", errors="replace")
    before_failed = set(parse_failed_modules(before_text))
    before_ran = bool(RAN_TESTS_RE.search(before_text))
    after_log = run_dir / "tests-after.log"

    tests_could_not_run = False
    unrun_reason = ""
    newly_failed: list[str] = []
    passed_both: set[str] = set()
    if modules is None:
        tests_could_not_run = True
        unrun_reason = "release workflow unreadable"
        after_log.write_text(f"tests could not run: {unrun_reason}\n", encoding="utf-8")
    elif not modules:
        tests_could_not_run = True
        unrun_reason = "release workflow lists no test modules"
        after_log.write_text(f"tests could not run: {unrun_reason}\n", encoding="utf-8")
    elif not before_ran:
        tests_could_not_run = True
        unrun_reason = "tests before apply did not run"
        after_log.write_text(f"tests could not run: {unrun_reason}\n", encoding="utf-8")
    else:
        after_failed_list, after_passed_list, runner_error = run_unittest_modules(repo_root, modules, after_log)
        after_failed = set(after_failed_list)
        after_passed = set(after_passed_list)
        if runner_error:
            tests_could_not_run = True
            unrun_reason = runner_error
        elif not after_failed and not after_passed:
            tests_could_not_run = True
            unrun_reason = "no test module ran"
        else:
            newly_failed = sorted(after_failed - before_failed)
            passed_both = (set(modules) - before_failed) & after_passed

    orig_labels = {item["id"]: item["removal_label"] for item in findings_data["findings"]}
    outcomes: dict[str, dict[str, str]] = {}
    reverted = False
    revert_failed = False
    residual_paths: list[str] = []
    reason = apply_data["reason"]
    phase = "settled"

    if tests_could_not_run or newly_failed:
        core = (
            f"tests could not run ({unrun_reason})"
            if tests_could_not_run
            else "newly failing module(s): " + ", ".join(newly_failed)
        )
        revert_ok, residual_paths = restore_plugin_tree(repo_root)
        reverted = revert_ok
        revert_failed = not revert_ok
        phase = "settled" if revert_ok else "revert_failed"
        reason = format_revert_reason(core, revert_ok, residual_paths)
        for fid in applied_ids + failed_ids:
            outcomes[fid] = {"label": "keep", "reason": reason}
    else:
        for fid in applied_ids:
            if orig_labels.get(fid) == "unreferenced" and passed_both:
                outcomes[fid] = {"label": "removed", "reason": REMOVED_WORDING}
            elif orig_labels.get(fid) == "unreferenced":
                outcomes[fid] = {"label": "candidate", "reason": "no test module ran and passed both before and after"}
            else:
                outcomes[fid] = {"label": "candidate", "reason": ""}
        for fid in failed_ids:
            outcomes[fid] = {"label": "keep", "reason": "removal failed"}

    updated = dict(apply_data)
    updated.update({
        "phase": phase,
        "refactor_paths": refactor_paths,
        "reverted": reverted,
        "revert_failed": revert_failed,
        "residual_paths": residual_paths,
        "reason": reason,
        "newly_failed": newly_failed,
        "tests_could_not_run": tests_could_not_run,
        "outcomes": outcomes,
    })
    write_json(apply_path, updated)
    return cmd_report([str(run_dir)])


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--help" in args or "-h" in args:
        sys.stdout.write(HELP_TEXT)
        return 0
    plugin_root, _manifest = locate_plugin_root()
    if not args:
        fail("usage error: pass plan, report, apply, or settle\nValid skills: " + ", ".join(list_skills(plugin_root)))
    subcmd, rest = args[0], args[1:]
    if subcmd == "plan":
        return cmd_plan(rest)
    if subcmd == "report":
        return cmd_report(rest)
    if subcmd == "apply":
        return cmd_apply(rest)
    if subcmd == "settle":
        return cmd_settle(rest)
    fail("unknown subcommand; expected plan, report, apply, or settle")


if __name__ == "__main__":
    raise SystemExit(main())
