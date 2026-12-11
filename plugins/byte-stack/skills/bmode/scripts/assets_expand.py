# The expand half of assets.py: assets.py compiles this file into its own namespace on first use (see
# _load_expand there), so every name below resolves in assets.py and this file is not run by itself.
# Keep the header a comment: a docstring here would replace the one assets.py prints as its --help text.
EXPAND_SECTIONS = ("skills", "principles", "optional-companions")
SKILL_REF_RE = re.compile(r"^(?:(?P<plugin>[a-z0-9][a-z0-9-]*):)?(?P<slug>[a-z0-9][a-z0-9-]*)$")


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
