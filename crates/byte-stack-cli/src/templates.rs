//! The brief templates of the bmode skill, which a repository can replace with its own.

use byte_stack_core::assets::{Kind, Owner, resolve};
use byte_stack_core::fs_safe::resolve_lenient;
use byte_stack_core::safety::FixedError;

use crate::context::{Context, read_text, reason};

/// The rules that every template takes in. This file is no template itself.
pub(crate) const SHARED_RULES: &str = "shared-rules";

/// The bmode skill as the owner of the templates and playbooks.
pub(crate) fn owner(context: &Context) -> Result<Owner, FixedError> {
    let dir = resolve_lenient(context.bmode()?);
    Ok(Owner::new(&dir, &dir))
}

/// Returns the name of every bundled template, sorted.
pub(crate) fn names(context: &Context) -> Result<Vec<String>, FixedError> {
    let folder = context.bmode()?.join("references/briefs");
    let mut names = Vec::new();
    for entry in folder
        .read_dir()
        .map_err(|error| FixedError::from_io(&error))?
    {
        let path = entry.map_err(|error| FixedError::from_io(&error))?.path();
        if path.extension().is_some_and(|ext| ext == "md")
            && let Some(name) = path.file_stem().and_then(|stem| stem.to_str())
            && name != SHARED_RULES
        {
            names.push(name.to_owned());
        }
    }
    names.sort();
    Ok(names)
}

/// Reads a template, from the repository when it has its own.
pub(crate) fn text(context: &Context, name: &str) -> Result<String, FixedError> {
    let key = format!("briefs/{name}.md");
    let (_, path) = resolve(
        &context.git(),
        Some(&context.cwd),
        Kind::References,
        &key,
        &owner(context)?,
    )
    .map_err(|error| reason(&error))?
    .ok_or(FixedError::new("the template was not found"))?;
    read_text(&path)
}
