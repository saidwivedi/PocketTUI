"""write_all: a long paste reaches the PTY whole.

A single non-blocking os.write to a PTY master takes only what the buffer has
room for, so these drive the real helper against a real PTY whose raw-mode
slave is drained by a thread, and compare what arrives byte for byte.
"""

import asyncio
import os
import pty
import sys
import threading
import time
import tty
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as A  # noqa: E402


def payload(size):
    lines, n = [], 0
    while sum(map(len, lines)) < size:
        lines.append(f"line {n:06d} {'x' * 40}\n".encode())
        n += 1
    return b"".join(lines)[:size]


def run_write(data, delay=0.0, chunks=None):
    master, slave = pty.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    got = bytearray()

    def drain():
        time.sleep(delay)
        while len(got) < len(data):
            got.extend(os.read(slave, 65536))

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        async def go():
            for part in chunks or [data]:
                await asyncio.wait_for(A.write_all(master, part), timeout=30)
        asyncio.run(go())
        reader.join(timeout=30)
    finally:
        os.close(master)
        os.close(slave)
    return bytes(got)


def test_a_200k_frame_arrives_byte_exact():
    data = payload(200_000)
    assert run_write(data) == data


def test_a_slow_reader_still_gets_every_byte():
    data = payload(200_000)
    assert run_write(data, delay=1.0) == data


def test_consecutive_frames_arrive_in_order():
    data = payload(120_000)
    parts = [data[i:i + 30_000] for i in range(0, len(data), 30_000)]
    assert run_write(data, delay=0.3, chunks=parts) == data


def test_a_cancelled_write_leaves_no_writer_on_the_fd():
    master, slave = pty.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    try:
        async def go():
            loop = asyncio.get_running_loop()
            task = asyncio.create_task(A.write_all(master, payload(200_000)))
            await asyncio.sleep(0.2)  # nobody reads: blocked on writability
            assert not task.done()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert not loop.remove_writer(master)
        asyncio.run(go())
    finally:
        os.close(master)
        os.close(slave)


def test_a_closed_fd_raises_oserror():
    # EBADF here; EIO from a hung-up PTY takes the same path in pump_in.
    master, slave = pty.openpty()
    os.close(slave)
    os.close(master)

    async def go():
        await A.write_all(master, b"x")
    try:
        asyncio.run(go())
    except OSError:
        pass
    else:
        raise AssertionError("expected OSError on a closed fd")
