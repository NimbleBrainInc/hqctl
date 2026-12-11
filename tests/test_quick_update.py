"""A quick update finds open PRs first and fetches only repos that moved."""

import json
import subprocess
from pathlib import Path

MANIFEST = {"org": "o", "repos": {"a": {"path": "a"}, "b": {"path": "b"}}}


def _pr(n, state):
    return {
        "number": n,
        "state": state,
        "reviewRequests": {"nodes": []},
        "latestReviews": {"nodes": []},
    }


def test_prs_come_from_one_bulk_lookup_with_a_fallback(m, monkeypatch):
    # The bulk answer: w0 has an open PR older than a closed one, w1 has none, w2 is missing.
    asked = []

    def graphql(fields, per_query=10):
        asked.append(sorted(fields))
        return {
            "w0": {
                "open": {"nodes": [_pr(1, "OPEN")]},
                "any": {"nodes": [_pr(9, "CLOSED")]},
            },
            "w1": {"open": {"nodes": []}, "any": {"nodes": []}},
        }

    alone = []

    def sh(*args, cwd=None, env=None):
        alone.append(args)
        return subprocess.CompletedProcess(
            args, 0, json.dumps([{"number": 7, "state": "MERGED"}]), ""
        )

    monkeypatch.setattr(m, "graphql", graphql)
    monkeypatch.setattr(m, "sh", sh)
    run = m.Run(root=None, dry_run=True, manifest=MANIFEST, quick=True)
    works = [
        m.Work("a", br, Path(br), Path("a"), True)
        for br in ("open-old", "none", "unanswered")
    ]
    prs = m.prs_for(run, works)
    assert prs[0]["number"] == 1 and prs[0]["reviewRequests"] == [], (
        "an open PR wins over a newer closed one"
    )
    assert prs[1] is None, "a branch without PRs has none"
    assert prs[2]["number"] == 7 and len(alone) == 1 and "unanswered" in alone[0], (
        "a work the bulk answer lacks is asked alone"
    )
    assert m.prs_for(run, works) == prs and asked[1:] == [[]] and len(alone) == 1, (
        "a work is looked up once per command"
    )


def _fetches(m, monkeypatch, tips):
    calls = []

    def sh(*args, cwd=None, env=None):
        calls.append(args)
        out = {"rev-parse": "abc\n", "rev-list": "0\n"}.get(args[1], "")
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(m, "sh", sh)
    run = m.Run(root=None, dry_run=True, manifest=MANIFEST, quick=True, tips=tips)
    state = m.fast_forward(run, "b", "b", Path("b"), "main", "main")
    assert state.status == "current", state
    return any(c[:2] == ("git", "fetch") for c in calls)


def test_a_repo_whose_tip_is_here_is_not_fetched(m, monkeypatch):
    assert not _fetches(m, monkeypatch, {"o/b": ("main", "abc")})


def test_a_repo_that_moved_is_fetched(m, monkeypatch):
    assert _fetches(m, monkeypatch, {"o/b": ("main", "def")})


def test_a_repo_whose_default_branch_changed_is_fetched(m, monkeypatch):
    assert _fetches(m, monkeypatch, {"o/b": ("trunk", "abc")})


def test_a_repo_the_lookup_could_not_see_is_fetched(m, monkeypatch):
    assert _fetches(m, monkeypatch, {})
