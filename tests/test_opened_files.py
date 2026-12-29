"""Pictures that programs open on the computer: the stand-ins put in front of
the real openers, the sessions that get them, and the records they leave turned
into "sent" frames.

No real opener or viewer is ever run: the stand-ins find scripts of the test's
own. The sessions are real ones, on an isolated tmux server.
"""

import json
import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest

import app as A

PNG = b"\x89PNG\r\n\x1a\n"
TMUX_TEST_BIN = ["tmux", "-L", "pockettui-opened-test", "-f", "/dev/null"]
BASH32 = shutil.which("bash-3.2") or str(Path.home() / ".local/bin/bash-3.2")
SHELLS = [s for s in (["/bin/sh"], ["dash"], ["bash", "--posix"], [BASH32, "--posix"],
                      ["busybox", "sh"]) if shutil.which(s[0])]
THREAD = "11111111-aaaa-4bbb-8ccc-000000000001"


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.delenv("POCKETTUI_OPENS", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setattr(A, "TMUX_BIN", list(TMUX_TEST_BIN))


class Desk:
    """A folder with openers that write down how they were called, the stand-ins
    for them, and a folder with pictures."""

    def __init__(self, tmp_path):
        self.real, self.work, self.said = (tmp_path / n for n in ("real", "work", "said"))
        self.real.mkdir()
        self.work.mkdir()
        for name in ("xdg-open", "feh", "gio"):
            self.install(name)
        self.env = {"PATH": f"{self.real}:/usr/bin:/bin", "HOME": str(tmp_path), "TMUX_PANE": "%1",
                    "TMUX": "/tmp/tmux-1/default,77,0"}
        self.refresh()

    def install(self, name, code=7):
        p = self.real / name
        p.write_text(f'#!/bin/sh\nprintf "%s\\0" "$0" "$@" >> "{self.said}"\ncat\nexit {code}\n')
        p.chmod(0o755)

    def refresh(self):
        assert A.opens_refresh()

    def picture(self, name="plot.png", data=PNG):
        p = self.work / name
        p.write_bytes(data)
        os.utime(p, (time.time() - 10,) * 2)
        return p

    def run(self, name, *args, shell=None, bin_=None, **env):
        self.said.unlink(missing_ok=True)
        script = str((bin_ or A.OPENS_DIR / "bin") / name)
        env = {k: v for k, v in {**self.env, "PATH": f"{A.OPENS_DIR / 'bin'}:{self.env['PATH']}",
                                 **env}.items() if v is not None}
        return subprocess.run([*(shell or []), script, *args], cwd=self.work, env=env,
                              input=b"in", capture_output=True, timeout=10)

    def called(self):
        return self.said.read_bytes().decode().split("\0")[:-1] if self.said.exists() else []

    def records(self, folder=None):
        rows = sorted((folder or A.OPENS_DIR / "new").iterdir(), key=lambda p: p.stat().st_mtime_ns)
        return [p.read_bytes().decode().split("\0") for p in rows]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "tmux", lambda *a, **k: (1, ""))
    monkeypatch.setenv("PATH", f"{tmp_path / 'real'}:/usr/bin:/bin")
    return Desk(tmp_path)


# ---- a stand-in ------------------------------------------------------------

@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: os.path.basename(s[0]))
def test_the_real_program_runs_as_it_would_have(desk, shell):
    odd = ["a b.png", 'q"\'`$x.PNG', "new\nline.jpg", "-dash.png", "ünï.gif"]
    for name in odd:
        desk.picture(name)
    args = [*odd, "", "*", "no-such.png", "notes.txt", "file:///x/a%20b.png", "https://example.net/a.png"]
    p = desk.run("xdg-open", *args, shell=shell)
    assert (p.returncode, p.stdout, p.stderr) == (7, b"in", b"")
    assert desk.called() == [str(desk.real / "xdg-open"), *args]
    [rec] = desk.records()
    assert rec[:4] == ["1", desk.env["TMUX"], "%1", ""]
    assert rec[6:] == [str(desk.work), *odd, "file:///x/a%20b.png", "end"]
    if os.path.exists("/proc/self"):
        assert rec[5].split()[0] == str(os.getpid()) and rec[5].split()[-1] in ("0", "1")


def test_what_is_no_picture_leaves_no_record(desk):
    desk.picture("page.html")
    for args in ([], ["https://example.net/a.png"], ["page.html"], ["."], ["gone.png"], ["--help"]):
        assert desk.run("xdg-open", *args).returncode == 7
        assert desk.called() == [str(desk.real / "xdg-open"), *args]
    assert all(A.opens_record(p) == (None, False) for p in (A.OPENS_DIR / "new").iterdir())


def test_only_the_part_that_opens_counts(desk):
    desk.picture()
    desk.run("gio", "info", "plot.png")
    desk.run("feh", "--bg-fill", "plot.png")
    assert not desk.records()
    desk.run("gio", "open", "plot.png")
    desk.run("feh", "plot.png")
    assert len(desk.records()) == 2


@pytest.mark.parametrize("env", [{"TMUX_PANE": None}, {"POCKETTUI_OPENS": "0"}])
def test_outside_tmux_and_switched_off_it_only_runs_the_program(desk, env):
    desk.picture()
    assert desk.run("xdg-open", "plot.png", **env).returncode == 7
    assert desk.called()[1:] == ["plot.png"] and not desk.records()


def test_a_codex_command_without_a_pane_is_noted(desk):
    desk.picture()
    desk.run("xdg-open", "plot.png", TMUX_PANE=None, TMUX=None, CODEX_THREAD_ID=THREAD)
    assert desk.records()[0][1:4] == ["", "", THREAD]


def test_the_environment_is_passed_on(desk):
    desk.picture()
    (desk.real / "xdg-open").write_text("#!/bin/sh\nenv\n")
    run = lambda path: {x for x in subprocess.run(  # noqa: E731
        [path, "plot.png"], cwd=desk.work, capture_output=True, text=True,
        env={**desk.env, "PWD": str(desk.work), "p": "1", "n": "2", "chain": "3", "a": "4"},
    ).stdout.splitlines() if not x.startswith("_=")}
    assert run(str(A.OPENS_DIR / "bin" / "xdg-open")) == run(str(desk.real / "xdg-open"))


def test_whatever_fails_the_real_program_runs(desk):
    desk.picture()
    new = A.OPENS_DIR / "new"

    def ran():
        p = desk.run("xdg-open", "plot.png")
        return (p.returncode, p.stdout, p.stderr) == (7, b"in", b"") and len(desk.called()) == 2

    new.chmod(0o500)                       # a sandbox: to the temporary folder
    assert ran() and len(desk.records(A.OPENS_TMP)) == 1
    [p.unlink() for p in A.OPENS_TMP.iterdir()]
    A.OPENS_TMP.rmdir()                    # which has to be ours, and no link
    A.OPENS_TMP.symlink_to(desk.work)
    assert ran() and [p.name for p in desk.work.iterdir()] == ["plot.png"]
    new.chmod(0o700)
    new.rmdir()
    assert ran()


def test_records_nobody_reads_do_not_pile_up(desk, monkeypatch):
    monkeypatch.setattr(A, "OPENS_WAITING", 3)
    desk.refresh()
    desk.picture()
    for _ in range(9):
        assert desk.run("xdg-open", "plot.png").returncode == 7
    assert len(desk.records()) == 4


def test_the_first_pictures_of_many(desk):
    names = [desk.picture(f"{i:02}.png").name for i in range(30)]
    desk.run("feh", *names)
    assert desk.called()[1:] == names
    assert desk.records()[0][7:-1] == names[:A.OPENS_FILES]


def test_two_installs_do_not_call_each_other(desk, monkeypatch, tmp_path):
    first = A.OPENS_DIR / "bin"
    monkeypatch.setattr(A, "OPENS_DIR", tmp_path / "second")
    desk.refresh()
    desk.picture()
    path = f"{A.OPENS_DIR / 'bin'}:{first}:{desk.env['PATH']}:{first}"
    assert desk.run("xdg-open", "plot.png", PATH=path).returncode == 7
    assert desk.run("xdg-open", "plot.png", bin_=first, PATH=path).returncode == 7


def test_a_program_that_is_gone(desk):
    os.unlink(desk.real / "feh")
    p = desk.run("feh", "x.png", PATH=f"{A.OPENS_DIR / 'bin'}:/nowhere")
    assert p.returncode == 127 and b"not found" in p.stderr


# ---- the folder ------------------------------------------------------------

def test_there_is_a_stand_in_for_what_is_installed_and_nothing_else(desk, monkeypatch):
    monkeypatch.setattr(A, "OPENS_PROGRAMS", {n: "" for n in ("xdg-open", "feh", "ptui-none")})
    bin_ = A.OPENS_DIR / "bin"
    names = lambda: {p.name for p in bin_.iterdir()} - {A.OPENS_MARK}  # noqa: E731
    desk.refresh()
    assert not (bin_ / "ptui-none").exists()
    desk.install("ptui-none")
    desk.refresh()
    assert "ptui-none" in names()
    (desk.real / "ptui-none").unlink()
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")     # itself does not count
    desk.refresh()
    assert "ptui-none" not in names() and "xdg-open" in names()
    before = (bin_ / "xdg-open").stat().st_ino
    desk.refresh()
    assert (bin_ / "xdg-open").stat().st_ino == before
    A.opens_remove()
    assert "xdg-open" not in names()


@pytest.mark.parametrize("name", A.OPENS_PROGRAMS)
def test_every_stand_in_is_sound(name, tmp_path):
    text = A.opens_script(name)
    assert "@" not in text.replace('"$@"', "")
    p = tmp_path / name
    p.write_text(text)
    for shell in SHELLS:
        assert subprocess.run([*shell, "-n", str(p)], capture_output=True).stderr == b""


# ---- the sessions ----------------------------------------------------------

@pytest.fixture
def tmux(monkeypatch, tmp_path):
    if not shutil.which("tmux"):
        pytest.skip("tmux not installed")
    for name in ("TMUX", "TMUX_PANE", "ZDOTDIR"):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    (home / "real").mkdir(parents=True)
    (home / "real" / "xdg-open").write_text("#!/bin/sh\n")
    (home / "real" / "xdg-open").chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("PATH", f"{home / 'real'}:{os.environ['PATH']}")
    yield home
    subprocess.run([*TMUX_TEST_BIN, "kill-server"], capture_output=True, timeout=10)


def ask(target, line, home):
    """What a line prints in a pane, by way of a file."""
    out = home / "out"
    out.unlink(missing_ok=True)
    A.tmux("send-keys", "-t", target, f"{{ {line}; }} > ~/o; mv ~/o ~/out", "Enter")
    until(out.exists)
    return out.read_text().split()


def until(f, s=10):
    end = time.monotonic() + s
    while not (got := f()):
        assert time.monotonic() < end
        time.sleep(0.02)
    return got


FIND = "command -v xdg-open; echo ${ZDOTDIR-unset}"


def test_a_new_session_finds_the_stand_ins_and_nothing_else_does(tmux):
    path = os.environ["PATH"]
    ours = str(A.OPENS_DIR / "bin" / "xdg-open")
    assert A.tmux_new_session("one", "-c", str(tmux)) == 0
    assert ask("one:", FIND, tmux)[0] == ours
    # The server this started keeps the PATH it would have had.
    assert A.tmux("show-environment", "-g", "PATH")[1].strip() == f"PATH={path}"
    A.tmux("new-session", "-d", "-s", "own")
    assert ask("own:", FIND, tmux)[0] == str(tmux / "real" / "xdg-open")
    # A window opened in a device's view of the session.
    A.tmux("new-session", "-d", "-s", "view", "-t", "=one")
    A.opens_view("view", "one")
    A.tmux("new-session", "-d", "-s", "view2", "-t", "=own")
    A.opens_view("view2", "own")
    for view, found in (("view", True), ("view2", False)):
        env = A.tmux("show-environment", "-t", view, "PATH")
        assert (env[0] == 0 and env[1].startswith(f"PATH={A.OPENS_DIR}")) is found


@pytest.mark.skipif(not shutil.which("zsh"), reason="zsh not installed")
def test_zsh_runs_the_users_files_and_then_finds_the_stand_ins(tmux, monkeypatch):
    monkeypatch.setenv("SHELL", shutil.which("zsh"))
    (tmux / ".zshenv").write_text("saw=env\n")
    # As macOS's path_helper does, and then some.
    (tmux / ".zprofile").write_text(f'saw+=,profile:$ZDOTDIR\nPATH="{tmux}/real:$PATH"\n')
    (tmux / ".zshrc").write_text("saw+=,rc; PS1='$ '; precmd() { ran=yes }\n")
    A.tmux_new_session("z", "-c", str(tmux))
    got = ask("z:", FIND + "; echo $saw $ran \"[$precmd_functions]\" ${+functions[_pockettui_opens]}", tmux)
    assert got == [str(A.OPENS_DIR / "bin" / "xdg-open"), str(tmux),
                   f"env,profile:{tmux},rc", "yes", "[]", "0"]
    # Only the first pane is led through the folder, which may go.
    assert A.tmux("show-environment", "-t", "z", "ZDOTDIR")[1].strip() == f"ZDOTDIR={tmux}"
    (tmux / ".zshrc").write_text("PS1='$ '; export POCKETTUI_OPENS=0\n")
    A.tmux_new_session("off", "-c", str(tmux))
    assert ask("off:", FIND, tmux)[0] == str(tmux / "real" / "xdg-open")


@pytest.mark.skipif(not shutil.which("zsh"), reason="zsh not installed")
def test_zsh_without_a_zshenv_or_with_one_that_fails(tmux, monkeypatch):
    monkeypatch.setenv("SHELL", shutil.which("zsh"))
    (tmux / ".zshrc").write_text("PS1='$ '\n")
    for n, text in enumerate((None, "no_such_command\nreturn 3\n")):
        if text:
            (tmux / ".zshenv").write_text(text)
        A.tmux_new_session(f"z{n}", "-c", str(tmux))
        assert ask(f"z{n}:", FIND, tmux) == [str(A.OPENS_DIR / "bin" / "xdg-open"), str(tmux)]


@pytest.mark.parametrize("how", ["server", "tmux", "mark"])
def test_a_user_who_does_not_want_it_gets_sessions_as_before(tmux, monkeypatch, how):
    A.tmux("new-session", "-d", "-s", "own")
    if how == "server":
        monkeypatch.setenv("POCKETTUI_OPENS", "0")
    else:
        A.tmux("set-environment", *(["-g", "POCKETTUI_OPENS", "0"] if how == "tmux"
                                    else ["-gr", "POCKETTUI_OPENS"]))
    calls, real = [], A.tmux
    monkeypatch.setattr(A, "tmux", lambda *a, **k: (calls.append((a, k)), real(*a, **k))[1])
    assert A.tmux_new_session("one", "-c", str(tmux)) == 0
    assert calls[-1] == (("new-session", "-d", *A.tmux_zdotdir_env(str(tmux)),
                          "-s", "one", "-c", str(tmux)), {})
    assert not (A.OPENS_DIR / "bin").exists()


def test_a_folder_that_cannot_be_made_costs_the_feature_and_not_the_session(tmux):
    A.OPENS_DIR.write_text("in the way")
    assert A.tmux_new_session("one", "-c", str(tmux)) == 0
    assert ask("one:", FIND, tmux)[0] == str(tmux / "real" / "xdg-open")


# ---- the records -----------------------------------------------------------

PANES = {"%1": {"srv": "77:1000", "pid": 4242, "session": "work"},
         "%2": {"srv": "77:1000", "pid": 4343, "session": "play"}}


@pytest.fixture
def box(monkeypatch, tmp_path):
    """The records' side alone: panes of the test's own, and a wait for copies."""
    assert A.opens_private(A.OPENS_DIR / "new") and A.opens_private(A.OPENS_TMP)
    monkeypatch.setattr(A, "opens_panes", lambda: PANES)
    monkeypatch.setattr(A, "tmux", lambda *a, **k: (0, ""))
    monkeypatch.setattr(A, "OPENS_STILL_S", 0.05)
    monkeypatch.setattr(A, "_OPENS_LOGGED", float("-inf"))

    class Box:
        n = 0
        dir = tmp_path / "pics"

        def picture(self, name="a.png", data=None, age=10):
            self.dir.mkdir(exist_ok=True)
            Box.n += 1
            p = self.dir / name
            p.write_bytes(PNG + str(Box.n).encode() if data is None else data)
            os.utime(p, (time.time() - age,) * 2)
            return p

        def note(self, *paths, pane="%1", tmux="/tmp/t/default,77,3", thread="", init=None,
                 chain="9 4242 1", folder=None, end="end"):
            Box.n += 1
            p = (folder or A.OPENS_DIR / "new") / f"1-{Box.n}"
            p.write_text("\0".join(["1", tmux, pane, thread, A.opens_comm(1) if init is None else init,
                                    chain, str(self.dir), *map(str, paths), end]))
            return p

        def take(self):
            again = A.opens_take()
            until(lambda: not A._OPENS_TAKING)
            return again

        def opened(self):
            return [os.path.basename(e["path"]) for e in A.opens_all()]
    return Box()


def test_a_file_deleted_at_once_is_kept(box, monkeypatch):
    p = box.picture()
    data = p.read_bytes()
    box.note("a.png")
    monkeypatch.setattr(A, "opens_panes", lambda: (p.unlink(), PANES)[1])     # once it is held open
    box.take()
    [e] = A.opens_all()
    assert (e["path"], e["pid"], e["srv"]) == (str(p), 4242, "77:1000")
    where = A.sent_now({"id": e["id"], "i": 0, "path": e["path"]}, A.sent_index_read(), {})
    assert where["state"] == "ok" and Path(where["path"]).read_bytes() == data
    assert not list((A.OPENS_DIR / "new").iterdir())


def test_a_file_still_being_written_is_waited_for(box):
    p = box.picture(data=PNG)
    os.utime(p)
    fh = open(p, "ab", buffering=0)

    def write():
        for _ in range(8):
            time.sleep(0.02)
            fh.write(b"more")
    t = threading.Thread(target=write)
    box.note(p)
    t.start()
    box.take()
    t.join()
    [e] = A.opens_all()
    copy = A.sent_copy(A.sent_index_read(), e["id"] + "/0")
    assert copy.read_bytes() == p.read_bytes() == PNG + b"more" * 8


def test_the_same_picture_is_one(box):
    p = box.picture()
    box.note(p)
    box.note("./a.png", chain="7 9 4242 1")      # xdg-open calling the viewer
    box.take()
    box.note(p)
    box.take()
    box.note(box.picture("tmp1.png", p.read_bytes()))      # PIL's show() again
    box.take()
    assert box.opened() == ["a.png"]
    box.note(p, pane="%2", chain="4343")
    box.take()
    box.picture()                                   # drawn anew
    box.note(p)
    box.take()
    assert [e["pid"] for e in A.opens_all()] == [4242, 4343, 4242]


def test_a_script_that_opens_hundreds(box):
    for i in range(60):
        box.note(box.picture(f"{i:03}.png"))
    while box.take():
        pass
    assert box.opened() == [f"{i:03}.png" for i in range(A.OPENS_BURST)]


def test_what_is_no_file_to_show_is_passed_over(box, monkeypatch):
    box.picture()
    os.mkfifo(box.dir / "pipe.png")
    (box.dir / "dir.png").mkdir()
    box.picture("empty.png", b"")
    monkeypatch.setattr(A, "OPENS_SETTLE_S", 0.1)
    box.note("pipe.png", "dir.png", "empty.png", "gone.png", "a.png\n", "a.txt", "/dev/null",
             "https://example.net/a.png", "file://elsewhere/a.png")
    box.take()
    assert not A.opens_all()
    box.note("file://" + str(box.dir) + "/%61.png")
    box.take()
    assert box.opened() == ["a.png"]


def test_a_record_that_is_none_of_ours(box, tmp_path):
    p = box.picture()
    good = box.note(p)
    text = good.read_bytes()
    good.unlink()
    new = A.OPENS_DIR / "new"
    (tmp_path / "elsewhere").write_bytes(text)
    (new / "link").symlink_to(tmp_path / "elsewhere")
    os.mkfifo(new / "pipe")
    (new / "junk").write_bytes(os.urandom(999))
    (new / "long").write_bytes(b"1\0" * A.OPENS_RECORD_MAX + text)
    for q in new.iterdir():
        os.utime(q, (time.time() - 9,) * 2, follow_symlinks=False)
    assert not box.take() and not A.opens_all() and not list(new.iterdir())
    # The temporary folder only while nobody else can write to it.
    box.note(p, folder=A.OPENS_TMP)
    A.OPENS_TMP.chmod(0o770)
    box.take()
    assert not A.opens_all()
    A.OPENS_TMP.chmod(0o700)
    box.take()
    assert box.opened() == ["a.png"]


def test_a_half_written_record_waits_for_its_rest(box):
    p = box.picture()
    rec = box.note(p, end="")
    assert box.take() and rec.exists()
    rec.write_bytes(rec.read_bytes() + b"end")
    assert not box.take() and box.opened() == ["a.png"]


def test_whose_pane_it_is(monkeypatch):
    monkeypatch.setattr(A, "opens_comm", lambda pid: {1: "systemd", 50: "systemd"}.get(pid, "x"))
    rec = {"tmux": "/tmp/t/default,77,3", "pane": "%1", "thread": "", "chain": [9, 4242, 1]}
    pane = lambda **kw: A.opens_pane({**rec, **kw}, PANES)  # noqa: E731
    assert pane() is PANES["%1"]
    assert pane(pane="%9") is None
    assert pane(tmux="/tmp/t/other,78,3") is None and pane(tmux="") is None
    assert pane(chain=[9, 8, 50, 1]) is None      # a daemon that serves other panes
    assert pane(chain=[50, 1]) and pane(chain=[1])      # what made it has ended
    assert pane(chain=[])                         # no /proc
    assert pane(chain=[], thread=THREAD) is None
    assert pane(thread=THREAD) is PANES["%1"]


def test_a_sandbox_has_a_process_list_of_its_own(box):
    box.note(box.picture(), chain="2 1", init="some-sandbox")
    box.take()
    assert box.opened() == ["a.png"]


def test_a_no_to_tmux_counts_for_sessions_that_have_it(box, monkeypatch):
    monkeypatch.setattr(A, "tmux", lambda *a, **k: (0, "A=1\n-POCKETTUI_OPENS\n"))
    box.note(box.picture())
    box.take()
    assert not A.opens_all()


def test_the_record_outlives_the_server_but_not_the_pane(box, monkeypatch):
    box.note(box.picture())
    box.take()
    monkeypatch.setattr(A, "OPENS", None)
    A.opens_forget()
    assert box.opened() == ["a.png"]
    monkeypatch.setattr(A, "opens_panes", lambda: {"%1": {**PANES["%1"], "srv": "77:2000"}})
    A.opens_forget()
    assert not A.opens_all()
    monkeypatch.setattr(A, "OPENS", None)
    assert not A.opens_all()


# ---- as sends --------------------------------------------------------------

class Talk(A.SentAgent):
    """An agent in a conversation, with a log that has its turns."""
    sid, stays = "s1", True

    def conversation(self, pane, home, now):
        return self.sid

    def log(self, sid, home):
        return A.SENT_LOGS.setdefault(sid, A.SentLog(path=Path("/x/s1.jsonl"), turn="t1"))


@pytest.fixture
def poll(box, monkeypatch):
    agent = Talk()
    monkeypatch.setattr(A, "SENT_PANES", {})
    monkeypatch.setattr(A, "SENT_LOGS", {})
    monkeypatch.setattr(A, "tmux", lambda *a, **k: (
        0, "work\t4242\t/x\t\nplay\t4343\t/x\t\n" if "list-panes" in a else ""))
    monkeypatch.setattr(A, "restore_process_tree", dict)

    def find(pane, pid, tree):
        pane.source, pane.agent = agent, os.getpid() if agent.sid else int(pid)
    monkeypatch.setattr(A, "sent_find", find)

    def go(session="work"):
        return A.sent_poll({"v": session})["v"]
    go.agent = agent
    return go


def test_a_plain_shells_pictures_are_grouped_by_time(box, poll):
    poll.agent.sid = ""
    for name in ("a.png", "b.png"):
        box.note(box.picture(name))
    box.take()
    a, b = poll()
    assert (a["agent"], a["caption"], a["group"]) == ("opened", "", a["id"])
    assert b["group"] == a["group"] and b["id"] != a["id"]
    assert a["files"][0]["path"] == str(box.dir / "a.png") and len(a["files"][0]["sha"]) == 64
    assert not poll("play")
    for e in A.opens_all():
        e["ts"] -= 100
    box.note(box.picture("c.png"))
    box.take()
    assert poll()[-1]["group"] == poll()[-1]["id"]


def test_an_agents_go_with_its_reply(box, poll):
    box.note(box.picture())
    box.take()
    assert [s["group"] for s in poll()] == ["s1t1"]
    A.SENT_LOGS["s1"].turn = "t2"
    box.note(box.picture("b.png"))
    box.take()
    assert [s["group"] for s in poll()] == ["s1t1", "s1t2"]


def test_an_agent_whose_conversation_is_not_known_yet_is_waited_for(box, poll, monkeypatch):
    monkeypatch.setattr(A, "SENT_LOOK_S", 0)
    monkeypatch.setattr(A, "sent_find", lambda pane, pid, tree: vars(pane).update(
        source=poll.agent, agent=os.getpid()))
    poll.agent.sid = ""
    box.note(box.picture())
    box.take()
    assert poll() == [] and A.opens_unplaced() == ["work"]
    poll.agent.sid = "s1"
    assert [s["group"] for s in poll()] == ["s1t1"] and not A.opens_unplaced()


@pytest.mark.parametrize("sha", [True, False])
def test_what_the_agent_sent_itself_is_there_once(box, poll, sha):
    p = box.picture()
    box.note(p)
    box.take()
    [e] = poll()
    log_ = A.SENT_LOGS["s1"]
    log_.sends["t9"] = {"id": "t9", "agent": "claude", "group": "s1t1", "ts": time.time(), "caption": "",
                        "files": [{"path": str(p), "size": p.stat().st_size, "also": [],
                                   "sha": e["files"][0]["sha"] if sha else ""}]}
    assert [s["id"] for s in poll()] == ["t9"]
    box.note(box.picture(data=PNG + b"another plot, later"))
    box.take()
    assert sorted(s["agent"] for s in poll()) == ["claude", "opened"]


def test_a_codex_command_is_found_by_its_conversation(box, poll):
    box.note(box.picture(), pane="", tmux="", thread=THREAD, chain="9 8 1")
    box.take()
    assert not poll() and not A.opens_unplaced()
    poll.agent.sid = THREAD
    A.SENT_LOGS[THREAD] = A.SentLog(path=Path("/x/c.jsonl"), turn="u1")
    assert [s["group"] for s in poll()] == ["cu1"]
    assert A.opens_all()[0]["srv"] == "77:1000"


def test_off_nothing_is_shown(box, poll, monkeypatch):
    box.note(box.picture())
    box.take()
    monkeypatch.setenv("POCKETTUI_OPENS", "0")
    assert poll() == [] and not A.opens_unplaced() and not A.opens_known()


# ---- noticing --------------------------------------------------------------

@pytest.mark.parametrize("native", [True, False])
def test_a_record_is_noticed_as_it_is_written(box, monkeypatch, native):
    if not native:
        def refused(stop):
            raise OSError("no more watches")
        monkeypatch.setattr(A, "opens_waiter", refused)
        monkeypatch.setattr(A, "SENT_POLL_S", 0.05)
    kicked = threading.Event()
    with A.opens_watching(kicked.set):
        time.sleep(0.2)
        t = time.monotonic()
        box.note(box.picture())
        assert kicked.wait(3)
        assert time.monotonic() - t < 1
        assert box.opened() == ["a.png"]
    until(lambda: not any(t.name == "opens-watch" for t in threading.enumerate()))


def test_records_left_while_the_server_was_down_are_read(box):
    box.note(box.picture())
    kicked = threading.Event()
    with A.opens_watching(kicked.set):
        assert kicked.wait(3) and box.opened() == ["a.png"]


def test_a_server_told_no_takes_the_stand_ins_away(desk, monkeypatch):
    monkeypatch.setenv("POCKETTUI_OPENS", "0")
    with A.opens_watching(lambda: None):
        assert not (A.OPENS_DIR / "bin" / "xdg-open").exists()


def test_the_folders_are_private(desk):
    for d in (A.OPENS_DIR, A.OPENS_DIR / "new", A.OPENS_TMP):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
