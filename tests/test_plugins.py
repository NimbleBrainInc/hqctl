"""Profile plugins install, update, and report failures."""

import json
import subprocess

MANIFEST = {
    "repos": {},
    "base": {"plugins": {"a": {"marketplace": "mk", "repo": "o/mk"}}},
    "profiles": {"p": {"plugins": {"b": {"marketplace": "mk", "repo": "o/mk"}}}},
}


def test_a_profile_plans_its_plugins_and_the_base(m):
    assert set(m.plan_for(MANIFEST, ["p"]).plugins) == {"a", "b"}


def test_plugins_all_takes_every_plugin_any_profile_names(m):
    every = {
        **MANIFEST,
        "profiles": {
            **MANIFEST["profiles"],
            "q": {"plugins": {"c": {"marketplace": "mk", "repo": "o/mk"}}},
            "all": {"plugins": "all"},
        },
    }
    assert set(m.plan_for(every, ["all"]).plugins) == {"a", "b", "c"}


def _go(
    m,
    monkeypatch,
    fail=(),
    installed=(),
    markets=("mk",),
    agents=("claude",),
    dry=False,
):
    wanted = m.plan_for(MANIFEST, ["p"]).plugins
    calls = []

    def sh(*args, cwd=None, env=None):
        calls.append(args)
        out = ""
        if args[2:4] == ("marketplace", "list"):
            out = json.dumps([{"name": n} for n in markets])
        elif args[2:3] == ("list",):
            out = json.dumps([{"id": i, "scope": "user"} for i in installed])
        code = 1 if any(f in args for f in fail) else 0
        return subprocess.CompletedProcess(args, code, out, "boom" if code else "")

    monkeypatch.setattr(m, "sh", sh)
    run = m.Run(root=None, dry_run=dry, manifest={})
    run.agents = list(agents)
    m.plugins(run, wanted)
    return run.steps[-1], run.action_needed, calls


def test_no_agents_skips_without_calls(m, monkeypatch):
    step, needs, calls = _go(m, monkeypatch, agents=())
    assert step.status == "skipped" and not calls


def test_a_dry_run_installs_nothing(m, monkeypatch):
    step, needs, calls = _go(m, monkeypatch, dry=True, installed=["a@mk"])
    assert step.status == "changed" and "would install" in step.detail
    assert all(c[2] != "install" and "update" not in c for c in calls)


def test_a_missing_plugin_installs(m, monkeypatch):
    step, needs, _ = _go(m, monkeypatch, installed=["a@mk"])
    assert (step.status, needs) == ("changed", []), step


def test_a_marketplace_that_cannot_be_added_needs_a_person(m, monkeypatch):
    step, needs, _ = _go(m, monkeypatch, markets=(), fail=["add"])
    assert step.status == "action_needed" and len(needs) == 2


def test_one_failed_update_is_reported_with_the_rest_current(m, monkeypatch):
    step, needs, _ = _go(m, monkeypatch, installed=["a@mk", "b@mk"], fail=["a@mk"])
    assert (
        step.status == "action_needed"
        and "1 current" in step.detail
        and len(needs) == 1
    )


def test_a_failed_marketplace_update_fails_every_plugin(m, monkeypatch):
    step, needs, _ = _go(m, monkeypatch, installed=["a@mk", "b@mk"], fail=["mk"])
    assert (
        step.status == "action_needed"
        and "current" not in step.detail
        and len(needs) == 2
    )


def test_a_copy_from_another_marketplace_is_replaced(m, monkeypatch):
    step, needs, calls = _go(m, monkeypatch, installed=["a@old", "b@mk"])
    assert ("claude", "plugin", "uninstall", "a@old", "--scope", "user") in calls, calls
    assert step.status == "changed" and "1 replaced" in step.detail and not needs, step


def test_an_old_copy_stays_until_the_new_one_is_in(m, monkeypatch):
    step, needs, calls = _go(m, monkeypatch, installed=["a@old", "b@mk"], fail=["a@mk"])
    assert all("uninstall" not in c for c in calls)


def test_a_failed_uninstall_needs_a_person(m, monkeypatch):
    step, needs, calls = _go(
        m, monkeypatch, installed=["a@old", "b@mk"], fail=["uninstall"]
    )
    assert step.status == "action_needed" and any("a@old" in n for n in needs), needs
