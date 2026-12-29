"""Files Claude Code sends the user: found in the conversation logs of a
session's panes, and pushed to its attached clients as "sent" frames.

The log lines are shaped from real ones. Nothing here runs tmux or a Claude:
the pane list, the process tree and the home folder are the test's own.
"""

import asyncio
import hashlib
import json
import os
import queue
import stat
import threading
import time
from pathlib import Path

import pytest

import app as A

CWD = "/srv/project"
SID = "11111111-aaaa-4bbb-8ccc-000000000001"
SID2 = "11111111-aaaa-4bbb-8ccc-000000000002"


def rec(**kw):
    return json.dumps({"cwd": CWD, "timestamp": "2026-12-28T10:00:00.000Z", **kw}) + "\n"


def call(id_, name="SendUserFile"):
    return rec(type="assistant", message={"role": "assistant", "content": [
        {"type": "tool_use", "id": id_, "name": name, "input": {}}]})


def result(id_, *paths, caption="A plot", at="2026-12-28T10:00:01.000Z", **att):
    return rec(type="user", timestamp=at,
               message={"role": "user", "content": [
                   {"tool_use_id": id_, "type": "tool_result", "content": "delivered"}]},
               toolUseResult={"caption": caption, "attachments": [
                   {"path": p, "size": 2048, "isImage": True, "pathValidated": True, **att}
                   for p in paths]})


def send(id_, *paths, **kw):
    return call(id_) + result(id_, *paths, **kw)


@pytest.fixture
def log_(tmp_path):
    log = A.SentLog(path=tmp_path / "log.jsonl")
    log.path.write_text(rec(type="user", message={"role": "user", "content": "hi"}))
    return log


def add(log, text):
    with open(log.path, "a") as fh:
        fh.write(text)


# ---- the log reader ---------------------------------------------------------

def test_a_send_is_read_with_its_caption_and_every_file(log_, monkeypatch):
    monkeypatch.setenv("HOME", "/home/user")
    add(log_, send("t1", CWD + "/out/a.png", "/home/user/b.zip", "/data/c.pdf"))
    A.sent_read(log_)
    assert list(log_.sends.values()) == [{
        "id": "t1", "agent": "claude", "group": "log", "ts": A._restore_iso_utc("2026-12-28T10:00:01.000Z"),
        "caption": "A plot", "files": [
            {"path": CWD + "/out/a.png", "size": 2048, "sha": "", "also": ["out/a.png"]},
            {"path": "/home/user/b.zip", "size": 2048, "sha": "", "also": ["~/b.zip"]},
            {"path": "/data/c.pdf", "size": 2048, "sha": "", "also": []}]}]
    assert log_.sends["t1"]["ts"] > 0


def test_a_file_whose_upload_failed_is_kept(log_):
    add(log_, send("t1", "/x/a.png", upload_error="too large"))
    A.sent_read(log_)
    assert [f["path"] for f in log_.sends["t1"]["files"]] == ["/x/a.png"]


def test_a_half_written_last_line_waits_for_its_rest(log_):
    text = send("t1", "/x/a.png")
    add(log_, text[:-40])
    A.sent_read(log_)
    assert not log_.sends
    add(log_, text[-40:])
    A.sent_read(log_)
    assert list(log_.sends) == ["t1"]


def test_only_what_was_appended_is_read(log_, monkeypatch):
    fed = []
    real = A.sent_feed
    monkeypatch.setattr(A, "sent_feed", lambda l, line: (fed.append(line), real(l, line)))
    add(log_, send("t1", "/x/a.png"))
    A.sent_read(log_)
    assert len(fed) == 2          # the greeting never reaches json.loads
    A.sent_read(log_)
    assert len(fed) == 2
    add(log_, send("t2", "/x/b.png"))
    A.sent_read(log_)
    assert len(fed) == 4 and list(log_.sends) == ["t1", "t2"]
    assert log_.offset == log_.path.stat().st_size


@pytest.mark.parametrize("replace", [False, True])
def test_a_log_cut_short_or_replaced_is_read_from_its_start(log_, tmp_path, replace):
    add(log_, send("t1", "/x/a.png") + send("t2", "/x/b.png"))
    A.sent_read(log_)
    if replace:
        new = tmp_path / "new"
        new.write_text(send("t1", "/x/a.png") + send("t3", "/x/c.png") + call("t4") * 9)
        os.replace(new, log_.path)
    else:
        log_.path.write_text(send("t3", "/x/c.png"))
    A.sent_read(log_)
    assert list(log_.sends) == ["t1", "t2", "t3"]


def test_what_is_no_send_is_passed_over(log_):
    null = json.loads(result("t2", "/x/a.png"))
    null["toolUseResult"] = None
    add(log_, call("t1", name="FetchMail") + result("t1", "/x/mail.pdf")  # another tool's
              + call("t2") + json.dumps(null) + "\n"                      # a replayed record
              + call("t3") + result("t3")                                 # nothing attached
              + call("t4") + result("t4", "relative.png")
              + '{"attachments" half a record\n[1, "attachments"]\n'
              + result("t5", "/x/never_called.png"))
    A.sent_read(log_)
    assert not log_.sends


def test_an_id_that_is_no_string_names_nothing(log_):
    for bad in ([1], {"a": 1}, 7, None):
        add(log_, call(bad) + result(bad, "/x/a.png"))
    add(log_, send("t1", "/x/a.png"))
    A.sent_read(log_)
    assert list(log_.sends) == ["t1"]


def human(uuid, text="Plot it"):
    return rec(type="user", uuid=uuid, origin={"kind": "human"},
               message={"role": "user", "content": text})


def groups(log):
    A.sent_read(log)
    return [[s["id"] for s in log.sends.values() if s["group"] == g]
            for g in dict.fromkeys(s["group"] for s in log.sends.values())]


def test_what_was_sent_since_the_users_last_message_is_one_group(log_):
    """Only what a person typed starts another: not a background task's or
    another agent's report, a tool result, a compaction or a slash command."""
    text = {"role": "user", "content": "human text"}
    add(log_, human("u1") + send("t1", "/x/a.png")
        + rec(type="user", uuid="n1", origin={"kind": "task-notification"}, message=text)
        + send("t2", "/x/b.png")
        + rec(type="user", uuid="n2", origin={"kind": "peer"}, message=text)
        + rec(type="user", uuid="n3", isMeta=True, message=text)
        + rec(type="user", uuid="n4", isCompactSummary=True, message=text)
        + rec(type="attachment", uuid="n5", attachment={
            "type": "queued_command", "prompt": "done", "origin": {"kind": "task-notification"}})
        + send("t3", "/x/c.png"))
    assert groups(log_) == [["t1", "t2", "t3"]]
    add(log_, human("u2"))
    assert groups(log_) == [["t1", "t2", "t3"]]
    add(log_, send("t4", "/x/d.png"))
    assert groups(log_) == [["t1", "t2", "t3"], ["t4"]]


def test_a_message_typed_while_claude_works_starts_a_group(log_):
    add(log_, human("u1") + send("t1", "/x/a.png")
        + rec(type="attachment", uuid="q1", attachment={
            "type": "queued_command", "prompt": "and b", "origin": {"kind": "human"}})
        + send("t2", "/x/b.png"))
    assert groups(log_) == [["t1"], ["t2"]]


def test_a_resumed_log_keeps_its_groups(log_):
    text = human("u1") + send("t1", "/x/a.png") + human("u2") + send("t2", "/x/b.png")
    add(log_, text + text)
    assert groups(log_) == [["t1"], ["t2"]]
    add(log_, human("u3") + send("t3", "/x/c.png"))
    assert groups(log_) == [["t1"], ["t2"], ["t3"]]


def test_a_resumed_conversation_repeats_its_sends_once(log_):
    add(log_, send("t1", "/x/a.png") + send("t1", "/x/a.png"))
    A.sent_read(log_)
    assert list(log_.sends) == ["t1"]


def test_a_missing_log_is_looked_for_again(log_):
    log_.path.unlink()
    A.sent_read(log_)
    assert log_.path is None


# ---- from a session to its logs -----------------------------------------------

class World:
    """A tmux with one pane per session, a Claude under each pane's shell."""

    def __init__(self, home, monkeypatch):
        self.home, self.now, self.walks = home, 100.0, 0
        self.panes = {"work": 900001}
        self.agents = {900001: 900002}
        self.alive = {900001, 900002}
        (home / ".claude/sessions").mkdir(parents=True)
        (home / ".claude/projects/-srv-project").mkdir(parents=True)
        monkeypatch.setattr(A, "SENT_LOGS", {})
        monkeypatch.setattr(A, "SENT_PANES", {})
        monkeypatch.setattr(A, "tmux", lambda *a: (0, "".join(
            f"{n}\t{p}\n" for n, p in self.panes.items())))
        monkeypatch.setattr(A, "restore_process_tree", self.tree)
        monkeypatch.setattr(A.os, "kill", self.kill)

    def tree(self):
        self.walks += 1
        return {shell: [(pid, "claude")] for shell, pid in self.agents.items()}

    def kill(self, pid, sig):
        assert sig == 0
        if pid not in self.alive:
            raise ProcessLookupError

    def into(self, sid, pid=900002):
        (self.home / f".claude/sessions/{pid}.json").write_text(
            json.dumps({"pid": pid, "sessionId": sid, "cwd": CWD}))

    def write(self, sid, text):
        with open(self.home / f".claude/projects/-srv-project/{sid}.jsonl", "a") as fh:
            fh.write(text)

    def poll(self, views=None, after=1.5):
        self.now += after
        got = A.sent_poll({"device-1-work": "work"} if views is None else views,
                          self.home, self.now)
        return {v: [s["id"] for s in sends] for v, sends in got.items()}


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_a_session_gives_the_sends_of_its_claude(world):
    world.into(SID)
    world.write(SID, send("t1", "/x/a.png"))
    assert world.poll() == {"device-1-work": ["t1"]}
    world.write(SID, send("t2", "/x/b.png"))
    assert world.poll() == {"device-1-work": ["t1", "t2"]}
    assert world.walks == 1       # the process is known: its file is re-read


def test_a_new_conversation_under_the_same_process_is_followed(world):
    """/clear gives the running process another id and another log. The cards
    of the one before are still in the scrollback, so its sends stay."""
    world.into(SID)
    world.write(SID, send("t1", "/x/a.png"))
    world.poll()
    world.into(SID2)
    world.write(SID2, send("t2", "/x/b.png", at="2026-12-28T11:00:00.000Z"))
    assert world.poll() == {"device-1-work": ["t1", "t2"]}


def test_a_claude_that_ended_is_looked_for_again_but_not_on_every_poll(world):
    world.into(SID)
    world.poll()
    world.alive.discard(900002)
    world.agents.clear()
    for _ in range(8):
        world.poll()
    assert 2 <= world.walks <= 4
    world.agents[900001] = 900003
    world.alive.add(900003)
    world.into(SID2, pid=900003)
    world.write(SID2, send("t2", "/x/b.png"))
    assert world.poll(after=A.SENT_LOOK_S) == {"device-1-work": ["t2"]}


def test_a_log_that_breaks_the_reader_costs_no_other_session(world, monkeypatch):
    world.panes["other"] = 900011
    world.agents[900011] = 900012
    world.alive |= {900011, 900012}
    world.into(SID)
    world.into(SID2, pid=900012)
    world.write(SID, send("t1", "/x/a.png"))
    world.write(SID2, send("t2", "/x/b.png"))
    real = A.sent_feed

    def feed(log, line):
        if log.path.stem == SID:
            raise TypeError("unhashable type")
        real(log, line)
    monkeypatch.setattr(A, "sent_feed", feed)
    views = {"device-1-work": "work", "device-1-other": "other"}
    assert world.poll(views) == {"device-1-work": [], "device-1-other": ["t2"]}
    # And the log itself goes on after the line it broke on.
    monkeypatch.setattr(A, "sent_feed", real)
    world.write(SID, send("t3", "/x/c.png"))
    assert "t3" in world.poll(views)["device-1-work"]


def test_only_watched_sessions_are_read(world):
    world.panes["other"] = 900011
    world.agents[900011] = 900012
    world.alive |= {900011, 900012}
    world.into(SID)
    world.into(SID2, pid=900012)
    world.write(SID, send("t1", "/x/a.png"))
    world.write(SID2, send("t2", "/x/b.png"))
    assert world.poll() == {"device-1-work": ["t1"]}
    assert list(A.SENT_LOGS) == [SID]
    assert world.poll({"device-1-other": "other"}) == {"device-1-other": ["t2"]}


def test_a_pane_that_went_is_forgotten(world):
    world.into(SID)
    world.write(SID, send("t1", "/x/a.png"))
    world.poll()
    world.panes.clear()
    assert world.poll() == {"device-1-work": []}
    assert not A.SENT_LOGS and not A.SENT_PANES


# ---- to the client ------------------------------------------------------------

def test_every_client_is_told_once_per_connection(monkeypatch):
    sends = [{"id": "t1", "ts": 1, "caption": "", "files": []}]
    now = [100.0]
    monkeypatch.setattr(A.time, "time", lambda: now[0])
    polls = []
    monkeypatch.setattr(A, "SENT_POLL_S", 0.01)
    monkeypatch.setattr(A, "SENT_KICK", None)
    monkeypatch.setattr(A, "ATTACHED", {})
    monkeypatch.setattr(A, "sent_poll", lambda views: (
        polls.append(dict(views)), {v: list(sends) for v in views})[1])

    def told(att):
        out = []
        while not att.out.empty():
            m = json.loads(att.out.get_nowait())
            assert m["type"] == "sent"
            out.append([(s["id"], s["live"]) for s in m["sends"]])
        return out

    async def go():
        task = asyncio.create_task(A.sent_loop())
        await asyncio.sleep(0.05)
        assert not polls          # nobody attached: no work at all
        att = A.Attachment(0, -1, asyncio.Queue(), session="work", dev="1")
        att.live = True
        A.ATTACHED["device-1-work"] = att
        await asyncio.sleep(0.1)
        assert polls[0] == {"device-1-work": "work"}
        # Made before the client was there, so nothing for it to act on.
        assert told(att) == [[("t1", False)]]
        sends.append({"id": "t2", "ts": 102, "caption": "", "files": []})
        await asyncio.sleep(0.1)
        assert told(att) == [[("t2", True)]]
        # The device came back to its lingering view on a new socket.
        now[0] = 200.0
        att.adopt()
        att.live = True
        await asyncio.sleep(0.1)
        assert told(att) == [[("t1", False), ("t2", False)]]
        sends.append({"id": "t3", "ts": 201, "caption": "", "files": []})
        await asyncio.sleep(0.1)
        assert told(att) == [[("t3", True)]]
        att.live = False
        await asyncio.sleep(0.05)
        n = len(polls)
        await asyncio.sleep(0.05)
        assert len(polls) == n
        task.cancel()

    asyncio.run(go())


def test_the_capability_is_announced():
    assert A.server_capabilities()["sent_files"] is True


# ---- the copies -----------------------------------------------------------------

class Kept:
    """Files sent, and the store their copies go to. `send` is what sent_feed
    makes of one send, with the hash a recent log has unless `sha` is given."""

    def __init__(self, tmp_path):
        self.dir, self.n = tmp_path / "work", 0
        self.dir.mkdir()

    def file(self, name="plot.png", data=b"first", age=10):
        p = self.dir / name
        p.write_bytes(data)
        os.utime(p, (time.time() - age,) * 2)
        return p

    def send(self, p, sha=None, ts=None):
        self.n += 1
        data = p.read_bytes()
        return {"id": f"t{self.n}", "ts": time.time() if ts is None else ts, "files": [
            {"path": str(p), "size": len(data),
             "sha": hashlib.sha256(data).hexdigest() if sha is None else sha}]}

    def where(self, s, **q):
        return A.sent_now({"id": s["id"], "i": 0, "path": s["files"][0]["path"], **q},
                          A.sent_index_read(), {s["id"]: s})

    def copies(self):
        return sorted(p.name for p in A.SENT_DIR.glob("*/*"))


@pytest.fixture
def kept(tmp_path):
    return Kept(tmp_path)


def modes(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def test_a_copy_outlives_an_overwritten_and_a_deleted_original(kept):
    p = kept.file()
    s = kept.send(p)
    A.sent_keep(s, 0)
    got = kept.where(s)
    copy = Path(got["path"])
    assert got["state"] == "ok" and copy != p and copy.name == "plot.png"
    p.write_bytes(b"second")
    assert kept.where(s) == got and copy.read_bytes() == b"first"
    p.unlink()
    assert kept.where(s) == got
    assert modes(A.SENT_DIR) == modes(copy.parent) == 0o700
    assert modes(copy) == modes(A.SENT_DIR / "index.json") == 0o600
    assert not list(A.SENT_DIR.glob(".copy-*"))


def test_a_file_already_overwritten_is_not_kept_as_what_was_sent(kept):
    p = kept.file()
    s = kept.send(p)
    kept.file(data=b"fi_st")          # the same size, and older than the send
    A.sent_keep(s, 0)
    assert not kept.copies()
    p.write_bytes(b"longer")
    assert kept.where(s) == {"path": str(p), "state": "changed"}
    p.unlink()
    assert kept.where(s) == {"path": str(p), "state": "gone"}


@pytest.mark.parametrize("change,copied", [
    (lambda p: None, True),
    (lambda p: p.write_bytes(b"longer"), False),
    (lambda p: os.utime(p, (time.time() + 5,) * 2), False)])
def test_without_a_hash_size_and_age_decide(kept, change, copied):
    p = kept.file()
    s = kept.send(p, sha="")
    change(p)
    A.sent_keep(s, 0)
    assert kept.copies() == (["plot.png"] if copied else [])
    # And a send with no time to compare with is never copied.
    s = kept.send(kept.file("b.png"), sha="", ts=0)
    A.sent_keep(s, 0)
    assert "b.png" not in kept.copies()


@pytest.mark.parametrize("sha", [None, ""])
def test_a_file_written_while_it_is_copied_is_not_kept(kept, monkeypatch, sha):
    p = kept.file(data=b"a" * (3 << 20))
    s = kept.send(p, sha=sha)

    def nap(_):          # an idle copy sleeps between the pieces it reads
        with open(p, "r+b") as fh:
            fh.seek(-1, 2)
            fh.write(b"b")
    monkeypatch.setattr(A.time, "sleep", nap)
    A.sent_keep(s, 0, idle=True)
    assert not kept.copies() and not list(A.SENT_DIR.glob(".copy-*"))


def test_a_copy_that_takes_too_long_is_given_up(kept, monkeypatch):
    s = kept.send(kept.file())
    monkeypatch.setattr(A, "SENT_COPY_S", -1)
    A.sent_keep(s, 0)
    assert not kept.copies() and not list(A.SENT_DIR.glob(".copy-*"))


def test_the_same_content_is_stored_once(kept):
    a, b = kept.file("a.png"), kept.file("b.png")
    sends = [kept.send(a), kept.send(b), kept.send(a)]
    for s in sends:
        A.sent_keep(s, 0)
    paths = [Path(kept.where(s)["path"]) for s in sends]
    assert [p.name for p in paths] == ["a.png", "b.png", "a.png"]
    assert len({os.stat(p).st_ino for p in paths}) == 1
    assert len(A.sent_index_read()["files"]) == 1


def test_the_oldest_copies_make_room(kept, monkeypatch):
    monkeypatch.setattr(A, "SENT_KEEP_BYTES", 10)
    now, sends = time.time(), []
    for n, ago in ((1, 30), (2, 40), (3, 20)):
        sends.append(kept.send(kept.file(f"{n}.png", bytes([n]) * 4, age=90), ts=now - ago))
    stray = A.SENT_DIR / "mine.txt"
    A.sent_keep(sends[0], 0)
    stray.write_text("not ours")
    beside = Path(kept.where(sends[0])["path"]).parent / "mine.txt"
    beside.write_text("not ours")
    for s in sends[1:]:
        A.sent_keep(s, 0)
    assert kept.copies() == ["1.png", "3.png", "mine.txt"]   # the second was the oldest
    A.sent_keep(kept.send(kept.file("4.png", b"4444", age=90), ts=now - 10), 0)
    assert kept.copies() == ["3.png", "4.png", "mine.txt"]
    assert stray.exists() and beside.exists()                # only what it wrote
    assert (kept.dir / "1.png").exists() and (kept.dir / "2.png").exists()
    # One older than everything kept is not worth a newer one, nor tried again.
    old = kept.send(kept.file("5.png", b"5555", age=90), ts=now - 60)
    A.sent_keep(old, 0)
    assert kept.copies() == ["3.png", "4.png", "mine.txt"]
    assert A.sent_index_read()["sends"]["t5/0"] == ""


def test_a_file_too_big_stays_where_it_is(kept, monkeypatch):
    monkeypatch.setattr(A, "SENT_KEEP_FILE", 4)
    s = kept.send(kept.file())
    A.sent_keep(s, 0)
    assert not kept.copies() and kept.where(s)["path"] == s["files"][0]["path"]


def test_no_link_leads_out_of_the_store(kept, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "plot.png").write_bytes(b"theirs")
    s = kept.send(kept.file())
    A.sent_keep(s, 0)
    home = Path(kept.where(s)["path"]).parent
    # The copy's folder replaced by a link, then the copy itself.
    (home / "plot.png").unlink()
    home.rmdir()
    home.symlink_to(outside)
    assert kept.where(s)["path"] == s["files"][0]["path"]
    with A.sent_index() as idx:
        A.sent_drop(idx, home.name)
    assert (outside / "plot.png").read_bytes() == b"theirs"
    home.unlink()
    A.sent_keep(kept.send(kept.file()), 0)
    (home / "plot.png").unlink()
    (home / "plot.png").symlink_to(outside / "plot.png")
    with A.sent_index() as idx:
        A.sent_drop(idx, home.name)
    assert (outside / "plot.png").read_bytes() == b"theirs"


def test_a_store_that_is_a_link_is_not_used(kept, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    A.SENT_DIR.symlink_to(outside)
    old = outside / ".copy-x"
    old.write_text("theirs")
    os.utime(old, (1, 1))
    A.sent_keep(kept.send(kept.file()), 0)
    A.sent_sweep()
    assert os.listdir(outside) == [".copy-x"]


def test_a_page_is_opened_beside_its_pictures_while_it_is_the_same(kept):
    p = kept.file("report.html")
    s = kept.send(p, ts=time.time() - 1)
    A.sent_keep(s, 0)
    assert kept.where(s, beside=True) == {"path": str(p), "state": "ok"}
    p.write_bytes(b"other")
    assert Path(kept.where(s, beside=True)["path"]).read_bytes() == b"first"
    p.unlink()
    assert Path(kept.where(s, beside=True)["path"]).read_bytes() == b"first"


def test_old_sends_wait_for_nobody_and_hold_up_nothing(kept, monkeypatch):
    """The news go ahead of what a first read of the log finds, and a read that
    hangs costs its own copy only."""
    monkeypatch.setattr(A, "SENT_TRIED", set())
    monkeypatch.setattr(A, "SENT_JOBS", {})
    monkeypatch.setattr(A, "SENT_COPY_S", -4.9)
    done, hang = queue.SimpleQueue(), threading.Event()

    def keep(send, i, idle=False):
        if send["id"] == "hangs":
            hang.wait()
        done.put((send["id"], i, idle))
    monkeypatch.setattr(A, "sent_keep", keep)
    now, two = time.time(), [{}, {}]
    sends = [{"id": "old", "ts": now - 999, "files": two}, {"id": "hangs", "ts": now, "files": [{}]},
             {"id": "new", "ts": now, "files": [{}]}]
    A.sent_keep_all(sends[1:2])
    A.sent_keep_all(sends)
    A.sent_keep_all(sends)
    got = sorted(done.get(timeout=5) for _ in range(3))
    assert got == [("new", 0, False), ("old", 0, True), ("old", 1, True)]
    hang.set()
    assert done.get(timeout=5)[0] == "hangs" and done.empty()


def test_the_route_answers_in_order_and_refuses_what_is_no_list(kept, monkeypatch):
    s = kept.send(kept.file())
    A.sent_keep(s, 0)
    log = A.SentLog()
    log.sends = {s["id"]: s}
    monkeypatch.setattr(A, "SENT_LOGS", {"c": log})
    p = s["files"][0]["path"]
    out = json.loads(A.api_sent_files({"files": [
        {"id": "other", "i": 0, "path": p}, {"id": s["id"], "i": 0, "path": p},
        {"id": [1], "i": {}, "path": p + ".gone"}]}).body)["files"]
    assert [f["state"] for f in out] == ["ok", "ok", "gone"]
    assert out[0]["path"] == p and out[1]["path"] != p
    assert A.api_sent_files({"files": "x"}).status_code == 400


def test_a_copy_opens_like_any_file_and_is_not_written_to(kept):
    s = kept.send(kept.file())
    A.sent_keep(s, 0)
    copy = kept.where(s)["path"]
    link = json.loads(A.api_file_link(copy).body)["url"]
    assert "signed_file" in link
    assert b'"plot.png"' in A.api_fs_download_link(copy).body
    r = A.api_fs_write({"path": copy, "content": "x", "hash": A.fs_hash(b"first")})
    assert r.status_code == 403 and Path(copy).read_bytes() == b"first"
    # Nothing under /api without the pairing token but the signed links.
    assert not any("sent" in p for p in A.SIGNED_PATHS)
