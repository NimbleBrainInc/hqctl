"""What this release changes or relies on beyond the engine it was moved from."""

import subprocess
import sys

from hq_cli import __version__


def test_version_flag_needs_no_root():
    out = subprocess.run(
        [sys.executable, "-m", "hq_cli", "--version"], capture_output=True, text=True
    )
    assert out.returncode == 0 and out.stdout.strip() == f"hq-cli {__version__}"


def _preflight(m, monkeypatch, tmp_path, rc_text):
    monkeypatch.setattr(m.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setattr(m, "SHELL_PATH", "")
    monkeypatch.setattr(m, "WINDOWS", False)
    monkeypatch.setattr(m, "find_bin", lambda name: None)
    rc = tmp_path / ".zshrc"
    rc.write_text(rc_text)
    m.preflight(m.Run(root=tmp_path, dry_run=False, manifest={}))
    return rc.read_text()


def test_a_shell_rc_with_the_earlier_marker_is_left_alone(m, monkeypatch, tmp_path):
    earlier = '\n# added by the NimbleBrain workspace (./hq)\nexport PATH="$HOME/.local/bin:$PATH"\n'
    assert _preflight(m, monkeypatch, tmp_path, earlier) == earlier


def test_a_shell_rc_without_a_marker_gets_one_path_line(m, monkeypatch, tmp_path):
    text = _preflight(m, monkeypatch, tmp_path, "")
    assert text.count(m.PATH_MARKER) == 1 and text.count(".local/bin") == 1
    assert _preflight(m, monkeypatch, tmp_path, text) == text, (
        "a second run adds nothing"
    )


def test_the_engine_pin_in_tools_lock_is_not_a_tool(m, tmp_path):
    (tmp_path / "tools.lock").write_text(
        "hq-cli  0.1.0  any  any  "
        + "0" * 64
        + "  https://example.invalid/hq_cli-0.1.0-py3-none-any.whl\n"
    )
    run = m.Run(root=tmp_path, dry_run=True, manifest={})
    m.tools(run, [])
    assert run.steps[-1].status == "ok", run.steps[-1]
