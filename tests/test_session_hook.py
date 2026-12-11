"""The session hook answers in Claude Code's format."""

import io
import json
import sys
from contextlib import redirect_stdout

import pytest


def _hook(m, monkeypatch, update):
    monkeypatch.setattr(m, "cmd_update", update)
    out = io.StringIO()
    with redirect_stdout(out):
        assert m.session_hook(m.Run(root=None, dry_run=False, manifest={}), True) == 0
    return json.loads(out.getvalue())


def _stub(status, *needs):
    def update(run, quick):
        run.record("pull", status, "offline")
        run.action_needed.extend(needs)

    return update


def test_a_clean_run_adds_context_and_no_message(m, monkeypatch):
    clean = _hook(m, monkeypatch, _stub("ok"))
    assert "systemMessage" not in clean
    assert "pull" in clean["hookSpecificOutput"]["additionalContext"]


def test_a_person_must_act_raises_a_message(m, monkeypatch):
    assert "sign in" in _hook(m, monkeypatch, _stub("ok", "sign in"))["systemMessage"]


def test_a_failed_step_raises_a_message(m, monkeypatch):
    assert (
        "failed: pull: offline"
        in _hook(m, monkeypatch, _stub("failed"))["systemMessage"]
    )


def test_an_exception_propagates_and_stderr_is_restored(m, monkeypatch):
    def boom(run, quick):
        raise RuntimeError("boom")

    stderr = sys.stderr
    with pytest.raises(RuntimeError):
        _hook(m, monkeypatch, boom)
    assert sys.stderr is stderr
