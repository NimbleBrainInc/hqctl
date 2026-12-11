# hq-cli

The CLI behind each workspace's `./hq`. The README says what it does and how a workspace
pins it; this file is how to change it.

- **One module, one contract.** `src/hq_cli/cli.py` is the whole CLI. Its public contract is
  the `workspace.yaml` schema and the commands with their output, which hooks parse
  (`guard` answers in Claude Code's `PreToolUse` format, `update --quick --hook` in its
  `SessionStart` format). A change that breaks either is a new minor version below 1.0 and
  a new major after.
- **Nothing organization-specific.** Every org, repo, profile and URL comes from the
  workspace's manifest. This repo is public: no organization's names, hosts, repo paths, or
  people in code, tests, or commit messages. Tests use `o`, `acme`, `example.invalid`.
- **The guard fails open.** It allows any event it cannot parse, so a broken hook never
  blocks work. It keeps edits in a work; it is not a security boundary. A path is judged by
  where it resolves, so `..` and symlinks out of a work are denied; `tests/test_guard.py`
  holds those cases.
- **Downloads are verified.** Every tool the CLI installs is checked against the sha256 in
  the workspace's `tools.lock` before it is unpacked. Keep it that way for anything new.
- **Runtime dependencies are exact.** Bump them deliberately, in their own PR.
- **Tests stub the module's globals** with `monkeypatch` (`sh`, `graphql`, `shutil`), so no
  test touches the network or GitHub.

Check before a PR: `uv run ruff check && uv run ruff format --check && uv run ty check && uv run pytest`.

Release: bump `__version__` in `src/hq_cli/__init__.py` and `version` in `pyproject.toml`,
merge, then push the tag `v<version>`. The release workflow refuses a tag that does not
match the package version.
