"""The guard refuses an edit to a repo's shared checkout and allows everything else.

It allows anything it cannot parse, so a broken hook never blocks work: it keeps edits in
a work, it is not a security boundary. What it must get right is resolution, so a path
that only looks like it is inside a work (through `..` or a symlink) is judged by where
it lands.
"""

import io
import json
import subprocess

import pytest


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    repo = root / "products" / "x" / "code"
    for path in (root, repo):
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
    (repo / ".gitignore").write_text("scratch/\n")
    (root / "work" / "x" / "topic").mkdir(parents=True)
    return root, repo


def _guard(m, monkeypatch, capsys, root, event):
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(event if isinstance(event, str) else json.dumps(event))
    )
    manifest = {"org": "o", "repos": {"x": {"path": "products/x/code"}}}
    m.cmd_guard(m.Run(root=root, dry_run=False, manifest=manifest))
    out = capsys.readouterr().out
    return (
        json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out else "allow"
    )


def _edit(path, cwd=None):
    event = {"tool_name": "Edit", "tool_input": {"file_path": str(path)}}
    if cwd:
        event["cwd"] = str(cwd)
    return event


def test_an_edit_in_a_shared_checkout_is_denied(m, monkeypatch, capsys, workspace):
    root, repo = workspace
    assert _guard(m, monkeypatch, capsys, root, _edit(repo / "a.py")) == "deny"


def test_an_edit_in_hqs_own_checkout_is_denied(m, monkeypatch, capsys, workspace):
    root, _ = workspace
    assert _guard(m, monkeypatch, capsys, root, _edit(root / "AGENTS.md")) == "deny"


def test_an_edit_in_a_work_is_allowed(m, monkeypatch, capsys, workspace):
    root, _ = workspace
    assert (
        _guard(m, monkeypatch, capsys, root, _edit(root / "work/x/topic/a.py"))
        == "allow"
    )


def test_dot_dot_out_of_a_work_is_judged_where_it_lands(
    m, monkeypatch, capsys, workspace
):
    root, repo = workspace
    sneaky = root / "work" / "x" / "topic" / ".." / ".." / ".." / "products/x/code/a.py"
    assert _guard(m, monkeypatch, capsys, root, _edit(sneaky)) == "deny"


def test_a_symlink_from_a_work_into_a_shared_checkout_is_denied(
    m, monkeypatch, capsys, workspace
):
    root, repo = workspace
    link = root / "work" / "x" / "topic" / "link"
    link.symlink_to(repo, target_is_directory=True)
    assert _guard(m, monkeypatch, capsys, root, _edit(link / "a.py")) == "deny"


def test_a_relative_path_resolves_against_the_events_cwd(
    m, monkeypatch, capsys, workspace
):
    root, repo = workspace
    assert _guard(m, monkeypatch, capsys, root, _edit("a.py", cwd=repo)) == "deny"
    assert (
        _guard(m, monkeypatch, capsys, root, _edit("a.py", cwd=root / "work/x/topic"))
        == "allow"
    )


def test_an_ignored_file_is_allowed(m, monkeypatch, capsys, workspace):
    root, repo = workspace
    assert (
        _guard(m, monkeypatch, capsys, root, _edit(repo / "scratch/notes.md"))
        == "allow"
    )


def test_a_path_outside_the_workspace_is_allowed(
    m, monkeypatch, capsys, workspace, tmp_path
):
    root, _ = workspace
    assert (
        _guard(m, monkeypatch, capsys, root, _edit(tmp_path / "elsewhere.txt"))
        == "allow"
    )


def test_a_tool_it_does_not_guard_is_allowed(m, monkeypatch, capsys, workspace):
    root, repo = workspace
    event = {"tool_name": "Read", "tool_input": {"file_path": str(repo / "a.py")}}
    assert _guard(m, monkeypatch, capsys, root, event) == "allow"


@pytest.mark.parametrize(
    "event", ["not json", "[]", json.dumps({"tool_name": "Edit", "tool_input": None})]
)
def test_an_event_it_cannot_parse_is_allowed(m, monkeypatch, capsys, workspace, event):
    root, _ = workspace
    assert _guard(m, monkeypatch, capsys, root, event) == "allow"


def test_the_override_allows_a_shared_edit(m, monkeypatch, capsys, workspace):
    root, repo = workspace
    monkeypatch.setenv("HQ_ALLOW_SHARED_EDITS", "1")
    assert _guard(m, monkeypatch, capsys, root, _edit(repo / "a.py")) == "allow"
