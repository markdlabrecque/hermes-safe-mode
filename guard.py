"""hermes-safe-mode decision logic. Pure standard library; imports nothing from Hermes.

Given a shell command string, find recursive deletes (``rm -r``, ``find ... -delete``) and decide,
per target path, whether to allow, ask a human (``approve``) or refuse (``block``). Paths are resolved
properly (``~``, ``$HOME``, ``..``, symlinks, ``cd`` earlier in the same command) instead of being
pattern-matched, so "exactly one level below home" is exact, with no name-length cap and no list of
folders to keep in sync.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

ALLOW, APPROVE, BLOCK = "allow", "approve", "block"
_RANK = {ALLOW: 0, APPROVE: 1, BLOCK: 2}
_ACTIONS = set(_RANK)
MAX_DEPTH = 4  # nesting of bash -c / eval / heredoc scripts we are willing to follow

SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
# wrappers that run another command: name -> options that take a separate value
WRAPPERS = {
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-T", "-U", "-D", "-R"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S"},
    "nice": {"-n"},
    "ionice": {"-c", "-n", "-p"},
    "stdbuf": {"-i", "-o", "-e"},
    "timeout": {"-s", "-k"},
    "xargs": {"-I", "-i", "-n", "-L", "-P", "-s", "-E", "-d", "-a"},
    "nohup": set(), "time": set(), "command": set(), "exec": set(), "setsid": set(), "builtin": set(),
}


@dataclass
class Policy:
    """What to do for each class of target. Values: allow | approve | block."""
    enabled: bool = True
    home_dir: str = BLOCK         # the home directory itself, its contents (~/*), or a parent of it
    one_deep: str = APPROVE       # any folder exactly one level below home (dot-folders included)
    contents_wipe: str = APPROVE  # rm -r <one-deep or protected folder>/*
    unresolved: str = BLOCK       # target contains a variable / $(...) / backticks we cannot evaluate
    unknown_targets: str = APPROVE  # recursive rm whose targets come from elsewhere (xargs, stdin)
    protect: dict = field(default_factory=dict)  # extra paths (any depth) -> action

    def describe(self) -> dict:
        return {"enabled": self.enabled, "home_dir": self.home_dir, "one_deep": self.one_deep,
                "contents_wipe": self.contents_wipe, "unresolved": self.unresolved,
                "unknown_targets": self.unknown_targets, "protect": dict(self.protect)}


def load_policy(hermes_home: str | os.PathLike | None = None) -> Policy:
    """Read ``$HERMES_HOME/safe-mode.json`` (optional). Unknown keys and bad values are ignored."""
    home = Path(hermes_home or os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    p = Policy()
    try:
        data = json.loads((home / "safe-mode.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return p
    if not isinstance(data, dict):
        return p
    if isinstance(data.get("enabled"), bool):
        p.enabled = data["enabled"]
    for key in ("home_dir", "one_deep", "contents_wipe", "unresolved", "unknown_targets"):
        if data.get(key) in _ACTIONS:
            setattr(p, key, data[key])
    prot = data.get("protect")
    if isinstance(prot, list):
        prot = {str(x): APPROVE for x in prot}
    if isinstance(prot, dict):
        p.protect = {str(k): v for k, v in prot.items() if v in _ACTIONS}
    return p


@dataclass
class Finding:
    action: str
    target: str
    reason: str


# ---------------------------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------------------------
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_SHELL_PREFIX = re.compile(r"(?:^|[;&|(]\s*)(?:sudo\s+)?(?:\S*/)?(?:%s)\b[^;&|]*$" % "|".join(SHELLS))


def _strip_heredocs(cmd: str) -> tuple[str, list[str]]:
    """Remove heredoc bodies (they are data, not commands) but keep the ones fed to a shell."""
    lines, out, scripts, i = cmd.split("\n"), [], [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        m = _HEREDOC.search(line)
        if m and "<<<" not in line:
            word, body = m.group(2), []
            while i < len(lines) and lines[i].strip() != word:
                body.append(lines[i])
                i += 1
            i += 1  # the terminator
            if _SHELL_PREFIX.search(line[: m.start()]):
                scripts.append("\n".join(body))
    return "\n".join(out), scripts


def _newlines_to_semicolons(cmd: str) -> str:
    """An unquoted newline separates commands; shlex would treat it as plain whitespace."""
    out, quote, esc = [], "", False
    for ch in cmd.replace("\\\n", " "):
        if esc:
            esc = False
        elif ch == "\\" and quote != "'":
            esc = True
        elif quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "\n":
            ch = ";"
        out.append(ch)
    return "".join(out)


def _simple_commands(cmd: str) -> list[list[str]]:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    toks = list(lex)  # ValueError on unbalanced quotes: caller falls back
    cmds, cur, i = [], [], 0
    while i < len(toks):
        t = toks[i]
        if t and set(t) <= set("();&|<>"):
            if "<" in t or ">" in t:          # redirection: drop it, its target, and a leading fd number
                if cur and cur[-1].isdigit():
                    cur.pop()
                i += 1
            else:                              # ; & && | || ( ) ;;  -> end of a simple command
                if cur:
                    cmds.append(cur)
                cur = []
        else:
            cur.append(t)
        i += 1
    if cur:
        cmds.append(cur)
    return cmds


def _unwrap(argv: list[str]) -> tuple[list[str], bool]:
    """Strip sudo/env/nice/... and VAR=val prefixes. Returns (argv, came_through_xargs)."""
    via_xargs = False
    for _ in range(12):
        while argv and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0]):
            argv = argv[1:]
        if not argv:
            break
        head = os.path.basename(argv[0])
        if head not in WRAPPERS:
            break
        via_xargs = via_xargs or head == "xargs"
        takes_value, rest, i = WRAPPERS[head], argv[1:], 0
        while i < len(rest) and rest[i].startswith("-") and rest[i] != "-":
            if rest[i] == "--":
                i += 1
                break
            i += 2 if rest[i] in takes_value else 1
        rest = rest[i:]
        if head == "timeout" and rest:   # timeout DURATION cmd
            rest = rest[1:]
        argv = rest
    return argv, via_xargs


def _rm_operands(argv: list[str]) -> tuple[bool, list[str]]:
    recursive, ops, opts_done = False, [], False
    for t in argv[1:]:
        if not opts_done and t == "--":
            opts_done = True
        elif not opts_done and t.startswith("--"):
            recursive = recursive or t == "--recursive"
        elif not opts_done and t.startswith("-") and len(t) > 1:
            recursive = recursive or any(c in "rR" for c in t[1:])
        else:
            ops.append(t)
    return recursive, ops


def _find_roots(argv: list[str]) -> tuple[bool, list[str]]:
    """(deletes?, starting paths) for a find command."""
    roots = []
    for t in argv[1:]:
        if t.startswith("-") or t in ("(", ")", "!", ","):
            break
        roots.append(t)
    deletes = "-delete" in argv
    for j, t in enumerate(argv):
        if t in ("-exec", "-execdir", "-ok", "-okdir") and j + 1 < len(argv):
            inner, _ = _unwrap(argv[j + 1:])
            if inner and os.path.basename(inner[0]) == "rm" and _rm_operands(inner)[0]:
                deletes = True
    return deletes, roots or ["."]


# ---------------------------------------------------------------------------------------------
# path resolution
# ---------------------------------------------------------------------------------------------
_HOME_VAR = re.compile(r"\$\{HOME\}|\$HOME(?![A-Za-z0-9_])")
_GLOB = re.compile(r"[*?\[]")


def _within_or_equal(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _classify_path(path: str, home: str, pol: Policy, protect: dict[str, str]) -> tuple[str, str]:
    """Action + reason for an absolute, normalised, glob-free path."""
    best = (ALLOW, "")

    def bump(action: str, reason: str) -> None:
        nonlocal best
        if _RANK[action] > _RANK[best[0]]:
            best = (action, reason)

    cands = {path}
    try:
        if os.path.lexists(path):
            cands.add(os.path.realpath(path))
    except OSError:
        pass
    for c in cands:
        if c == home:
            bump(pol.home_dir, "your home directory")
        elif home.startswith(c.rstrip("/") + "/") or c == "/":
            bump(pol.home_dir, "a parent of your home directory")
        elif _within_or_equal(c, home):
            rel = os.path.relpath(c, home)
            if "/" not in rel:
                bump(pol.one_deep, f"~/{rel}, a top-level folder in your home directory")
        if c in protect:
            bump(protect[c], f"{c}, a protected folder")
    return best


def _expand(op: str, home: str, cwd: str | None) -> tuple[str | None, bool]:
    """-> (absolute path or None, unresolved). `unresolved` means variables we cannot evaluate."""
    s = op
    if s == "~" or s.startswith("~/"):
        s = home + s[1:]
    elif s.startswith("~"):
        return None, True                      # ~otheruser
    s = _HOME_VAR.sub(home, s)
    if "$" in s or "`" in s:
        prefix = re.split(r"[$`]", s, maxsplit=1)[0]
        base = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
        # a variable below an absolute path that is outside home (e.g. /tmp/build-$ID) is none of our business
        if prefix.startswith("/") and base and not _within_or_equal(base, home) and not home.startswith(base + "/"):
            return None, False
        return None, True
    if not s.startswith("/"):
        if cwd is None:
            return None, False                 # relative path and we do not know where we are
        s = cwd.rstrip("/") + "/" + s
    return s, False


def _classify_operand(op: str, home: str, cwd: str | None, pol: Policy, protect: dict[str, str]) -> tuple[str, str]:
    s, unresolved = _expand(op, home, cwd)
    if unresolved:
        return pol.unresolved, "its target contains a variable or command substitution that cannot be checked"
    if s is None:
        return ALLOW, ""
    if _GLOB.search(s):
        comps = s.split("/")
        gi = next(i for i, c in enumerate(comps) if _GLOB.search(c))
        prefix = os.path.normpath("/".join(comps[:gi]) or "/")
        if gi == len(comps) - 1:               # wildcard in the last component: wipes the folder's contents
            act, why = _classify_path(prefix, home, pol, protect)
            if act == ALLOW:
                return ALLOW, ""
            if prefix == home or why.startswith("a parent"):
                return pol.home_dir, f"the contents of {why}"
            return pol.contents_wipe, f"everything inside {why}"
        if prefix == home:                     # ~/*/x : the wildcard can match any top-level folder
            return pol.one_deep, "a wildcard that can match any top-level folder in your home directory"
        act, why = _classify_path(prefix, home, pol, protect)
        return (pol.home_dir, f"a wildcard below {why}") if why.startswith("a parent") else (ALLOW, "")
    return _classify_path(os.path.normpath(s), home, pol, protect)


# ---------------------------------------------------------------------------------------------
# analysis
# ---------------------------------------------------------------------------------------------
def _normalise_protect(pol: Policy, home: str) -> dict[str, str]:
    out = {}
    for k, v in pol.protect.items():
        s, _ = _expand(k, home, None)
        if s:
            out[os.path.normpath(s)] = v
    return out


def analyze(command: str, pol: Policy, home: str | None = None, workdir: str | None = None,
            _depth: int = 0) -> list[Finding]:
    """Findings for every risky recursive delete in `command` (empty list = nothing to flag)."""
    home = os.path.normpath(home or str(Path.home()))
    protect = _normalise_protect(pol, home)
    findings: list[Finding] = []
    body, scripts = _strip_heredocs(command)
    cwd = os.path.normpath(workdir) if workdir else None

    def recurse(script: str) -> None:
        if _depth < MAX_DEPTH:
            findings.extend(analyze(script, pol, home, cwd, _depth + 1))

    for s in scripts:
        recurse(s)
    try:
        cmds = _simple_commands(_newlines_to_semicolons(body))
    except ValueError:
        if re.search(r"(^|[\s;&|(`])rm\s+([^;&|\n]*\s)?-[A-Za-z]*[rR]", body):
            findings.append(Finding(APPROVE, command, "the command could not be parsed and looks like a recursive delete"))
        return findings

    for argv in cmds:
        argv, via_xargs = _unwrap(argv)
        if not argv:
            continue
        head = os.path.basename(argv[0])
        if head in ("cd", "pushd"):
            tgt = argv[1] if len(argv) > 1 and argv[1] != "-" else (home if len(argv) == 1 else None)
            path, unres = _expand(tgt, home, cwd) if tgt else (None, True)
            cwd = os.path.normpath(path) if path and not unres and not _GLOB.search(path) else None
            continue
        if head in SHELLS:
            for j, t in enumerate(argv[1:], 1):
                if t.startswith("-") and not t.startswith("--") and "c" in t[1:] and j + 1 < len(argv):
                    recurse(argv[j + 1])
                    break
            continue
        if head == "eval":
            recurse(" ".join(argv[1:]))
            continue
        if head == "rm":
            recursive, ops = _rm_operands(argv)
            if not recursive:
                continue
        elif head == "find":
            recursive, ops = _find_roots(argv)
            if not recursive:
                continue
        else:
            continue
        if not ops:
            if via_xargs:
                findings.append(Finding(pol.unknown_targets, "(from xargs)", "a recursive delete whose targets come from another command"))
            continue
        for op in ops:
            action, why = _classify_operand(op, home, cwd, pol, protect)
            if action != ALLOW:
                findings.append(Finding(action, op, why))
    return findings


@dataclass
class Decision:
    action: str
    message: str = ""
    rule_key: str = ""
    findings: list = field(default_factory=list)


def evaluate(command: str, pol: Policy, home: str | None = None, workdir: str | None = None) -> Decision:
    """Strongest finding wins: block > approve > allow."""
    if not pol.enabled or not command or not command.strip():
        return Decision(ALLOW)
    found = analyze(command, pol, home, workdir)
    if not found:
        return Decision(ALLOW)
    top = max(found, key=lambda f: _RANK[f.action]).action
    shown = [f for f in found if f.action == top]
    detail = "; ".join(f"{f.target} ({f.reason})" for f in shown[:4]) + (" ..." if len(shown) > 4 else "")
    if top == BLOCK:
        msg = (f"Safe mode blocked this command: recursive delete of {detail}. "
               "Do not retry it or rephrase it; tell the user and let them decide.")
        return Decision(BLOCK, msg, "", found)
    key = "safe-mode:" + hashlib.sha1(command.encode("utf-8")).hexdigest()[:12]  # 'always' only ever matches this exact command
    msg = f"Safe mode: this command recursively deletes {detail}. Approve only if you meant to."
    return Decision(APPROVE, msg, key, found)
