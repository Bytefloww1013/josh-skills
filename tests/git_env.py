"""Import this from every test module that starts Git, before the module reads the environment.

Git sets these variables for its own hooks, where they would point the Git calls of a test at another repository. The
import drops them. tests/test_byte_stack_git_variables.py checks that no module forgets it.
"""
import os

GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")

for _name in GIT_ENV_DROP:
    os.environ.pop(_name, None)


def redirects(other):
    """The variables with the values that Git would give them for a hook of another repository."""
    paths = (f"{other}/.git", f"{other}", f"{other}/.git/index", f"{other}/.git", f"{other}/.git/objects")
    return dict(zip(GIT_ENV_DROP, paths, strict=True))
