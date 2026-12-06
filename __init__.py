"""hermes-safe-mode: Hermes plugin entry point.

Registers a ``pre_tool_call`` hook that inspects terminal commands for risky recursive deletes and
either blocks them or sends them to Hermes' normal human-approval gate (``approve``). Also adds
``hermes safe-mode <check|status>`` for dry runs. The decision logic lives in ``guard.py`` (stdlib only).
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)

_policy_cache: dict = {"mtime": None, "policy": None}


def _guard():
    from . import guard  # Hermes loads plugins as packages
    return guard


def _policy():
    guard = _guard()
    home = os.environ.get("HERMES_HOME") or os.path.join(os.path.expanduser("~"), ".hermes")
    path = os.path.join(home, "safe-mode.json")
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        mtime = None
    if _policy_cache["policy"] is None or _policy_cache["mtime"] != mtime:
        _policy_cache.update(mtime=mtime, policy=guard.load_policy(home))
    return _policy_cache["policy"]


def pre_tool_call(tool_name: str = "", args: dict | None = None, **_kwargs):
    """Hermes hook: return a block/approve directive for risky terminal commands, else None."""
    if tool_name != "terminal":
        return None
    args = args or {}
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    guard = _guard()
    try:
        decision = guard.evaluate(command, _policy(), workdir=args.get("workdir") or None)
    except Exception:  # noqa: BLE001 - a bug here must never silently disable the guard or wedge the agent
        log.exception("safe-mode: analysis failed")
        import re
        if re.search(r"(^|[\s;&|(`])rm\s+([^;&|\n]*\s)?-[A-Za-z]*[rR]", command):
            return {"action": "approve", "message": "Safe mode could not analyse this recursive delete; approve only if intended.",
                    "rule_key": "safe-mode:analysis-error"}
        return None
    if decision.action == guard.BLOCK:
        return {"action": "block", "message": decision.message}
    if decision.action == guard.APPROVE:
        return {"action": "approve", "message": decision.message, "rule_key": decision.rule_key}
    return None


# ---- CLI: hermes safe-mode ... -------------------------------------------------------------
def _setup_cli(parser) -> None:
    sub = parser.add_subparsers(dest="safe_cmd")
    chk = sub.add_parser("check", help="dry-run commands against the policy (nothing is executed)")
    chk.add_argument("commands", nargs="+", help="shell command(s) to analyse, one per argument")
    chk.add_argument("--cwd", default=None, help="pretend the command runs from this directory")
    sub.add_parser("status", help="show the effective policy")


def _handle_cli(args) -> int:
    guard = _guard()
    pol = _policy()
    cmd = getattr(args, "safe_cmd", None)
    if cmd == "status":
        import json
        print(json.dumps(pol.describe(), indent=2))
        print("home:", os.path.expanduser("~"))
        return 0
    if cmd == "check":
        worst = 0
        for c in args.commands:
            d = guard.evaluate(c, pol, workdir=args.cwd)
            print(f"{d.action.upper():8} {c}")
            for f in d.findings:
                print(f"           - {f.action}: {f.target}: {f.reason}")
            worst = max(worst, {guard.ALLOW: 0, guard.APPROVE: 1, guard.BLOCK: 2}[d.action])
        return 0 if worst == 0 else 1
    print("usage: hermes safe-mode {check,status}")
    return 2


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_cli_command(
        name="safe-mode", help="Dry-run the recursive-delete guard",
        description="hermes-safe-mode blocks or asks before risky recursive deletes (rm -r, find -delete).",
        setup_fn=_setup_cli, handler_fn=_handle_cli)
