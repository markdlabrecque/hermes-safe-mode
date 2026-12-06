# hermes-safe-mode

A [Hermes](https://hermes-agent.nousresearch.com) plugin that stops an agent from wiping out the wrong
directory. It inspects every terminal command before it runs, works out what a recursive delete
(`rm -r`, `find ... -delete`) would actually remove, and either **asks you** (Hermes' normal
approval card) or **refuses outright**.

By default:

| Target | Action |
|---|---|
| your home directory, `~/*`, or a parent of home | block |
| any folder exactly one level below home (`~/Documents`, `~/.ssh`, `~/anything-new`) | ask |
| `~/Documents/*` (wiping a protected folder's contents) | ask |
| a variable or `$(...)` it cannot evaluate (`rm -rf $DIR`) | block |
| `xargs rm -r` with targets from another command | ask |
| anything deeper (`~/Documents/test`, `~/.cache/foo`), or outside home | allow |

Targets are *resolved*, not pattern-matched: `~`, `$HOME`, `${HOME}`, `..`, symlinks, `cd` earlier in
the same command, `sudo`/`env`/`nice`/`timeout` prefixes, `bash -c "..."`, `eval` and
`bash <<EOF` scripts. `~/Documents/test/../../Music` is caught; `echo "rm -rf ~"` is not a delete.
There is no list of folders to keep in sync and no limit on name length.

## Install

```
hermes plugins install markdlabrecque/hermes-safe-mode
hermes plugins enable hermes-safe-mode
```

Restart the gateway (or start a new CLI session) so the hook loads.

## Dry-run it

Nothing is executed:

```
hermes safe-mode check "<command>" ["<command>" ...]
hermes safe-mode status
```

`check` prints ALLOW, APPROVE or BLOCK for each command and the reason, and exits non-zero if any
command would be stopped. Add `--cwd DIR` to pretend the command runs from that directory.

## Configure

Optional `~/.hermes/safe-mode.json` (re-read on change, no restart needed). Each action is
`allow`, `approve` or `block`.

```json
{
  "one_deep": "approve",
  "home_dir": "block",
  "contents_wipe": "approve",
  "unresolved": "block",
  "unknown_targets": "approve",
  "protect": { "~/Projects/personal": "approve", "~/Projects/work": "block" },
  "enabled": true
}
```

`protect` takes any path (any depth) and a per-path action; a plain list means `approve` for each.

## How approvals work

`approve` hands the command to Hermes' human-approval gate (once / session / always / deny, with the
usual timeout that fails closed). Each approval is keyed to the exact command, so choosing "always"
never allows a *different* delete. If no human can answer (cron, unattended API sessions) the command
is refused. `block` returns a message telling the agent not to retry or rephrase.

## Limits

This is a seatbelt against accidents, not a sandbox against a determined agent.

- Only the `terminal` tool is inspected, not code run through `execute_code` or a script it wrote
  earlier.
- Not covered: `rsync --delete`, `git clean`, `shutil.rmtree`, `dd`, `mv` to nowhere.
- A relative path (`rm -rf Documents`) is only checked when the cwd is known: after a `cd` in the same
  command, or when the tool call carries a `workdir`.
- Variables are never expanded, only blocked (or approved) as unresolved.
- If Hermes runs with `approvals.mode: off` or yolo, check whether `approve` directives still prompt on
  your version. `block` always holds.
- Pair it with `approvals.deny` globs in `config.yaml` if you want a second, independent layer.

## Develop

```
python3 -m unittest discover -s tests
```

`guard.py` is plain standard-library Python with no Hermes imports.

MIT licensed.
