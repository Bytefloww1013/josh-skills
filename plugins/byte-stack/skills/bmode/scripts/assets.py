"""Find repository-owned assets and the defaults shipped by an installed skill."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

KINDS = ("playbooks", "workflows", "references", "scripts")
SKILL = Path(__file__).resolve().parents[1]
FRONTMATTER_KEY = re.compile(r"^[a-z0-9][a-z0-9-]*$")
EXPAND_SECTIONS = ("skills", "principles", "optional-companions")
SKILL_REF_RE = re.compile(r"^(?:(?P<plugin>[a-z0-9][a-z0-9-]*):)?(?P<slug>[a-z0-9][a-z0-9-]*)$")
MANIFEST_SCHEMA_VERSION = 1
MAX_SCAN_BYTES = 1024 * 1024
SKIP_SCAN_DIRS = frozenset({".git", "__pycache__"})
GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
PLUGIN_MANIFEST_DIRS = (".claude-plugin", ".codex-plugin", ".antigravity-plugin")
# Build the cache-path separator and regex from parts so this file itself never contains a literal cache path.
_CACHE_SEP = r"(?:(?:\\?/)+|\\+|(?:%2[fF])+)(?:\.(?:(?:\\?/)+|\\+|(?:%2[fF])+))*"
_CACHE_SEG = r"[A-Za-z0-9._-]+"
_CACHE_VER = r"(?:[0-9a-fA-F]{7,40}|v?[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[-+][A-Za-z0-9._-]+)?)"
PINNED_CACHE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_-])|(?<=%2f)|(?<=%2F))"
    r"plugins" + _CACHE_SEP + r"cache" + _CACHE_SEP
    + r"(?P<marketplace>" + _CACHE_SEG + r")" + _CACHE_SEP
    + r"(?P<plugin>" + _CACHE_SEG + r")" + _CACHE_SEP
    + r"(?P<version>" + _CACHE_VER + r")"
    + r"(?=$|[/\\ \"'`\t\r\n;|&)>:,\]}]|%2[fF])"
)
# A match is a local host cache when a home or config-dir form ends right before it (not a URL or an unrelated path).
# A local path starts the text or follows whitespace, a quote, an assignment, or a shell or sed separator.
# ":" and "@" are left out: they put the path on a remote host (host:/path, user@host:/path) or in a URL.
PATH_BOUNDARY = " \t\r\n'\"`=(|;&,"
LOCAL_CACHE_PREFIX_RE = re.compile(
    r"(?:(?<![^\s'\"`=(])(?:~|\$HOME|\$\{HOME\}|(?:/[^\s'\"`:]*)?)/+\.(?:claude|codex)"
    r"|\$CLAUDE_CONFIG_DIR|\$\{CLAUDE_CONFIG_DIR\}|\$CODEX_HOME|\$\{CODEX_HOME\})/+\Z"
)


class FixedError(ValueError):
    """A ValueError whose message is fixed text, safe to print: it holds no path or other user input."""


class RegistryError(FixedError):
    """Raised when a host plugin registry cannot be read or parsed."""


def git_env():
    """The environment for a Git call, without inherited variables that can redirect the repo lookup. Hooks set some."""
    return {**{k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}, "LC_ALL": "C"}


def checkout(cwd):
    result = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True, env=git_env())
    if result.returncode == 0:
        return Path(result.stdout.rstrip("\n"))
    if "not a git repository" in result.stderr or "must be run in a work tree" in result.stderr:
        return None
    raise ValueError(result.stderr.strip() or f"cannot identify worktree at {cwd}")


def checked(base, parts):
    path = base
    for part in parts:
        if path.exists() and not path.is_dir():
            raise ValueError(f"expected directory: {path}")
        path = path / part
        if path.is_symlink():
            raise ValueError(f"symlink in asset path: {path}")
    return path


def _repo_parts(kind, owner):
    """Path segments of an owner's asset folder below the worktree root."""
    return [".byte-stack", kind, *([owner.name] if owner != SKILL else [])]


def roots(cwd, kind, owner):
    repo = checkout(cwd) if cwd is not None else None
    if repo:
        yield "repo", checked(repo, _repo_parts(kind, owner))
    yield "bundled", owner / kind


def validate_key(kind, key):
    """Validate an asset key and return its path segments."""
    parts = key.split("/")
    if any(not p.isprintable() or p in ("", ".", "..") or "\\" in p or ":" in p for p in parts):
        raise ValueError(f"invalid asset key: {key}")
    if kind in ("playbooks", "workflows") and not key.endswith(".md"):
        raise ValueError(f"expected a Markdown key: {key}")
    return parts


def parse_frontmatter(content, path="<asset>"):
    """Parse flat scalar YAML frontmatter (`key: value`) and return (meta, body)."""
    lines = content.splitlines()
    if not lines or lines[0] != "---":
        return {}, content
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError(f"unterminated frontmatter: {path}")
    meta = {}
    for line in lines[1:end_idx]:
        if not line:
            continue
        if line.startswith((" ", "\t", "-")) or ":" not in line:
            raise ValueError(f"invalid frontmatter line: {path}")
        raw_key, raw_val = line.split(":", 1)
        key = raw_key.strip()
        if not FRONTMATTER_KEY.fullmatch(key):
            raise ValueError(f"invalid frontmatter key: {path}")
        if key in meta:
            raise ValueError(f"duplicate frontmatter key '{key}': {path}")
        val = raw_val.strip()
        if val.startswith('"'):
            if len(val) < 2 or not val.endswith('"'):
                raise ValueError(f"invalid frontmatter string: {path}")
            try:
                decoded = json.loads(val)
            except ValueError as error:
                raise ValueError(f"invalid frontmatter string: {path}") from error
            if not isinstance(decoded, str):
                raise ValueError(f"invalid frontmatter string: {path}")
            val = decoded
        elif val.startswith("'"):
            if len(val) < 2 or not val.endswith("'"):
                raise ValueError(f"invalid frontmatter string: {path}")
            val = val[1:-1].replace("''", "'")
        meta[key] = val
    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def parse_markdown(content, path="<asset>"):
    """Return (trigger, title) of a Markdown asset. Each is "" when the text has none."""
    if not content.strip():
        raise ValueError(f"empty asset: {path}")
    meta, body = parse_frontmatter(content, path)
    if not body.strip():
        raise ValueError(f"empty asset: {path}")
    fm_trigger = meta.get("use-when", "").strip()
    body_trigger = ""
    for line in body.splitlines():
        if line.startswith("Use when: "):
            body_trigger = line.removeprefix("Use when: ").strip()
            break
    if fm_trigger and body_trigger and fm_trigger != body_trigger:
        raise ValueError(f"conflicting trigger descriptions: {path}")
    title = next((line[2:].strip() for line in body.splitlines() if line.startswith("# ")), "")
    return fm_trigger or body_trigger, title


def _is_markdown(path, kind):
    return kind != "scripts" and path.suffix == ".md"


def inspect_file(path, kind):
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f"expected regular file: {path}")
    if not _is_markdown(path, kind):
        with path.open("rb"):
            pass
        return ""
    return parse_markdown(path.read_text(encoding="utf-8"), path)[0]


def lookup_key(kind, key):
    """Return the key to resolve: a playbook or workflow named without its `.md` gets it added."""
    if kind not in ("playbooks", "workflows") or key.endswith(".md"):
        return key
    # Check the key as given first, so the added suffix can't turn an unsafe part ("", "..") into a safe one.
    validate_key("references", key)
    if "." in key.rsplit("/", 1)[-1]:
        return key
    return f"{key}.md"


def resolve(cwd, kind, key, owner=SKILL):
    keys = [lookup_key(kind, key)]
    if kind == "references" and "." not in key.rsplit("/", 1)[-1]:
        keys.append(f"{key}.md")
    search_roots = None
    for candidate in keys:
        parts = validate_key(kind, candidate)
        if search_roots is None:
            search_roots = list(roots(cwd, kind, owner))
        for source, base in search_roots:
            path = checked(base, parts)
            try:
                inspect_file(path, kind)
            except FileNotFoundError:
                continue
            return source, path
    raise KeyError(key)


def parse_skill_list(raw_value, field_name, path):
    """Parse a comma-separated scalar frontmatter value into validated skill references."""
    text = raw_value.strip()
    if not text:
        return []
    refs = []
    seen = set()
    for part in text.split(","):
        ref = part.strip()
        if not ref or not SKILL_REF_RE.fullmatch(ref):
            raise ValueError(f"invalid frontmatter {field_name} entry: {path}")
        if ref not in seen:
            seen.add(ref)
            refs.append(ref)
    return refs


def _skill_file(skills_dir, slug):
    """Return <skills_dir>/<slug>/SKILL.md when it is a regular file reached without a symlink, else None."""
    try:
        candidate = checked(skills_dir, [slug, "SKILL.md"])
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def _plugin_name(plugin_root):
    """Return the plugin name for plugin_root from cache path, manifest, or directory name."""
    parts = cache_path_components(plugin_root)
    if parts is not None:
        return parts[1]
    return _manifest_version(plugin_root, "name") or plugin_root.name


def _codex_version_sort_key(name):
    """Order dotted numeric versions numerically above non-numeric names, then by name."""
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", name):
        return (1, tuple(int(part) for part in name.split(".")), name)
    return (0, (), name)


def _discover_codex_plugin_skill(plugin_root, plugin_name, slug):
    """Find SKILL.md for plugin_name/slug in the same Codex cache marketplace, or None."""
    parts = cache_path_components(plugin_root)
    if parts is None:
        return None
    target_id = f"{plugin_name}@{parts[0]}"
    records = [rec for rec in discover_codex_installs(plugin_name=plugin_name) if rec["plugin_id"] == target_id]
    records.sort(key=lambda rec: _codex_version_sort_key(rec["plugin_root"].name), reverse=True)
    for rec in records:
        skills_dir = rec["plugin_root"] / "skills"
        if skills_dir.is_symlink() or not skills_dir.is_dir():
            continue
        candidate = _skill_file(skills_dir, slug)
        if candidate is not None:
            return candidate
    return None


def _resolve_skill_ref(owner, ref, plugin_root, own_plugin, project, claude_cache):
    """Lazily resolve one skill reference to its SKILL.md path or None."""
    match = SKILL_REF_RE.fullmatch(ref)
    plugin = match.group("plugin")
    slug = match.group("slug")
    if plugin is None or (own_plugin is not None and plugin == own_plugin):
        return _skill_file(owner.parent, slug)
    if plugin_root is None:
        return _skill_file(owner.parent, slug)
    sibling_root = plugin_root.parent / plugin
    if not sibling_root.is_symlink() and sibling_root.is_dir():
        sibling_skills = sibling_root / "skills"
        if not sibling_skills.is_symlink() and sibling_skills.is_dir():
            candidate = _skill_file(sibling_skills, slug)
            if candidate is not None:
                return candidate
    if cache_path_components(plugin_root) is not None:
        if _is_under(owner, claude_config_dir() / "plugins"):
            if plugin not in claude_cache:
                try:
                    records = discover_claude_installs(cli_fallback=False, plugin_name=plugin)
                    selected = effective_claude_install(records, project)
                except (OSError, ValueError):
                    selected = None
                claude_cache[plugin] = selected["plugin_root"] if selected is not None else None
            target_root = claude_cache[plugin]
            if target_root is not None and not target_root.is_symlink():
                skills_dir = target_root / "skills"
                if not skills_dir.is_symlink() and skills_dir.is_dir():
                    candidate = _skill_file(skills_dir, slug)
                    if candidate is not None:
                        return candidate
        elif _is_under(owner, codex_home_dir() / "plugins"):
            try:
                candidate = _discover_codex_plugin_skill(plugin_root, plugin, slug)
            except (OSError, ValueError):
                candidate = None
            if candidate is not None:
                return candidate
    return None


def expand_playbook(cwd, key, owner=SKILL, project=None):
    """Resolve a playbook and lazily expand its declared skills, principles, and optional companions."""
    source, path = resolve(cwd, "playbooks", key, owner)
    content = path.read_text(encoding="utf-8")
    meta, _ = parse_frontmatter(content, path)
    plugin_root = infer_plugin_root(owner)
    own_plugin = _plugin_name(plugin_root) if plugin_root is not None else None
    claude_cache = {}
    entries = []
    for section in EXPAND_SECTIONS:
        raw_value = meta.get(section, "")
        for ref in parse_skill_list(raw_value, section, path):
            resolved = _resolve_skill_ref(
                owner, ref, plugin_root, own_plugin, project or cwd, claude_cache
            )
            if resolved is not None:
                entries.append((section, ref, "installed", resolved))
            else:
                entries.append((section, ref, "missing", None))
    return source, path, entries


class PlaceFault(ValueError):
    """A name or a folder that hides or blocks assets. `list` warns about it, but `resolve` still names an unknown key."""


def _walk_assets(base, kind, bundled, skip):
    """Yield (key, path, error) for each asset below base, without opening a file or following a symlink.

    error is None for a file that can be read. A path that makes `resolve` fail for a key in bundled is an error too.
    A base that can't be listed has the key "". Hidden names are left out, but with skip a hidden symlink is an error.
    """
    def walk(folder):
        for path in sorted(folder.iterdir()):
            key = path.relative_to(base).as_posix()
            try:
                mode = path.lstat().st_mode
            except OSError as error:
                yield key, path, error
                continue
            is_link, is_dir = stat.S_ISLNK(mode), stat.S_ISDIR(mode)
            if skip is not None and not is_link and skip(key, is_dir):
                continue
            if _is_hidden_asset(path.name) and not (is_link and skip is not None):
                continue
            if is_link:
                yield key, path, ValueError(f"symlink in asset path: {path}")
            elif is_dir:
                if key in bundled:
                    yield key, path, PlaceFault(f"expected regular file: {path}")
                try:
                    yield from walk(path)
                except OSError as error:
                    yield key, path, PlaceFault(f"{error.strerror or 'os error'}: {path}")
            elif kind in ("playbooks", "workflows") and path.suffix != ".md":
                if any(name.startswith(f"{key}/") for name in bundled):
                    yield key, path, PlaceFault(f"expected directory: {path}")
            elif not stat.S_ISREG(mode):
                yield key, path, ValueError(f"expected regular file: {path}")
            else:
                yield key, path, None

    try:
        yield from walk(base)
    except OSError as error:
        yield "", base, PlaceFault(f"{error.strerror or 'os error'}: {base}")


def _name_fault(kind, key):
    """Return the PlaceFault of a key that `resolve` refuses, or None."""
    try:
        validate_key(kind, key)
    except ValueError as error:
        return PlaceFault(str(error))
    return None


def _load(path, markdown):
    """Read a whole Markdown asset. Any other file is only opened, to prove that it can be."""
    with path.open("rb") as handle:
        return (handle.read() if markdown else b""), False


def _broken(source, kind, key, path, error, name, truncated):
    if isinstance(error, OSError):
        reason = error.strerror or "os error"
    else:
        reason = str(error).removesuffix(f": {path}").removesuffix(f": {key}")
    if not name.isprintable():
        name = name.encode("unicode_escape").decode("ascii")
    return {"kind": kind, "key": key, "source": source, "reason": reason, "name": name, "truncated": truncated, "error": error}


def catalog(cwd, kind, owner=SKILL, *, skip=None, load=None):
    """List the bundled assets of one kind and the repo's, which replace bundled ones with the same key.

    Returns (entries, broken). entries maps each key to its source, path, trigger, title and truncated flag.
    broken holds one record per file that can't be used: its kind, key, source, reason, printable name (relative to
    the repo, or a bundled key), truncated flag and the original error. A broken repo file also hides the bundled
    asset it replaces, because `resolve` fails for that key. A file that load cut off hides nothing, because the rest of
    it can be good. A repo file with the name of a bundled folder hides the assets of that folder, even when load leaves
    the file out. Those assets get one record with a key that ends in "/". If load raises, the file's own record stands
    for them instead. With cwd None, only the bundled assets are listed.

    skip and load apply to repo files only. skip(key, is_dir) returns true for a path to leave out unopened.
    load(path, markdown) returns (content, truncated), or None to leave the file out. It never gets a file with a name
    that `resolve` refuses.
    """
    entries, broken = {}, []
    for source, base in reversed(list(roots(cwd, kind, owner))):
        if not base.exists():
            continue
        if not base.is_dir():
            raise ValueError(f"expected directory: {base}")
        in_repo = source == "repo"
        prefix = "/".join(_repo_parts(kind, owner)) if in_repo else f"bundled {kind}"
        own_load = load if in_repo else None
        found, hidden = {}, []
        for key, path, error in _walk_assets(base, kind, entries, skip if in_repo else None):
            truncated = False
            try:
                if error is not None:
                    raise error
                misnamed = _name_fault(kind, key)
                if misnamed and own_load:
                    raise misnamed
                markdown = _is_markdown(path, kind)
                loaded = (own_load or _load)(path, markdown)
                if any(name.startswith(f"{key}/") for name in entries):
                    # `resolve` finds this file, but none of the bundled assets in a folder with the same name.
                    fault = PlaceFault("a repo file has this name")
                    broken.append(_broken("bundled", kind, f"{key}/", path, fault, f"bundled {kind}/{key}/", False))
                    hidden.append(f"{key}/")
                if loaded is None:
                    continue
                content, truncated = loaded
                within = f" within first {len(content)} bytes" if truncated else ""
                trigger = title = ""
                if markdown:
                    if truncated:
                        content = content[:content.rfind(b"\n") + 1]  # drop the line that the limit cut
                        if not content:
                            raise ValueError(f"trigger not established{within}")
                    trigger, title = parse_markdown(content.decode("utf-8"), path)
                # A repo file without a trigger keeps the bundled file's, but is listed as the repo's.
                trigger = trigger or entries.get(key, {}).get("trigger", "")
                if kind == "playbooks" and not trigger:
                    raise ValueError(f"missing 'Use when: ' description{within}: {path}")
                # Last, because `resolve` reports a fault of the content before one of the name.
                if misnamed:
                    raise misnamed
            except (OSError, ValueError) as err:
                broken.append(_broken(source, kind, key, path, err, f"{prefix}/{key}".rstrip("/"), truncated))
                if key and not truncated:
                    hidden.append(f"{key}/")
            else:
                found[key] = {"source": source, "path": path, "trigger": trigger, "title": title, "truncated": truncated}
        entries = {key: entry for key, entry in entries.items() if not f"{key}/".startswith(tuple(hidden))}
        entries.update(found)
    return entries, broken


def sha256_file(path):
    """Return lowercase SHA-256 hex digest of a regular file."""
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise FixedError("expected regular file")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _raise(error):
    raise error


def walk_tree(base, prune):
    """Yield every directory and file path under base; skip directories where prune(name) is true.

    Raises on any listing error, so an unreadable directory never drops out silently. Symlinked
    directories are yielded but not descended into.
    """
    for root_str, dirnames, filenames in os.walk(base, onerror=_raise, followlinks=False):
        root = Path(root_str)
        dirnames[:] = sorted(d for d in dirnames if not prune(d))
        for name in [*dirnames, *sorted(filenames)]:
            yield root / name


def _is_hidden_asset(name):
    return name.startswith(".") or name == "__pycache__"


def collect_skill_hashes(skill_root):
    """Return sorted {relative_posix_path: sha256} for SKILL.md and asset directories."""
    if skill_root.is_symlink() or not skill_root.is_dir():
        raise FixedError("expected skill directory")
    skill_md = skill_root / "SKILL.md"
    if skill_md.is_symlink() or not skill_md.is_file():
        raise FixedError("missing SKILL.md in skill root")
    hashes = {"SKILL.md": sha256_file(skill_md)}
    for kind in KINDS:
        base = skill_root / kind
        if not os.path.lexists(base):
            continue
        if base.is_symlink() or not base.is_dir():
            raise FixedError(f"expected directory for {kind}")
        for path in walk_tree(base, _is_hidden_asset):
            if _is_hidden_asset(path.name):
                continue
            if path.is_symlink():
                raise FixedError("symlink in asset path")
            if path.is_dir():
                continue
            hashes[path.relative_to(skill_root).as_posix()] = sha256_file(path)
    return dict(sorted(hashes.items()))


def role_hashes(skill_root, role):
    """Hash a skill tree, replacing any validation message with fixed text naming its role."""
    try:
        return collect_skill_hashes(skill_root)
    except ValueError:
        raise FixedError(f"invalid {role} asset tree") from None


def diff_hashes(baseline, target):
    """Return (added, changed, removed) sorted relative paths from baseline to target."""
    added = sorted(key for key in target if key not in baseline)
    removed = sorted(key for key in baseline if key not in target)
    changed = sorted(key for key in baseline if key in target and baseline[key] != target[key])
    return added, changed, removed


def cache_path_components(path):
    """If path contains plugins/cache/<marketplace>/<plugin>/<version>, return (marketplace, plugin, version)."""
    parts = path.parts
    for idx in range(len(parts) - 4):
        if parts[idx] == "plugins" and parts[idx + 1] == "cache":
            marketplace, plugin, version = parts[idx + 2], parts[idx + 3], parts[idx + 4]
            if marketplace not in ("", ".", "..") and plugin not in ("", ".", "..") and version not in ("", ".", ".."):
                return marketplace, plugin, version
    return None


def infer_plugin_root(skill_root):
    """Infer the enclosing plugin root for a skill directory, or None for a standalone skill."""
    if skill_root.parent.name != "skills":
        return None
    candidate = skill_root.parents[1]
    if any((candidate / marker).exists() for marker in (*PLUGIN_MANIFEST_DIRS, ".orphaned_at")):
        return candidate
    if cache_path_components(candidate) is not None:
        return candidate
    return None


def _manifest_version(plugin_root, field="version"):
    """Read a non-empty string field (default version) from a plugin manifest under plugin_root."""
    if plugin_root is None:
        return None
    for rel in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json", ".antigravity-plugin/plugin.json"):
        manifest = plugin_root / rel
        if not manifest.is_file() or manifest.is_symlink():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get(field), str) and data[field].strip():
            return data[field].strip()
    return None


def claude_config_dir():
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".claude"


def codex_home_dir():
    raw = os.environ.get("CODEX_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def _is_under(path, ancestor):
    try:
        path.resolve().relative_to(ancestor.resolve())
        return True
    except (OSError, ValueError):
        return False


def is_source_checkout(skill_root):
    """Return True when skill_root lives in a Git checkout outside any plugin cache."""
    if cache_path_components(skill_root) is not None:
        return False
    if _is_under(skill_root, claude_config_dir() / "plugins") or _is_under(skill_root, codex_home_dir() / "plugins"):
        return False
    if not skill_root.exists():
        return False
    try:
        return checkout(skill_root) is not None
    except ValueError:
        return False


def _git_head(path):
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _is_plugin_id(plugin_id, plugin_name="byte-stack"):
    return isinstance(plugin_id, str) and (plugin_id == plugin_name or plugin_id.startswith(f"{plugin_name}@"))


def _claude_record(plugin_id, rec, where):
    """Decode one Claude Code install record (registry entry or `claude plugin list --json` item)."""
    if not isinstance(rec, dict):
        raise RegistryError(f"invalid plugin record in {where}")
    install_path = rec.get("installPath")
    if not isinstance(install_path, str) or not install_path.strip():
        raise RegistryError(f"missing installPath in {where}")

    def text(key):
        value = rec.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else None

    plugin_root = Path(install_path)
    return {
        "source": "claude",
        "plugin_id": plugin_id,
        "plugin_root": plugin_root,
        "skill_root": plugin_root / "skills" / "bmode",
        "version": text("version"),
        "git_commit": text("gitCommitSha"),
        "scope": text("scope"),
        "project_path": text("projectPath"),
    }


def _parse_claude_cli_list(plugin_name="byte-stack"):
    claude = shutil.which("claude")
    if not claude:
        raise RegistryError("Claude Code plugin registry is unreadable and claude CLI is unavailable")
    try:
        proc = subprocess.run([claude, "plugin", "list", "--json"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RegistryError("failed to run claude plugin list --json fallback") from exc
    if proc.returncode != 0:
        raise RegistryError("claude plugin list --json fallback exited non-zero")
    try:
        items = json.loads(proc.stdout)
    except ValueError as exc:
        raise RegistryError("claude plugin list --json returned invalid JSON") from exc
    if not isinstance(items, list):
        raise RegistryError("claude plugin list --json returned unexpected structure")
    return [_claude_record(item["id"], item, "claude plugin list output")
            for item in items if isinstance(item, dict) and _is_plugin_id(item.get("id"), plugin_name)]


def discover_claude_installs(cli_fallback=True, plugin_name="byte-stack"):
    """Return installed records for plugin_name from Claude Code's registry (or CLI fallback if unreadable)."""
    reg_path = claude_config_dir() / "plugins" / "installed_plugins.json"
    if not os.path.lexists(reg_path):
        return []
    try:
        raw = reg_path.read_text(encoding="utf-8")
    except OSError:
        if not cli_fallback:
            raise RegistryError("Claude Code installed_plugins.json is unreadable") from None
        return _parse_claude_cli_list(plugin_name)
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RegistryError("invalid JSON in Claude Code installed_plugins.json") from exc
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), dict):
        raise RegistryError("unexpected structure in Claude Code installed_plugins.json")
    records = []
    for plugin_id, entries in data["plugins"].items():
        if not _is_plugin_id(plugin_id, plugin_name):
            continue
        entry_list = [entries] if isinstance(entries, dict) else entries
        if not isinstance(entry_list, list):
            raise RegistryError("invalid plugin entry list in Claude Code installed_plugins.json")
        records.extend(_claude_record(plugin_id, rec, "Claude Code installed_plugins.json") for rec in entry_list)
    return records


def discover_codex_installs(plugin_name="byte-stack"):
    """Return installed records for plugin_name from Codex's plugin cache."""
    cache_root = codex_home_dir() / "plugins" / "cache"
    if not os.path.lexists(cache_root):
        return []
    if cache_root.is_symlink() or not cache_root.is_dir():
        raise RegistryError("invalid Codex plugin cache path")
    records = []
    for marketplace_dir in sorted(cache_root.iterdir()):
        if marketplace_dir.is_symlink() or not marketplace_dir.is_dir():
            continue
        plugin_dir = marketplace_dir / plugin_name
        if not os.path.lexists(plugin_dir) or plugin_dir.is_symlink() or not plugin_dir.is_dir():
            continue
        for version_dir in sorted(plugin_dir.iterdir()):
            if version_dir.is_symlink() or not version_dir.is_dir():
                continue
            if (version_dir / ".orphaned_at").exists():
                continue
            skills_dir = version_dir / "skills"
            skill_root = skills_dir / "bmode"
            if plugin_name == "byte-stack":
                if skill_root.is_symlink() or not skill_root.is_dir():
                    continue
            elif skills_dir.is_symlink() or not skills_dir.is_dir():
                continue
            version = _manifest_version(version_dir) or version_dir.name
            records.append({
                "source": "codex",
                "plugin_id": f"{plugin_name}@{marketplace_dir.name}",
                "plugin_root": version_dir,
                "skill_root": skill_root,
                "version": version,
                "git_commit": None,
                "scope": None,
            })
    return records


def detect_loaded_info(skill_root, installs=None):
    """Describe the loaded skill root's host, plugin root, version, commit and checkout status."""
    plugin_root = infer_plugin_root(skill_root)
    source = is_source_checkout(skill_root)
    cache_parts = cache_path_components(plugin_root or skill_root)
    version = None
    git_commit = None

    if source:
        host = "source"
        git_commit = _git_head(skill_root)
        version = _manifest_version(plugin_root)
    else:
        matched = None
        if installs:
            resolved = skill_root.resolve()
            for inst in installs:
                try:
                    if inst["skill_root"].resolve() == resolved:
                        matched = inst
                        break
                except OSError:
                    continue
        if matched is not None:
            host = matched["source"]
            version = matched["version"]
            git_commit = matched["git_commit"]
        elif _is_under(skill_root, claude_config_dir() / "plugins") or ".claude" in skill_root.parts:
            host = "claude"
        elif _is_under(skill_root, codex_home_dir() / "plugins") or ".codex" in skill_root.parts:
            host = "codex"
        elif plugin_root and (plugin_root / ".antigravity-plugin").is_dir() and any(
            part in (".gemini", ".agents") for part in skill_root.parts
        ):
            host = "antigravity"
        else:
            host = "unknown"
        if version is None:
            if host == "claude" and cache_parts is not None:
                version = cache_parts[2]
            else:
                version = _manifest_version(plugin_root) or (cache_parts[2] if cache_parts is not None else None)

    return {
        "root": str(skill_root),
        "plugin_root": plugin_root,
        "host": host,
        "source_checkout": source,
        "version": version,
        "git_commit": git_commit,
    }


def find_pinned_cache_matches(text):
    """Yield (marketplace, plugin, version, start) for each pinned plugin cache path in text."""
    for match in PINNED_CACHE_RE.finditer(text):
        marketplace = match.group("marketplace")
        plugin = match.group("plugin")
        if marketplace in (".", "..") or plugin in (".", ".."):
            continue
        yield marketplace, plugin, match.group("version"), match.start()


def is_local_cache_pin(text, start):
    """Return True when the pin at text[start:] follows a recognised local host cache prefix."""
    if LOCAL_CACHE_PREFIX_RE.search(text[max(0, start - 512):start]):
        return True
    # Otherwise the literal configured directory must end right before the match and start a local
    # path: at the start of the text or after a boundary character, never inside a URL or a longer path.
    before = text[:start]
    stripped = before.rstrip("/")
    if stripped == before:
        return False
    for root in (claude_config_dir(), codex_home_dir()):
        root_text = str(root).rstrip("/")
        if root_text and stripped.endswith(root_text):
            begin = len(stripped) - len(root_text)
            # The token holding the path (up to whitespace or a quote) must not be a URL: a query value
            # such as ?root=<path> follows "=" or "&" yet is not local.
            token_start = max(stripped.rfind(c, 0, begin) for c in " \t\r\n'\"`") + 1
            if (begin == 0 or stripped[begin - 1] in PATH_BOUNDARY) and "://" not in stripped[token_start:begin]:
                return True
    return False


def scan_text_file(path):
    """Scan a single regular non-symlink file for pinned cache paths; return list of hit dicts."""
    if path.is_symlink():
        return []
    st = path.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SCAN_BYTES:
        return []
    raw = path.read_bytes()
    if b"\x00" in raw:
        return []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return []
    hits = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for marketplace, plugin, version, _ in find_pinned_cache_matches(line):
            hits.append({
                "path": str(path),
                "line": line_no,
                "match": f"plugins/cache/{marketplace}/{plugin}/{version}",
            })
    return hits


def scan_paths(targets, skip_file=None):
    """Scan files/directories under targets for pinned cache paths."""
    hits = []
    skip_resolved = skip_file.resolve() if skip_file is not None else None
    for target in targets:
        if not os.path.lexists(target):
            raise FixedError("scan path does not exist")
        if target.is_symlink():
            continue
        if target.is_file():
            if skip_resolved is not None and target.resolve() == skip_resolved:
                continue
            hits.extend(scan_text_file(target))
            continue
        if not target.is_dir():
            continue
        # Only bin/ folders at or below the target matter: an ancestor named bin must not disable the log skip.
        target_is_bin = target.resolve().name == "bin"
        for file_path in walk_tree(target, lambda name: name in SKIP_SCAN_DIRS):
            if file_path.is_symlink() or file_path.is_dir():
                continue
            if (file_path.suffix == ".log" and file_path.stem.strip(".")
                    and not target_is_bin and "bin" not in file_path.relative_to(target).parent.parts):
                if not file_path.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
                    continue
            if skip_resolved is not None and file_path.resolve() == skip_resolved:
                continue
            hits.extend(scan_text_file(file_path))
    return hits


def _write_json_atomic(out_path, payload):
    if os.path.lexists(out_path) and (out_path.is_symlink() or out_path.is_dir()):
        raise FixedError("manifest output path must be a regular file path")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".assets-manifest-", suffix=".tmp", dir=str(out_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_path, out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _install_hashes(installs):
    """Return {resolved skill root: (install record, file hashes)} for each distinct installed root."""
    roots = {}
    for inst in installs:
        skill_root = inst["skill_root"]
        if not skill_root.is_dir() or not (skill_root / "SKILL.md").is_file():
            raise RegistryError("installed byte-stack root is missing from disk")
        key = str(skill_root.resolve())
        if key not in roots:
            roots[key] = (inst, role_hashes(skill_root, "installed byte-stack"))
    return roots


def same_plugin_roots(host, loaded_root, plugin_root, install_hashes):
    """Return the keys of discovered installs from the loaded root's host and plugin identity."""
    parts = cache_path_components(plugin_root or loaded_root)
    if parts is None:
        return set()
    plugin_id = f"{parts[1]}@{parts[0]}"
    return {key for key, (inst, _) in install_hashes.items()
            if inst["source"] == host and inst["plugin_id"] == plugin_id}


def effective_claude_install(records, project):
    """Return the Claude Code install record that applies to project, or None.

    A record whose projectPath contains project wins, then a user-scope record, then the first. The
    drift hook and record/check share this rule.
    """
    if project:
        project = Path(project).resolve()
        for rec in records:
            if rec["project_path"] and project.is_relative_to(Path(rec["project_path"]).resolve()):
                return rec
    return next((rec for rec in records if rec["scope"] == "user"), records[0] if records else None)


def superseding_roots(host, loaded_root, plugin_root, installs, project):
    """Return the key of the loaded plugin's Claude Code install for project when it is not the loaded root."""
    parts = cache_path_components(plugin_root or loaded_root)
    if host != "claude" or parts is None:
        return set()
    plugin_id = f"{parts[1]}@{parts[0]}"
    current = effective_claude_install(
        [inst for inst in installs if inst["source"] == "claude" and inst["plugin_id"] == plugin_id], project)
    if current is None:
        return set()
    key = str(current["skill_root"].resolve())
    return set() if key == str(loaded_root.resolve()) else {key}


def drift_entry(inst, added, changed, removed):
    return {
        "source": inst["source"],
        "version": inst["version"],
        "git_commit": inst["git_commit"],
        "root": str(inst["skill_root"]),
        "plugin_root": str(inst["plugin_root"]),
        "added": added,
        "changed": changed,
        "removed": removed,
    }


def record_manifest(cwd, owner, out_arg, watch_args, project=None):
    """Record the loaded bmode root, metadata, asset hashes, installed roots' hashes and watched file hashes.

    When the Claude Code install of the loaded plugin for project (default cwd) has replaced the loaded root with
    different files, nothing is written and that install is returned: record from the new root instead.
    Returns (out_path or None, manifest or None, superseded entries).
    """
    out_path = out_arg if out_arg.is_absolute() else (cwd / out_arg)
    files = role_hashes(owner, "loaded skill")
    watched = {}
    for watch_arg in watch_args:
        # Keep the path as supplied (symlinks unresolved) so check hashes whatever it points to then.
        watch_path = Path(os.path.abspath(cwd / watch_arg))
        if not watch_path.is_file():
            raise FixedError("watched path must be an existing regular file")
        watched[str(watch_path)] = sha256_file(watch_path)
    installs = [] if is_source_checkout(owner) else (discover_claude_installs() + discover_codex_installs())
    info = detect_loaded_info(owner, installs=installs)
    install_hashes = _install_hashes(installs)
    superseded = []
    for key in sorted(superseding_roots(info["host"], owner, info["plugin_root"], installs, project or cwd)):
        inst, inst_files = install_hashes[key]
        added, changed, removed = diff_hashes(files, inst_files)
        if added or changed or removed:
            superseded.append(drift_entry(inst, added, changed, removed))
    if superseded:
        return None, None, superseded
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "loaded_root": info["root"],
        "plugin_root": str(info["plugin_root"]) if info["plugin_root"] else None,
        "host": info["host"],
        "source_checkout": info["source_checkout"],
        "plugin_version": info["version"],
        "git_commit": info["git_commit"],
        "files": files,
        "watched": dict(sorted(watched.items())),
        "installs": {
            root: {"source": inst["source"], "version": inst["version"], "files": hashes}
            for root, (inst, hashes) in sorted(install_hashes.items())
        },
    }
    _write_json_atomic(out_path, manifest)
    return out_path, manifest, []


def _is_str_map(value):
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


def _load_manifest(path):
    if not os.path.lexists(path) or path.is_symlink() or not path.is_file():
        raise FixedError("manifest path must be an existing regular file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise FixedError("invalid JSON in manifest file") from exc
    if not isinstance(data, dict) or data.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise FixedError("unsupported or malformed manifest")
    if not isinstance(data.get("loaded_root"), str) or not data["loaded_root"].strip():
        raise FixedError("manifest missing loaded_root")
    for key in ("plugin_root", "host", "plugin_version", "git_commit"):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise FixedError(f"manifest field {key} must be a string")
    if not isinstance(data.get("source_checkout", False), bool):
        raise FixedError("manifest field source_checkout must be a boolean")
    if not _is_str_map(data.get("files")):
        raise FixedError("manifest has invalid files map")
    if not _is_str_map(data.get("watched", {})):
        raise FixedError("manifest has invalid watched map")
    installs = data.get("installs", {})
    if not isinstance(installs, dict) or not all(
        isinstance(rec, dict) and _is_str_map(rec.get("files")) for rec in installs.values()
    ):
        raise FixedError("manifest has invalid installs map")
    return data


def check_drift(cwd, owner, manifest_arg=None, scan_args=None, project=None):
    """Check plugin drift against installed roots, watched files, and pinned paths."""
    manifest_path = None
    recorded_installs = {}
    if manifest_arg is not None:
        manifest_path = manifest_arg if manifest_arg.is_absolute() else (cwd / manifest_arg)
        manifest = _load_manifest(manifest_path)
        baseline_files = manifest["files"]
        loaded_root = Path(manifest["loaded_root"])
        loaded_plugin_root = Path(manifest["plugin_root"]) if manifest.get("plugin_root") else infer_plugin_root(loaded_root)
        source_checkout = manifest.get("source_checkout", False)
        loaded_host = manifest.get("host") or "unknown"
        loaded_version = manifest.get("plugin_version")
        loaded_commit = manifest.get("git_commit")
        watched_map = manifest.get("watched", {})
        recorded_installs = manifest.get("installs", {})
    else:
        loaded_root = owner
        baseline_files = role_hashes(owner, "loaded skill")
        source_checkout = is_source_checkout(owner)
        loaded_plugin_root = infer_plugin_root(owner)
        loaded_host = "source" if source_checkout else "unknown"
        loaded_version = None
        loaded_commit = None
        watched_map = {}

    loaded_exists = loaded_root.is_dir() and (loaded_root / "SKILL.md").is_file()
    loaded_orphaned = bool(loaded_plugin_root and (loaded_plugin_root / ".orphaned_at").exists())
    drifts = []
    known = []

    if manifest_path is not None and loaded_exists:
        current_loaded_files = role_hashes(loaded_root, "recorded skill")
        added, changed, removed = diff_hashes(baseline_files, current_loaded_files)
        if added or changed or removed:
            drifts.append({
                "source": "loaded",
                "version": loaded_version,
                "git_commit": loaded_commit,
                "root": str(loaded_root),
                "plugin_root": str(loaded_plugin_root) if loaded_plugin_root else None,
                "added": added,
                "changed": changed,
                "removed": removed,
            })

    if not source_checkout:
        installs = discover_claude_installs() + discover_codex_installs()
        if manifest_path is None:
            info = detect_loaded_info(loaded_root, installs=installs)
            loaded_host = info["host"]
            loaded_version = info["version"]
            loaded_commit = info["git_commit"]
            loaded_plugin_root = info["plugin_root"]
            loaded_orphaned = bool(loaded_plugin_root and (loaded_plugin_root / ".orphaned_at").exists())
        loaded_key = str(loaded_root.resolve()) if loaded_exists else None
        install_hashes = _install_hashes(installs)
        if not loaded_exists and not same_plugin_roots(loaded_host, loaded_root, loaded_plugin_root, install_hashes):
            raise FixedError("recorded skill root is missing and no current install of its plugin replaces it")
        # A current install that replaced the loaded root is always new drift, recorded or not.
        superseding = superseding_roots(loaded_host, loaded_root, loaded_plugin_root, installs, project or cwd)
        for root_key, (inst, inst_files) in install_hashes.items():
            added, changed, removed = diff_hashes(baseline_files, inst_files)
            if not (added or changed or removed or (loaded_orphaned and root_key != loaded_key)):
                continue
            entry = drift_entry(inst, added, changed, removed)
            # Any other difference the manifest recorded with the same hashes predates the run.
            recorded = recorded_installs.get(root_key)
            is_known = root_key not in superseding and recorded is not None and recorded["files"] == inst_files
            (known if is_known else drifts).append(entry)
    elif not loaded_exists:
        raise FixedError("recorded skill root is missing and no current install of its plugin replaces it")
    elif manifest_path is None:
        info = detect_loaded_info(loaded_root)
        loaded_version = info["version"]
        loaded_commit = info["git_commit"]

    watched_drifts = []
    for watch_str, expected_sha in sorted(watched_map.items()):
        watch_path = Path(watch_str)
        if not watch_path.exists():
            watched_drifts.append({"path": watch_str, "status": "removed"})
        elif sha256_file(watch_path) != expected_sha:
            watched_drifts.append({"path": watch_str, "status": "changed"})

    if scan_args is not None:
        targets = [p if p.is_absolute() else (cwd / p) for p in scan_args]
    elif manifest_path is not None:
        targets = [manifest_path.resolve().parent]
    else:
        targets = []
    pinned_paths = scan_paths(targets, skip_file=manifest_path)

    has_drift = bool(drifts or loaded_orphaned or watched_drifts or pinned_paths)
    return {
        "status": "drift" if has_drift else "ok",
        "loaded": {
            "root": str(loaded_root),
            "plugin_root": str(loaded_plugin_root) if loaded_plugin_root else None,
            "host": loaded_host,
            "version": loaded_version,
            "git_commit": loaded_commit,
            "orphaned": loaded_orphaned,
            "source_checkout": source_checkout,
            "missing": not loaded_exists,
        },
        "manifest": str(manifest_path.resolve()) if manifest_path is not None else None,
        "drifts": drifts,
        "known": known,
        "watched": watched_drifts,
        "pinned_paths": pinned_paths,
    }


def format_check_report(report, *, verbose=False):
    """Format a check report dict as concise plain text."""
    loaded = report["loaded"]
    ver = loaded["version"] or loaded["host"]
    if report["status"] == "ok":
        lines = [f"ok: loaded={ver} ({loaded['root']})"]
        if not verbose:
            return lines[0]
    else:
        lines = [f"drift: loaded={ver} host={loaded['host']} root={loaded['root']}"]
    if loaded["orphaned"]:
        lines.append("orphaned: loaded plugin root has .orphaned_at marker")
    for label, items in (("target", report["drifts"]), ("recorded (not new)", report["known"])):
        for item in items:
            lines.append(f"{label}: {item['source']} version={item['version'] or item['source']} root={item['root']}")
            lines.extend(f"  {kind}: {rel}" for kind in ("added", "changed", "removed") for rel in item[kind])
    for item in report["watched"]:
        lines.append(f"watched {item['status']}: {item['path']}")
    for hit in report["pinned_paths"]:
        lines.append(f"pinned: {hit['path']}:{hit['line']}: {hit['match']}")
    return "\n".join(lines)


PROJECT_HELP = ("Claude Code project directory that selects the install "
                "(default: $CLAUDE_PROJECT_DIR, else --cwd); pass the session project when running from another worktree")


def _fixed_usage_error(name):
    def error(_message):
        sys.stderr.write(f"assets.py {name}: usage error (run with --help for usage)\n")
        raise SystemExit(2)
    return error


def _exit_unknown_key(parser, cwd, kind, key, owner):
    """Exit 1 with the available keys for kind when key is not found. With a file that can't be read, raise its error."""
    entries, broken = catalog(cwd, kind, owner)
    for record in broken:
        if not isinstance(record["error"], PlaceFault):
            raise record["error"]
    keys = ", ".join(sorted(entries)) or "(none)"
    parser.exit(1, f"unknown {kind} key: {key}. Available: {keys}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    parser.add_argument("--owner", type=Path, default=SKILL, help="installed directory of the consuming skill")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list-playbooks")
    listing = commands.add_parser("list")
    listing.add_argument("kind", choices=KINDS)
    get = commands.add_parser("resolve")
    get.add_argument("kind", choices=KINDS)
    get.add_argument("key")
    exp = commands.add_parser("expand", help="resolve a playbook and its declared skills, principles, and companions")
    exp.add_argument("kind", choices=("playbooks",))
    exp.add_argument("key")
    exp.add_argument("--strict", action="store_true", help="exit 1 if any declared skill is missing")
    rec = commands.add_parser("record", help="record loaded bmode asset hashes and watched rule files")
    rec.add_argument("--out", type=Path, required=True, help="manifest JSON output path")
    rec.add_argument("--watch", type=Path, nargs="+", action="extend", default=[], help="external rule file(s) to hash")
    rec.add_argument("--project", type=Path, default=None, help=PROJECT_HELP)
    root = commands.add_parser("root", help="print the loaded skill directory")
    root.add_argument("--project", type=Path, help="accepted for compatibility with check")
    root.error = _fixed_usage_error("root")
    chk = commands.add_parser("check", help="check for plugin drift, watched-file changes, and pinned cache paths")
    chk.add_argument("--manifest", type=Path, default=None, help="recorded manifest JSON path")
    chk.add_argument("--scan", type=Path, nargs="+", action="extend", default=None, help="path(s) to scan for pinned cache paths")
    chk.add_argument("--verbose", action="store_true", help="show recorded install differences on clean checks")
    chk.add_argument("--json", action="store_true", dest="as_json", help="emit findings as JSON")
    chk.add_argument("--project", type=Path, default=None, help=PROJECT_HELP)
    # record and check print fixed usage text: their arguments can hold paths or other user input.
    rec.error, chk.error = _fixed_usage_error("record"), _fixed_usage_error("check")
    args, extra = parser.parse_known_args()
    if extra:
        if args.command in ("record", "check", "root"):
            _fixed_usage_error(args.command)(None)
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    try:
        owner = args.owner.resolve()
        skill_md = owner / "SKILL.md"
        # root matches check, which refuses a symlinked SKILL.md; other commands keep accepting it.
        installed = skill_md.is_file() and not (args.command == "root" and skill_md.is_symlink())
    except (OSError, RuntimeError):
        parser.exit(2, "cannot resolve installed skill directory\n")
    if not installed:
        if args.command == "root":
            parser.exit(2, "missing installed skill for --owner\n")
        parser.error("missing installed skill for --owner")
    if args.command == "root":
        if "\n" in str(owner) or "\r" in str(owner):
            parser.exit(2, "cannot print skill directory on one line\n")
        print(owner)
        return
    kind = getattr(args, "kind", "playbooks")
    # The Claude Code project selects the install; --cwd still anchors relative paths and repo assets.
    project = args.cwd / (getattr(args, "project", None) or os.environ.get("CLAUDE_PROJECT_DIR", "").strip() or ".")
    try:
        if args.command == "resolve":
            try:
                source, path = resolve(args.cwd, kind, args.key, owner)
            except KeyError:
                _exit_unknown_key(parser, args.cwd, kind, args.key, owner)
            print(f"{source}\t{path}")
        elif args.command == "expand":
            try:
                source, path, entries = expand_playbook(args.cwd, args.key, owner, project=project)
            except KeyError:
                _exit_unknown_key(parser, args.cwd, kind, args.key, owner)
            print(f"{source}\t{path}")
            missing = []
            for section, ref, status, skill_path in entries:
                if status == "installed":
                    print(f"{section}\t{ref}\t{status}\t{skill_path}")
                else:
                    print(f"{section}\t{ref}\t{status}")
                    missing.append(ref)
            if args.strict and missing:
                parser.exit(1, f"missing declared skill(s): {', '.join(missing)}\n")
        elif args.command == "record":
            out_path, manifest, superseded = record_manifest(args.cwd, owner, args.out, args.watch, project)
            if out_path is None:
                for item in superseded:
                    print(f"superseded by: {item['source']} version={item['version'] or item['source']} root={item['root']}")
                    print("\n".join(f"  {kind}: {rel}" for kind in ("added", "changed", "removed") for rel in item[kind]))
                parser.exit(1, "record: the current install replaced the loaded root. Re-read the listed files "
                               "from the new root, then run record, resolve and check with the new root's "
                               "scripts/assets.py.\n")
            print(f"recorded\t{out_path}\t{len(manifest['files'])}\t{len(manifest['watched'])}")
        elif args.command == "check":
            report = check_drift(args.cwd, owner, args.manifest, args.scan, project)
            if args.as_json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                print(format_check_report(report, verbose=args.verbose))
            if report["status"] != "ok":
                parser.exit(1)
        else:
            entries, broken = catalog(args.cwd, kind, owner)
            for key, entry in sorted(entries.items()):
                print(f"{key}\t{entry['trigger']}\t{entry['source']}")
            for item in broken:
                print(f"warning: skipped {item['name']}: {item['reason']}", file=sys.stderr)
    except FixedError as error:
        parser.exit(2, f"{error}\n")
    except OSError as error:
        if args.command in ("record", "check"):
            parser.exit(2, f"I/O error during {args.command}: {error.strerror or 'os error'}\n")
        parser.exit(2, f"{error}\n")
    except ValueError as error:
        if args.command in ("record", "check"):
            parser.exit(2, f"invalid input during {args.command}\n")
        parser.exit(2, f"{error}\n")
    except Exception:
        # A traceback would exit 1, which callers read as drift; report unknown instead.
        if args.command in ("record", "check"):
            parser.exit(2, f"unexpected error during {args.command}\n")
        raise


if __name__ == "__main__":
    main()
