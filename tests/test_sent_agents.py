"""Pictures Codex makes with its own tool: found in the logs it keeps, and told to the clients of the pane that made them.

The records have the shape of real ones, with text and names made up. As in
test_sent_files.py nothing runs: the panes, the processes and who holds which
lock are the test's own, except where a lock is said to be real.
"""

import fcntl
import json
import os
from pathlib import Path

import pytest

import app as A
from test_sent_files import SID, World, send

T1 = "01a2c208-0000-7000-8000-000000000001"
T2 = "01a2c208-0000-7000-8000-000000000002"
T3 = "01a2c208-0000-7000-8000-000000000003"
AT = 1798551703.0
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


def line(**kw):
    return json.dumps(kw, separators=(",", ":")) + "\n"


def event(payload, n=0):
    ms = int((AT + n) * 1000)
    return line(timestamp="2026-12-29T13:41:43.344Z", ordinal=n, type="event_msg",
                payload={**payload, "completed_at_ms": ms} if "item" in payload else payload)


def meta(sid, cwd, source="vscode"):
    return line(timestamp="2026-12-29T13:41:17.528Z", ordinal=0, type="session_meta",
                payload={"session_id": sid, "id": sid, "cwd": cwd, "source": source,
                         "history_mode": "paginated"})


def human(id_, text="Draw it", n=0):
    return event({"type": "item_completed", "thread_id": T1, "turn_id": "turn", "item": {
        "type": "UserMessage", "id": id_, "content": [{"type": "text", "text": text}]}}, n)


def drawn(path, id_="exec-1", n=0, result="QUJD", **kw):
    return event({"type": "item_completed", "thread_id": T1, "turn_id": "turn", "item": {
        "type": "Extension", "kind": "image_gen.generation", "id": id_,
        "status": "completed", "revisedPrompt": "a long prompt", "result": result,
        "transparentBackground": False, "failure": None, "savedPath": str(path), **kw}}, n)


class Agents(World):
    """World's tmux, with a title and a folder for each pane, and other agents
    than Claude in them. `holds` is who has which conversation's lock."""

    def __init__(self, home, monkeypatch):
        super().__init__(home, monkeypatch)
        self.names, self.titles, self.args = {900002: "codex"}, {}, {}
        self.holds = {1: set()}                    # 1 is Codex's daemon
        self.cwd = str(home / "work")
        os.mkdir(self.cwd)
        monkeypatch.delenv("CODEX_HOME", raising=False)
        monkeypatch.setattr(A, "SENT_CODEX_NAMES", {})
        monkeypatch.setattr(A, "tmux", lambda *a: (0, "".join(
            f"{n}\t{p}\t{self.cwd}\t{self.titles.get(p, 'host')}\n"
            for n, p in self.panes.items())))
        monkeypatch.setattr(A, "restore_open_files", lambda pid: [])
        monkeypatch.setattr(A, "restore_cmdline", lambda pid: self.args.get(pid, "codex"))
        monkeypatch.setattr(A, "sent_locks",
                            lambda pid, folder: (set(self.holds.get(pid, ())), True))
        monkeypatch.setattr(A, "sent_locked", lambda folder, ids: {
            s: pid for pid, held in self.holds.items() for s in held if s in ids})

    def tree(self):
        self.walks += 1
        return {shell: [(pid, self.names.get(pid, "claude"))]
                for shell, pid in self.agents.items()}

    def pane(self, name, shell, agent, kind="codex"):
        self.panes[name], self.agents[shell], self.names[agent] = shell, agent, kind
        self.alive |= {shell, agent}

    def name(self, sid, name):
        p = self.home / ".codex/session_index.jsonl"
        p.parent.mkdir(exist_ok=True)
        with open(p, "a") as fh:
            fh.write(line(id=sid, thread_name=name, updated_at="2026-12-29T13:41:20Z"))

    def title(self, title, shell=900001):
        self.titles[shell] = title

    def rollout(self, sid):
        p = self.home / f".codex/sessions/2026/12/29/rollout-2026-12-29T13-41-17-{sid}.jsonl"
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(meta(sid, self.cwd))
        return p

    def image(self, name="exec-1", sid=T1):
        p = self.home / f".codex/generated_images/{sid}/{name}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(PNG)
        os.utime(p, (AT - 1,) * 2)
        return p

    def draw(self, sid, id_, n=0):
        with open(self.rollout(sid), "a") as fh:
            fh.write(drawn(self.image(id_, sid), id_, n))

    def thread(self, sid, name, id_=None, n=0, by=1):
        """A conversation that is loaded, and what it has drawn."""
        self.name(sid, name)
        self.holds.setdefault(by, set()).add(sid)
        self.rollout(sid)
        if id_:
            self.draw(sid, id_, n)

    def polls(self, n=4, **kw):
        """The ids of the last of `n` polls, by session."""
        for _ in range(n):
            got = self.poll({f"d-{s}": s for s in self.panes}, **kw)
        return {v[2:]: ids for v, ids in got.items()}


@pytest.fixture
def world(tmp_path, monkeypatch):
    return Agents(tmp_path, monkeypatch)


# ---- Codex's log ------------------------------------------------------------

@pytest.fixture
def roll(world):
    return A.SentLog(path=world.rollout(T1))


def add(log, text):
    with open(log.path, "a") as fh:
        fh.write(text)
    A.SENT_AGENTS["codex"].read(log)


def groups(log):
    return [[s["id"] for s in log.sends.values() if s["group"] == g]
            for g in dict.fromkeys(s["group"] for s in log.sends.values())]


def test_a_picture_codex_made_is_a_send(world, roll):
    p = world.image()
    add(roll, human("u1") + drawn(p))
    assert roll.sends == {"exec-1": {
        "id": "exec-1", "agent": "codex", "group": roll.path.stem + "u1", "ts": AT,
        "caption": "", "files": [
            {"path": str(p), "size": len(PNG), "sha": "",
             "also": roll.sends["exec-1"]["files"][0]["also"]}]}}
    assert roll.cwd == world.cwd


def test_its_copy_is_kept(world, roll):
    p = world.image()
    add(roll, drawn(p))
    s = roll.sends["exec-1"]
    A.sent_keep(s, 0)
    p.unlink()
    got = A.sent_now({"id": "exec-1", "i": 0, "path": str(p)}, A.sent_index_read(), {})
    assert got["state"] == "ok" and Path(got["path"]).read_bytes() == PNG


@pytest.mark.parametrize("change", [
    {"status": "failed"}, {"failure": {"message": "no capacity"}}, {"savedPath": None},
    {"savedPath": 7}, {"id": None}, {"id": ["x"]}, {"kind": "sleep"}, {"savedPath": "rel.png"}])
def test_a_generation_that_failed_or_is_not_understood_is_nothing(world, roll, change):
    add(roll, drawn(world.image(), **{"id_" if k == "id" else k: v for k, v in change.items()}))
    assert not roll.sends


def test_only_a_picture_in_codexs_own_folder_counts(world, roll, tmp_path):
    out = tmp_path / "out.png"
    out.write_bytes(PNG)
    inside = world.image().parent
    (inside / "link.png").symlink_to(out)
    (inside / "near.png").symlink_to(inside / "exec-1.png")
    (inside / "dir.png").mkdir()
    (inside / "notes.txt").write_text("x")
    for i, p in enumerate([out, inside / "link.png", inside / "near.png", inside / "dir.png",
                           inside / "notes.txt", f"{inside}/../../../out.png"]):
        add(roll, drawn(p, f"x{i}"))
    assert not roll.sends


def test_one_deleted_since_is_still_told(world, roll):
    p = world.image()
    p.unlink()
    add(roll, drawn(p))
    assert roll.sends["exec-1"]["files"][0]["size"] is None


def test_a_message_of_the_users_starts_a_group_and_injected_context_does_not(world, roll):
    add(roll, human("u1") + drawn(world.image("a"), "a")
        + line(type="response_item", payload={"type": "message", "role": "user",
               "content": [{"type": "input_text", "text": '"UserMessage"'}]})
        + drawn(world.image("b"), "b") + human("u2") + drawn(world.image("c"), "c"))
    assert groups(roll) == [["a", "b"], ["c"]]


def test_turns_repeated_by_a_resume_are_taken_once(world, roll):
    text = (human("u1") + drawn(world.image("a"), "a")
            + human("u2") + drawn(world.image("b"), "b"))
    add(roll, text + text + drawn(world.image("c"), "c"))
    assert groups(roll) == [["a"], ["b", "c"]]


def test_the_older_form_of_the_log(world, roll):
    """image_generation_end and user_message, by Codex's source."""
    def old(id_, **kw):
        return event({"type": "image_generation_end", "call_id": id_, "status": "completed",
                      "result": "QUJD", "saved_path": str(world.image(id_)), **kw})
    said = event({"type": "user_message", "message": "Draw it"})
    add(roll, said + old("a") + said + old("b") + old("a") + old("c", status="failed"))
    assert groups(roll) == [["a"], ["b"]]
    assert roll.sends["a"]["ts"] == A._restore_iso_utc("2026-12-29T13:41:43.344Z")


def test_a_line_of_megabytes_arriving_in_pieces_is_read_about_twice(world, roll, monkeypatch):
    add(roll, "")
    text = drawn(world.image(), result="QUJD" * 750_000)
    parsed, got = [], [0]
    loads = json.loads
    monkeypatch.setattr(A.json, "loads", lambda s, **k: (parsed.append(len(s)), loads(s, **k))[1])

    class Counted:
        def __init__(self, *a):
            self.fh = open(*a)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

        def __getattr__(self, name):
            return getattr(self.fh, name)

        def __iter__(self):
            return iter(self.readline, b"")

        def readline(self):
            data = self.fh.readline()
            got[0] += len(data)
            return data

    monkeypatch.setattr(A, "open", Counted, raising=False)
    for i in range(0, len(text), 100_000):
        assert not roll.sends
        add(roll, text[i:i + 100_000])
    assert list(roll.sends) == ["exec-1"]
    assert got[0] < 2.2 * len(text)
    assert len(parsed) == 1 and parsed[0] < 2000      # none of the base64
    assert roll.offset == roll.path.stat().st_size


# ---- from a pane to Codex's conversation ----------------------------------------

@pytest.mark.parametrize("title, name", [
    ("⠹ Paper boat | work", "Paper boat"), ("Paper boat | work", "Paper boat"),
    ("[ ! ] Action Required | Paper boat | work", "Paper boat"),
    ("● ⠋ Paper  boat | work", "Paper boat"), ("A | B | work", "A | B"),
    ("⠹ work", ""), ("work", ""), ("", ""), ("me@example.net: /srv", "")])
def test_the_name_in_the_title(title, name):
    assert A.sent_codex_title(title) == name


def test_a_long_name_is_cut_in_the_title(world):
    name = "Compare every paper boat on every table there is in the house"
    world.thread(T1, name, "a")
    world.title(f"{name[:45]}... | work")
    assert world.polls() == {"work": ["a"]}


def test_the_one_loaded_conversation_of_the_name_is_the_panes(world):
    world.thread(T1, "Paper boat", "a")
    world.thread(T2, "Paper crane", "b")
    world.name(T3, "Paper boat")                 # not loaded
    world.title("⠹ Paper boat | work")
    assert world.polls() == {"work": ["a"]}
    world.draw(T1, "c", 5)
    world.draw(T2, "d", 6)
    assert world.polls(1) == {"work": ["a", "c"]}


@pytest.mark.parametrize("why", ["unnamed", "unloaded", "elsewhere", "no log", "no index",
                                 "index is a folder", "index is noise", "remote", "server"])
def test_a_pane_that_cannot_be_told_shows_nothing(world, why):
    world.thread(T1, "Paper boat", "a")
    world.title("Paper boat | work")
    index = world.home / ".codex/session_index.jsonl"
    if why == "unnamed":
        world.title("⠹ work")
    elif why == "unloaded":
        world.holds[1].clear()
    elif why == "elsewhere":
        world.rollout(T1).write_text(meta(T1, "/srv/other") + drawn(world.image("a"), "a"))
    elif why == "no log":
        world.rollout(T1).unlink()
    elif why.startswith("no index"):
        index.unlink()
    elif why == "index is a folder":
        index.unlink()
        index.mkdir()
    elif why == "index is noise":
        index.write_text('[1]\nnull\n{"id": 7}\n{"id": "x", "thread_name": "Paper boat"}\n{"id')
    elif why == "remote":
        world.args[900002] = "codex --remote ws://example.net"
    else:
        world.args[900002] = "codex app-server"
    assert world.polls(6) == {"work": []}


def test_two_conversations_of_one_name_show_nothing_until_one_goes(world):
    world.thread(T1, "Paper boat", "a")
    world.thread(T2, "Paper boat", "b")
    world.pane("two", 900011, 900012)
    world.title("Paper boat | work")
    world.title("Paper boat | work", 900011)
    assert world.polls(8) == {"work": [], "two": []}
    del world.panes["two"]
    world.holds[1].discard(T2)
    assert world.polls() == {"work": ["a"]}


def test_a_second_of_the_name_stops_new_pictures_and_takes_none_away(world):
    world.thread(T1, "Paper boat", "a")
    world.title("Paper boat | work")
    world.polls()
    world.thread(T2, "Paper boat", "b")
    world.polls(3)
    world.draw(T1, "c", 5)
    world.draw(T2, "d", 6)
    assert world.polls(4) == {"work": ["a"]}


def test_a_name_in_the_title_before_it_is_in_the_index(world):
    """For a second another conversation of that name is the only one."""
    world.thread(T2, "Paper boat", "other")
    world.holds[1].add(T1)
    world.draw(T1, "mine")
    assert world.polls() == {"work": []}
    world.title("Paper boat | work")
    assert world.polls(1) == {"work": []}
    world.name(T1, "Paper boat")
    for _ in range(6):
        assert world.polls(1) == {"work": []}
    world.name(T1, "Red paper boat")
    world.title("Red paper boat | work")
    assert world.polls() == {"work": ["mine"]}


def test_the_list_follows_a_new_conversation_and_leaves_the_old_one(world):
    world.thread(T1, "Paper boat", "a")
    world.title("Paper boat | work")
    world.polls()
    world.draw(T1, "b", 1)                       # and /new before the next poll
    world.title("⠹ work")
    assert world.polls(1) == {"work": ["a", "b"]}
    # Another pane has gone on with the first one.
    world.pane("two", 900011, 900012)
    world.title("Paper boat | work", 900011)
    world.draw(T1, "c", 2)
    world.thread(T2, "Paper crane", "d", 3)
    world.title("Paper crane | work")
    assert world.polls(6) == {"work": ["a", "b", "d"], "two": ["a", "b", "c"]}


def test_a_codex_that_ended_leaves_its_pictures(world):
    world.thread(T1, "Paper boat", "a")
    world.title("Paper boat | work")
    world.polls()
    world.alive.discard(900002)
    world.agents.clear()
    world.draw(T1, "b", 1)
    assert world.polls(1) == {"work": ["a", "b"]}
    world.draw(T1, "c", 2)                       # resumed somewhere else
    assert world.polls(8) == {"work": ["a", "b"]}


def test_a_process_that_runs_its_conversation_itself_settles_it(world):
    """`codex exec`: no title, and its lock tells it from one of the same name."""
    world.thread(T1, "Paper boat", "a", by=900002)
    world.thread(T2, "Paper boat", "b")
    assert world.polls(1) == {"work": ["a"]}
    world.holds[900002].add(T3)                  # two of them: no telling
    world.rollout(T3)
    world.draw(T1, "c", 1)
    world.polls(4)
    world.draw(T1, "d", 2)
    assert "d" not in world.polls(4)["work"]
    world.rollout(T3).write_text(meta(T3, world.cwd, {"subagent": {"thread_spawn": {}}}))
    assert world.polls(4) == {"work": ["a", "c", "d"]}


def test_an_answer_is_not_asked_for_on_every_poll(world, monkeypatch):
    world.thread(T1, "Paper boat", "a")
    world.title("Paper boat | work")
    asked = []
    real = A.sent_locked
    monkeypatch.setattr(A, "sent_locked", lambda *a: (asked.append(1), real(*a))[1])
    world.polls(20)
    assert len(asked) == 1                       # then only whether it still runs


def told(world):
    return A.sent_poll({"d": "work"}, world.home, world.now)["d"]


# ---- beside Claude -----------------------------------------------------------

@pytest.mark.parametrize("name", ["sent_codex_names", "sent_codex_feed", "sent_locks"])
def test_what_breaks_for_another_agent_costs_claude_nothing(world, monkeypatch, name):
    world.pane("claude", 900011, 900012, "claude")
    world.into(SID, pid=900012)
    world.write(SID, send("t1", "/x/a.png"))
    world.thread(T1, "Paper boat", "a")
    world.title("Paper boat | work")
    monkeypatch.setattr(A, name, lambda *a: 1 / 0)
    assert world.polls(4) == {"work": [], "claude": ["t1"]}


def test_a_session_with_two_agents_has_both(world):
    world.thread(T1, "Paper boat", "a")
    world.title("Paper boat | work")
    world.polls()
    world.names[900003], world.agents[900001] = "claude", 900003
    world.alive ^= {900002, 900003}
    world.into(SID, pid=900003)
    world.write(SID, send("t1", "/x/a.png"))
    world.polls(6)
    assert {s["id"]: s["agent"] for s in told(world)} == {"a": "codex", "t1": "claude"}


# ---- the locks, for real --------------------------------------------------------

@pytest.mark.skipif(not os.path.exists("/proc/locks"), reason="Linux's /proc")
def test_a_lock_held_is_told_from_a_file_only_open(tmp_path):
    ids = [T1, T2, T3]
    files = [open(tmp_path / f"{s}.lock", "w") for s in ids]
    try:
        fcntl.flock(files[0], fcntl.LOCK_EX)
        assert A.sent_locks(os.getpid(), tmp_path) == ({T1}, True)
        assert A.sent_locked(tmp_path, ids) == {T1: os.getpid()}
        assert A.sent_locked(tmp_path, [T2]) == {}
    finally:
        for fh in files:
            fh.close()
    assert A.sent_locked(tmp_path, ids) == {}
    assert A.sent_locks(os.getpid(), tmp_path / "none") == (set(), True)


def test_without_proc_an_answer_is_only_likely(tmp_path, monkeypatch):
    """macOS: lsof has the files, not the locks on them."""
    lock = f"{os.path.realpath(tmp_path)}/{T1}.lock"
    monkeypatch.setattr(A, "restore_open_files", lambda pid: [lock, "/x/y.lock"])
    assert A.sent_locks(2 ** 22 + 7, tmp_path) == ({T1}, False)
