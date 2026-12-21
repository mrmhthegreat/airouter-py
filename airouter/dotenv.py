"""Loading a ``.env`` file when the ``airouter`` command starts.

``airouter serve`` then works the same as exporting every line first. Rules:

* A variable that is already set in the real environment is never replaced.
* A few names that change how programs are found or run (PATH, LD_*, PYTHON*, ...) are ignored, so a stray
  .env in some directory cannot redirect where airouter looks for pdftotext or tesseract.
* No ``${VAR}`` expansion and no multi-line values; that is all most .env files use.

``AIROUTER_ENV_FILE=path`` loads that file instead (it must exist); ``AIROUTER_ENV_FILE=off`` loads nothing. Only
the command does this, never ``import airouter``, so programs that embed it keep their environment as it is.
"""
from __future__ import annotations

import os
import re
import stat
import sys
from dataclasses import dataclass, field
from typing import Optional

MAX_ENV_FILE_BYTES = 1 << 20
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DENIED = {"PATH", "HOME", "SHELL", "IFS", "BASH_ENV", "ENV"}
_DENIED_PREFIXES = ("LD_", "DYLD_", "PYTHON")


@dataclass
class EnvLoad:
    set: list[str] = field(default_factory=list)     # variables this file set
    kept: list[str] = field(default_factory=list)    # already in the environment, so left alone
    denied: list[str] = field(default_factory=list)  # names that are not allowed in a .env file
    skipped: int = 0                                 # lines that were not NAME=value
    loose: bool = False                              # other users can read the file


def env_file_choice(v: str) -> tuple[str, bool]:
    """Which file to load ("" = none), and whether the user named it (a missing file is then an error)."""
    v = v.strip()
    if not v:
        return ".env", False
    if v.lower() in ("off", "none", "false", "0", "no"):
        return "", False
    return v, True


def denied(name: str) -> bool:
    return name in _DENIED or name.startswith(_DENIED_PREFIXES)


def parse_env_line(line: str) -> Optional[tuple[str, str]]:
    """Read one NAME=value line (an optional leading ``export `` is allowed). None for blank lines, comments and
    anything that is not NAME=value."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    k, eq, v = line.removeprefix("export ").partition("=")
    k, v = k.strip(), v.strip()
    if not eq or not _KEY_RE.fullmatch(k):
        return None
    if v.startswith('"'):  # "text with \n \t \" \\ escapes"; anything after the closing quote is a comment
        m = re.match(r'"((?:[^"\\]|\\.)*)', v)
        body = m.group(1) if m else v[1:]
        return k, re.sub(r"\\(.)", lambda e: {"n": "\n", "t": "\t"}.get(e.group(1), e.group(1)), body)
    if v.startswith("'"):  # literal text
        return k, v[1:].split("'", 1)[0]
    return k, v.split(" #", 1)[0].strip()  # an unquoted value ends at " #"


def load_env_file(path: str) -> EnvLoad:
    """Set the variables of a file that are not already set. Raises OSError or ValueError when it cannot be read."""
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        raw = f.read(MAX_ENV_FILE_BYTES + 1)
    if len(raw) > MAX_ENV_FILE_BYTES:
        raise ValueError(f"file is larger than {MAX_ENV_FILE_BYTES} bytes")
    res = EnvLoad(loose=os.name != "nt" and bool(stat.S_IMODE(st.st_mode) & 0o077))
    for line in raw.decode("utf-8-sig", "replace").splitlines():
        kv = parse_env_line(line)
        if kv is None:
            if line.strip() and not line.strip().startswith("#"):
                res.skipped += 1
        elif denied(kv[0]):
            res.denied.append(kv[0])
        elif kv[0] in os.environ:
            res.kept.append(kv[0])
        elif "\0" in kv[1]:
            res.skipped += 1
        else:
            os.environ[kv[0]] = kv[1]
            res.set.append(kv[0])
    return res


def startup_env(args: list[str]) -> None:
    """Load the .env file before any command runs. Only ``serve`` reports what it did (names only, never values), so
    the output of other commands stays clean."""
    path, explicit = env_file_choice(os.environ.get("AIROUTER_ENV_FILE", ""))
    if not path:
        return
    say = lambda s: print(s, file=sys.stderr)  # noqa: E731
    try:
        res = load_env_file(path)
    except (OSError, ValueError) as e:
        if isinstance(e, FileNotFoundError) and not explicit:
            return  # no .env here: nothing to do
        say(f"airouter: cannot read {path}: {getattr(e, 'strerror', None) or e}")
        if explicit:
            raise SystemExit(1) from None
        return
    if not args or args[0] != "serve":
        return
    say(f"note: loaded {len(res.set)} variable(s) from {path} (variables already set in the environment are kept)")
    if res.denied:
        say(f"note: {path}: ignored {', '.join(res.denied)} (not allowed in an env file)")
    if res.skipped:
        say(f"note: {path}: {res.skipped} line(s) are not NAME=value and were skipped")
    if res.loose:
        say(f"note: {path} can be read by other users; it holds secrets, so run: chmod 600 {path}")
