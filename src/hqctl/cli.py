"""The workspace CLI: install profiles of repos, skills, and tools.

Run through ./hq, never directly. A profile in workspace.yaml names the repos, skills, and
tools for a kind of work. GitHub decides which of those repos the person may clone.
Installing is idempotent; every step reports ok, changed, skipped, action_needed, or
failed. Exit code: 0 done, 2 a person must act (see action_needed), 1 failure.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

import truststore
import yaml

from hqctl import __version__

# Trust the certificates the operating system trusts, so downloads work behind a proxy or
# antivirus that inspects HTTPS.
truststore.inject_into_ssl()

BIN = Path.home() / ".local" / "bin"
WINDOWS = platform.system() == "Windows"
PATH_MARKER = "# added by the workspace CLI (./hq)"
# Markers an earlier release wrote. A shell rc file that carries one already has the PATH
# line, so it is not written a second time.
PATH_MARKERS = (PATH_MARKER, "# added by the NimbleBrain workspace (./hq)")
SHELL_PATH = os.environ.get(
    "PATH", ""
)  # as the person's shells see it, before hq adds BIN
GUIDES = ["AGENTS.md", "CLAUDE.md", "README.md"]
AGENTS = {
    "claude": "claude-code",
    "codex": "codex",
}  # binary -> `skills` CLI agent name
AGENT_LABELS = {
    "claude-code": "Claude Code",
    "codex": "Codex",
}  # as `skills ls` reports them
SKILLS_CLI = "skills@1.7.0"
QUIET = {
    "DO_NOT_TRACK": "1",  # never report our skill names
    "DISABLE_TELEMETRY": "1",
    "NODE_USE_SYSTEM_CA": "1",  # trust the OS certificates, as hq.py does
}
PREK = "prek"  # the git hook runner; a profile that lists it gets commit checks
PREK_CONFIGS = ("prek.toml", ".pre-commit-config.yaml", ".pre-commit-config.yml")
DIST_TOOLS = {
    "node": ["node", "npm", "npx"]
}  # tools that are a distribution, not one binary


@dataclass
class Result:
    name: str
    status: str
    detail: str = ""


@dataclass
class RepoState:
    name: str
    path: str
    status: str  # cloned, updated, current, skipped, no-access, failed, would-clone, would-update
    detail: str = ""


@dataclass
class Plan:
    """What the installed profiles add up to."""

    profiles: list[str]
    repos: list[str]
    skills: list[str]  # "*" stands for every skill in the skill sources
    tools: list[str]
    required_by: dict[str, str] = field(
        default_factory=dict
    )  # repo pulled in -> which needed it
    mcp: dict[str, dict] = field(default_factory=dict)  # suggested MCP servers, by name
    plugins: dict[str, dict] = field(
        default_factory=dict
    )  # Claude Code plugins, by name


@dataclass
class Run:
    root: Path
    dry_run: bool
    manifest: dict
    quick: bool = False  # present repos only, trusting the checkout over the GitHub API
    steps: list[Result] = field(default_factory=list)
    repos: list[RepoState] = field(default_factory=list)
    action_needed: list[str] = field(default_factory=list)
    mcp_suggestions: list[dict] = field(default_factory=list)
    access: dict[str, bool] = field(default_factory=dict)
    agents: list[str] = field(default_factory=list)
    deferred_skills: set[str] = field(default_factory=set)
    next_steps: list[str] = field(default_factory=list)
    # Each work's pull request, by work id, looked up once per command: `update` cleans up
    # merged work and then lists what is left, and both need the same answer.
    prs: dict[str, dict | None] = field(default_factory=dict)
    # Each repo's default branch on GitHub, by owner/name in lower case: (name, tip oid).
    # `update --quick` fetches only the checkouts whose origin is behind it.
    tips: dict[str, tuple[str, str]] = field(default_factory=dict)

    def record(self, name: str, status: str, detail: str = "") -> None:
        self.steps.append(Result(name, status, detail))
        log(f"{status:>13}  {name}  {detail}")

    def report(self, as_json: bool, extra: dict | None = None) -> int:
        if as_json:
            out = {
                "dry_run": self.dry_run,
                "steps": [asdict(s) for s in self.steps],
                "repos": [asdict(r) for r in self.repos],
                "action_needed": self.action_needed,
                "mcp_suggestions": self.mcp_suggestions,
                "next": self.next_steps,
                **(extra or {}),
            }
            print(json.dumps(out, indent=2))
        if self.next_steps and not self.action_needed:
            log("\nNext:\n" + "\n".join(f"  - {n}" for n in self.next_steps))
        if self.action_needed:
            log("\nNeeds you:\n" + "\n".join(f"  - {a}" for a in self.action_needed))
        if any(s.status == "failed" for s in self.steps):
            return 1
        return 2 if self.action_needed else 0


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def sh(
    *args: str, cwd: Path | None = None, env: dict | None = None
) -> subprocess.CompletedProcess:
    full_env = {**os.environ, **env} if env else None
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=full_env)


def os_arch() -> tuple[str, str]:
    machine = platform.machine()
    arch = {
        "arm64": "arm64",
        "aarch64": "arm64",
        "x86_64": "x86_64",
        "amd64": "x86_64",
    }.get(machine.lower())
    if arch is None:
        raise SystemExit(f"hq: unsupported architecture {machine}")
    return platform.system().lower(), arch


# The workspace's own repo: the hq checkout at the root. It is not in the manifest, since it
# assembles the manifest, but work on it runs like work on any repo.
HQ = "hq"


def full_name(manifest: dict, key: str) -> str:
    if key == HQ and HQ not in manifest["repos"]:
        return f"{manifest['org']}/{HQ}"
    return manifest["repos"][key].get("repo") or f"{manifest['org']}/{key}"


def is_checkout(path: Path) -> bool:
    return (path / ".git").exists()


def find_bin(name: str) -> str | None:
    """A command on PATH or in BIN, with the extensions Windows adds (gh.exe, npx.cmd)."""
    return shutil.which(name) or shutil.which(name, path=str(BIN))


def gh_bin() -> str:
    return find_bin("gh") or str(BIN / "gh")


def graphql(fields: dict[str, str], per_query: int = 10) -> dict[str, dict | None]:
    """Answer many GitHub lookups at once: each value is a top-level GraphQL field and its
    key is the alias it comes back under. GitHub resolves one large query slowly, so the
    fields go out in small queries run side by side. A field whose query failed is absent
    from the answer, and the caller falls back to asking for it alone."""
    items = list(fields.items())
    groups = [items[i : i + per_query] for i in range(0, len(items), per_query)]

    def ask(group: list[tuple[str, str]]) -> dict:
        query = "query {\n" + "\n".join(f"{k}: {v}" for k, v in group) + "\n}"
        res = sh(gh_bin(), "api", "graphql", "-f", f"query={query}")
        try:
            # A field that fails comes back null beside the others, with an error.
            return json.loads(res.stdout).get("data") or {}
        except json.JSONDecodeError:
            return {}

    out: dict[str, dict | None] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for answer in pool.map(ask, groups):
            out.update(answer)
    return out


def gql_str(s: str) -> str:
    """A GraphQL string literal; JSON's string escapes are GraphQL's."""
    return json.dumps(s)


# --- state and profiles ------------------------------------------------------------


def state_path(root: Path) -> Path:
    return root / ".hq" / "state.json"


def load_state(root: Path) -> dict:
    path = state_path(root)
    if path.exists():
        return json.loads(path.read_text())
    return {"profiles": [], "skills": []}


def save_state(root: Path, state: dict) -> None:
    path = state_path(root)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n")


def plan_for(manifest: dict, profiles: list[str]) -> Plan:
    defined = manifest.get("profiles", {})
    unknown = [p for p in profiles if p not in defined]
    if unknown:
        raise SystemExit(
            f"hq: unknown profile: {', '.join(unknown)}. Profiles: {', '.join(defined)}"
        )
    base = manifest.get("base", {})
    repos: list[str] = list(base.get("repos", []))
    skills: list[str] = list(base.get("skills", []))
    tools: list[str] = list(base.get("tools", []))
    mcp: dict[str, dict] = dict(base.get("mcp") or {})
    plugins: dict[str, dict] = dict(base.get("plugins") or {})

    def add(dest: list[str], items: list[str]) -> None:
        dest.extend(i for i in items if i not in dest)

    for name in profiles:
        prof = defined[name]
        add(
            repos,
            list(manifest["repos"])
            if prof.get("repos") == "all"
            else prof.get("repos", []),
        )
        if prof.get("skills") == "all":
            # every skill in the sources, plus every skill any profile names
            add(skills, ["*"])
            for other in defined.values():
                if other.get("skills") != "all":
                    add(skills, other.get("skills", []))
        else:
            add(skills, prof.get("skills", []))
        add(tools, prof.get("tools", []))
        mcp.update(prof.get("mcp") or {})
        if prof.get("plugins") == "all":
            # every plugin any profile names: skills now ship inside plugins too
            for other in defined.values():
                if isinstance(other.get("plugins"), dict):
                    plugins.update(other["plugins"])
        else:
            plugins.update(prof.get("plugins") or {})

    required_by: dict[str, str] = {}
    i = 0
    while i < len(repos):  # pull in `requires`, transitively
        for dep in manifest["repos"][repos[i]].get("requires", []):
            if dep not in repos:
                required_by[dep] = repos[i]
                repos.append(dep)
        i += 1
    return Plan(profiles, repos, skills, tools, required_by, mcp, plugins)


# --- steps -------------------------------------------------------------------------


def preflight(run: Run) -> None:
    system, arch = os_arch()
    run.agents = [a for a in AGENTS if find_bin(a)]
    if str(BIN) in SHELL_PATH.split(os.pathsep):
        path_note = f"{BIN} on PATH"
    elif WINDOWS:
        path_note = windows_user_path(run.dry_run)
    else:
        shell = os.environ.get("SHELL", "")
        rc = Path.home() / (".zshrc" if shell.endswith("zsh") else ".bashrc")
        text = rc.read_text() if rc.exists() else ""
        if any(marker in text for marker in PATH_MARKERS):
            path_note = f"{BIN} added in {rc.name}; open a new shell"
        elif run.dry_run:
            path_note = f"would add {BIN} to PATH in {rc.name}"
        else:
            with rc.open("a") as f:
                f.write(f'\n{PATH_MARKER}\nexport PATH="$HOME/.local/bin:$PATH"\n')
            path_note = f"added {BIN} to PATH in {rc.name}"
    agents = ", ".join(run.agents) or "none found"
    detail = f"{system}/{arch}; agents: {agents}; {path_note}"
    run.record("preflight", "ok" if run.agents else "action_needed", detail)
    if not run.agents:
        run.action_needed.append("Install Claude Code or Codex, then rerun.")


def windows_user_path(dry_run: bool) -> str:
    """Put BIN on the user's PATH in the Windows environment, which new terminals and
    apps read; there is no shell rc file to edit."""
    if sys.platform != "win32":
        return f"{BIN} not on PATH"
    import ctypes
    import winreg

    access = winreg.KEY_READ | winreg.KEY_WRITE
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, access) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        parts = [part for part in value.split(";") if part]
        here = os.path.normcase(str(BIN))
        if any(os.path.normcase(os.path.expandvars(part)) == here for part in parts):
            return f"{BIN} on your PATH; open a new terminal"
        if dry_run:
            return f"would add {BIN} to your PATH"
        winreg.SetValueEx(key, "Path", 0, kind, ";".join([str(BIN), *parts]))
    # Tell running programs the environment changed (HWND_BROADCAST, WM_SETTINGCHANGE).
    ctypes.windll.user32.SendMessageTimeoutW(
        0xFFFF, 0x1A, 0, "Environment", 2, 5000, None
    )
    return f"added {BIN} to your PATH; open a new terminal"


def tools(run: Run, wanted: list[str]) -> None:
    system, arch = os_arch()
    pins = {}
    for line in (run.root / "tools.lock").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        tool, version, os_, arch_, sha, url = line.split()
        if os_ == system and arch_ == arch:
            pins[tool] = (version, sha, url)

    notes, status = [], "ok"
    for tool in wanted:
        bins = DIST_TOOLS.get(tool, [tool])
        if all(find_bin(b) for b in bins):
            notes.append(f"{tool} present")
            continue
        if tool not in pins:
            notes.append(f"{tool} has no pin for {system}/{arch}")
            status = "failed"
            continue
        version, sha, url = pins[tool]
        if run.dry_run:
            notes.append(f"would install {tool} {version}")
            continue
        try:
            install_binary(tool, sha, url)
            notes.append(f"installed {tool} {version}")
            status = "changed"
        except Exception as e:  # report and keep going; later steps name what they need
            notes.append(f"{tool} failed: {e}")
            status = "failed"
    run.record("tools", status, "; ".join(notes))


def install_binary(tool: str, sha: str, url: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / url.rsplit("/", 1)[1]
        urllib.request.urlretrieve(url, archive)
        got = hashlib.sha256(archive.read_bytes()).hexdigest()
        if got != sha:
            raise RuntimeError(
                f"checksum mismatch (expected {sha[:12]}, got {got[:12]})"
            )
        out = Path(tmp) / "x"
        if archive.suffix == ".zip":
            zipfile.ZipFile(archive).extractall(out)
        else:
            tarfile.open(archive).extractall(out, filter="data")
        BIN.mkdir(parents=True, exist_ok=True)
        if tool in DIST_TOOLS:
            top = next(out.iterdir())
            home = Path.home() / ".local" / "share" / "hq" / top.name
            if home.exists():
                shutil.rmtree(home)
            home.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(top), home)
            if WINDOWS:
                # Windows links need admin rights, so each command gets a .cmd that runs it.
                for name in DIST_TOOLS[tool]:
                    target = next(
                        p
                        for p in (home / f"{name}.exe", home / f"{name}.cmd")
                        if p.exists()
                    )
                    (BIN / f"{name}.cmd").write_text(f'@"{target}" %*\r\n')
                return
            for name in DIST_TOOLS[tool]:
                link = BIN / name
                if link.is_symlink() or link.exists():
                    link.unlink()
                link.symlink_to(home / "bin" / name)
            return
        exe = f"{tool}.exe" if WINDOWS else tool
        binary = next(p for p in out.rglob(exe) if p.is_file())
        dest = BIN / exe
        shutil.copy2(binary, dest)
        dest.chmod(0o755)


def git(run: Run) -> None:
    probe = sh("git", "--version")
    if probe.returncode == 0:
        run.record("git", "ok", probe.stdout.strip())
        return
    run.record("git", "action_needed", "git is missing")
    if platform.system() == "Darwin":
        if not run.dry_run:
            sh("xcode-select", "--install")
        run.action_needed.append(
            "Finish the Command Line Tools install in the macOS dialog, then rerun."
        )
    else:
        run.action_needed.append(
            "Install git with the system package manager (for example, sudo apt install git),"
            " then rerun."
        )


def auth(run: Run, setup_git: bool = True) -> bool:
    if sh(gh_bin(), "auth", "status").returncode != 0:
        run.record("auth", "action_needed", "not signed in to GitHub")
        run.action_needed.append(
            "Sign in to GitHub: gh auth login --web --git-protocol https, then rerun."
        )
        return False
    if setup_git and not run.dry_run:
        sh(gh_bin(), "auth", "setup-git")
    user = sh(gh_bin(), "api", "user", "--jq", ".login")
    who = (
        user.stdout.strip()
        if user.returncode == 0
        else "a token that cannot read /user"
    )
    run.record("auth", "ok", f"signed in as {who}")
    return True


def has_access(repo: str) -> bool:
    return sh(gh_bin(), "api", f"repos/{repo}", "--jq", ".full_name").returncode == 0


def my_teams(run: Run) -> list[str] | None:
    """The person's teams in the org, or None when GitHub cannot say."""
    res = sh(
        gh_bin(),
        "api",
        "--paginate",
        "user/teams",
        "--jq",
        f'.[] | select(.organization.login == "{run.manifest["org"]}") | .slug',
    )
    return res.stdout.split() if res.returncode == 0 else None


def check_access(run: Run, keys: list[str]) -> None:
    todo = [k for k in keys if k not in run.access]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = pool.map(lambda k: (k, has_access(full_name(run.manifest, k))), todo)
        run.access.update(dict(results))


def origin_of(path: Path) -> str | None:
    url = sh("git", "remote", "get-url", "origin", cwd=path).stdout.strip()
    if not url:
        return None
    url = url.removesuffix(".git").removesuffix("/")
    for prefix in ("git@github.com:", "https://github.com/", "ssh://git@github.com/"):
        if url.startswith(prefix):
            return url[len(prefix) :].lower()
    return url.lower()


def tracked_changes(path: Path) -> int:
    out = sh("git", "status", "--porcelain", cwd=path).stdout.splitlines()
    return sum(1 for row in out if not row.startswith("??"))


def sync_repo(run: Run, key: str) -> RepoState:
    spec = run.manifest["repos"][key]
    repo = full_name(run.manifest, key)
    path = run.root / spec["path"]
    rel = spec["path"]

    if run.quick and not is_checkout(path):
        return RepoState(key, rel, "skipped", "not cloned; ./hq update clones it")
    if not run.quick and not run.access.get(key):
        detail = "present, left untouched" if is_checkout(path) else ""
        return RepoState(key, rel, "no-access", detail)

    if not is_checkout(path):
        if path.exists() and any(path.iterdir()):
            return RepoState(
                key, rel, "failed", "path exists and is not an empty directory"
            )
        if run.dry_run:
            return RepoState(key, rel, "would-clone")
        path.parent.mkdir(parents=True, exist_ok=True)
        res = sh(gh_bin(), "repo", "clone", repo, str(path), "--", "--quiet")
        if res.returncode != 0:
            return RepoState(key, rel, "failed", res.stderr.strip().splitlines()[-1])
        return RepoState(key, rel, "cloned")

    origin = origin_of(path)
    if origin != repo.lower():
        return RepoState(key, rel, "failed", f"origin is {origin}, expected {repo}")

    branch = sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=path).stdout.strip()
    if run.quick:
        default = default_branch(path)
    else:
        looked_up = sh(
            gh_bin(),
            "repo",
            "view",
            repo,
            "--json",
            "defaultBranchRef",
            "--jq",
            ".defaultBranchRef.name",
        ).stdout.strip()
        default = looked_up or "main"
        # Only an answer from GitHub moves the checkout; "main" here is a guess.
        if looked_up:
            branch = follow_default(run, path, branch, default)
    return fast_forward(run, key, rel, path, branch, default)


def follow_default(run: Run, path: Path, branch: str, default: str) -> str:
    """Point the checkout at the repo's default branch when GitHub's has changed.

    `start`, `submit` and `update --quick` read the default from `origin/HEAD`, which git
    sets at clone and never refreshes, so without this they keep branching from and
    opening PRs against the old default. A clean checkout still on the old default moves
    to the new one; any other is left on its branch for `fast_forward` to report. Returns
    the branch the checkout is on afterwards."""
    old = default_branch(path)
    if old == default or run.dry_run:
        return branch
    if sh("git", "fetch", "--quiet", "origin", default, cwd=path).returncode != 0:
        return branch
    sh("git", "remote", "set-head", "origin", default, cwd=path)
    if branch != old or tracked_changes(path):
        return branch
    if sh("git", "switch", "--quiet", default, cwd=path).returncode != 0:
        return branch
    return default


def fast_forward(
    run: Run, key: str, rel: str, path: Path, branch: str, default: str
) -> RepoState:
    """Bring a checkout to its default branch's tip, only when that cannot lose work: it
    is on the default branch, has no tracked changes, and the merge fast-forwards."""
    dirty = tracked_changes(path)
    if dirty:
        return RepoState(key, rel, "skipped", f"{dirty} uncommitted changes")
    if branch == "HEAD":
        return RepoState(
            key, rel, "skipped", f"detached HEAD; git -C {rel} checkout {default}"
        )
    if branch != default:
        return RepoState(key, rel, "skipped", f"on branch {branch}")

    # Fetch only when GitHub's tip is unknown or not already here: one bulk lookup of every
    # tip costs less than a fetch per repo, and most repos have not moved.
    tip = run.tips.get(full_name(run.manifest, key).lower())
    here = sh(
        "git", "rev-parse", "--verify", "--quiet", f"origin/{default}", cwd=path
    ).stdout.strip()
    if tip != (default, here):
        fetched = sh("git", "fetch", "--quiet", "origin", default, cwd=path)
        if fetched.returncode != 0:
            return RepoState(
                key, rel, "failed", "could not fetch; ./hq update checks access"
            )
    behind = sh(
        "git", "rev-list", "--count", f"HEAD..origin/{default}", cwd=path
    ).stdout.strip()
    if behind in ("", "0"):
        return RepoState(key, rel, "current")
    if run.dry_run:
        return RepoState(key, rel, "would-update", f"{behind} behind")
    res = sh("git", "merge", "--ff-only", "--quiet", f"origin/{default}", cwd=path)
    if res.returncode != 0:
        return RepoState(key, rel, "skipped", "cannot fast-forward (diverged)")
    return RepoState(key, rel, "updated", f"{behind} commits")


def sync_self(run: Run) -> RepoState:
    """Pull hq's own checkout, under the same rules as every repo.

    hq is not in the manifest's repos, so nothing else pulls it, and a merged change to
    hq.py, workspace.yaml, the guide or the workspace skill would reach no one. This run
    has already loaded hq.py and the manifest, so a pull takes effect on the next command.
    """
    path = run.root
    if not is_checkout(path):
        return RepoState(HQ, ".", "skipped", "not a git checkout")
    branch = sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=path).stdout.strip()
    state = fast_forward(run, HQ, ".", path, branch, default_branch(path))
    if state.status == "updated":
        state.detail += "; the next ./hq command runs the new version"
    return state


def default_tips(run: Run, keys: list[str]) -> dict[str, tuple[str, str]]:
    """Each repo's default branch and its tip on GitHub, in one bulk lookup. A repo the
    lookup cannot see is left out, so its checkout is fetched as usual."""
    names = {f"r{i}": full_name(run.manifest, k) for i, k in enumerate(keys)}
    answer = graphql(
        {
            alias: f"repository(owner: {gql_str(name.split('/')[0])}, "
            f"name: {gql_str(name.split('/')[1])}) "
            "{ defaultBranchRef { name target { oid } } }"
            for alias, name in names.items()
        }
    )
    tips = {}
    for alias, name in names.items():
        ref = (answer.get(alias) or {}).get("defaultBranchRef") or {}
        if ref.get("name") and (ref.get("target") or {}).get("oid"):
            tips[name.lower()] = (ref["name"], ref["target"]["oid"])
    return tips


def repos(run: Run, keys: list[str], required_by: dict[str, str] | None = None) -> None:
    if run.quick:
        run.tips = default_tips(run, [*keys, HQ])
    else:
        check_access(run, keys)
    with ThreadPoolExecutor(max_workers=8) as pool:
        run.repos = list(pool.map(lambda k: sync_repo(run, k), keys))
    run.repos.append(sync_self(run))
    for r in run.repos:
        if required_by and r.name in required_by:
            why = f"required by {required_by[r.name]}"
            r.detail = f"{r.detail}; {why}" if r.detail else why

    for r in run.repos:
        if r.status not in ("current",):
            log(f"{r.status:>13}  {r.path}  {r.detail}")
    counts: dict[str, int] = {}
    for r in run.repos:
        counts[r.status] = counts.get(r.status, 0) + 1
    summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
    denied = [r.name for r in run.repos if r.status == "no-access"]
    if denied:
        run.action_needed.append(
            f"No access to {', '.join(denied)}. Ask an admin if your work needs "
            + ("it." if len(denied) == 1 else "them.")
        )
    if counts.get("failed"):
        status = "failed"
    elif denied:
        status = "action_needed"
    elif counts.get("cloned") or counts.get("updated"):
        status = "changed"
    else:
        status = "ok"
    run.record("repos", status, summary)


def has_commit_checks(path: Path) -> bool:
    return any((path / name).is_file() for name in PREK_CONFIGS)


def pre_commit_hook(path: Path) -> str | None:
    """What runs on `git commit` in this checkout: "prek", "other" for a hook something else
    put there, or None. prek registers in git's config where git reads hooks from it, and
    writes a hook file where it does not."""
    name = "hook.prek-managed-pre-commit.command"
    if sh("git", "config", "--get", name, cwd=path).returncode == 0:
        return "prek"
    hooks = sh("git", "rev-parse", "--git-path", "hooks", cwd=path).stdout.strip()
    hook = path / hooks / "pre-commit"
    if hook.is_file():
        return "prek" if "prek" in hook.read_text(errors="replace") else "other"
    # A `core.hooksPath` elsewhere is another tool's; one that names git's own folder is not.
    common = sh("git", "rev-parse", "--git-common-dir", cwd=path).stdout.strip()
    own = path / common / "hooks"
    return None if (path / hooks).resolve() == own.resolve() else "other"


def commit_checks(run: Run, plan: Plan) -> None:
    """Turn on prek in each of the plan's repos that has a config for it, so its checks run
    on `git commit`, once per clone: every worktree of the clone shares the hook.

    Only for profiles that name `prek` in their tools. A person keeps it off with
    `git config hq.commitChecks off`, in one repo or `--global`, and a hook another tool put
    there is left alone. The checks are a convenience: a hook can always be skipped, so what
    must hold is CI's to enforce."""
    if PREK not in plan.tools:
        return
    present = checkouts(run)
    paths = {
        k: present[k]
        for k in [*plan.repos, HQ]
        if k in present and has_commit_checks(present[k])
    }
    on, off, other, changed, failed = [], [], [], [], []
    for key, path in paths.items():
        wanted = sh(
            "git", "config", "--type=bool", "--get", "hq.commitChecks", cwd=path
        )
        hook = pre_commit_hook(path)
        if hook == "other":
            other.append(key)
            continue
        want = wanted.stdout.strip() != "false"
        if want == (hook == PREK):
            (on if want else off).append(key)
            continue
        if run.dry_run:
            changed.append(f"would turn {'on' if want else 'off'} in {key}")
            continue
        if not find_bin(PREK):
            tools(run, [PREK])  # a quick update runs no tools step of its own
        prek = find_bin(PREK)
        if not prek:
            failed.append(f"{key}: prek is not installed")
            continue
        # Without the flag, prek refuses every commit on a branch that has no config.
        args = ("install", "--allow-missing-config") if want else ("uninstall",)
        res = sh(prek, *args, cwd=path)
        if res.returncode == 0:
            changed.append(f"turned {'on' if want else 'off'} in {key}")
        else:
            failed.append(f"{key}: {last_line(res)}")
    notes = [*changed]
    if on:
        notes.append(f"on in {', '.join(on)}")
    if off:
        notes.append(f"off in {', '.join(off)}, by hq.commitChecks")
    if other:
        notes.append(f"left alone in {', '.join(other)}, which has another hook")
    notes += failed
    status = (
        "failed"
        if failed
        else "skipped"
        if run.dry_run and changed
        else "changed"
        if changed
        else "ok"
    )
    run.record("commit checks", status, "; ".join(notes) or "no repo has any")


def requires(run: Run) -> None:
    manifest = run.manifest["repos"]
    present = {k for k, v in manifest.items() if is_checkout(run.root / v["path"])}
    missing, pulled_in = [], []
    for key in sorted(present):
        for dep in manifest[key].get("requires", []):
            if dep in present:
                continue
            check_access(run, [dep])
            if not run.access[dep]:
                if not any(
                    r.name == dep and r.status == "no-access" for r in run.repos
                ):
                    missing.append(f"{key} needs {dep}, which you cannot access")
                continue
            state = sync_repo(run, dep)
            run.repos.append(state)
            if state.status in ("cloned", "would-clone"):
                present.add(dep)
                pulled_in.append(f"{state.status} {dep} for {key}")
            else:
                missing.append(
                    f"{key} needs {dep}: {state.status} {state.detail}".strip()
                )
    denied = [
        f"{k} needs {d}, which you cannot access"
        for k in sorted(present)
        for d in manifest[k].get("requires", [])
        if run.access.get(d) is False
    ]
    if missing:
        run.record("requires", "action_needed", "; ".join(pulled_in + missing))
        run.action_needed.extend(missing)
    elif denied:
        run.record("requires", "action_needed", "; ".join(pulled_in + denied))
    elif pulled_in:
        run.record("requires", "changed", "; ".join(pulled_in))
    else:
        run.record("requires", "ok", "every present repo has what it needs")


def npx() -> str:
    return find_bin("npx") or str(BIN / "npx")


def skills_cli(*args: str) -> subprocess.CompletedProcess:
    return sh(npx(), "-y", SKILLS_CLI, *args, env=QUIET)


def source_has(source: str, name: str) -> bool:
    return (
        sh(
            gh_bin(), "api", f"repos/{source}/contents/skills/{name}/SKILL.md"
        ).returncode
        == 0
    )


def source_skills(source: str) -> list[str]:
    res = sh(
        gh_bin(),
        "api",
        f"repos/{source}/contents/skills",
        "--jq",
        '.[] | select(.type == "dir") | .name',
    )
    return res.stdout.split() if res.returncode == 0 else []


def resolve_skills(
    sources: list[str], wanted: list[str]
) -> tuple[dict[str, str], list[str]]:
    """Map each wanted skill to its source repo. `owner/repo@name` names one explicitly;
    a bare name comes from the first `skill_sources` repo that has it; `*` means every
    skill in the sources."""
    everything: dict[str, str] = {}
    if "*" in wanted:
        for source in reversed(sources):  # earlier sources win
            for name in source_skills(source):
                everything[name] = source
        wanted = [w for w in wanted if w != "*" and w not in everything]

    def locate(entry: str) -> tuple[str, str | None]:
        if "@" in entry:
            source, name = entry.split("@", 1)
            return name, source
        return entry, next((src for src in sources if source_has(src, entry)), None)

    with ThreadPoolExecutor(max_workers=8) as pool:
        found = list(pool.map(locate, wanted))
    unknown = [name for name, source in found if source is None]
    resolved = {**everything, **{name: source for name, source in found if source}}
    return resolved, unknown


def installed_skills() -> dict[str, dict]:
    res = skills_cli("ls", "-g", "--json")
    try:
        return {s["name"]: s for s in json.loads(res.stdout)}
    except (json.JSONDecodeError, TypeError):
        return {}


def occupied(name: str) -> bool:
    """A skill folder the CLI does not know about, which installing would overwrite."""
    home = Path.home()
    return any(
        (d / name).exists() or (d / name).is_symlink()
        for d in (home / ".agents" / "skills", home / ".claude" / "skills")
    )


def agents_of(installed: dict) -> set[str]:
    """The agents a skill reaches. The CLI keeps skills in ~/.agents/skills, which is where
    Codex reads them, so `skills ls` names only the agents it linked them into."""
    found = set(installed.get("agents", []))
    if Path(installed.get("path", "")).parent == Path.home() / ".agents" / "skills":
        found.add(AGENT_LABELS["codex"])
    return found


def skills(run: Run, wanted: list[str], state: dict) -> None:
    if not shutil.which("npx") and not (BIN / "npx").exists():
        run.record("skills", "skipped", "npx is not installed yet")
        return
    if not run.agents:
        run.record("skills", "skipped", "no agents to install into")
        return
    sources = run.manifest.get("skill_sources", [])
    pins = [entry.split("@", 1) for entry in wanted if "@" in entry]
    check = list(dict.fromkeys([*sources, *(src for src, _ in pins)])) if wanted else []
    with ThreadPoolExecutor(max_workers=4) as pool:
        blocked = {
            src.lower() for src, ok in zip(check, pool.map(has_access, check)) if not ok
        }
    readable = [src for src in sources if src.lower() not in blocked]
    resolved, unknown = resolve_skills(readable, wanted)
    agents = [AGENTS[a] for a in run.agents]
    labels = {AGENT_LABELS[a] for a in agents}
    have = installed_skills()
    ours = {s["name"]: s["source"] for s in state.get("skills", [])}

    # An unavailable source cannot tell us that an installed skill moved or went
    # away. A blocked pin must also win over a wildcard from a readable source.
    deferred = {name for src, name in pins if src.lower() in blocked}
    if blocked:
        deferred.update(
            n for n, s in have.items() if (s.get("source") or "").lower() in blocked
        )
        deferred.update(n for n, src in ours.items() if src.lower() in blocked)
        for name in deferred:
            resolved.pop(name, None)
        detail = f"Could not read skill sources: {', '.join(sorted(blocked))}"
        if unknown:
            detail += f"; unresolved: {', '.join(unknown)}"
            unknown = []
        run.record("skill sources", "action_needed", detail)
        run.action_needed.append(f"{detail}. Ask an admin if your work needs them.")
    run.deferred_skills = deferred

    # A skill installed from any skill source, or from any repo in the workspace's org, is
    # the workspace's to replace when its name moves to another source: a source repo can
    # be renamed or folded into another and leave the list. One from anywhere else is the
    # person's own.
    managed = {src.lower() for src in sources}
    org = f"{run.manifest['org']}/".lower()

    to_add: dict[str, list[str]] = {}
    current, clashes, moved = [], [], []
    for name, source in sorted(resolved.items()):
        existing = have.get(name)
        installed_from = (existing or {}).get("source") or ""
        if existing is None and occupied(name):
            clashes.append(f"{name} (an existing folder)")
        elif existing is None:
            to_add.setdefault(source, []).append(name)
        elif installed_from.lower() != source.lower():
            if installed_from.lower() in managed or installed_from.lower().startswith(
                org
            ):
                moved.append(name)
                to_add.setdefault(source, []).append(name)
            else:
                clashes.append(f"{name} (from {installed_from or 'a manual install'})")
        elif labels <= agents_of(existing):
            current.append(name)
        else:
            to_add.setdefault(source, []).append(name)

    failed, added = [], []
    if moved and not run.dry_run:
        args = ["remove", "-g", "-y"]
        for name in moved:
            args += ["--skill", name]
        if skills_cli(*args).returncode != 0:
            failed.append(f"could not remove the old copies of {', '.join(moved)}")
            for names in to_add.values():
                names[:] = [n for n in names if n not in moved]
    for source, names in to_add.items():
        if not names:
            continue
        if run.dry_run:
            added.extend(names)
            continue
        args = ["add", source, "-g", "-y"]
        for agent in agents:
            args += ["--agent", agent]
        for name in names:
            args += ["--skill", name]
        res = skills_cli(*args)
        if res.returncode == 0:
            added.extend(names)
        else:
            tail = (res.stderr or res.stdout).strip().splitlines()
            failed.append(f"{source}: {tail[-1] if tail else 'skills add failed'}")

    stale = [
        n
        for n, src in ours.items()
        if n not in resolved
        and n not in deferred
        and n in have
        and (have[n].get("source") or "").lower() == src.lower()
    ]
    if stale and not run.dry_run:
        args = ["remove", "-g", "-y"]
        for name in stale:
            args += ["--skill", name]
        if skills_cli(*args).returncode != 0:
            failed.append(f"could not remove {', '.join(stale)}")

    if not run.dry_run:
        keep = [
            {"name": n, "source": s}
            for n, s in sorted(resolved.items())
            if n in added or n in current
        ]
        keep.extend(s for s in state.get("skills", []) if s["name"] in deferred)
        state["skills"] = keep

    verb = "would install" if run.dry_run else "installed"
    parts = []
    if added:
        parts.append(f"{verb} {len(added)}")
    if moved:
        parts.append(
            f"{'would move' if run.dry_run else 'moved'} {', '.join(moved)} to a new source"
        )
    if current:
        parts.append(f"{len(current)} current")
    if stale:
        parts.append(f"{'would remove' if run.dry_run else 'removed'} {len(stale)}")
    if clashes:
        parts.append(f"left alone: {', '.join(clashes)}")
    if unknown:
        parts.append(f"not found in any skill source: {', '.join(unknown)}")
    parts.extend(failed)
    if failed or unknown:
        status = "failed"
    elif (added or stale) and not run.dry_run:
        status = "changed"
    else:
        status = "ok"
    run.record("skills", status, "; ".join(parts) or "nothing to install")


def update_skills(run: Run, state: dict, why: str = "") -> None:
    names = [
        s["name"]
        for s in state.get("skills", [])
        if s["name"] not in run.deferred_skills
    ]
    blocked = any(
        s.name == "skills" and s.status != "ok" and s.status != "changed"
        for s in run.steps
    )
    if not names or run.dry_run or blocked:
        return
    res = skills_cli("update", "-g", "-y", *names)
    run.record(
        "skills update",
        "ok" if res.returncode == 0 else "failed",
        f"{len(names)} skills" + (f"; {why}" if why else ""),
    )


def refresh_skills(run: Run, state: dict) -> None:
    """Keep installed skills current from `update --quick`, which runs no skills step.

    When the pull fast-forwarded the checkout of a repo an installed skill comes from, that
    repo's skills may have changed, so this runs the `skills update` the full update runs.
    A pull that moved no such repo runs nothing. Without it, skills stay as old as the last
    full `./hq update`, which the session hook never runs."""
    sources = {s["source"].lower() for s in state.get("skills", [])}
    moved = [
        r.name
        for r in run.repos
        if r.status == "updated" and full_name(run.manifest, r.name).lower() in sources
    ]
    if not moved or (not shutil.which("npx") and not (BIN / "npx").exists()):
        return
    update_skills(run, state, f"{', '.join(moved)} changed")


GROUPINGS = ("products", "clients")


def group_of(path: str) -> tuple[str, str] | None:
    """A repo under products/<key>/ belongs to product <key>, one under clients/<key>/ to
    client <key>; anything else is shared."""
    parts = path.split("/")
    if parts[0] in GROUPINGS and len(parts) > 1:
        return parts[0], parts[1]
    return None


def generate(run: Run) -> None:
    groups: dict[tuple[str, str] | None, list[str]] = {}
    count = 0
    for key, spec in run.manifest["repos"].items():
        path = run.root / spec["path"]
        if not is_checkout(path):
            continue
        guide = next((g for g in GUIDES if (path / g).exists()), "")
        guide_cell = f"`{spec['path']}/{guide}`" if guide else "none"
        row = f"| `{spec['path']}` | {spec.get('description', '')} | {guide_cell} |"
        groups.setdefault(group_of(spec["path"]), []).append(row)
        count += 1

    lines = [
        "# Workspace",
        "",
        "Generated by `./hq` from `workspace.yaml`. Do not edit; run `./hq update` instead.",
        "It lists the repos checked out on this machine, grouped by product and client.",
        "Read a repo's guide before editing it.",
    ]
    order: list[tuple[str, str]] = []
    for kind in GROUPINGS:
        listed = run.manifest.get(kind) or {}
        present = [g[1] for g in groups if g is not None and g[0] == kind]
        order += [(kind, k) for k in listed if k in present]
        order += [(kind, k) for k in sorted(present) if k not in listed]
    for group in order:
        kind, key = group
        info = (run.manifest.get(kind) or {}).get(key, {})
        lines += ["", f"## {info.get('name', key)}", ""]
        if info.get("description"):
            lines.append(info["description"] + ".")
        if info.get("guide"):
            present = (run.root / info["guide"]).exists()
            lines.append(
                f"Guide: `{info['guide']}`" + ("" if present else " (not installed)")
            )
        lines += ["", "| Path | What | Guide |", "|---|---|---|", *groups[group]]
    if None in groups:
        lines += [
            "",
            "## Shared",
            "",
            "| Path | What | Guide |",
            "|---|---|---|",
            *groups[None],
        ]
    body = "\n".join(lines) + "\n"
    target = run.root / "WORKSPACE.md"
    current = target.read_text() if target.exists() else ""
    if current == body:
        run.record("generate", "ok", f"WORKSPACE.md lists {count} repos")
    elif run.dry_run:
        run.record(
            "generate", "skipped", f"would write WORKSPACE.md with {count} repos"
        )
    else:
        target.write_text(body)
        run.record("generate", "changed", f"wrote WORKSPACE.md with {count} repos")


def mcp_command(agent: str, name: str, spec: dict) -> tuple[str, str]:
    """The command that adds one MCP server to an agent, and any step it cannot express."""
    if agent == "claude":
        if "url" in spec:
            args = ["claude", "mcp", "add", "--transport", "http", name, spec["url"]]
            for key, value in (spec.get("headers") or {}).items():
                args += ["-H", f"{key}: {value}"]
        else:
            args = ["claude", "mcp", "add", name]
            for key, value in (spec.get("env") or {}).items():
                args += ["-e", f"{key}={value}"]
            args += ["--", *spec["command"]]
        return shlex.join(args), ""
    if "url" in spec:
        note = ""
        if spec.get("headers"):
            pairs = ", ".join(f'"{k}" = "{v}"' for k, v in spec["headers"].items())
            note = f"then add `http_headers = {{ {pairs} }}` under [mcp_servers.{name}] in ~/.codex/config.toml"
        return shlex.join(["codex", "mcp", "add", name, "--url", spec["url"]]), note
    args = ["codex", "mcp", "add", name]
    for key, value in (spec.get("env") or {}).items():
        args += ["--env", f"{key}={value}"]
    return shlex.join([*args, "--", *spec["command"]]), ""


def mcp(run: Run, servers: dict[str, dict]) -> None:
    """Suggest the profiles' MCP servers that an agent does not have yet. Never installs:
    most need a personal sign-in or key."""
    if not servers or not run.agents:
        run.record("mcp", "ok", "no MCP servers to suggest")
        return
    missing = 0
    for name, spec in servers.items():
        for agent in run.agents:
            have = sh(agent, "mcp", "get", name, cwd=run.root).returncode == 0
            if have:
                continue
            command, note = mcp_command(agent, name, spec)
            run.mcp_suggestions.append(
                {
                    "server": name,
                    "agent": agent,
                    "command": command,
                    "needs": spec.get("needs", ""),
                    "note": note,
                }
            )
            missing += 1
    total = len(servers) * len(run.agents)
    if not missing:
        run.record(
            "mcp", "ok", f"all {len(servers)} suggested MCP servers are configured"
        )
        return
    run.record(
        "mcp",
        "ok",
        f"{missing} of {total} suggested MCP servers not configured (see below)",
    )
    log("\nSuggested MCP servers (optional; add the ones you use):")
    for sug in run.mcp_suggestions:
        needs = f"  (needs {sug['needs']})" if sug["needs"] else ""
        log(f"  {sug['agent']}: {sug['command']}{needs}")
        if sug["note"]:
            log(f"      {sug['note']}")


def last_line(res: subprocess.CompletedProcess) -> str:
    lines = (res.stderr or res.stdout).strip().splitlines()
    return lines[-1] if lines else f"exit {res.returncode}"


def plugins(run: Run, wanted: dict[str, dict]) -> None:
    """Install the profiles' Claude Code plugins at user scope, adding each plugin's
    marketplace first, and bring installed ones up to date. A plugin the profiles now take
    from a different marketplace has the old copy removed once the new one is in, so its
    skills and hooks never run twice. A plugin needs no personal key
    to install, unlike an MCP server; one it bundles asks for its own sign-in on first use.
    Plugins are Claude Code's, so with no Claude Code there is nothing to do."""
    if not wanted:
        run.record("plugins", "ok", "no plugins to install")
        return
    if "claude" not in run.agents:
        run.record(
            "plugins", "skipped", "plugins need Claude Code, which is not installed"
        )
        return
    listed = sh("claude", "plugin", "marketplace", "list", "--json", cwd=run.root)
    try:
        marketplaces = {m["name"] for m in json.loads(listed.stdout or "[]")}
    except json.JSONDecodeError:
        marketplaces = set()
    listed = sh("claude", "plugin", "list", "--json", cwd=run.root)
    try:
        installed = {
            p["id"]
            for p in json.loads(listed.stdout or "[]")
            if p.get("scope") == "user"
        }
    except json.JSONDecodeError:
        installed = set()
    added, current, replaced, failed = [], [], [], []

    def drop_other_copies(name: str, plugin_id: str) -> None:
        for other in sorted(
            i for i in installed if i.split("@", 1)[0] == name and i != plugin_id
        ):
            done = sh(
                "claude", "plugin", "uninstall", other, "--scope", "user", cwd=run.root
            )
            if done.returncode != 0:
                failed.append(
                    f"{other}: could not remove after installing {plugin_id} ({last_line(done)})"
                )
            else:
                replaced.append(other)

    for name, spec in wanted.items():
        market = spec["marketplace"]
        plugin_id = f"{name}@{market}"
        if run.dry_run:
            if plugin_id in installed:
                current.append(plugin_id)
            else:
                added.append(plugin_id)
            continue
        if market not in marketplaces:
            done = sh(
                "claude", "plugin", "marketplace", "add", spec["repo"], cwd=run.root
            )
            if done.returncode != 0:
                failed.append(
                    f"{plugin_id}: could not add {spec['repo']} ({last_line(done)})"
                )
                continue
            marketplaces.add(market)
        else:
            done = sh("claude", "plugin", "marketplace", "update", market, cwd=run.root)
            if done.returncode != 0:
                failed.append(
                    f"{plugin_id}: could not update {market} ({last_line(done)})"
                )
                continue
        if plugin_id in installed:
            done = sh(
                "claude", "plugin", "update", plugin_id, "--scope", "user", cwd=run.root
            )
            if done.returncode != 0:
                failed.append(f"{plugin_id}: could not update ({last_line(done)})")
            else:
                current.append(plugin_id)
                drop_other_copies(name, plugin_id)
            continue
        done = sh(
            "claude", "plugin", "install", plugin_id, "--scope", "user", cwd=run.root
        )
        if done.returncode != 0:
            failed.append(f"{plugin_id}: {last_line(done)}")
        else:
            added.append(plugin_id)
            drop_other_copies(name, plugin_id)
    for problem in failed:
        run.action_needed.append(
            f"Plugin {problem}. Its repo may be one your GitHub account cannot read."
        )
    parts = [
        f"{len(added)} {'would install' if run.dry_run else 'installed'}"
        if added
        else "",
        f"{len(current)} current" if current else "",
        f"{len(replaced)} replaced" if replaced else "",
    ]
    detail = ", ".join(p for p in parts if p) or "none installed"
    if failed:
        detail += f", {len(failed)} failed"
    status = "action_needed" if failed else ("changed" if added or replaced else "ok")
    run.record("plugins", status, detail + (f": {', '.join(added)}" if added else ""))


IGNORE_START = "# >>> ./hq: workspace repos (rewritten on every run; do not edit)"
IGNORE_END = "# <<< ./hq"


def ignore_repos(run: Run) -> None:
    """Keep every manifest repo path in hq's local .git/info/exclude, so the repos hq
    installs never show up as untracked files in hq itself."""
    res = sh("git", "rev-parse", "--git-path", "info/exclude", cwd=run.root)
    if res.returncode != 0:
        run.record("ignore", "skipped", "hq is not a git checkout")
        return
    target = (run.root / res.stdout.strip()).resolve()
    paths = sorted(spec["path"] for spec in run.manifest["repos"].values())
    block = "\n".join([IGNORE_START, *(f"/{p}/" for p in paths), IGNORE_END])
    current = target.read_text() if target.exists() else ""
    if IGNORE_START in current and IGNORE_END in current:
        head, rest = current.split(IGNORE_START, 1)
        tail = rest.split(IGNORE_END, 1)[1]
        updated = f"{head}{block}{tail}"
    else:
        updated = (
            f"{current.rstrip()}\n\n{block}\n" if current.strip() else f"{block}\n"
        )
    if updated == current:
        run.record("ignore", "ok", f"{len(paths)} repo paths ignored by hq")
    elif run.dry_run:
        run.record("ignore", "skipped", f"would ignore {len(paths)} repo paths in hq")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(updated)
        run.record("ignore", "changed", f"{len(paths)} repo paths ignored by hq")


# --- work: one change to one repo, in its own folder, landed by pull request ------------
#
# A work is a git worktree on its own branch. `./hq start` puts it at work/<repo>/<topic>,
# inside hq, so every agent that can open hq can open it and documents compile with hq as
# their root. Work is found from `git worktree list`, never from a record of its own, so a
# worktree made by hand anywhere shows up too; only those under work/ are cleaned up by
# `./hq update` once merged.

WORK_DIR = "work"
PR_FIELDS = (
    "number,state,url,title,isDraft,reviewDecision,mergeable,headRefOid,"
    "mergeCommit,reviewRequests,latestReviews,author"
)


@dataclass
class Work:
    repo: str  # manifest key
    branch: str
    path: Path
    main: Path  # the repo's shared checkout
    managed: bool  # under hq's work/ folder

    @property
    def id(self) -> str:
        return f"{self.repo}/{self.branch}"


def count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def slugify(text: str) -> str:
    out, dash = [], False
    for ch in text.strip().lower():
        if ch.isascii() and ch.isalnum():
            out.append(ch)
            dash = False
        elif not dash and out:
            out.append("-")
            dash = True
    return "".join(out).strip("-")[:60].strip("-")


def checkouts(run: Run) -> dict[str, Path]:
    found = {HQ: run.root} if is_checkout(run.root) else {}
    for key, spec in run.manifest["repos"].items():
        path = run.root / spec["path"]
        if is_checkout(path):
            found[key] = path
    return found


def default_branch(path: Path) -> str:
    ref = sh("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=path)
    return ref.stdout.strip().removeprefix("origin/") or "main"


def all_work(run: Run) -> list[Work]:
    found = []
    work_root = (run.root / WORK_DIR).resolve()
    mains = checkouts(run)
    with ThreadPoolExecutor(max_workers=8) as pool:
        lists = pool.map(
            lambda main: sh("git", "worktree", "list", "--porcelain", cwd=main).stdout,
            mains.values(),
        )
    for (key, main), out in zip(mains.items(), lists):
        for block in out.strip().split("\n\n")[
            1:
        ]:  # the first entry is the checkout itself
            fields = dict(
                line.split(" ", 1) for line in block.splitlines() if " " in line
            )
            if "branch" not in fields:
                continue  # detached or bare
            path = Path(fields["worktree"])
            if not path.exists():
                continue
            branch = fields["branch"].removeprefix("refs/heads/")
            managed = path.resolve().is_relative_to(work_root)
            found.append(Work(key, branch, path, main, managed))
    return found


def find_work(run: Run, ident: str) -> Work:
    """A work by `<repo>/<branch>`, or by a folder inside it."""
    works = all_work(run)
    for w in works:
        if w.id == ident:
            return w
    here = Path(ident).expanduser()
    if here.exists():
        here = here.resolve()
        for w in works:
            if here.is_relative_to(w.path.resolve()):
                return w
    raise SystemExit(
        f"hq: no work called {ident}. `./hq work` lists them; "
        "a work is named <repo>/<topic>, as `./hq start` printed it."
    )


def changes(path: Path) -> int:
    """Files changed or added and not yet saved, untracked ones included."""
    return len(sh("git", "status", "--porcelain", cwd=path).stdout.splitlines())


def unpushed(w: Work) -> int:
    upstream = sh("git", "rev-parse", "--abbrev-ref", "@{u}", cwd=w.path).stdout.strip()
    base = upstream or f"origin/{default_branch(w.main)}"
    out = sh("git", "rev-list", "--count", f"{base}..HEAD", cwd=w.path).stdout.strip()
    return int(out or 0)


def pr_for(run: Run, w: Work) -> dict | None:
    res = sh(
        gh_bin(),
        "pr",
        "list",
        "--repo",
        full_name(run.manifest, w.repo),
        "--head",
        w.branch,
        "--state",
        "all",
        "--limit",
        "1",
        "--json",
        PR_FIELDS,
    )
    try:
        prs = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    return prs[0] if prs else None


def prs_for(run: Run, works: list[Work]) -> list[dict | None]:
    """Each work's pull request: its branch's newest open one, else its newest of any
    state. Every work is asked in one bulk lookup, and a work the lookup could not answer
    is asked alone. A work already looked up in this run is not asked again."""
    todo = [w for w in works if w.id not in run.prs]
    aliases = {f"w{i}": w for i, w in enumerate(todo)}

    def field(w: Work) -> str:
        owner, name = full_name(run.manifest, w.repo).split("/")
        # Two connections, so an open PR older than the branch's newest PRs is still found.
        newest = f"headRefName: {gql_str(w.branch)}, first: 1, orderBy: {{field: CREATED_AT, direction: DESC}}"
        return (
            f"repository(owner: {gql_str(owner)}, name: {gql_str(name)}) {{ "
            f"open: pullRequests({newest}, states: OPEN) {{ nodes {{ {PR_GQL} }} }} "
            f"any: pullRequests({newest}) {{ nodes {{ {PR_GQL} }} }} }}"
        )

    answer = graphql({a: field(w) for a, w in aliases.items()})
    missing = []
    for alias, w in aliases.items():
        repo = answer.get(alias)
        if not repo:
            missing.append(w)
            continue
        newest = next(iter(repo["open"]["nodes"] + repo["any"]["nodes"]), None)
        run.prs[w.id] = newest and pr_from_gql(newest)
    with ThreadPoolExecutor(max_workers=8) as pool:
        for w, pr in zip(missing, pool.map(lambda w: pr_for(run, w), missing)):
            run.prs[w.id] = pr
    return [run.prs[w.id] for w in works]


# The GraphQL selection for PR_FIELDS, which pr_from_gql turns into `gh pr list --json`'s
# shape so both lookups answer alike.
PR_GQL = (
    "number state url title isDraft reviewDecision mergeable headRefOid "
    "mergeCommit { oid } author { login } "
    "reviewRequests(first: 50) { nodes { requestedReviewer { "
    "... on User { login } ... on Bot { login } ... on Mannequin { login } "
    "... on Team { name slug } } } } "
    "latestReviews(first: 50) { nodes { state author { login } } }"
)


def pr_from_gql(node: dict) -> dict:
    return {
        **node,
        "reviewRequests": [
            r["requestedReviewer"]
            for r in node["reviewRequests"]["nodes"]
            if r.get("requestedReviewer")
        ],
        "latestReviews": node["latestReviews"]["nodes"],
    }


def reviewers_of(pr: dict) -> list[str]:
    return [r.get("login") or r.get("name") or "" for r in pr.get("reviewRequests", [])]


def describe(w: Work, pr: dict | None, local: int, ahead: int) -> str:
    """Where a work stands, in words for the person."""
    if pr is None or (pr["state"] == "CLOSED" and not local and not ahead):
        if pr is not None:
            return f"closed without merging (#{pr['number']})"
        if local or ahead:
            parts = []
            if local:
                parts.append(count(local, "unsaved change"))
            if ahead:
                parts.append(count(ahead, "save") + " not on GitHub")
            return "in progress: " + ", ".join(parts)
        return (
            "in progress, saved"
            if sh("git", "rev-parse", "--abbrev-ref", "@{u}", cwd=w.path).stdout.strip()
            else "started, nothing changed yet"
        )
    n = f"#{pr['number']}"
    if pr["state"] == "MERGED":
        state = f"done: merged ({n})"
    elif pr["isDraft"]:
        state = f"in progress, draft {n}"
    elif pr.get("mergeable") == "CONFLICTING":
        state = f"conflicts with main ({n})"
    elif pr.get("reviewDecision") == "CHANGES_REQUESTED":
        state = f"changes requested ({n})"
    elif pr.get("reviewDecision") == "APPROVED":
        state = f"approved, waiting to be merged ({n})"
    else:
        who = ", ".join(reviewers_of(pr)) or "no reviewer assigned"
        state = f"in review ({n}, {who})"
    if local or ahead:
        state += "; " + count(local + ahead, "change") + " since it was sent"
    return state


def ensure_identity() -> str | None:
    """Commits need a name and email. Take them from the GitHub account if git has none."""
    if sh("git", "config", "user.email").stdout.strip():
        return None
    res = sh(gh_bin(), "api", "user", "--jq", "[.id, .login, .name // .login] | @tsv")
    if res.returncode != 0 or not res.stdout.strip():
        return "git has no name and email set, and GitHub did not say who you are"
    uid, login, name = res.stdout.strip().split("\t")
    sh("git", "config", "--global", "user.name", name)
    sh(
        "git",
        "config",
        "--global",
        "user.email",
        f"{uid}+{login}@users.noreply.github.com",
    )
    return None


def save_work(run: Run, w: Work, message: str | None) -> bool:
    """Commit everything in the work folder and push it. False when the person must act."""
    if changes(w.path):
        if not message:
            run.record(
                "save", "action_needed", count(changes(w.path), "unsaved change")
            )
            run.action_needed.append(
                f'Say in one line what changed: ./hq save {w.id} -m "<what changed>"'
            )
            return False
        problem = ensure_identity()
        if problem:
            run.record("save", "failed", problem)
            return False
        sh("git", "add", "--all", cwd=w.path)
        res = sh("git", "commit", "--quiet", "-m", message, cwd=w.path)
        if res.returncode != 0:
            tail = (res.stderr or res.stdout).strip().splitlines()
            run.record("save", "failed", tail[-1] if tail else "git commit failed")
            return False
    res = sh("git", "push", "--quiet", "-u", "origin", w.branch, cwd=w.path)
    if res.returncode != 0 and "rejected" in res.stderr:
        # Someone else saved to this work too: bring theirs in, then push.
        merged = sh("git", "pull", "--quiet", "--no-rebase", "--no-edit", cwd=w.path)
        if merged.returncode != 0:
            sh("git", "merge", "--abort", cwd=w.path)
            run.record("save", "action_needed", "others saved to this work too")
            run.action_needed.append(
                f"Someone else changed {w.id} on GitHub in the same places. In {w.path}, "
                "run `git pull`, resolve the conflicted files, commit, then save again."
            )
            return False
        res = sh("git", "push", "--quiet", "-u", "origin", w.branch, cwd=w.path)
    if res.returncode != 0:
        tail = res.stderr.strip().splitlines()
        run.record("save", "failed", tail[-1] if tail else "git push failed")
        return False
    return True


def conflicts_with_main(w: Work) -> list[str]:
    main = f"origin/{default_branch(w.main)}"
    sh("git", "fetch", "--quiet", "origin", cwd=w.path)
    res = sh(
        "git", "merge-tree", "--write-tree", "--name-only", "HEAD", main, cwd=w.path
    )
    if res.returncode != 1:
        return []
    lines = res.stdout.split("\n\n")[0].splitlines()[1:]  # after the tree id
    return [line for line in lines if line]


def finish_work(run: Run, w: Work, pr: dict) -> str | None:
    """Remove a merged work once what landed on main is what was reviewed. Returns why
    not, or None when removed."""
    if changes(w.path):
        return count(changes(w.path), "change") + " made after it merged"
    head, merge = pr["headRefOid"], (pr.get("mergeCommit") or {}).get("oid")
    here = sh("git", "rev-parse", "HEAD", cwd=w.path).stdout.strip()
    # The PR head can hold commits this folder never saw (an update from main, a reviewer's
    # edit), and its branch is gone once merged; fetch it by id before comparing.
    sh("git", "fetch", "--quiet", "origin", head, cwd=w.main)
    if sh("git", "merge-base", "--is-ancestor", here, head, cwd=w.path).returncode:
        return "has saves that were not part of what merged"
    if merge:
        sh("git", "fetch", "--quiet", "origin", merge, cwd=w.main)
        base = sh("git", "merge-base", head, f"{merge}^", cwd=w.main).stdout.strip()
        if change_id(w.main, base, head) != change_id(w.main, f"{merge}^", merge):
            return "what merged is not the change that was reviewed"
    if run.dry_run:
        return None
    sh("git", "worktree", "remove", str(w.path), cwd=w.main)
    sh("git", "branch", "-D", w.branch, cwd=w.main)
    sh("git", "push", "--quiet", "origin", "--delete", w.branch, cwd=w.main)
    drop_empty_parent(w)
    return None


def drop_empty_parent(w: Work) -> None:
    parent = w.path.parent
    if (
        w.managed
        and parent.name == w.repo
        and parent.exists()
        and not any(parent.iterdir())
    ):
        parent.rmdir()


def change_id(path: Path, a: str, b: str) -> str:
    """An id for the lines a change adds and removes, ignoring where they sit, so a PR and
    the commit that merged it match even when main moved around them."""
    # Bytes, not text: a diff can carry content that is not UTF-8.
    diff = subprocess.run(
        ["git", "diff", "-U0", a, b], cwd=path, capture_output=True
    ).stdout
    res = subprocess.run(
        ["git", "patch-id", "--stable"], input=diff, cwd=path, capture_output=True
    )
    return res.stdout.decode().split(" ")[0]


def tidy_work(run: Run) -> None:
    """Remove merged work under work/, after checking it landed as reviewed."""
    works = [w for w in all_work(run) if w.managed]
    prs = prs_for(run, works)
    done, kept = [], []
    for w, pr in zip(works, prs):
        if not pr or pr["state"] != "MERGED":
            continue
        try:
            why = finish_work(run, w, pr)
        except FileNotFoundError:
            # Another `./hq update` (one runs as each session starts) removed this work
            # after it was listed. It is finished either way; anything else is a real error.
            if w.path.exists():
                raise
            continue
        if why:
            kept.append(f"{w.id} ({why})")
        else:
            done.append(w.id)
    if kept:
        run.record("work", "action_needed", f"merged but kept: {'; '.join(kept)}")
        run.action_needed.append(
            "Merged work was kept because it may not match what was reviewed: "
            + "; ".join(kept)
            + ". Look at each before discarding it."
        )
    elif done:
        verb = "would finish" if run.dry_run else "finished"
        run.record("work", "changed", f"{verb} {', '.join(done)}")
    else:
        run.record("work", "ok", "no merged work to clean up")


def search_prs(run: Run, *query: str) -> list[dict]:
    res = sh(
        gh_bin(),
        "search",
        "prs",
        *query,
        "--owner",
        run.manifest["org"],
        "--state",
        "open",
        "--json",
        "number,title,url,repository,author",
        "--limit",
        "50",
    )
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return []


def loose_changes(run: Run) -> list[tuple[str, int]]:
    found = checkouts(run)
    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = pool.map(changes, found.values())
    return [(k, n) for k, n in zip(found, counts) if n]


# --- commands ------------------------------------------------------------------------


def profile_fit(run: Run, profiles: list[str]) -> None:
    """Say so when the account can reach little of a profile, and name the profiles its
    teams stand for. A team is named after the profile it serves."""
    base = set(run.manifest.get("base", {}).get("repos", []))
    poor = []
    for name in profiles:
        own = [k for k in plan_for(run.manifest, [name]).repos if k not in base]
        reach = sum(1 for k in own if run.access.get(k))
        if own and reach * 2 < len(own):
            poor.append(f"{name} ({reach} of {len(own)} repos)")
    if not poor:
        return
    teams = my_teams(run) or []
    fits = [p for p in run.manifest.get("profiles", {}) if p in teams]
    advice = (
        f"Your GitHub teams match {', '.join(fits)}: ./hq remove "
        f"{' '.join(p.split(' ')[0] for p in poor)}, then ./hq install."
        if fits
        else "Ask an admin to add you to the team for your work."
    )
    run.record("profiles", "action_needed", f"mostly out of reach: {', '.join(poor)}")
    run.action_needed.append(
        f"Your account can reach little of {', '.join(poor)}. {advice}"
    )


def profiles_from_teams(run: Run) -> list[str]:
    """The profiles named after the person's teams. Needs gh, signed in."""
    probe = Run(root=run.root, dry_run=run.dry_run, manifest=run.manifest)
    tools(probe, ["gh"])
    if not auth(probe, setup_git=False):
        run.steps += probe.steps
        run.action_needed += probe.action_needed
        return []
    teams = my_teams(run) or []
    found = [p for p in run.manifest.get("profiles", {}) if p in teams]
    if not found:
        run.record("profiles", "action_needed", "no team matches a profile")
        run.action_needed.append(
            "Your GitHub account is in no team named after a profile. Ask an admin to "
            "add you to the team for your work, or name a profile: ./hq profiles, then "
            "./hq install <profile>."
        )
    else:
        log(f"profiles from your GitHub teams: {', '.join(found)}")
    return found


def apply(run: Run, profiles: list[str], state: dict) -> None:
    """Bring the workspace to what `profiles` add up to."""
    plan = plan_for(run.manifest, profiles)
    log(f"profiles: {', '.join(plan.profiles)}")
    preflight(run)
    tools(run, plan.tools)
    git(run)
    if auth(run):
        repos(run, plan.repos, plan.required_by)
        requires(run)
        commit_checks(run, plan)
        profile_fit(run, plan.profiles)
    skills(run, plan.skills, state)
    generate(run)
    ignore_repos(run)
    mcp(run, plan.mcp)
    plugins(run, plan.plugins)
    if not run.dry_run:
        state["profiles"] = plan.profiles
        save_state(run.root, state)


def cmd_install(run: Run, names: list[str]) -> None:
    """Install the named profiles, or with none named, the ones the person's GitHub
    teams stand for."""
    if not names:
        names = profiles_from_teams(run)
        if not names:
            return
    state = load_state(run.root)
    profiles = list(state["profiles"])
    profiles.extend(n for n in names if n not in profiles)
    apply(run, profiles, state)
    run.next_steps.append(
        "Tell the person to reopen their agent in the hq folder and ask "
        '"What do I do here?"'
    )


def cmd_update(run: Run, quick: bool) -> dict:
    """Bring the workspace current, clean up merged work, and show what is open. `quick`
    only pulls repos, refreshes skills whose source repo the pull moved, and cleans up,
    fast enough to run as each session starts."""
    state = load_state(run.root)
    if not state["profiles"]:
        run.record("update", "action_needed", "no profiles installed")
        run.action_needed.append(
            "Install a profile first: ./hq profiles, then ./hq install <name>."
        )
        return {}
    if quick:
        run.quick = True
        plan = plan_for(run.manifest, state["profiles"])
        repos(run, plan.repos, plan.required_by)
        commit_checks(run, plan)
        refresh_skills(run, state)
    else:
        apply(run, state["profiles"], state)
        update_skills(run, state)
    tidy_work(run)
    log("")
    return cmd_work(run, managed_only=quick)


def cmd_remove(run: Run, names: list[str]) -> None:
    state = load_state(run.root)
    missing = [n for n in names if n not in state["profiles"]]
    if missing:
        raise SystemExit(f"hq: not installed: {', '.join(missing)}")
    remaining = [p for p in state["profiles"] if p not in names]
    run.agents = [a for a in AGENTS if find_bin(a)]
    wanted = plan_for(run.manifest, remaining).skills if remaining else []
    skills(run, wanted, state)
    run.record("remove", "ok", f"removed {', '.join(names)}; repos stay on disk")
    if not run.dry_run:
        state["profiles"] = remaining
        save_state(run.root, state)


def cmd_profiles(run: Run) -> dict:
    manifest = run.manifest
    installed = set(load_state(run.root)["profiles"])
    signed_in = sh(gh_bin(), "auth", "status").returncode == 0
    rows = []
    for name, prof in manifest.get("profiles", {}).items():
        plan = plan_for(manifest, [name])
        if signed_in:
            check_access(run, plan.repos)
            reachable = sum(1 for k in plan.repos if run.access.get(k))
            access = f"{reachable}/{len(plan.repos)} repos"
        else:
            access = "sign in to check access"
        skill_count = "all" if "*" in plan.skills else str(len(plan.skills))
        rows.append(
            {
                "name": name,
                "description": prof.get("description", ""),
                "installed": name in installed,
                "repos": len(plan.repos),
                "skills": skill_count,
                "mcp": sorted(plan.mcp),
                "access": access,
            }
        )
        mark = "*" if name in installed else " "
        print(f"{mark} {name:<14} {prof.get('description', '')}", file=sys.stderr)
        mcp_note = f", {len(plan.mcp)} suggested MCP servers" if plan.mcp else ""
        print(f"  {'':<14} {access}, {skill_count} skills{mcp_note}", file=sys.stderr)
    print("\n* installed", file=sys.stderr)
    return {"profiles": rows}


def cmd_status(run: Run) -> dict:
    state = load_state(run.root)
    profiles = state["profiles"]
    log(f"profiles: {', '.join(profiles) or 'none installed'}")
    keys = plan_for(run.manifest, profiles).repos if profiles else []
    rows = []
    for key in keys:
        spec = run.manifest["repos"][key]
        path = run.root / spec["path"]
        if not is_checkout(path):
            rows.append({"name": key, "path": spec["path"], "state": "missing"})
            log(f"  {'missing':<12} {spec['path']}")
            continue
        branch = sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=path).stdout.strip()
        branch = "DETACHED" if branch == "HEAD" else branch
        dirty = tracked_changes(path)
        rows.append(
            {"name": key, "path": spec["path"], "branch": branch, "dirty": dirty}
        )
        note = f"{dirty} uncommitted" if dirty else ""
        log(f"  {branch:<12} {spec['path']:<48} {note}")
    log(f"skills installed by hq: {len(state.get('skills', []))}")
    return {"profiles": profiles, "repos": rows, "skills": state.get("skills", [])}


def cmd_start(run: Run, repo: str, topic: str, from_main: bool) -> dict:
    present = checkouts(run)
    if repo != HQ and repo not in run.manifest["repos"]:
        raise SystemExit(
            f"hq: no repo called {repo}. Repos on this machine: {', '.join(sorted(present))}"
        )
    if repo not in present:
        run.record("start", "action_needed", f"{repo} is not on this machine")
        run.action_needed.append(
            f"{repo} is not installed. `./hq profiles` shows which profile has it."
        )
        return {}
    main = present[repo]
    slug = slugify(topic)
    if not slug:
        raise SystemExit('hq: name the work with a few words, like "acme proposal"')
    can_write = sh(
        gh_bin(),
        "api",
        f"repos/{full_name(run.manifest, repo)}",
        "--jq",
        ".permissions.push",
    ).stdout.strip()
    if can_write != "true":
        run.record("start", "action_needed", f"no write access to {repo}")
        run.action_needed.append(
            f"You can read {repo} but not change it. Ask an admin for write access."
        )
        return {}

    existing = next(
        (w for w in all_work(run) if w.repo == repo and w.branch == slug), None
    )
    if existing:
        w, how = existing, "reopened"
    else:
        path = run.root / WORK_DIR / repo / slug
        if path.exists() and any(path.iterdir()):
            raise SystemExit(f"hq: {path} exists and is not a work folder")
        sh("git", "fetch", "--quiet", "--prune", "origin", cwd=main)

        def has(ref: str) -> bool:
            verify = sh("git", "rev-parse", "--verify", "--quiet", ref, cwd=main)
            return verify.returncode == 0

        if has(f"refs/heads/{slug}"):
            args, how = [str(path), slug], "reopened"
        elif has(f"refs/remotes/origin/{slug}"):
            args, how = (
                ["--track", "-b", slug, str(path), f"origin/{slug}"],
                "picked up",
            )
        else:
            base = f"origin/{default_branch(main)}"
            args, how = ["--no-track", "-b", slug, str(path), base], "started"
        path.parent.mkdir(parents=True, exist_ok=True)
        res = sh("git", "worktree", "add", "--quiet", *args, cwd=main)
        if res.returncode != 0:
            tail = res.stderr.strip().splitlines()
            run.record(
                "start", "failed", tail[-1] if tail else "git worktree add failed"
            )
            return {}
        w = Work(repo, slug, path, main, True)

    moved = 0
    if from_main and (moved := changes(main)):
        # The stash is shared by every worktree and session, so apply this entry by its
        # id rather than popping whatever is on top.
        tag = f"hq {w.id} {os.getpid()}"
        sh(
            "git",
            "stash",
            "push",
            "--quiet",
            "--include-untracked",
            "-m",
            tag,
            cwd=main,
        )
        entries = sh("git", "stash", "list", "--format=%H %gd %gs", cwd=main).stdout
        sha = next((e.split()[0] for e in entries.splitlines() if e.endswith(tag)), "")
        if (
            not sha
            or sh("git", "stash", "apply", "--quiet", sha, cwd=w.path).returncode
        ):
            run.record("start", "action_needed", "could not move the changes over")
            run.action_needed.append(
                f"The changes from {rel_path(run, main)} are kept in the git stash entry "
                f"'{tag}', because they clash with {w.id}. In {rel_path(run, w.path)}, apply "
                "that entry and resolve the files."
            )
            return {"work": work_row(run, w)}
        entries = sh("git", "stash", "list", "--format=%H %gd", cwd=main).stdout
        ref = next(
            (e.split()[1] for e in entries.splitlines() if e.startswith(sha)), ""
        )
        if ref:
            sh("git", "stash", "drop", "--quiet", ref, cwd=main)
    detail = f"{how} {w.id}" + (
        f", with {count(moved, 'change')} moved from the shared copy" if moved else ""
    )
    run.record("start", "changed" if how == "started" or moved else "ok", detail)
    run.next_steps += [
        f"Make every change for this work in {rel_path(run, w.path)}/. Paths in the repo's "
        "guides and skills are relative to that folder.",
        f'Save progress: ./hq save {w.id} -m "<what changed>". '
        f'Send for review: ./hq submit {w.id} -m "<what changed>" --title "<title>" --body "<for the reviewer>".',
    ]
    return {"work": work_row(run, w)}


def rel_path(run: Run, path: Path) -> str:
    try:
        return str(path.resolve().relative_to(run.root))
    except ValueError:
        return str(path)


def work_row(run: Run, w: Work, pr: dict | None = None, state: str = "") -> dict:
    return {
        "id": w.id,
        "repo": w.repo,
        "branch": w.branch,
        "path": rel_path(run, w.path),
        "managed": w.managed,
        "state": state,
        "pr": pr and {"number": pr["number"], "url": pr["url"], "state": pr["state"]},
    }


def cmd_save(run: Run, ident: str, message: str | None) -> dict:
    w = find_work(run, ident)
    if save_work(run, w, message):
        run.record(
            "save", "changed", f"{w.id} is saved on GitHub, not yet sent for review"
        )
        run.next_steps.append(
            f'When it is ready: ./hq submit {w.id} --title "<title>" --body "<for the reviewer>"'
        )
    return {"work": work_row(run, w)}


def cmd_submit(
    run: Run,
    ident: str,
    message: str | None,
    title: str | None,
    body: str | None,
    reviewers: list[str],
) -> dict:
    w = find_work(run, ident)
    base = default_branch(w.main)
    if not save_work(run, w, message):
        return {"work": work_row(run, w)}
    if (
        sh(
            "git", "rev-list", "--count", f"origin/{base}..HEAD", cwd=w.path
        ).stdout.strip()
        == "0"
    ):
        run.record("submit", "action_needed", "nothing to send")
        run.action_needed.append(
            f"{w.id} has no changes yet, so there is nothing to review."
        )
        return {"work": work_row(run, w)}
    clash = conflicts_with_main(w)
    if clash:
        run.record(
            "submit", "action_needed", f"conflicts with {base}: {', '.join(clash)}"
        )
        run.action_needed.append(
            f"Others changed the same places on {base}. In {rel_path(run, w.path)}, run "
            f"`git merge origin/{base}`, resolve {', '.join(clash)}, commit, then submit again."
        )
        return {"work": work_row(run, w)}

    repo = full_name(run.manifest, w.repo)
    pr = pr_for(run, w)
    if pr and pr["state"] == "OPEN":
        if pr["isDraft"]:
            sh(gh_bin(), "pr", "ready", str(pr["number"]), "--repo", repo)
        # Only what was passed is rewritten: without --title or --body the PR keeps the
        # description it has, which may have been edited on GitHub since it opened.
        described = []
        edit = []
        if title:
            edit += ["--title", title]
            described.append("title")
        if body:
            edit += ["--body", body]
            described.append("description")
        if edit:
            res = sh(gh_bin(), "pr", "edit", str(pr["number"]), "--repo", repo, *edit)
            if res.returncode != 0:
                tail = res.stderr.strip().splitlines()
                run.record(
                    "submit", "failed", tail[-1] if tail else "gh pr edit failed"
                )
                return {"work": work_row(run, w)}
        again = [
            r["author"]["login"]
            for r in pr.get("latestReviews", [])
            if r.get("state") == "CHANGES_REQUESTED"
        ]
        ask = sorted(set(again + reviewers))
        if ask:
            sh(
                gh_bin(),
                "pr",
                "edit",
                str(pr["number"]),
                "--repo",
                repo,
                "--add-reviewer",
                ",".join(ask),
            )
        verb = "sent again" if again else "updated"
        if described:
            verb += f", {' and '.join(described)} replaced"
        run.record("submit", "changed", f"{verb}: {pr['url']}")
    else:
        if not title:
            title = w.branch.replace("-", " ").capitalize()
        if not body:
            log_lines = sh(
                "git", "log", "--format=- %s", f"origin/{base}..HEAD", cwd=w.path
            ).stdout
            body = log_lines.strip()
        args = [
            "pr",
            "create",
            "--repo",
            repo,
            "--base",
            base,
            "--head",
            w.branch,
            "--title",
            title,
            "--body",
            body,
        ]
        for r in reviewers:
            args += ["--reviewer", r]
        res = sh(gh_bin(), *args, cwd=w.path)
        if res.returncode != 0:
            tail = res.stderr.strip().splitlines()
            run.record("submit", "failed", tail[-1] if tail else "gh pr create failed")
            return {"work": work_row(run, w)}
        run.record("submit", "changed", f"sent for review: {res.stdout.strip()}")
    # GitHub requests code owners a moment after a pull request opens.
    for _ in range(8):
        pr = pr_for(run, w) or pr
        if pr is None or reviewers_of(pr):
            break
        time.sleep(1)
    if pr is None:
        run.record("submit", "failed", "the pull request did not appear on GitHub")
        return {"work": work_row(run, w)}
    who = reviewers_of(pr)
    if not who:
        run.action_needed.append(
            f"No one was asked to review {pr['url']}. Ask the person who should, then run "
            f"./hq submit {w.id} --reviewer <their GitHub username>."
        )
    else:
        run.next_steps.append(
            f"Tell the person it is waiting for {', '.join(who)} to review: {pr['url']}. "
            "Nothing else to do until they respond; ./hq work shows where it stands."
        )
    return {"work": work_row(run, w, pr)}


def cmd_work(run: Run, managed_only: bool = False) -> dict:
    # The searches and the shared copies' changes need nothing below, so they run while
    # the work folders are read. `update --quick` lists only work folders, so it has no
    # use for the person's other pull requests.
    side = ThreadPoolExecutor(max_workers=3)
    mine = None if managed_only else side.submit(search_prs, run, "--author", "@me")
    asked = side.submit(search_prs, run, "--review-requested", "@me")
    loose_later = side.submit(loose_changes, run)
    side.shutdown(wait=False)
    works = all_work(run)
    others = 0
    if managed_only:
        others = sum(1 for w in works if not w.managed)
        works = [w for w in works if w.managed]

    def local(w: Work) -> tuple[int, int] | None:
        try:
            return changes(w.path), unpushed(w)
        except FileNotFoundError:
            # Another `./hq update` (one runs as each session starts) removed this work
            # after it was listed, so there is nothing left to report; anything else is a
            # real error.
            if w.path.exists():
                raise
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = pool.map(local, works)
        prs = prs_for(run, works)
        states = list(pending)
    rows = []
    log("Your work:" if works else "Your work: none open")
    for w, pr, st in zip(works, prs, states):
        if st is None:
            continue
        state = describe(w, pr, *st)
        rows.append(work_row(run, w, pr, state))
        log(f"  {w.id:<40} {state}\n  {'':<40} {rel_path(run, w.path)}")
    if others:
        log(f"  and {others} worktrees outside work/; ./hq work lists them")
    here = {r["pr"]["url"] for r in rows if r["pr"]}
    elsewhere = (
        [] if mine is None else [p for p in mine.result() if p["url"] not in here]
    )
    if elsewhere:
        log("\nYour open pull requests with no work folder on this machine:")
        for p in elsewhere:
            log(f"  {p['repository']['name']}#{p['number']}  {p['title']}  {p['url']}")
    review = asked.result()
    if review:
        log("\nWaiting for your review:")
        for p in review:
            log(
                f"  {p['repository']['name']}#{p['number']}  {p['title']} (by {p['author']['login']})  {p['url']}"
            )
    loose = loose_later.result()
    if loose:
        log("\nChanges in shared copies, outside any work (not saved, not reviewed):")
        for key, n in loose:
            log(
                f'  {key}: {count(n, "file")}; move them with ./hq start {key} "<topic>" --from-main'
            )
    return {
        "work": rows,
        "elsewhere": elsewhere,
        "review_requested": review,
        "loose": [{"repo": k, "files": n} for k, n in loose],
    }


def cmd_discard(run: Run, ident: str, yes: bool) -> dict:
    w = find_work(run, ident)
    pr = pr_for(run, w)
    me = sh(gh_bin(), "api", "user", "--jq", ".login").stdout.strip()
    open_mine = pr and pr["state"] == "OPEN" and pr["author"]["login"] == me
    loses = []
    if n := changes(w.path):
        loses.append(count(n, "unsaved change"))
    if n := unpushed(w):
        loses.append(count(n, "save") + " not on GitHub")
    if open_mine:
        loses.append(f"closes {pr['url']}")
    if not yes:
        run.record(
            "discard",
            "action_needed",
            f"{w.id}: " + ("; ".join(loses) or "nothing is lost"),
        )
        run.action_needed.append(
            f"Discarding {w.id} deletes its folder"
            + (f" ({'; '.join(loses)})" if loses else "")
            + f". Confirm with the person, then run ./hq discard {w.id} --yes."
        )
        return {"work": work_row(run, w, pr)}
    if open_mine:
        sh(
            gh_bin(),
            "pr",
            "close",
            str(pr["number"]),
            "--repo",
            full_name(run.manifest, w.repo),
            "--delete-branch",
        )
    sh("git", "worktree", "remove", "--force", str(w.path), cwd=w.main)
    sh("git", "branch", "-D", w.branch, cwd=w.main)
    drop_empty_parent(w)
    run.record("discard", "changed", f"discarded {w.id}")
    return {"work": work_row(run, w, pr)}


GUARDED_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def session_hook(run: Run, quick: bool) -> int:
    """Claude Code SessionStart hook: run the update with its report captured, then hand
    the whole report to the model as context and show what needs the person (or what
    failed) as a message they see. Exits 0, since Claude Code reads hook JSON only then."""
    report, stderr = io.StringIO(), sys.stderr
    sys.stderr = report
    try:
        run.report(False, cmd_update(run, quick))
    finally:
        sys.stderr = stderr
    failed = [f"{s.name}: {s.detail}" for s in run.steps if s.status == "failed"]
    notice = [f"failed: {f}" for f in failed] + run.action_needed
    out: dict = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": report.getvalue(),
        }
    }
    if notice:
        out["systemMessage"] = "hq needs you:\n" + "\n".join(f"  - {n}" for n in notice)
    print(json.dumps(out))
    return 0


def cmd_guard(run: Run) -> None:
    """Claude Code PreToolUse hook: refuse a file edit in a repo's shared checkout, where
    it is neither saved nor reviewed, and point at a work folder instead. Allows anything
    it cannot parse, so a broken hook never blocks work."""
    if os.environ.get("HQ_ALLOW_SHARED_EDITS") == "1":
        return
    try:
        event = json.load(sys.stdin)
        if event.get("tool_name") not in GUARDED_TOOLS:
            return
        tool_input = event.get("tool_input", {})
        target = Path(
            tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        )
        if not target.is_absolute():
            target = Path(event.get("cwd") or run.root) / target
        target = target.resolve()
    except (json.JSONDecodeError, TypeError, AttributeError, OSError):
        return
    if target.is_relative_to((run.root / WORK_DIR).resolve()):
        return
    owner = None
    for key, spec in run.manifest["repos"].items():
        path = (run.root / spec["path"]).resolve()
        if target.is_relative_to(path) and (
            owner is None or len(path.parts) > len(owner[1].parts)
        ):
            owner = (key, path)
    if (
        owner is None
        and target.is_relative_to(run.root.resolve())
        and is_checkout(run.root)
    ):
        owner = (HQ, run.root.resolve())  # hq's own files are a repo's shared copy too
    if owner is None or not is_checkout(owner[1]):
        return
    key, path = owner
    if sh("git", "check-ignore", "--quiet", str(target), cwd=path).returncode == 0:
        return
    where = "hq's own checkout" if key == HQ else f"{rel_path(run, path)}/"
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"{where} is the shared copy of the {key} repo, kept in step with GitHub; "
                        "an edit here is neither saved nor reviewed. Open a work folder with "
                        f'`./hq start {key} "<topic>"` (add --from-main to bring over edits already '
                        "made here) and make the change in the folder it prints."
                    ),
                }
            }
        )
    )


HELP = """./hq: the workspace CLI.

Changing anything in a repo is a "work": its own folder under work/, saved to GitHub,
and reviewed by someone else before it lands. Name a work <repo>/<topic>, as start prints it.

  ./hq start <repo> "<topic>"      open a work folder, or reopen one; prints the folder.
                                   <repo> is one from workspace.yaml, or hq itself.
                                   --from-main moves edits made in the shared copy into it
  ./hq save <work> -m "<what changed>"
                                   save progress to GitHub, not yet for review
  ./hq submit <work> -m "<what changed>" --title "<title>" --body "<for the reviewer>"
                                   send it for review; run again after changing it
  ./hq work                        what is in progress, in review, needs changes, or waits
                                   for your review
  ./hq discard <work>              throw a work away (asks for --yes first)

Setting up and keeping current:
  ./hq profiles | install [<profile>] | update [--quick] | remove <profile> | status
  (install with no profile installs the ones named after your GitHub teams)

Exit code 0 done, 2 the person must act (read "Needs you"), 1 failed.
Merged work under work/ is removed by `./hq update` once what landed matches what was reviewed.
"""


def main() -> int:
    p = argparse.ArgumentParser(prog="hq", description=(__doc__ or "").splitlines()[0])
    p.add_argument(
        "--root", type=Path, required=True, help="the hq checkout (set by ./hq)"
    )
    p.add_argument("--version", action="version", version=f"hqctl {__version__}")
    sub = p.add_subparsers(dest="command")

    def common(sp: argparse.ArgumentParser, dry: bool = True) -> None:
        if dry:
            sp.add_argument(
                "--dry-run", action="store_true", help="report, change nothing"
            )
        sp.add_argument(
            "--json", action="store_true", help="print a JSON report on stdout"
        )

    common(sub.add_parser("profiles", help="list profiles and your access"), dry=False)
    sp = sub.add_parser(
        "install", help="install profiles; with none named, those of your GitHub teams"
    )
    sp.add_argument("names", nargs="*")
    common(sp)
    sp = sub.add_parser("update", help="re-apply the installed profiles")
    sp.add_argument(
        "--quick",
        action="store_true",
        help="only pull repos, refresh skills whose source moved, and clean up merged work",
    )
    sp.add_argument(
        "--hook",
        action="store_true",
        help="answer as a Claude Code SessionStart hook: the report as context, "
        "and what needs the person as a visible message",
    )
    common(sp)
    sp = sub.add_parser("remove", help="stop tracking profiles and unlink their skills")
    sp.add_argument("names", nargs="+")
    common(sp)
    common(
        sub.add_parser("status", help="installed profiles and their repos"), dry=False
    )
    sp = sub.add_parser("start", help="open a work folder for a change to a repo")
    sp.add_argument("repo", help="the repo, as workspace.yaml names it")
    sp.add_argument("topic", help="a few words naming the change")
    sp.add_argument(
        "--from-main",
        action="store_true",
        help="move edits made in the repo's shared copy into the work",
    )
    common(sp, dry=False)
    sp = sub.add_parser("save", help="save a work to GitHub, not yet for review")
    sp.add_argument("work", help="<repo>/<topic>, or a folder inside the work")
    sp.add_argument("-m", "--message", help="one line saying what changed")
    common(sp, dry=False)
    sp = sub.add_parser("submit", help="send a work for review, or again after changes")
    sp.add_argument("work", help="<repo>/<topic>, or a folder inside the work")
    sp.add_argument("-m", "--message", help="one line saying what changed")
    sp.add_argument("--title", help="the review's title")
    sp.add_argument("--body", help="what the reviewer should know")
    sp.add_argument(
        "--reviewer", action="append", default=[], help="a GitHub username to ask"
    )
    common(sp, dry=False)
    common(
        sub.add_parser("work", help="open work, reviews, and loose changes"), dry=False
    )
    sp = sub.add_parser("discard", help="throw a work away")
    sp.add_argument("work", help="<repo>/<topic>, or a folder inside the work")
    sp.add_argument("--yes", action="store_true", help="the person has confirmed")
    common(sp, dry=False)
    sub.add_parser("guard", help="Claude Code hook: keep edits out of shared copies")
    sub.add_parser("help", help="how to use ./hq")
    args = p.parse_args()

    if args.command in (None, "help"):
        print(HELP, end="")
        return 0

    # Tools this run installs must work within the same run, before any new shell exists.
    if str(BIN) not in SHELL_PATH.split(os.pathsep):
        os.environ["PATH"] = f"{BIN}{os.pathsep}{SHELL_PATH}"
    root = args.root.resolve()
    manifest = yaml.safe_load((root / "workspace.yaml").read_text())
    run = Run(root=root, dry_run=getattr(args, "dry_run", False), manifest=manifest)

    if args.command == "guard":
        cmd_guard(run)
        return 0
    extra = None
    if args.command == "install":
        cmd_install(run, args.names)
    elif args.command == "update" and args.hook:
        return session_hook(run, args.quick)
    elif args.command == "update":
        extra = cmd_update(run, args.quick)
    elif args.command == "remove":
        cmd_remove(run, args.names)
    elif args.command == "profiles":
        extra = cmd_profiles(run)
    elif args.command == "status":
        extra = cmd_status(run)
    elif args.command == "start":
        extra = cmd_start(run, args.repo, args.topic, args.from_main)
    elif args.command == "save":
        extra = cmd_save(run, args.work, args.message)
    elif args.command == "submit":
        extra = cmd_submit(
            run, args.work, args.message, args.title, args.body, args.reviewer
        )
    elif args.command == "work":
        extra = cmd_work(run)
    elif args.command == "discard":
        extra = cmd_discard(run, args.work, args.yes)
    return run.report(args.json, extra)


def main_exit() -> None:
    """The `hq` console script: exit with main's code."""
    sys.exit(main())


if __name__ == "__main__":
    main_exit()
