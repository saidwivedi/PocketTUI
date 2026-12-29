import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import resolver as R  # noqa: E402


# The resolver reads $PATH for command vocabulary, so a test that resolves
# "git status" is at the mercy of whatever the machine — or the git hook
# running the suite, which puts git-core with its `git-status` on the front of
# $PATH — happens to have installed. Pin the vocabulary to a fixed list of the
# commands any shell has instead.
PATH_COMMANDS = """
awk bash cat chmod chown clear cp curl cut date df diff du echo env find gcc
git grep gzip head htop kill less ln ls make man mkdir mv nano node npm npx
pip pip3 ps pytest python python3 rm rmdir rsync scp sed sort ssh tail tar
tmux top touch tree uniq vim wc wget which xargs zsh
""".split()


@pytest.fixture(autouse=True)
def pinned_path_commands(monkeypatch):
    monkeypatch.setattr(R, "path_commands", lambda deadline=0.0: list(PATH_COMMANDS))


# The server's daily install check posts to pockettui.com. No test may reach
# the network, and a server started by a test (in process or as a child, which
# inherits the environment) would otherwise send one.
@pytest.fixture(autouse=True)
def no_install_check(monkeypatch):
    monkeypatch.setenv("POCKETTUI_NO_PING", "1")


# Session restore keeps its record under ~/.pockettui/restore, which the
# installed service on this machine reads and writes too. Every test that runs
# the watcher or a session route gets a private one instead.
@pytest.fixture(autouse=True)
def private_restore_dir(monkeypatch, tmp_path_factory):
    app = sys.modules.get("app")
    if app is not None and hasattr(app, "RESTORE_DIR"):
        monkeypatch.setattr(app, "RESTORE_DIR",
                            tmp_path_factory.mktemp("restore"))


# The copies of the files Claude sent, under ~/.pockettui/sent, for the same
# reason.
@pytest.fixture(autouse=True)
def private_sent_dir(monkeypatch, tmp_path_factory):
    app = sys.modules.get("app")
    if app is not None and hasattr(app, "SENT_DIR"):
        monkeypatch.setattr(app, "SENT_DIR", tmp_path_factory.mktemp("kept") / "sent")


# The stand-ins for the programs that open pictures, under ~/.pockettui/opens,
# are in the PATH of the sessions of the installed service. Off, as a user turns
# them off, but for the tests that are about them.
@pytest.fixture(autouse=True)
def private_opens(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("POCKETTUI_OPENS", "0")
    app = sys.modules.get("app")
    if app is not None and hasattr(app, "OPENS_DIR"):
        home = tmp_path_factory.mktemp("opens")
        monkeypatch.setattr(app, "OPENS_DIR", home / "opens")
        monkeypatch.setattr(app, "OPENS_TMP", home / "tmp")
        monkeypatch.setattr(app, "OPENS", None)
        monkeypatch.setattr(app, "_OPENS_REFRESHED", float("-inf"))
