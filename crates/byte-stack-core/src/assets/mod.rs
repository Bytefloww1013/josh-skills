//! Playbooks, references and scripts, the installed copies of the plugin that ships them, and drift between copies.

mod capture;
mod catalog;
mod drift;
mod installs;
mod markdown;
mod pins;
mod scalar;

pub use capture::{
    ListSpec, PayloadRules, SCHEMA_VERSION, WritePlan, WriteStatus, is_capture_key, plan_write,
    render_playbook, unified_diff, validate_payload, validate_playbook_text,
};
pub use catalog::{
    Broken, Catalog, EXPAND_SECTIONS, Entry, Expanded, Expansion, Loaded, Owner, RepoFiles, Source,
    catalog, expand_playbook, inspect_file, listed_skills, resolve, roots,
};
pub use drift::{
    CheckRequest, DriftEntry, DriftReport, Hashes, LoadedState, MANIFEST_SCHEMA_VERSION, Manifest,
    RecordRequest, Recorded, RecordedInstall, TreeDiff, Watched, check_drift, collect_skill_hashes,
    diff_hashes, record_manifest,
};
pub use installs::{
    Hosts, InstallHost, InstallRecord, LoadedInfo, PLUGIN_MANIFEST_DIRS, VersionKey,
    cache_path_components, effective_claude_install, infer_plugin_root, manifest_version,
    plugin_name, plugin_source_dir, version_sort_key,
};
pub use markdown::{
    Frontmatter, KINDS, Kind, SkillRef, Summary, lookup_key, parse_frontmatter, parse_markdown,
    parse_skill_list, validate_key,
};
pub use pins::{PinHit, PinMatch, PinScan, byte_stack_pins, find_pinned_cache_matches, scan_paths};
pub use scalar::{BadScalar, Scalar, parse_scalar};
