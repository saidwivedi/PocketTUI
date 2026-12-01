"""The new-session sheet's backend: POST /api/session with a folder and an
agent id, and GET /api/session/options.

Session creation runs against a real tmux on an isolated socket
(`-L pockettui-start-test`), as test_type.py does, because what is worth
proving is what a pane shows: the folder it opened in and the agent's command
typed and run there. The agent table is pointed at an `echo` so no real agent
ever starts, and HOME and the recent-folders file live in a temp dir.
"""

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as A  # noqa: E402

TMUX_TEST_BIN = ["tmux", "-L", "pockettui-start-test", "-f", "/dev/null"]

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None,
                                reason="tmux not installed")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "projects" / "webapp").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(A, "RECENT_DIRS_PATH", h / ".pockettui" / "recent_dirs.json")
    return h


@pytest.fixture(autouse=True)
def isolated_tmux(monkeypatch):
    monkeypatch.setattr(A, "TMUX_BIN", list(TMUX_TEST_BIN))
    monkeypatch.setattr(A, "AUTH_TOKEN", None)
    # The server this test starts takes its default-shell from here: plain sh,
    # with no rc file of the developer's to find a real agent on PATH.
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(A, "SESSION_AGENTS", {
        "claude": ("Claude Code", "echo agent-started-in-$PWD"),
        "codex": ("Codex", "echo codex-started"),
    })
    monkeypatch.setattr(A, "_AGENT_PROBE", {"at": 0.0, "found": None, "thread": None})
    yield
    subprocess.run([*TMUX_TEST_BIN, "kill-server"], capture_output=True, timeout=10)


@pytest.fixture
def client():
    with TestClient(A.app) as c:
        yield c


def pane_path(name):
    return A.tmux("display", "-p", "-t", f"={name}:", "#{pane_current_path}")[1].strip()


def pane_when(name, marker, timeout=10.0):
    deadline = time.monotonic() + timeout
    text = ""
    while time.monotonic() < deadline:
        text = A.tmux("capture-pane", "-p", "-J", "-t", f"={name}:")[1]
        if marker in text:
            return text
        time.sleep(0.1)
    return text


def test_agent_table_matches_restore_naming():
    # The source's table, since the fixture has swapped the live one for echoes.
    src = Path(A.__file__).read_text(encoding="utf-8")
    assert '"claude": ("Claude Code", "claude")' in src
    assert '"codex": ("Codex", "codex")' in src
    for aid in ("claude", "codex"):
        assert A.RESTORE_RESUME[aid][0] == {"claude": "Claude Code", "codex": "Codex"}[aid]


def test_create_in_folder_types_agent(client, home):
    folder = home / "projects" / "webapp"
    r = client.post("/api/session", json={"name": "web", "dir": str(folder),
                                           "agent": "claude"})
    assert r.status_code == 200, r.text
    assert r.json() == {"session": "web"}
    # The echo's output, which only a run in the folder prints: the typed
    # command itself still reads $PWD.
    text = pane_when("web", f"agent-started-in-{folder}")
    assert f"agent-started-in-{folder}" in text
    assert Path(pane_path("web")) == folder
    assert A.recent_dirs_load()[0]["path"] == str(folder)


def test_create_in_folder_plain_shell(client, home):
    folder = home / "projects" / "webapp"
    r = client.post("/api/session", json={"name": "web", "dir": str(folder)})
    assert r.status_code == 200, r.text
    time.sleep(0.5)
    assert Path(pane_path("web")) == folder
    assert "started" not in A.tmux("capture-pane", "-p", "-t", "=web:")[1]


def test_default_create_unchanged(client, home):
    r = client.post("/api/session", json={"name": "plain", "dir": ""})
    assert r.status_code == 200, r.text
    assert Path(pane_path("plain")) == home
    # Home never enters the recent list.
    assert A.recent_dirs_load() == []


def test_unknown_agent_refused_before_create(client, home):
    r = client.post("/api/session", json={"name": "x", "dir": "", "agent": "rm -rf ~"})
    assert r.status_code == 400
    assert not A.session_exists("x")


def test_options_with_stubbed_probe(client, home, monkeypatch):
    monkeypatch.setattr(A, "agent_on_service_path", lambda n: False)
    asked = []

    def probe(names):
        asked.append(list(names))
        return {"claude": True, "codex": False}

    monkeypatch.setattr(A, "agent_login_probe", probe)
    folder = home / "projects" / "webapp"
    assert client.post("/api/session", json={"name": "web", "dir": str(folder)}).status_code == 200
    data = client.get("/api/session/options").json()
    assert data["home"] == str(home)
    assert data["agents"] == [
        {"id": "claude", "label": "Claude Code", "available": True},
        {"id": "codex", "label": "Codex", "available": False},
    ]
    # Stored once and live once, listed once.
    assert data["recent"] == [str(folder)]
    # Cached: a second ask does not probe again.
    client.get("/api/session/options")
    assert asked == [["claude", "codex"]]


def test_probe_without_answer_offers_everything(monkeypatch):
    monkeypatch.setattr(A, "agent_on_service_path", lambda n: n == "claude")
    monkeypatch.setattr(A, "agent_login_probe", lambda names: None)
    assert A.agent_availability() == {"claude": True, "codex": True}


def test_slow_probe_does_not_hold_the_route(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(A, "agent_on_service_path", lambda n: False)
    monkeypatch.setattr(A, "agent_login_probe",
                        lambda names: (release.wait(5), {n: False for n in names})[1])
    t = time.monotonic()
    assert A.agent_availability(wait=0.3) == {"claude": True, "codex": True}
    assert time.monotonic() - t < 1.0
    worker = A._AGENT_PROBE["thread"]
    release.set()
    worker.join(5)
    assert A.agent_availability(wait=0.3) == {"claude": False, "codex": False}


def test_recent_dedupes_drops_gone_and_caps(home, monkeypatch):
    dirs = []
    for i in range(12):
        d = home / f"d{i:02d}"
        d.mkdir()
        dirs.append(d)
        A.recent_dirs_add(str(d))
    A.recent_dirs_add(str(dirs[3]))      # again: moves to the front, once
    gone = dirs[11]
    gone.rmdir()
    sessions = [{"cwd": str(home), "created": 2_000_000_000},
                {"cwd": "relative/path", "created": 2_000_000_000},
                {"cwd": str(home / "projects"), "last_activity": 2_100_000_000}]
    got = A.recent_dirs(sessions)
    assert got[0] == str(home / "projects")      # live, and newest
    assert got[1] == str(dirs[3])
    assert str(gone) not in got and str(home) not in got
    assert len(got) == A.RECENT_DIRS_MAX == 8
    assert len(set(got)) == len(got)


def test_hung_existence_check_is_bounded(monkeypatch):
    real_isdir = os.path.isdir

    def isdir(p):
        if p == "/hung":
            time.sleep(3)
        return False if p == "/gone" else real_isdir(p)

    monkeypatch.setattr(os.path, "isdir", isdir)
    t = time.monotonic()
    got = A.dirs_not_gone(["/gone", "/hung", "/tmp"], budget=0.3)
    assert time.monotonic() - t < 1.0
    # Unknown is not gone: the folder behind the hung check stays offered.
    assert got == ["/hung", "/tmp"]
