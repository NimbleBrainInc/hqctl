"""A quick update refreshes skills only when their source moved."""

import subprocess
import types

import pytest

REPOS = {"src": {"path": "packages/src"}, "other": {"path": "other"}}
MANIFEST = {"org": "o", "repos": REPOS}
STATE = {
    "skills": [
        {"name": "a", "source": "O/src"},
        {"name": "b", "source": "o/src"},
        {"name": "w", "source": "o/hq"},
    ]
}


def _go(m, monkeypatch, status, repo="src", dry=False):
    monkeypatch.setattr(
        m, "shutil", types.SimpleNamespace(which=lambda name: "/bin/npx")
    )
    calls = []

    def sh(*args, cwd=None, env=None):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(m, "sh", sh)
    run = m.Run(root=None, dry_run=dry, manifest=MANIFEST, quick=True)
    run.repos = [m.RepoState(repo, REPOS.get(repo, {}).get("path", "."), status)]
    m.refresh_skills(run, STATE)
    return run.steps, [c for c in calls if "update" in c]


def test_a_moved_source_updates_its_skills_once(m, monkeypatch):
    steps, calls = _go(m, monkeypatch, "updated")
    assert len(calls) == 1 and calls[0][-3:] == ("a", "b", "w"), calls
    assert steps[-1].name == "skills update" and "src changed" in steps[-1].detail, (
        steps
    )


@pytest.mark.parametrize("status", ["current", "skipped", "would-update"])
def test_an_unmoved_source_refreshes_nothing(m, monkeypatch, status):
    steps, calls = _go(m, monkeypatch, status)
    assert not calls and not steps


def test_a_repo_no_skill_comes_from_refreshes_nothing(m, monkeypatch):
    steps, calls = _go(m, monkeypatch, "updated", repo="other")
    assert not calls and not steps


def test_a_dry_run_changes_nothing(m, monkeypatch):
    steps, calls = _go(m, monkeypatch, "updated", dry=True)
    assert not calls


def test_hq_is_a_skill_source_too(m, monkeypatch):
    steps, calls = _go(m, monkeypatch, "updated", repo="hq")
    assert len(calls) == 1
