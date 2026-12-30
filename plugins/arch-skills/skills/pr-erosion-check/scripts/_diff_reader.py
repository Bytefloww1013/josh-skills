"""Reads the change once for every check of erosion_scan.py. Internal module, not a command.

The Git options below fix the format of the diff, so that a user's Git settings (color, external diff tools,
prefixes, submodule logs) can't change what the parser sees.
"""
import os
import re
import subprocess

# Git sets these for its own hooks, where they would point the scan at another repository than the --repo folder.
GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
GIT_CONFIG = ("-c", "core.quotePath=false", "-c", "diff.suppressBlankEmpty=false")
DIFF_OPTIONS = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-relative", "--src-prefix=a/", "--dst-prefix=b/",
                "--find-renames", "--submodule=short", "--ignore-submodules=none")
HUNK = re.compile(rb"@@ -(\d+|\?)(?:,(\d+|\?))? \+(\d+)(?:,(\d+))? @@")  # `-?,?` with -B -D: the old lines are left out
ESCAPE = re.compile(rb"\\([0-7]{3}|.)")
ESCAPED = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r"}

# The header lines of one file, as groups in the order in which Git prints them.
HEADER = re.compile(rb"(old mode \d)|((?:new|new file|deleted file) mode \d)|((?:dis)?similarity index \d)|"
                    rb"((?:rename|copy) from )|((?:rename|copy) to )|(index [0-9a-f]+\.\.)")
# Header lines that never come last in a file's part of the diff, each with what the next line must match.
NEXT = tuple((re.compile(line), re.compile(after)) for line, after in (
    (rb"diff --git |(?:old|new file|deleted file) mode \d|(?:dis)?similarity index \d|(?:rename|copy) from |index \S+ \d+$",
     HEADER.pattern + rb"|--- |Binary files |GIT binary patch"),
    (rb"--- ", rb"\+\+\+ "),
    (rb"\+\+\+ ", HUNK.pattern)))
# Lines after which `git log -p`, `git format-patch` and diff.submodule=log print text that is not part of a file's diff.
NEW_TEXT = re.compile(rb"From [0-9a-f]{40,64}( |$)|commit [0-9a-f]{4,64}( |$)|Submodule |(Interdiff|Range-diff)\b")
MAIL_END = re.compile(rb"--\s*$|-{14}\d+\.\d")  # the signature, or the MIME boundary with Git's version

BAD_HUNK = "the hunk at line {}, which is longer or shorter than its header says"
NO_HUNK = "the lines after line {}, which have no complete '@@ -1 +1 @@' line"
NO_FILE = "the lines from line {}, which have no 'diff --git' line"


class ScanError(Exception):
    """Stops the scan with this message and exit code."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def run_git(repo, *args, hint="Run it in the --repo folder to see why"):
    """The stdout of a Git command as bytes. An error names the step, but not its arguments or Git's own message,
    because both can hold what the user gave. The hint says what to check."""
    env = {name: value for name, value in os.environ.items() if name not in GIT_ENV_DROP}
    try:
        res = subprocess.run(["git", *GIT_CONFIG, "-C", str(repo), *args], env=env, capture_output=True)
    except OSError as exc:
        raise ScanError(f"Git did not start: {exc.strerror}. Check that git is installed and on PATH")
    if res.returncode != 0:
        raise ScanError(f"git {args[0]} exited with status {res.returncode}. {hint}", res.returncode)
    return res.stdout


def text_of(raw):
    return raw.decode("utf-8", errors="replace")


def unquote(name):
    """A file name as Git prints it: in double quotes with C escapes when it holds special characters."""
    if len(name) < 2 or name[:1] != b'"' or name[-1:] != b'"':
        return name
    return ESCAPE.sub(lambda m: bytes([int(m[1], 8) & 255]) if len(m[1]) == 3 else ESCAPED.get(m[1], m[1]), name[1:-1])


def header_path(names):
    """The file name in `a/x b/x`, the end of a `diff --git` line, or None. Both halves name the same file, except in
    a rename, which has its own `rename to` line."""
    half = len(names) // 2
    old, new = unquote(names[:half]), unquote(names[half + 1:])
    if names[half:half + 1] == b" ":
        if old == new:
            return new  # no prefix
        if old[1:2] == b"/" and old[1:] == new[1:]:
            return new[2:]
    m = re.fullmatch(rb"a/.+? b/(.+)", names)
    return m[1] if m else None


def next_header(line):
    """What the line after this header line must match, or None when this one can be the last."""
    return next((after for first, after in NEXT if first.match(line)), None)


def parse_diff(data):
    """Parse the bytes of a `git diff`. Returns the files and a list of the parts that it could not read.

    The hunk lengths tell content from headers, so a deleted `-- x` (printed as `--- x`) stays content.
    """
    files, unread = [], []
    cur, old_left, new_left = None, 0, 0
    old_ln, new_ln = 0, 0  # the place in the old and the new version of the current file
    new_side = []  # the text of the lines of the last hunk that are in the new version
    old_from = 0  # where the last hunk starts in the old version
    hunk_ln = 0  # the line of the current file's last hunk header, 0 before the first one
    step = 0  # the HEADER group of the current file's last header line
    following = None  # what this line must match, after a header line that never comes last
    skip = False  # these lines are not part of a diff, or are already in unread
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    for number, raw in enumerate(lines, 1):
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        mark = raw[:1]
        if old_left > 0 or new_left > 0:
            if mark == b"\\":
                continue
            old, new = mark in (b"-", b" ", b""), mark in (b"+", b" ", b"")  # the sides that this line is on
            if (old or new) and old_left >= old and new_left >= new:
                if not old:
                    cur["added"].append((new_ln, text_of(raw[1:])))
                elif not new:
                    cur["removed"].append(text_of(raw[1:]))
                old_left -= old
                new_left -= new
                old_ln += old
                new_ln += new
                new_side += [lines[number - 1][1:]] if new else []
                continue
            unread.append(BAD_HUNK.format(hunk_ln))
            old_left = new_left = 0
            skip = True

        m = HUNK.match(raw)
        if following and not following.match(raw):
            unread.append(NO_HUNK.format(number - 1))
            skip = True
        following = None
        content = mark in (b"+", b"-", b" ")
        if NEW_TEXT.match(raw):
            cur, skip = None, True
        elif raw.startswith(b"diff --git "):
            cur = {"path": header_path(raw[11:]), "line": number, "added": [], "removed": [], "deleted": False}
            files.append(cur)
            old_ln, new_ln, hunk_ln, step, skip = 0, 0, 0, 0, False
            following = next_header(raw)
        elif raw.startswith((b"diff --cc ", b"diff --combined ")):
            unread.append(f"the merge diff at line {number}")
            cur, skip = None, True
        elif cur and m:
            old_at, old_count, new_at, new_count = (0 if n == b"?" else int(n or 1) for n in m.groups())
            old_at, new_at = old_at + (not old_count), new_at + (not new_count)  # a side without lines names the line before
            # `git diff -W` can start a hunk with the last lines of the one before it, as context. Any other hunk only
            # goes forward. The old line numbers can differ from the new ones here when Git ignores blank lines.
            again = lines[number:number + max(new_ln - new_at, 0)]
            repeats = again and [line[1:] for line in again] == new_side[-len(again):] and not any(
                line[:1] in (b"+", b"-") for line in again)
            # When Git ignores blank lines, the old number alone can be too small: such a hunk starts inside the last one.
            inside = new_at >= new_ln and old_at > old_from
            if (old_at < old_ln or new_at < new_ln) and not (repeats or inside):
                unread.append(NO_FILE.format(number))  # this one is from another file
                cur, skip = None, True
            else:
                old_ln, old_left, new_ln, new_left = old_at, old_count, new_at, new_count
                old_from, hunk_ln, new_side, skip = old_at, number, [], False
        elif cur and hunk_ln and raw.startswith(b"--- ") and lines[number:number + 1] and lines[number].startswith(b"+++ "):
            cur, skip = None, False  # the next file, without its `diff --git` line
        elif skip or mark in (b"", b"\\"):
            continue
        elif MAIL_END.match(raw):
            skip = True
        elif (h := HEADER.match(raw)) and h.lastindex not in (4, 5) and (cur is None or hunk_ln or h.lastindex <= step):
            unread.append(NO_FILE.format(number))  # this line starts the header of another file
            cur, skip = None, True
        elif cur is None:
            if m:
                unread.append(NO_FILE.format(number))
                skip = True
        elif hunk_ln:
            if content or raw.startswith(b"@@"):
                unread.append(BAD_HUNK.format(hunk_ln) if content else NO_HUNK.format(number - 1))
            skip = True
        elif h:
            # An option such as -w can hide every change in a renamed file, which then ends at its index line.
            following = None if step == 5 else next_header(raw)
            step = h.lastindex
            if raw.startswith(b"deleted"):
                cur["deleted"] = True
            elif step == 5:
                cur["path"] = unquote(raw.split(b" to ", 1)[1])
        elif raw.startswith((b"--- ", b"+++ ")):
            following = next_header(raw)
        elif content or raw.startswith(b"@@"):
            unread.append(NO_HUNK.format(number - 1))
            skip = True
    if old_left > 0 or new_left > 0:
        unread.append(BAD_HUNK.format(hunk_ln))
    elif following:
        unread.append(NO_HUNK.format(len(lines)))
    for f in files:
        if f["path"] is None:
            unread.append(f"the file name at line {f['line']}")
            f["path"] = lines[f["line"] - 1]
        f["path"] = text_of(f["path"])
    return files, unread


def read_range(repo, base):
    """The parsed files of <base>...HEAD. Fails when the parser and Git's own list of changed files disagree."""
    diff_range = f"{base}...HEAD"
    files, unread = parse_diff(run_git(repo, "diff", *DIFF_OPTIONS, diff_range, hint=(
        "Check that the --base value names a commit that shares history with HEAD")))
    names = run_git(repo, "diff", *DIFF_OPTIONS, "--name-only", "-z", diff_range).split(b"\0")
    found = {f["path"] for f in files}
    lost = [name for name in map(text_of, names) if name and name not in found]
    if lost:
        raise ScanError(f"Git reports {len(lost)} changed files that the scan did not find in the diff: {', '.join(lost)}")
    if unread:
        raise ScanError(f"the scan could not read all of the diff: {'; '.join(unread)}")
    return files


def read_saved(data):
    """The parsed files of a saved diff, and the parts that the parser could not read."""
    if not data:
        return [], ["the --diff input, which is empty"]
    files, unread = parse_diff(data)
    if not files:
        raise ScanError("the --diff input holds no 'diff --git' line. Save the plain output of git diff or gh pr diff, without color")
    return files, unread


def area_of(path, patterns):
    """First matching --area pattern ('modules/*' or 'label=dir'), else the top-level folder."""
    parts = path.split("/")
    for raw in patterns:
        label, _, pat = raw.rpartition("=")
        pat = pat.strip("/")
        star = pat.endswith("/*")
        pp = (pat[:-2] if star else pat).split("/")
        if star and len(parts) > len(pp) + 1 and parts[:len(pp)] == pp:
            return f"{label}:{parts[len(pp)]}" if label else "/".join(pp + [parts[len(pp)]])
        if not star and parts[:len(pp)] == pp and len(parts) > len(pp):
            return label or "/".join(pp)
    return parts[0] if len(parts) > 1 else "(root)"
