"""The new-session sheet's backend: POST /api/session with a folder and an
agent id, and GET /api/session/options.

Session creation runs against a real tmux on an isolated socket
(`-L pockettui-start-test`), as test_type.py does, because what is worth
proving is what a pane shows: the folder it opened in and the agent's command
typed and run there. The agent table is pointed at an `echo` so no real agent
ever starts, and HOME and the recent-folders file live in a temp dir.
"""

import json
import os
import re
import shlex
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

# The source's table, before the fixture swaps the live one for echoes. Only
# ever compared or handed to agent_command, never typed into a pane.
REAL_AGENTS = A.SESSION_AGENTS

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
    monkeypatch.setattr(A, "RATE", A.RateLimiter())
    # The server this test starts takes its default-shell from here: plain sh,
    # with no rc file of the developer's to find a real agent on PATH.
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    # The "" keeps the typed command from reading like what it prints.
    monkeypatch.setattr(A, "SESSION_AGENTS", {
        "claude": ("Claude Code", (
            ("claude", "echo agent-started-in-$PWD", 'echo claude-skip-""started'),)),
        "codex": ("Codex", (("codex", 'echo codex-""started', 'echo codex-skip-""started'),)),
        "gemini": ("Gemini", (
            ("agy", 'echo agy-""started', "printf 'agy-skip-%s %s\\n' started {trust}"),
            ("gemini", 'echo gemini-""started', 'echo gemini-skip-""started'))),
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
    assert {aid: label for aid, (label, _) in REAL_AGENTS.items()} == {
        "claude": "Claude Code", "codex": "Codex", "gemini": "Gemini"}
    for aid in ("claude", "codex"):
        assert A.RESTORE_RESUME[aid][0] == REAL_AGENTS[aid][0]


def programs_are(monkeypatch, **found):
    monkeypatch.setattr(A, "_AGENT_PROBE", {
        "at": time.monotonic(), "found": {"claude": True, "codex": True, **found},
        "thread": None})


def test_real_commands(home, monkeypatch):
    monkeypatch.setattr(A, "SESSION_AGENTS", REAL_AGENTS)
    folder = str(home / "projects")
    programs_are(monkeypatch, agy=False, gemini=True)
    assert [A.agent_command(a, False, folder) for a in REAL_AGENTS] == [
        "claude", "codex", "gemini"]
    assert [A.agent_command(a, True, folder) for a in REAL_AGENTS] == [
        "claude --dangerously-skip-permissions",
        "codex --dangerously-bypass-approvals-and-sandbox",
        "gemini --yolo --skip-trust"]
    programs_are(monkeypatch, agy=True, gemini=True)
    assert A.agent_command("gemini", False, folder) == "agy"
    assert A.agent_command("gemini", True, folder) == (
        "agy --dangerously-skip-permissions --settings "
        f"""'{{"trustedWorkspaces": ["{folder}"]}}'""")


def test_agy_trusts_the_folder_by_both_its_names(home, monkeypatch):
    monkeypatch.setattr(A, "SESSION_AGENTS", REAL_AGENTS)
    programs_are(monkeypatch, agy=True, gemini=False)
    real = home / "projects" / "webapp"
    link = home / "link"
    link.symlink_to(real)

    def trusted(folder):
        words = shlex.split(A.agent_command("gemini", True, folder))
        assert words[:3] == ["agy", "--dangerously-skip-permissions", "--settings"]
        assert len(words) == 4
        return json.loads(words[3])["trustedWorkspaces"]

    assert trusted(str(link)) == [str(link), str(real)]
    # Typed by hand, a folder can come with a slash after it or as "..".
    assert trusted(str(real) + "/") == [str(real)]
    assert trusted(str(real) + "/../webapp") == [str(real)]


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


@pytest.mark.parametrize("agent,skipping", [
    ("claude", "claude-skip-started"), ("codex", "codex-skip-started"),
    ("gemini", "gemini-skip-started")])
def test_skip_true_types_the_skip_command(client, home, monkeypatch, agent, skipping):
    programs_are(monkeypatch, agy=False, gemini=True)
    r = client.post("/api/session", json={"name": "web", "agent": agent, "skip": True})
    assert r.status_code == 200, r.text
    assert skipping in pane_when("web", skipping)


@pytest.mark.parametrize("extra", [{}, {"skip": False}, {"skip": "true"}, {"skip": 1}])
def test_anything_but_true_types_the_plain_command(client, home, extra):
    r = client.post("/api/session", json={"name": "web", "agent": "codex", **extra})
    assert r.status_code == 200, r.text
    text = pane_when("web", "codex-started")
    assert "codex-started" in text and "skip" not in text


def test_skip_without_agent_is_a_plain_shell(client, home):
    r = client.post("/api/session", json={"name": "web", "skip": True})
    assert r.status_code == 200, r.text
    time.sleep(0.5)
    assert "started" not in A.tmux("capture-pane", "-p", "-t", "=web:")[1]


@pytest.mark.parametrize("found,typed", [
    ({"agy": True, "gemini": True}, "agy-started"),
    ({"agy": True, "gemini": False}, "agy-started"),
    ({"agy": False, "gemini": True}, "gemini-started")])
def test_gemini_runs_agy_where_it_is_found(client, home, monkeypatch, found, typed):
    programs_are(monkeypatch, **found)
    r = client.post("/api/session", json={"name": "web", "agent": "gemini"})
    assert r.status_code == 200, r.text
    assert typed in pane_when("web", typed)


def test_gemini_is_agy_when_the_probe_did_not_answer(monkeypatch):
    monkeypatch.setattr(A, "agent_on_service_path", lambda n: False)
    monkeypatch.setattr(A, "agent_login_probe", lambda names: None)
    assert A.agent_command("gemini", False, "/tmp") == 'echo agy-""started'


def test_awkward_folder_name_reaches_agy_whole(client, home, monkeypatch):
    programs_are(monkeypatch, agy=True, gemini=False)
    folder = home / """it's a "big" $HOME `id` \u00e9"""
    folder.mkdir()
    r = client.post("/api/session", json={"name": "web", "dir": str(folder),
                                           "agent": "gemini", "skip": True})
    assert r.status_code == 200, r.text
    # What the shell handed the program, back from its quoting.
    text = pane_when("web", "agy-skip-started {")
    assert "agy-skip-started {" in text
    said = text.split("agy-skip-started ", 1)[1].splitlines()[0]
    assert json.loads(said)["trustedWorkspaces"] == [str(folder)] == [pane_path("web")]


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
        return {"claude": True, "codex": False, "agy": False, "gemini": True}

    monkeypatch.setattr(A, "agent_login_probe", probe)
    folder = home / "projects" / "webapp"
    assert client.post("/api/session", json={"name": "web", "dir": str(folder)}).status_code == 200
    data = client.get("/api/session/options").json()
    assert data["home"] == str(home)
    assert data["agents"] == [
        {"id": "claude", "label": "Claude Code", "available": True, "skip": True},
        {"id": "codex", "label": "Codex", "available": False, "skip": True},
        {"id": "gemini", "label": "Gemini", "available": True, "skip": True},
    ]
    # Stored once and live once, listed once.
    assert data["recent"] == [str(folder)]
    # Cached: a second ask does not probe again.
    client.get("/api/session/options")
    assert asked == [["claude", "codex", "agy", "gemini"]]


def test_probe_without_answer_offers_everything(monkeypatch):
    monkeypatch.setattr(A, "agent_on_service_path", lambda n: n == "claude")
    monkeypatch.setattr(A, "agent_login_probe", lambda names: None)
    assert A.agent_availability() == {"claude": True, "codex": True, "gemini": True}


def test_slow_probe_does_not_hold_the_route(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(A, "agent_on_service_path", lambda n: False)
    monkeypatch.setattr(A, "agent_login_probe",
                        lambda names: (release.wait(5), {n: False for n in names})[1])
    t = time.monotonic()
    assert A.agent_availability(wait=0.3) == {"claude": True, "codex": True, "gemini": True}
    assert time.monotonic() - t < 1.0
    worker = A._AGENT_PROBE["thread"]
    release.set()
    worker.join(5)
    assert A.agent_availability(wait=0.3) == {"claude": False, "codex": False, "gemini": False}


# Claude Code's horizontal scrolling, switched off by an environment variable.
# Checked by asking the shell in the pane, since what tmux's show-environment
# says is not what an already running pane was started with.
HSCROLL = "CLAUDE_CODE_HORIZONTAL_SCROLL"


@pytest.fixture
def no_hscroll(monkeypatch):
    # The variable may well be set where the suite runs, inside Claude Code.
    monkeypatch.delenv(HSCROLL, raising=False)


def user_starts_server():
    """A server started by the user's own tmux, not through A.tmux()."""
    subprocess.run([*TMUX_TEST_BIN, "new-session", "-d", "-s", "mine"],
                   check=True, capture_output=True, timeout=10)


def pane_hscroll(name):
    A.tmux("send-keys", "-t", f"={name}:", "-l", "--",
           f'echo "hscroll=<${{{HSCROLL}-unset}}>"')
    A.tmux("send-keys", "-t", f"={name}:", "Enter")
    found = None
    deadline = time.monotonic() + 10
    while found is None and time.monotonic() < deadline:
        time.sleep(0.1)
        found = re.search(r"hscroll=<(\w*)>",
                          A.tmux("capture-pane", "-p", "-J", "-t", f"={name}:")[1])
    return found and found.group(1)


def test_hscroll_off_in_first_pane_of_a_fresh_server(client, home, no_hscroll):
    assert client.post("/api/session", json={"name": "web"}).status_code == 200
    assert pane_hscroll("web") == "0"


def test_hscroll_backend_env_value_kept_on_a_fresh_server(client, home, monkeypatch):
    monkeypatch.setenv(HSCROLL, "1")
    assert client.post("/api/session", json={"name": "web"}).status_code == 200
    assert pane_hscroll("web") == "1"


def test_hscroll_off_in_panes_the_user_opens(home, no_hscroll):
    user_starts_server()
    assert pane_hscroll("mine") == "unset"
    A.set_claude_hscroll()
    subprocess.run([*TMUX_TEST_BIN, "new-session", "-d", "-s", "later"],
                   check=True, capture_output=True, timeout=10)
    assert pane_hscroll("later") == "0"


def test_hscroll_off_in_first_session_made_on_the_users_server(client, home, no_hscroll):
    user_starts_server()
    assert client.post("/api/session", json={"name": "web"}).status_code == 200
    assert pane_hscroll("web") == "0"


@pytest.mark.parametrize("choice,pane", [
    ((HSCROLL, "1"), "1"), ((HSCROLL, ""), ""),
    (("-r", HSCROLL), "unset")])
def test_hscroll_choice_in_tmux_is_left_alone(client, home, no_hscroll, choice, pane):
    user_starts_server()
    assert A.tmux("set-environment", "-g", *choice)[0] == 0
    before = A.tmux("show-environment", "-g", HSCROLL)
    assert client.post("/api/session", json={"name": "web"}).status_code == 200
    assert A.tmux("show-environment", "-g", HSCROLL) == before
    assert pane_hscroll("web") == pane


def test_hscroll_without_a_server_does_nothing(no_hscroll):
    A.set_claude_hscroll()
    assert A.tmux("list-sessions")[0] != 0      # and none was started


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
