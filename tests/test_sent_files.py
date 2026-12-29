"""Files Claude Code sends the user: found in the conversation logs of a
session's panes, and pushed to its attached clients as "sent" frames.

The log lines are shaped from real ones. Nothing here runs tmux or a Claude:
the pane list, the process tree and the home folder are the test's own.
"""

import asyncio
import json
import os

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
        "id": "t1", "ts": A._restore_iso_utc("2026-12-28T10:00:01.000Z"),
        "caption": "A plot", "files": [
            {"path": CWD + "/out/a.png", "size": 2048, "also": ["out/a.png"]},
            {"path": "/home/user/b.zip", "size": 2048, "also": ["~/b.zip"]},
            {"path": "/data/c.pdf", "size": 2048, "also": []}]}]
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
            out.append([s["id"] for s in m["sends"]])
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
        assert told(att) == [["t1"]]
        sends.append({"id": "t2", "ts": 2, "caption": "", "files": []})
        await asyncio.sleep(0.1)
        assert told(att) == [["t2"]]
        # The device came back to its lingering view on a new socket.
        att.adopt()
        att.live = True
        await asyncio.sleep(0.1)
        assert told(att) == [["t1", "t2"]]
        att.live = False
        await asyncio.sleep(0.05)
        n = len(polls)
        await asyncio.sleep(0.05)
        assert len(polls) == n
        task.cancel()

    asyncio.run(go())


def test_the_capability_is_announced():
    assert A.server_capabilities()["sent_files"] is True
