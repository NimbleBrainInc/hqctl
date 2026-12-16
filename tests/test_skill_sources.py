"""Full reconciliation can make progress when a skill source is unavailable."""

import json
import types
from subprocess import CompletedProcess

import pytest


def run_skills(m, monkeypatch, wanted, installed, *, denied=("o/one",), dry=False):
    manifest = {"org": "o", "skill_sources": ["o/one", "o/two"]}
    run = m.Run(root=None, dry_run=dry, manifest=manifest, agents=["claude"])
    state = {"skills": [{"name": n, "source": s} for n, s in installed.items()]}
    calls = []

    def listing(src):
        assert src.lower() not in denied
        return ["a", "b"] if src == "o/two" else ["c"]

    def skills_cli(*args):
        if "ls" in args:
            rows = [dict(row, agents=["Claude Code"]) for row in state["skills"]]
            return CompletedProcess(args, 0, json.dumps(rows), "")
        calls.append(args)
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(m, "shutil", types.SimpleNamespace(which=lambda _: "/bin/npx"))
    monkeypatch.setattr(m, "skills_cli", skills_cli)
    monkeypatch.setattr(m, "has_access", lambda src: src.lower() not in denied)
    monkeypatch.setattr(m, "source_skills", listing)
    monkeypatch.setattr(m, "source_has", lambda src, name: name in listing(src))
    monkeypatch.setattr(m, "occupied", lambda _: False)
    m.skills(run, wanted, state)
    m.update_skills(run, state)
    return run, calls, {s["name"]: s["source"] for s in state["skills"]}


@pytest.mark.parametrize("denied", [(), ("o/one",)])
def test_readable_source_installs_and_updates(m, monkeypatch, denied):
    run, calls, saved = run_skills(
        m, monkeypatch, ["a", "b"], {"b": "o/two"}, denied=denied
    )
    assert [c[0] for c in calls] == ["add", "update"]
    assert calls[0][1] == "o/two" and calls[0][-1] == "a"
    assert calls[1][-2:] == ("a", "b")
    assert saved == {"a": "o/two", "b": "o/two"}
    assert bool(run.action_needed) == bool(denied)


def test_unknown_names_do_not_prune_blocked_skills_or_stop_updates(m, monkeypatch):
    run, calls, saved = run_skills(
        m, monkeypatch, ["a", "b", "c", "typo"], {"b": "o/two", "c": "O/One"}
    )
    assert [c[0] for c in calls] == ["add", "update"]
    assert calls[-1] == ("update", "-g", "-y", "a", "b")
    assert saved == {"a": "o/two", "b": "o/two", "c": "O/One"}
    assert "o/one" in " ".join(run.action_needed)
    assert "Ask an admin" in " ".join(run.action_needed)
    assert "typo" in " ".join(s.detail for s in run.steps)


def test_wildcard_cannot_replace_a_blocked_copy_or_override_a_pin(m, monkeypatch):
    old = {"a": "o/one", "b": "o/two"}
    run, calls, saved = run_skills(
        m, monkeypatch, ["*", "o/extra@b"], old, denied=("o/one", "o/extra")
    )
    assert not calls and saved == old
    assert "o/extra" in " ".join(run.action_needed)


def test_empty_selection_still_removes_managed_skills(m, monkeypatch):
    _, calls, saved = run_skills(m, monkeypatch, [], {"c": "o/one"})
    assert [c[0] for c in calls] == ["remove"]
    assert saved == {}


def test_partial_preview_leaves_state_untouched(m, monkeypatch):
    old = {"c": "o/one"}
    run, calls, saved = run_skills(m, monkeypatch, ["*"], old, dry=True)
    assert saved == old and not calls
    assert any("would install 2" in s.detail for s in run.steps)
