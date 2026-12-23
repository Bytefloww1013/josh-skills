"""Safe writes into .byte-stack/, and the rules that keep secrets and home paths out of it."""
import contextlib
import errno
try:
    import fcntl
except ImportError:
    fcntl = None
import os
from pathlib import Path
import re
import stat
import tempfile

from assets import checked

_LOCAL_PATH_PATTERNS = (
    re.compile(r"/home/[A-Za-z0-9._-]+/"),
    re.compile(r"/Users/[A-Za-z0-9._-]+/"),
    re.compile(r"[A-Za-z]:\\Users\\"),
)
WEB_URL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9+./\\-])"
    r"[Hh][Tt][Tt][Pp][Ss]?://"
    r"(?:[A-Za-z0-9]+(?:-+[A-Za-z0-9]+)*(?:\.[A-Za-z0-9]+(?:-+[A-Za-z0-9]+)*)*"
    r"|\[(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){2,7}|[0-9A-Fa-f:]*::[0-9A-Fa-f:]*)\])"
    r"(?::(?:6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3}))?"
    r"(?:/[A-Za-z0-9._~-]+)*/?"
    r"(?=$|[\s)'\"`\]}>,;|&?#])"
)
_HOME_SEGMENT_RE = re.compile(r"/(?:home|Users)/[^/\\]")
_WIN_HOME_RE = re.compile(r"[A-Za-z]:\\Users\\(?:[^\s/\\'\"`<>|;,)\]}]+(?:\\[^\s'\"`<>|;,)\]}]*)?)?")
_NON_REL_HOME_RE = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]*://|(?<![\w.])-[A-Za-z]/|(?<![\w.])(?<!:/)(?<!<repo>)(?<!<bmode>)(?<!<cwd>)(?:/|[?#]))"
    r"[^\s'\"`<>|;,)\]}]+"
)
PEM_BEGIN_PATTERN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
SECRET_PATTERNS = (
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    PEM_BEGIN_PATTERN,
)
_LOCK_UNSUPPORTED_ERRNOS = frozenset(
    code for name in ("ENOSYS", "EOPNOTSUPP", "ENOTSUP", "EINVAL", "ENOLCK", "EBADF")
    for code in (getattr(errno, name, None),) if code is not None
)


def has_local_path(text, *, allow_relative=False):
    """True for a Windows home path or a non-web-URL path with a home/<name> or Users/<name> segment."""
    masked = WEB_URL_PATTERN.sub(" ", text)
    if not allow_relative and any(pat.search(masked) for pat in _LOCAL_PATH_PATTERNS):
        return True
    return bool(_WIN_HOME_RE.search(masked)) or any(_HOME_SEGMENT_RE.search(m.group()) for m in _NON_REL_HOME_RE.finditer(masked))


def redact_local_paths(text):
    """Replace every path that has_local_path(allow_relative=True) finds, and keep valid web URLs as they are."""
    def redact(segment):
        out = _WIN_HOME_RE.sub("<local-path>", segment)
        return _NON_REL_HOME_RE.sub(lambda m: "<local-path>" if _HOME_SEGMENT_RE.search(m.group()) else m.group(), out)

    parts, last = [], 0
    for m in WEB_URL_PATTERN.finditer(text):
        parts += [redact(text[last:m.start()]), m.group()]
        last = m.end()
    return "".join([*parts, redact(text[last:])])


class TargetChangedError(Exception):
    """The target no longer holds the bytes the caller planned against. `current` is what it holds now, or None."""

    def __init__(self, current):
        super().__init__("target modified concurrently after preflight")
        self.current = current


def check_regular(path):
    """Raise ValueError when the path exists and is a symlink or anything else but a regular file."""
    if path.is_symlink():
        raise ValueError(f"symlink in asset path: {path}")
    if path.exists() and not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"expected regular file: {path}")


def write_asset(repo, parts, content, expected, check, *, executable=False):
    """Atomically write bytes to repo/parts, unless the target changed since the caller read it.

    `expected` is the bytes the caller read from the target, or None when it was absent. Anything else
    there now raises TargetChangedError; a symlink on the path raises ValueError. `check` gets the path
    of the staged file, which has the target's suffix, and raises to stop the write.
    """
    target = checked(repo, parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    checked(repo, parts)
    with _dir_lock(target.parent):
        checked(repo, parts)
        check_regular(target)
        if target.exists() != (expected is not None):
            raise TargetChangedError(_read_if_file(target))
        mode = _target_mode(target, expected is not None, executable)
        fd, staged_name = tempfile.mkstemp(prefix=".asset-", suffix=f".tmp{target.suffix}", dir=target.parent)
        staged = Path(staged_name)
        try:
            _fill(fd, content)
            os.chmod(staged, mode)
            check(staged)
            if expected is not None:
                _replace(staged, target, expected)
            elif not _link_new(staged, target):
                _claim_and_replace(staged, target, mode)
        finally:
            staged.unlink(missing_ok=True)
    return target


@contextlib.contextmanager
def _dir_lock(directory):
    """Hold an advisory flock on a target's parent directory without creating a sidecar file."""
    if fcntl is None:
        yield
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError as err:
        raise OSError(err.errno, "cannot lock the target directory") from None
    try:
        locked = False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        except OSError as err:
            if err.errno not in _LOCK_UNSUPPORTED_ERRNOS:
                raise OSError(err.errno, "cannot lock the target directory") from None
        try:
            yield
        finally:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_if_file(path):
    """Return the file's bytes, or None when there is no regular file to read."""
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


def _fill(fd, content):
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _target_mode(target, exists, executable):
    """An existing file keeps its mode, a new one gets the umask default; `executable` adds the x bits."""
    umask = os.umask(0)
    os.umask(umask)
    if not exists:
        return (0o777 if executable else 0o666) & ~umask
    mode = stat.S_IMODE(target.lstat().st_mode)
    return (mode | 0o111) & ~umask if executable else mode


def _replace(staged, target, expected):
    """Replace the target if it still holds the expected bytes."""
    check_regular(target)
    current = _read_if_file(target)
    if current != expected:
        raise TargetChangedError(current)
    # A program that ignores the advisory lock can still save the target here, and that save is lost:
    # no portable call replaces a file only if its content is unchanged.
    os.replace(staged, target)


def _link_new(staged, target):
    """Link the staged file to a target that must not exist. Return False when the file system can't."""
    try:
        os.link(staged, target)
    except FileExistsError:
        raise _appeared(target) from None
    except OSError:
        return False
    return True


def _claim_and_replace(staged, target, mode):
    """Create the target without a hard link: claim the name with an empty file, then replace that file.

    A process that is killed between the two steps leaves the empty file, never a part of the content.
    """
    try:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError:
        raise _appeared(target) from None
    pin = None
    try:
        try:
            claim = os.fstat(fd)
            # An O_PATH descriptor keeps the claim's inode number taken and does not open the file.
            if hasattr(os, "O_PATH"):
                with contextlib.suppress(OSError):  # without the pin, this is as safe as a system without O_PATH
                    pin = os.open(str(target), os.O_PATH | os.O_NOFOLLOW)
        finally:
            os.close(fd)
        try:
            check_regular(target)
            try:
                still_claimed = os.path.samestat(target.lstat(), claim)
            except FileNotFoundError:
                still_claimed = False
            if not still_claimed:
                raise TargetChangedError(_read_if_file(target))
            _replace(staged, target, b"")
        except BaseException:
            with contextlib.suppress(OSError):
                left = target.lstat()
                if os.path.samestat(left, claim) and left.st_size == 0:  # nobody saved into it
                    target.unlink()
            raise
    finally:
        if pin is not None:
            os.close(pin)


def _appeared(target):
    if target.is_symlink():
        return ValueError(f"symlink in asset path: {target}")
    return TargetChangedError(_read_if_file(target))
