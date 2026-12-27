# hqctl

The command behind `./hq`: it assembles an organization's repos into one workspace and
moves every change through a reviewed pull request, for people and coding agents alike.

An organization keeps a workspace repo named `hq` (`<org>/hq`). It holds a manifest
(`workspace.yaml`), the guides its agents read, and a small `./hq` entry point. That entry
point downloads a pinned release of this CLI, checks its checksum, and runs it. Everything
the CLI does is driven by the manifest, so the same release serves any organization.

## What it does

- **Profiles.** `workspace.yaml` names profiles (`engineering`, `design`, ...), each a set
  of repos, skills, tools, MCP servers, and plugins. `./hq install` installs the profiles
  named after the person's GitHub teams; GitHub decides which repos they may clone, and the
  rest are reported, not failed.
- **Works.** `./hq start <repo> "<topic>"` opens a git worktree at `work/<repo>/<topic>` on
  its own branch. `./hq save` pushes it, `./hq submit` opens or updates its pull request,
  and `./hq update` removes it once what merged matches what was reviewed.
- **A guard for agents.** `./hq guard` is a `PreToolUse` hook: it refuses an edit to a
  repo's shared checkout, so an agent's change always happens in a work.
- **A session hook.** `./hq update --quick --hook` pulls the repos, refreshes skills whose
  source moved, cleans up merged work, and reports open work and reviews waiting.
- **Commit checks.** For a profile that lists `prek` in its tools, `install` and `update` turn
  on [prek](https://prek.j178.dev) in each of its repos that has a prek or pre-commit config,
  once per clone. `git config hq.commitChecks off` keeps it off for one repo, or everywhere
  with `--global`, and the next update removes it. A repo with another hook,
  or a prek hook you registered for every repo or disabled, is left alone. A hook can be
  skipped, so CI is what enforces a check.
- **A map.** `WORKSPACE.md` lists the repos present on the machine, grouped by product and
  client, each with its guide.

Every step reports `ok`, `changed`, `skipped`, `action_needed`, or `failed`. The exit code is
0 when done, 2 when a person must act, and 1 on failure.

## How a workspace runs it

The workspace's `tools.lock` pins this CLI the way it pins every other download, by
version, sha256, and URL:

```
hqctl  0.2.0  any  any  <sha256 of the wheel>  https://github.com/NimbleBrainInc/hqctl/releases/download/v0.2.0/hqctl-0.2.0-py3-none-any.whl
```

The entry point downloads that wheel once into `~/.local/share/hq/engines/<sha256>/`,
refuses it if the checksum differs, and runs it with `uv tool run`. No git is needed to
start, and a cached engine runs offline. Upgrading is a pull request that changes that
line, so every workspace chooses when it moves.

To run an unreleased checkout instead, set `HQ_ENGINE` to its path:

```sh
HQ_ENGINE=~/src/hqctl ./hq status
```

The entry point says so on stderr every time, so an override is never silent.

## Versioning

Two things are this CLI's public contract: the `workspace.yaml` schema, and the commands
with their output, which hooks parse (`guard`, `update --quick --hook`). A release that
breaks either is a new major version (while below 1.0, a new minor).

## Developing

```sh
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
uv run ty check
```

A release is a tag: pushing `v<version>` builds the wheel, attaches it and its sha256 to a
GitHub release, and the workspaces pin that sha256.

## License

Apache-2.0
