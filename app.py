#!/usr/bin/env python3
"""PocketTUI — phone-facing tmux terminal.

Serves a single-page mobile web app that lists the computer's tmux sessions
and attaches to them over a WebSocket-bridged PTY. Reached both directly at
http://<host>:5560/ and behind `tailscale serve` at https://<host>/pockettui/,
so every URL the frontend uses is relative — the proxy strips the /pockettui
prefix and this server always sees paths rooted at /.

Attach uses a *grouped* session (tmux new-session -t <target>): the phone gets
an independent view of the same windows, so attaching from the phone never
resizes or detaches the client already attached on the laptop. Each device gets
its own view, named <device>-<target>, so two phones can watch one session at
once; the views hide themselves from the session list by being grouped clones,
are killed when their device lets go, and any left over from an earlier run of
this server are swept away at start.
"""

import argparse
import array
import asyncio
import base64
import calendar
import concurrent.futures
import ctypes
import dataclasses
import errno
import fcntl
import getpass
import hashlib
import hmac
import http.cookiejar
import importlib
import ipaddress
import itertools
import json
import math
import mimetypes
import os
import pty
import queue
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import wave
import weakref
import zipfile
import zlib
from contextlib import asynccontextmanager, contextmanager
from html import escape as html_escape
from html.parser import HTMLParser
from pathlib import Path

from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (FileResponse, JSONResponse, Response,
                               StreamingResponse)
from starlette.requests import ClientDisconnect
import uvicorn

import qrcodegen
import resolver

HERE = Path(__file__).resolve().parent
HTML_PATH = HERE / "mobile_app.html"
VENDOR_DIR = HERE / "vendor"
TOKEN_PATH = HERE / ".token"
VOICE_DIR = HERE / "voice"
# Stamped into the tarball by deploy_cloudflare.sh. Absent from a git checkout
# and from installs made before versioning existed, which reads as "unknown".
VERSION_PATH = HERE / "VERSION"
# Written while the server runs and removed when it stops, so the installer can
# tell "never started" from "started and died" from "alive but not answering".
RUNTIME_PATH = HERE / "runtime.json"
# install.sh's own record of the last update: running, ok, rolled_back, failed.
# The phone cannot watch an install that restarts the service under it, so the
# verdict has to survive on disk for it to read back afterwards.
UPDATE_STATE_PATH = HERE / "update-state.json"


def installed_version() -> str:
    """Which build this install is, or "" when nothing stamped it.

    Read rather than cached: `pockettui update` rewrites the file under a
    running service, and the answer that matters is the one on disk now. Both
    the shell's version stamp and /api/version come through here, so the page
    can never name a different build from the API it is asking.
    """
    try:
        return VERSION_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# Cache-busting stamp, injected into the HTML/sw at serve time. Bumping on every
# server start is what makes iOS drop the old PWA shell after a redeploy.
CACHE_VERSION = time.strftime("%Y%m%d-%H%M%S")

# A device name from the client, which becomes part of a tmux session name
# (<device>-<target>). Anything else is treated as absent rather than rejected,
# so a client that sends nothing still gets the single-view behaviour below.
DEV_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,15}$")

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Run the pane watcher for the server's lifetime.

    The watcher (see "Pane watcher & notifications" below) is the one piece of
    this server that acts without a request to answer, so it lives as a task
    the lifespan owns: started once the app is up, cancelled — and awaited, so
    a mid-tick capture finishes cleanly — on the way down. The way down also
    takes any PTY still lingering without a socket (see linger_pty), which has
    no handler of its own to notice the shutdown.
    """
    task = asyncio.create_task(watcher_loop())
    ping_task = asyncio.create_task(ping_loop())
    sent_task = asyncio.create_task(sent_loop())
    try:
        yield
    finally:
        ping_task.cancel()
        sent_task.cancel()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # Every session's scrollback as it stands, so a reboot that follows
        # this stop loses nothing the watcher had not saved yet.
        try:
            await asyncio.to_thread(restore_save_all)
        except Exception as e:  # noqa: BLE001
            log(f"restore: shutdown save failed: {e!r}")
        await shutdown_full_browser()
        await reap_lingering()


app = FastAPI(title="PocketTUI", lifespan=lifespan)

# ---------------------------------------------------------------------------
# Pairing token
# ---------------------------------------------------------------------------
# This server bridges a full shell to anything that can reach it, and it binds
# beyond loopback by default, so every data route is gated on a shared secret.
# The token is short enough to retype on a phone (10 base32 chars, ~50 bits),
# which only stays safe because guessing is throttled — see AuthLimiter.

TOKEN_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"  # RFC4648 base32
TOKEN_LEN = 10
TOKEN_RE = re.compile(f"^[{TOKEN_ALPHABET}]{{{TOKEN_LEN}}}$")

# The header carries it rather than a cookie: allow_origins=["*"] plus a cookie
# the browser attaches automatically would let any page in the world drive this
# shell. A header has to be set deliberately by our own frontend.
TOKEN_HEADER = "X-PocketTUI-Token"

# The shell itself must load unauthenticated — it is what prompts for the token.
# Only the routes that read or touch the machine are gated.
GATED_PREFIXES = ("/api/",)

# The gated paths that answer without the header: signed links, which the
# browser fetches for itself — as a plain navigation, or as a tag's own media
# load — and neither can carry one. Their query string is the credential
# instead — see api_fs_signed_download and api_signed_file.
SIGNED_PATHS = ("/api/fs/signed_download", "/api/signed_file")

# The same exemption for the rendered-page route, which cannot be an exact
# match: the file it serves is spelled out in the URL path so that a relative
# link inside the page resolves to its sibling here — see api_fs_render_link.
SIGNED_PREFIXES = ("/api/fs/site/",)


def normalize_token(raw: str) -> str:
    """Canonical form of a typed token, or "" if it is not one.

    The user sees XXXXX-XXXXX but may retype it without the dash, in lower case,
    or with the whitespace a phone keyboard adds; all of those are the same
    token. Anything that is not 10 base32 characters after that is not a token
    at all, which is what lets a malformed .token file read as simply absent.
    """
    text = re.sub(r"[\s-]", "", str(raw or "")).upper()
    # 0 and 1 are excluded from the alphabet as look-alikes, so a typed 0 or 1
    # can only be a misread O or I — map rather than reject.
    text = text.replace("0", "O").replace("1", "I")
    return text if TOKEN_RE.match(text) else ""


def format_token(token: str) -> str:
    """Group the canonical form as XXXXX-XXXXX — far easier to read off a screen."""
    return f"{token[:5]}-{token[5:]}"


def pair_payload(address: str | None, token: str) -> str:
    """The body of a #pair= fragment: base64url JSON, padding stripped.

    One definition for the two places that hand a phone its pairing: the
    installer's QR at the end of a fresh install, and /api/pair_qr.svg for a
    device that is already paired. "a" is the address exactly as the settings
    sheet's field expects it, with no scheme forced (normalizeBackend adds
    one), and is left out entirely when the backend serves the shell itself —
    there the phone is already on the right origin and only the code is new.
    """
    payload = {"v": 1, "t": token}
    if address:
        payload["a"] = address
    enc = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).rstrip(b"=")
    return enc.decode()


def pair_url(shell_base: str, address: str | None, token: str) -> str:
    """The whole link a QR carries: the shell's URL with the payload behind #.

    A fragment rather than a query parameter so the secret never leaves the
    browser: it is not sent to the server that serves the shell, and it is not
    written into a proxy's access log.
    """
    return shell_base + "#pair=" + pair_payload(address, token)


def qr_svg(text: str, border: int = 4) -> str:
    """`text` as a self-contained QR SVG.

    Every dark module is one subpath of a single <path>, which keeps the
    document small enough to hand back on every Settings open, and the whole
    thing references nothing outside itself so it renders from a blob: URL.
    The white rect is the quiet zone as much as the background: a QR read off a
    dark-themed screen needs the light border to be actually light.
    """
    qr = qrcodegen.QrCode.encode_text(text, qrcodegen.QrCode.Ecc.MEDIUM)
    size = qr.get_size()
    dim = size + border * 2
    modules = " ".join(
        f"M{x + border},{y + border}h1v1h-1z"
        for y in range(size)
        for x in range(size)
        if qr.get_module(x, y)
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path d="{modules}" fill="#000000"/>'
        f'</svg>'
    )


def generate_token() -> str:
    """A fresh token. `secrets`, not `random`: this is the only thing guarding a shell."""
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(TOKEN_LEN))


def read_token() -> str:
    """The token on disk, or "" if there is none that is usable.

    A file we cannot read, or one holding something that is not a token, is
    treated as absent rather than as an error: the caller's job is to refuse to
    start either way, and the message it prints is the same.
    """
    try:
        return normalize_token(TOKEN_PATH.read_text(encoding="utf-8"))
    except OSError:
        return ""


def write_token(token: str) -> None:
    """Write the canonical token 0600.

    The mode is set before the secret is written, so it is never briefly
    world-readable on a shared machine.
    """
    fd = os.open(TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    os.chmod(TOKEN_PATH, 0o600)


# Set by main() before uvicorn starts. None means --no-auth: every gate below
# short-circuits open, which main() only permits on a loopback bind.
AUTH_TOKEN: str | None = None


def token_ok(candidate: str) -> bool:
    """Whether `candidate` is the pairing token.

    compare_digest rather than ==, so the number of leading characters a guess
    got right cannot be read off the response time.
    """
    if AUTH_TOKEN is None:
        return True
    return hmac.compare_digest(normalize_token(candidate), AUTH_TOKEN)


# ---------------------------------------------------------------------------
# Guess throttling
# ---------------------------------------------------------------------------

class AuthLimiter:
    """Exponential backoff on failed token attempts, per source IP and overall.

    ~50 bits of token is only out of reach while an attacker gets a bounded
    number of tries per second; unthrottled, a LAN peer could walk the space.
    After FREE_TRIES failures an IP is locked out for a doubling delay, so a
    sustained attack costs exponentially more wall-clock time than it gains.

    The global counter exists because the per-IP one is trivially sidestepped
    from a botnet or a spoofable v6 range: it applies the same backoff to the
    server as a whole once failures pile up regardless of where they came from.
    Its allowance is looser so that one attacker cannot cheaply lock out the
    legitimate phone — the per-IP limit is the sharp one.
    """

    FREE_TRIES = 5
    GLOBAL_FREE_TRIES = 50
    BASE_DELAY = 1.0
    MAX_DELAY = 300.0
    # A quiet IP is forgotten, so a phone that mistyped its token last week is
    # not still serving a penalty — and the table cannot grow without bound.
    FORGET_AFTER = 3600.0

    def __init__(self) -> None:
        self.failures: dict[str, tuple[int, float]] = {}
        self.global_failures = 0
        self.global_blocked_until = 0.0

    def _delay(self, count: int, free: int) -> float:
        over = count - free
        if over <= 0:
            return 0.0
        return min(self.BASE_DELAY * (2 ** (over - 1)), self.MAX_DELAY)

    def _prune(self, now: float) -> None:
        for key, (_, last) in list(self.failures.items()):
            if now - last > self.FORGET_AFTER:
                del self.failures[key]

    def blocked_for(self, ip: str) -> float:
        """Seconds this source must wait, or 0 if it may try now."""
        now = time.monotonic()
        self._prune(now)
        wait = max(0.0, self.global_blocked_until - now)
        entry = self.failures.get(ip)
        if entry is not None:
            count, last = entry
            wait = max(wait, last + self._delay(count, self.FREE_TRIES) - now)
        return max(0.0, wait)

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        count = self.failures.get(ip, (0, 0.0))[0] + 1
        self.failures[ip] = (count, now)
        self.global_failures += 1
        self.global_blocked_until = now + self._delay(
            self.global_failures, self.GLOBAL_FREE_TRIES)

    def record_success(self, ip: str) -> None:
        """Clear this source's penalty — the holder of the token is not an attacker.

        The global counter is also relieved, otherwise a long-running server
        would drift into permanent backoff on accumulated typos alone.
        """
        self.failures.pop(ip, None)
        self.global_failures = 0
        self.global_blocked_until = 0.0


LIMITER = AuthLimiter()


class RateLimiter:
    """Fixed-window request throttle, per (bucket, source IP).

    AuthLimiter guards the token; this guards everything an *authenticated*
    caller can do too fast — a stuck client retry loop creating sessions, or a
    page of image links hammering /api/file. Same construction as its
    neighbour: a dict, time.monotonic, and pruning on use, no external deps.

    A bucket names one class of endpoint, so heavy legitimate traffic on one
    (file serving) can never starve another (session mutation) of its own
    allowance. Windows are fixed rather than sliding: the count starts with a
    bucket's first request and the whole bucket forgets WINDOW seconds later,
    which is coarse but cheap and plenty for limits this size.
    """

    WINDOW = 60.0

    def __init__(self) -> None:
        # (bucket, ip) -> (count, window start)
        self.counts: dict[tuple[str, str], tuple[int, float]] = {}

    def allow(self, bucket: str, ip: str, limit: int) -> float:
        """Seconds this caller must wait, or 0.0 if the request may run now."""
        now = time.monotonic()
        for key, (_, started) in list(self.counts.items()):
            if now - started >= self.WINDOW:
                del self.counts[key]
        key = (bucket, ip)
        count, started = self.counts.get(key, (0, now))
        if count >= limit:
            return max(0.0, started + self.WINDOW - now)
        self.counts[key] = (count + 1, started)
        return 0.0


RATE = RateLimiter()

# Per-minute allowances. Session mutation (create/kill/rename) is something a
# human does a few times an hour; the file route serves every image link on a
# busy screen, so it gets room to breathe.
RATE_SESSION_MUTATE = 20
RATE_FILE = 120


def throttled(bucket: str, limit: int, request: Request) -> Response | None:
    """The 429 this request has earned, or None if it may proceed.

    Called at the top of a handler, so only requests that already passed the
    auth middleware are ever counted. The IP comes from the connection itself,
    for the reason peer_ip() gives.
    """
    wait = RATE.allow(bucket, peer_ip(request.scope.get("client")), limit)
    if wait <= 0:
        return None
    retry = max(1, math.ceil(wait))
    return no_store(JSONResponse(
        {"error": "rate_limited", "retry_after": retry},
        status_code=429, headers={"Retry-After": str(retry)}))


def peer_ip(scope_client) -> str:
    """The address the connection actually came from.

    Deliberately not X-Forwarded-For: that header is set by whoever is calling,
    so trusting it would let an attacker mint a fresh rate-limit bucket per
    guess simply by varying it.
    """
    return scope_client[0] if scope_client else "unknown"


# What each refusal reason means to the person holding the phone. The 401 body
# carries one so the shell can say something true about *this* refusal instead
# of its own generic guess. Deliberately nothing about the filesystem: an
# unauthenticated caller learns only what they already know, that they typed
# the wrong code or typed it too often.
AUTH_HINTS = {
    "bad token": (
        "The pairing code did not match the one on the computer. Re-run the "
        "installer to see it again, or run app.py --rotate-token for a new one."
    ),
    "too many attempts": (
        "Too many wrong codes from this device. Wait a minute and try again."
    ),
}


def check_auth(candidate: str, ip: str, where: str) -> tuple[bool, str]:
    """Throttled token check. Returns (ok, reason) — reason is empty when ok.

    Single place for the sequence every entry point needs: refuse outright while
    a source is backing off, verify, then either forgive or penalise it.
    """
    if AUTH_TOKEN is None:
        return True, ""
    wait = LIMITER.blocked_for(ip)
    if wait > 0:
        log(f"auth blocked {where} ip={ip} retry-after={wait:.0f}s")
        return False, "too many attempts"
    if token_ok(candidate):
        LIMITER.record_success(ip)
        return True, ""
    LIMITER.record_failure(ip)
    log(f"auth fail {where} ip={ip}")
    return False, "bad token"


# The proxy's own path shape, token-agnostic: `/b/<token>/h|s/` anywhere in a
# path. The read browse_peel makes, without the prefix arithmetic, because a
# Referer is an absolute URL and all that matters is whether the page that sent
# it was served by this proxy.
_BROWSE_REFERER = re.compile(r"/b/[^/]+/[hs]/")


def browse_referer_is_proxied(referer: str) -> bool:
    """Whether this request was made by a page this proxy served.

    The browser sets Referer itself and a page cannot forge it, so a match is a
    fetch or an XHR from a proxied document, which has no business on this
    server's API whatever credential it managed to put on the call. The shell's
    own calls never match: its Referer is its own path, or its bare origin.

    Absence is not a match, and cannot be. The hosted shell's cross-origin
    calls are sent under `strict-origin-when-cross-origin` and carry the origin
    alone, and a WebSocket handshake carries no Referer at all — so the attach
    socket is not covered by this gate, and neither is anything else a browser
    sends bare. What covers the rest is that a tab starts on api_browse_enter,
    which wipes this origin's storage before the proxied page ever runs.
    """
    if not referer:
        return False
    try:
        path = urllib.parse.urlsplit(referer).path
    except ValueError:
        return True
    return _BROWSE_REFERER.search(path) is not None


@app.middleware("http")
async def require_token(request: Request, call_next):
    """Gate the API routes on the pairing token.

    Registered before CORSMiddleware so it sits *inside* it: a 401 returned from
    out here would carry no Access-Control-Allow-Origin, and the browser would
    hide it from the frontend as a network error — leaving the phone unable to
    tell a wrong token from an unreachable host.

    Preflights pass through untouched. They carry no custom headers by
    definition, so 401-ing them would stop the browser ever sending the real
    request that does carry the token.
    """
    if AUTH_TOKEN is None or request.method == "OPTIONS":
        return await call_next(request)
    if not request.url.path.startswith(GATED_PREFIXES):
        return await call_next(request)
    if request.url.path in SIGNED_PATHS or request.url.path.startswith(SIGNED_PREFIXES):
        return await call_next(request)
    if browse_referer_is_proxied(request.headers.get("referer", "")):
        # A page the in-app browser served, asking this server for something.
        # Refused ahead of the token, because the tab flavour puts such a page
        # on this very origin and the question is who is calling rather than
        # what they are holding.
        log(f"api refused: proxied page called {request.url.path}")
        return no_store(JSONResponse({"error": "proxied_origin"}, status_code=403))

    ok, reason = check_auth(
        request.headers.get(TOKEN_HEADER, ""),
        peer_ip(request.scope.get("client")),
        f"http {request.url.path}",
    )
    if not ok:
        return no_store(JSONResponse(
            {"error": reason, "hint": AUTH_HINTS.get(reason, "")}, status_code=401))
    return await call_next(request)


# The hosted static shell calls this server cross-origin, so /api/sessions has
# to answer with CORS headers. The WebSocket is unaffected — WS handshakes are
# not subject to CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # PUT is /api/browse/bookmarks' save: the preflight for a method not
    # listed here is refused, and the hosted shell is always cross-origin.
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["*"],
    # Chrome's private-network preflight is rejected outright without this —
    # the public shell reaching this tailnet host is exactly that case.
    allow_private_network=True,
)


@app.middleware("http")
async def private_network(request: Request, call_next):
    """Let a public page reach this private-network host.

    Chrome's private-network-access check wants this on the preflight; setting
    it on every response is harmless where it isn't read.
    """
    response = await call_next(request)
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


# ---------------------------------------------------------------------------
# tmux helpers
# ---------------------------------------------------------------------------

# The tmux invocation every helper builds on. A list rather than a string so
# tests can point the whole server at an isolated tmux server
# (["tmux", "-L", "pockettui-test", "-f", "/dev/null"]) without touching the
# user's real sessions.
TMUX_BIN: list[str] = ["tmux"]

# Claude Code 2.1.354 and later, in fullscreen mode, cuts a wide table off at
# the pane edge and expects a horizontal wheel to reach the rest. The phone
# sends only vertical wheel reports, so ask for the old wrapping instead.
CLAUDE_HSCROLL = "CLAUDE_CODE_HORIZONTAL_SCROLL"


# The stderr of this thread's last tmux() call, errno-style, so the few callers
# that show tmux's own complaint can read it without every caller (and every
# test fake of tmux()) taking a third return value.
_TMUX_ERR = threading.local()


def tmux(*args: str, path: str | None = None) -> tuple[int, str]:
    """Run a tmux command, with `path` for its PATH if given, returning
    (returncode, stdout). Never raises."""
    _TMUX_ERR.text = ""
    try:
        # A tmux server takes its global environment from the client that starts
        # it, and spawns its first pane before set_claude_hscroll could reach
        # it. os.environ comes last, so a value the user set there wins.
        p = subprocess.run(
            [*TMUX_BIN, *args], capture_output=True, text=True, timeout=5,
            env={CLAUDE_HSCROLL: "0", **os.environ, **({"PATH": path} if path else {})},
        )
        _TMUX_ERR.text = p.stderr
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def tmux_stderr() -> str:
    """The first stderr line of this thread's last tmux() call, or ""."""
    lines = getattr(_TMUX_ERR, "text", "").strip().splitlines()
    return lines[0].strip() if lines else ""


# (major, minor) per TMUX_BIN, filled by the first successful `tmux -V`.
_TMUX_VERSION: dict[tuple[str, ...], tuple[int, int]] = {}


def tmux_version() -> tuple[int, int]:
    """The tmux version as (major, minor): "tmux 3.0a" -> (3, 0).

    Probed once per tmux invocation and cached. An answer that does not parse
    ("tmux master", a failed run) counts as new and is not cached, so a
    development build is not held to the limits of a release.
    """
    key = tuple(TMUX_BIN)
    if key in _TMUX_VERSION:
        return _TMUX_VERSION[key]
    m = re.search(r"(\d+)\.(\d+)", tmux("-V")[1])
    if not m:
        return (99, 0)
    _TMUX_VERSION[key] = (int(m.group(1)), int(m.group(2)))
    return _TMUX_VERSION[key]


def tmux_zdotdir_env(home: str) -> tuple[str, ...]:
    """`-e ZDOTDIR=<home>` for new-session, where this tmux has it.

    new-session -e arrived in tmux 3.2; 3.0a (Ubuntu 20.04) rejects the whole
    command with "unknown option -- e", so older servers go without the pin.
    """
    return ("-e", f"ZDOTDIR={home}") if tmux_version() >= (3, 2) else ()


def session_exists(name: str) -> bool:
    return tmux("has-session", "-t", f"={name}")[0] == 0


def session_rows() -> list[dict]:
    """Every tmux session, parsed, each carrying a group-representative flag.

    A session group holds one session the user made plus this app's per-device
    views of it, and only one member should ever stand for the group in the
    list or be a valid target for alias/kill/rename. The representative is the
    *oldest* member — not the one whose name matches the group, because the
    group keeps its original name forever while `rename-session` changes the
    session's: a renamed base would otherwise vanish from its own list. The
    views are always younger (they are created by attaching to something
    already listed), so oldest-member picks the user's session under any name.
    Ungrouped sessions represent themselves.
    """
    rc, out = tmux(
        "list-sessions",
        "-F",
        "#{session_name}\t#{session_created}\t#{session_attached}\t#{session_windows}"
        "\t#{session_grouped}\t#{session_group}\t#{session_id}\t#{@alias}\t#{@notify}"
        "\t#{@ptui_view}\t#{@ptui_order}",
    )
    if rc != 0:
        return []

    rows = []
    for line in out.splitlines():
        # The alias and notify fields are last and empty when unset, so split
        # to a fixed width rather than requiring every field to be present.
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        name, created, attached, windows, grouped, group, sid = parts[:7]
        alias = parts[7] if len(parts) > 7 else ""
        notify = parts[8] if len(parts) > 8 else ""
        rows.append({
            "name": name,
            "created": int(created or 0),
            "attached": int(attached or 0),
            "windows": int(windows or 0),
            "grouped": grouped == "1",
            "group": group,
            "sid": _session_sid(sid),
            "alias": alias,
            "notify": _notify_mode(notify),
            "view": parts[9] == "1" if len(parts) > 9 else False,
            "order": _order_value(parts[10] if len(parts) > 10 else ""),
        })

    # Oldest member per group, ordered by session id: tmux hands ids out in
    # creation order at full resolution, where session_created only has whole
    # seconds — and a view *is* minted within the same second as its base often
    # enough that a timestamp would tie exactly when it matters. The trailing
    # fields only order rows an unparseable id has left tied.
    oldest: dict[str, tuple[int, int, str]] = {}
    for row in rows:
        if not row["grouped"]:
            continue
        candidate = (row["sid"], row["created"], row["name"])
        if row["group"] not in oldest or candidate < oldest[row["group"]]:
            oldest[row["group"]] = candidate
    for row in rows:
        row["representative"] = (not row["grouped"]
                                 or oldest[row["group"]][2] == row["name"])
    return rows


def _session_sid(raw: str) -> int:
    """A #{session_id} ("$3") as its creation-ordered number; huge if unreadable,
    so a malformed id merely loses the representative race instead of crashing
    the whole list."""
    try:
        return int(raw.lstrip("$"))
    except ValueError:
        return 1 << 62


def _order_value(raw: str) -> int | None:
    """The raw @ptui_order option as the row's place in the list, or None for
    a session nobody has placed yet. A hand-set value that is not a number
    reads as unplaced rather than breaking the sort."""
    try:
        return int(raw)
    except ValueError:
        return None


def _notify_mode(raw: str) -> str:
    """The raw @notify option as one of "off"/"on"/"quiet". Legacy installs
    only ever wrote "on", and any other hand-set non-empty value was an opt-in
    too, so everything but the two known-quiet spellings reads as the louder
    mode rather than silently downgrading someone's notifications."""
    if raw in ("", "off"):
        return "off"
    return "quiet" if raw == "quiet" else "on"


def find_row(rows: list[dict], name: str) -> dict | None:
    """The row for `name` out of a session_rows() result, or None."""
    for row in rows:
        if row["name"] == name:
            return row
    return None


def other_group_members(rows: list[dict], row: dict) -> list[str]:
    """The names of every other session in `row`'s group — this app's device
    views of it, or the user's own hand-made clones. Empty for an ungrouped
    session."""
    if not row["grouped"]:
        return []
    return [r["name"] for r in rows
            if r["grouped"] and r["group"] == row["group"]
            and r["name"] != row["name"]]


def list_sessions() -> list[dict]:
    """All non-phone tmux sessions with their active pane's command, in the
    order the user dragged them into (see /api/session/order)."""
    sessions = []
    order: dict[str, int | None] = {}
    for row in session_rows():
        # Hide the grouped non-representatives — this app's own views are born
        # grouped onto their target, which is race-free in a way a marker set
        # after spawn is not. A user's own hand-made clone is hidden too,
        # reasonably: it mirrors a session already on the list.
        if not row["representative"]:
            continue
        cmd, title, cwd = active_pane(row["name"])
        # tmux seeds every pane's title with the hostname, which is the same
        # word on every row and tells the list nothing; dropping it here is
        # what lets the byline fall back to the folder the pane is in.
        if title == socket.gethostname():
            title = ""
        # The watcher's view of this session rides along regardless of the
        # @notify opt-in: the badge is in-app signal, and the phone's WS dies
        # seconds after backgrounding, so the list is where "still waiting on
        # you" survives. A session the watcher has not seen yet reads idle.
        w = WATCHER.get(row["name"])
        order[row["name"]] = row["order"]
        sessions.append({
            "name": row["name"],
            # tmux's own id for the session, which a rename keeps: what the
            # client remembers per-session state under (06-session-list.js).
            "sid": row["sid"],
            "created": row["created"],
            "attached": row["attached"],
            "windows": row["windows"],
            "command": cmd,
            "title": title,
            "cwd": cwd,
            "alias": row["alias"],
            "notify": row["notify"],
            "state": w.state if w else "idle",
            "last_activity": w.last_activity if w else 0,
        })

    # Newest first, then the placed ones by their place: a session nobody has
    # dragged yet is one the user has just made, and the top is where they
    # will look for it. Every drop places every row, so this only ever holds
    # the sessions made since the last one.
    sessions.sort(key=lambda s: s["created"], reverse=True)
    sessions.sort(key=lambda s: (order[s["name"]] is not None,
                                 order[s["name"]] or 0))
    return sessions


# The condition and body of the pane-title hook, kept here so the helper below
# and the tests read the same string. Only ssh panes are recorded: a local
# shell's own `user@host: /path` title would otherwise be remembered in a pane
# that later runs ssh, and the explorer would open at a stale local directory.
TITLE_HOOK = (
    'if-shell -F '
    '"#{&&:#{==:#{pane_current_command},ssh},#{m:*@*: /*,#{pane_title}}}" '
    '"set-option -pF @ptui_remote_cwd \\"#{pane_title}\\""'
)


def install_title_hook() -> None:
    """Have tmux remember each ssh pane's last shell-shaped title.

    The remote shell announces its cwd in the terminal title, but a TUI started
    inside that shell — Claude Code, vim, anything that sets its own title —
    overwrites it, and pane_cwd is left with a title that names no directory.
    A server hook copies every shell-shaped title into a pane option as it goes
    past, so the last one the shell set is still there after the TUI has taken
    the live title over.

    The hook is global and so lives only as long as the tmux server: this is
    called at startup and again whenever this app may have started a fresh
    server. Setting it twice is the same as setting it once. tmux before 3.0
    has no `set-option -F`, and there may be no server running at all, in which
    case the command simply fails and the explorer keeps its old behaviour.
    """
    rc, _ = tmux("set-hook", "-g", "pane-title-changed", TITLE_HOOK)
    if rc == 0:
        log("tmux pane-title hook installed: ssh panes remember their cwd")
    else:
        # Nothing is wrong yet if this is startup and no tmux server is up:
        # the first session this app creates installs the hook itself.
        log("no tmux pane-title hook: set-hook was refused (no server yet, or "
            "a tmux older than 3.0)")


def set_claude_hscroll() -> None:
    """Have new panes start with Claude Code's horizontal scrolling off.

    Set in the tmux server's global environment, so it also reaches the panes
    the user opens in tmux directly. A value already there is the user's and
    stays, and so does a removal mark (`set-environment -r`), which
    show-environment prints as `-NAME` and also answers with success.

    Called at startup and before each new-session: before, because a server
    the user started after this app did does not have the variable yet, and the
    pane new-session makes would miss it. With no server running both commands
    fail and tmux() supplies the default to the server it starts. Not done
    with new-session -e, which tmux before 3.2 does not have.
    """
    if tmux("show-environment", "-g", CLAUDE_HSCROLL)[0] == 0:
        return
    if tmux("set-environment", "-g", CLAUDE_HSCROLL, "0")[0] == 0:
        log(f"tmux global environment: {CLAUDE_HSCROLL}=0, so Claude Code "
            "wraps wide tables")


def ssh_title_path(title: str) -> str:
    """The absolute path an ssh pane's terminal title reports, or "".

    Remote shells set the title to `user@host: /the/cwd`, some without the
    space and some without the user, so the path is everything after the first
    colon — taken whole rather than split on whitespace, which a path may
    contain. A ~ path is refused: it names the remote home, and the local home
    is a different directory belonging to nobody in that session.
    """
    _, sep, rest = title.partition(":")
    if not sep:
        return ""
    if rest.startswith(" "):
        rest = rest[1:]
    rest = rest.rstrip()
    return rest if rest.startswith("/") else ""


def pane_cwd(name: str) -> str:
    """The working directory of the session's active pane, or "".

    list-panes rather than display-message, for the reason given in active_pane:
    display-message resolves its target against the calling client's session,
    and this server has no tty and so no session of its own.

    Inside ssh the pane's process is the ssh client, so pane_current_path is
    the local directory the user typed ssh in rather than the remote shell's
    cwd. The remote shell announces that cwd in the terminal title, so an ssh
    pane's title is tried first and taken when the same path — directly, or
    through PATH_REWRITES — is a directory on this machine too, which is the
    case for storage both ends mount. Anything else falls back to
    pane_current_path, and a pane running something other than ssh never has
    its title read: a local shell's title can say anything at all.

    A TUI running in the remote shell (Claude Code, vim) sets the title to its
    own text and the shell's is gone, which is why install_title_hook keeps the
    last shell-shaped one in @ptui_remote_cwd: the live title is still tried
    first, being the fresher of the two whenever it parses, and the remembered
    one covers the pane the TUI has taken over. Its limit is that the shell has
    to have drawn a prompt in the folder before the TUI started — a session
    that went straight into a TUI never announced a cwd for tmux to keep.
    """
    rc, out = tmux(
        "list-panes", "-t", f"={name}", "-f", "#{pane_active}",
        "-F", "#{pane_current_command}\t#{pane_current_path}\t#{pane_title}"
              "\t#{@ptui_remote_cwd}",
    )
    if rc != 0 or not out.strip():
        return ""
    parts = out.strip().splitlines()[0].split("\t")
    command = parts[0]
    path = parts[1].strip() if len(parts) > 1 else ""
    title = parts[2] if len(parts) > 2 else ""
    remembered = parts[3] if len(parts) > 3 else ""
    if os.path.basename(command) == "ssh":
        for candidate in (title, remembered):
            remote = ssh_title_path(candidate)
            if not remote:
                continue
            if os.path.isdir(remote):
                return remote
            for alt in rewritten_paths(remote):
                if os.path.isdir(alt):
                    return alt
    return path if os.path.isdir(path) else ""


def capture_pane(name: str, lines: int = 60) -> list[str]:
    """The visible text of the session's active pane, newest last, or [].

    The transcription prompt and the register detection both want to know what
    the user is looking at. `-p` prints to stdout instead of a buffer; the
    pane_active filter picks the same pane every other helper here reads, and
    for the same reason list-panes is used to find it rather than
    display-message (see active_pane).
    """
    rc, out = tmux("list-panes", "-t", f"={name}", "-f", "#{pane_active}",
                   "-F", "#{pane_id}")
    if rc != 0 or not out.strip():
        return []
    pane = out.strip().splitlines()[0].strip()
    rc, out = tmux("capture-pane", "-p", "-t", pane, "-S", f"-{max(0, lines)}")
    if rc != 0:
        return []
    return [line.rstrip() for line in out.splitlines()][-lines:]


# How much scrollback a reconnect replays. 500 lines is a few screens of
# context — enough to read back through what happened while the phone was away,
# small enough to send in one frame on a cellular link.
REPLAY_LINES = 500

# Hard ceiling on one replay frame. 500 lines only exceed this when something
# printed pathologically long lines; the oldest are dropped rather than letting
# one reconnect stall the socket behind megabytes of history.
REPLAY_MAX_BYTES = 2 * 1024 * 1024


def capture_history(name: str, lines: int = REPLAY_LINES,
                    screen: bool = False) -> str:
    """The tail of the active pane's *history* — the text above the visible
    screen — or "" when there is nothing worth replaying.

    Feeds the reconnect replay: the attach repaint restores the visible screen
    itself, so `-E -1` stops one line short of it and nothing is painted twice.
    `-e` keeps the SGR colors; `-J` joins tmux's soft-wrapped lines back
    together so xterm rewraps them at the phone's own width.

    A pane sitting in the alternate screen (htop, full-screen TUIs) answers ""
    outright: its history belongs to the primary screen the user is not looking
    at, and the attach repaint restores the TUI exactly as before.

    `screen` takes the visible screen too, for the session-restore save: after
    a reboot there is no repaint, and the last screen is the part worth having.
    On the alternate screen that is the TUI's last frame (the end of a Claude
    Code conversation), captured alone: plain capture-pane with no -S/-E reads
    the visible grid, where `-a` would read the hidden primary one.
    """
    # The active pane is filtered here rather than with `list-panes -f`, the
    # way session_group avoids `list-sessions -f`: tmux 3.0a has no -f on the
    # list commands at all, and passing it fails the whole command.
    rc, out = tmux("list-panes", "-t", f"={name}",
                   "-F", "#{pane_active}\t#{pane_id}\t#{alternate_on}")
    if rc != 0:
        return ""
    pane = ""
    alt = False
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0] == "1":
            pane = parts[1].strip()
            alt = len(parts) > 2 and parts[2].strip() == "1"
            if alt and not screen:
                return ""
            break
    if not pane:
        return ""
    if alt:
        rc, out = tmux("capture-pane", "-p", "-e", "-J", "-t", pane)
    else:
        rc, out = tmux("capture-pane", "-p", "-e", "-J", "-t", pane,
                       "-S", f"-{max(0, lines)}",
                       *(() if screen else ("-E", "-1")))
    if rc != 0:
        return ""
    text = out.rstrip("\n")
    if len(text.encode("utf-8")) > REPLAY_MAX_BYTES:
        kept = text.split("\n")
        size = sum(len(line.encode("utf-8")) + 1 for line in kept)
        drop = 0
        while drop < len(kept) and size > REPLAY_MAX_BYTES:
            size -= len(kept[drop].encode("utf-8")) + 1
            drop += 1
        text = "\n".join(kept[drop:])
    return text


def resolve_target(session: str, dev: str) -> str:
    """The session name whose active pane reflects what this device sees.

    The device's own grouped view is the pane the user is actually looking at,
    so it is tried first; the base session is the fallback for a device that is
    watching without a view of its own.
    """
    if not session:
        return ""
    for candidate in (view_name(session, dev) if dev else "", session):
        if candidate and session_exists(candidate):
            return candidate
    return ""


def tmux_names() -> list[str]:
    """Session and window names, which are vocabulary the user says out loud."""
    names: list[str] = []
    for args in (("list-sessions", "-F", "#{session_name}"),
                 ("list-windows", "-a", "-F", "#{window_name}")):
        rc, out = tmux(*args)
        if rc == 0:
            names.extend(line.strip() for line in out.splitlines() if line.strip())
    return names


def active_pane(name: str) -> tuple[str, str, str]:
    """(pane_current_command, pane_title, pane_current_path) of the session's
    active pane.

    list-panes with a pane_active filter, rather than display-message: the
    latter resolves its target against the calling client's session, which this
    server (running without a tty) does not have.
    """
    rc, out = tmux(
        "list-panes", "-t", f"={name}", "-f", "#{pane_active}",
        "-F", "#{pane_current_command}\t#{pane_title}\t#{pane_current_path}",
    )
    if rc != 0 or not out.strip():
        return "", "", ""
    parts = out.strip().splitlines()[0].split("\t")
    parts += [""] * (3 - len(parts))
    return parts[0], parts[1], parts[2]


def session_group(name: str) -> str:
    """The name of the group `name` belongs to, or "" if it is ungrouped.

    Filtered here rather than with `list-sessions -f`, which older tmux (3.0a)
    does not have — passing it there fails the whole command.
    """
    rc, out = tmux("list-sessions",
                   "-F", "#{session_name}\t#{session_grouped}\t#{session_group}")
    if rc != 0:
        return ""
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0] == name:
            return parts[2] if parts[1] == "1" else ""
    return ""


def view_name(target: str, dev: str) -> str:
    """The name of this device's own grouped view of `target`.

    Without a device name (an old cached shell) this keeps the original single
    view per target. With one, each device gets its own, which is the whole
    point: two devices hold different views and so never detach each other.
    """
    if not dev:
        return "ptui-" + target
    base = f"{dev}-{target}"
    # The name is user-facing on both ends, so it can collide with a real
    # session the user made. Reuse it only when it is already a view of this
    # target — the same *group*, not a group of the same name: a group keeps
    # the name it was born with, so after a rename the target's group is
    # called something else entirely (see mint_view_clear_of_stale_group), and
    # comparing names would step aside from the device's own view on every
    # reconnect. An ungrouped target has no view yet by definition, so
    # anything already holding the name is someone else's session.
    group = session_group(target)
    name = base
    for n in range(2, 10):
        if not session_exists(name):
            return name
        if group and session_group(name) == group:
            return name
        name = f"{base}-{n}"
    return name


def attach_argv(target: str, view: str) -> list[str]:
    """Command that gives the phone its own view of `target`.

    A grouped session shares the target's window objects but keeps its own
    current window, so the phone can sit on a different window than the laptop.
    Size is not private that way: it belongs to the shared window, and tmux's
    `window-size latest` gives that window the size of whichever client was
    active last — a keystroke, or an attach. Reuse the view across reconnects
    (-d kicks off any stale client of it) so the phone's window selection
    survives a dropout.
    """
    if session_exists(view):
        return [*TMUX_BIN, "attach", "-d", "-t", f"={view}"]
    return [*TMUX_BIN, "new-session", "-s", view, "-t", f"={target}"]


def mint_view_clear_of_stale_group(target: str, view: str) -> bool:
    """Make `view` ahead of the attach when a stale group named after `target`
    would otherwise swallow it. Did it make one?

    tmux keys session groups by *name*: a group is named after the session it
    was born around and keeps that name for as long as any member lives, since
    `rename-session` renames the session and never its group. Rename `work` to
    `old` and a group called "work" is left behind holding `old` alone. A new
    session the user then calls `work` is ungrouped and fine — right up to the
    moment a device asks for a view of it, because `new-session -t =work` goes
    through session_group_new("work"), which hands back the *existing* group
    of that name. The new `work` and its view are pulled into `old`'s group:
    the phone paints the renamed session's windows, and the new `work` drops
    off the list, no longer the oldest member of the group it now belongs to.

    The way past it is to name the group ourselves. The target is renamed to a
    private name, the view is made against that — tmux names the new group
    after it — and the target is renamed straight back, always, so a failed
    middle step cannot leave the user's session under a name they never chose.
    The stale group keeps the renamed session and nothing else.

    The cost is that the target answers only to the temporary name for the two
    tmux round trips in between, so a request racing this one finds no session
    under the real name for that long. That is the better end of the trade:
    the alternative is the device attaching to the wrong session outright.
    """
    rows = session_rows()
    row = find_row(rows, target)
    # A grouped target already has its group, whatever it is called, and the
    # attach child joins that one rather than creating anything.
    if row is None or row["grouped"]:
        return False
    if not any(r["grouped"] and r["group"] == target for r in rows):
        return False

    tmp = f"ptui-grp-{row['sid']}"
    n = 2
    while find_row(rows, tmp) is not None:
        tmp = f"ptui-grp-{row['sid']}-{n}"
        n += 1

    if tmux("rename-session", "-t", f"={target}", tmp)[0] != 0:
        return False
    try:
        made = tmux("new-session", "-d", "-s", view, "-t", f"={tmp}")[0] == 0
    finally:
        tmux("rename-session", "-t", f"={tmp}", target)
    if made:
        log(f"minted view={view} clear of the stale group {target!r}")
    return made


def enable_mouse(view: str) -> None:
    """Turn on mouse reporting for the phone's own session only.

    Drag-to-scroll on the phone works by synthesising SGR wheel events, which
    tmux only acts on with `mouse on`. The option is set on this device's view
    alone (a grouped session carries its own options), so the laptop's client of
    the same windows keeps whatever the user configured.
    """
    # No "=" exact-match prefix here: set-option rejects it outright
    # ("no such session"), unlike the session-target commands above.
    tmux("set-option", "-t", view, "mouse", "on")


def mark_view(view: str) -> None:
    """Stamp the view as one this server made.

    A grouped session is not proof of anything by itself — a user can make one
    by hand (`tmux new-session -t work`) and would not thank us for killing it.
    The marker is what lets sweep_views tell this app's per-device views from
    such a clone; it rides on the session, so it survives a rename and dies
    with the session it names.
    """
    # No "=" prefix, for the reason enable_mouse gives.
    tmux("set-option", "-t", view, "@ptui_view", "1")


# Build 0.8.118 tried to stop two clients resizing each other by pinning the
# shared windows to `window-size smallest` + `aggressive-resize on`, and by
# hooking `window-linked` on the view so windows opened later got pinned too.
# That made the smallest client win permanently — the laptop stuck at phone
# size — so the pins are gone. They outlive the code, though: they were written
# into the user's running tmux server, where they survive every upgrade. This
# undoes them, which is why it runs on attach rather than living in a release
# note nobody can execute.

def heal_size_pins(view: str) -> None:
    """Undo build 0.8.118's size pinning on the windows this view shares.

    Only the exact pinned values are unset, so a window-size the user chose for
    themselves — `manual`, say — survives. The hooks go whatever the windows
    say: `set-hook -u` drops the whole array (both entries the pin installed),
    and leaving them behind would re-pin the next window the group opens.
    """
    rc, out = tmux("list-windows", "-t", view, "-F",
                   "#{window_id}\t#{window-size}\t#{aggressive-resize}")
    fix: list[str] = []
    for line in (out.splitlines() if rc == 0 else []):
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        wid, size, aggressive = parts
        if size == "smallest":
            fix += [";", "set-option", "-w", "-t", wid, "-u", "window-size"]
        if aggressive in ("1", "on"):
            fix += [";", "set-option", "-w", "-t", wid, "-u",
                    "aggressive-resize"]
    rc, out = tmux("show-hooks", "-t", view)
    if rc == 0 and "window-linked" in out:
        fix += [";", "set-hook", "-u", "-t", view, "window-linked"]
    if fix:
        # One invocation for the lot: tmux takes ";"-separated commands, and
        # unsetting an option that is not set is a no-op, so this is safe to
        # repeat.
        tmux(*fix[1:])
        log(f"healed 0.8.118 size pins on view={view}")


def prepare_view(view: str, session: str) -> None:
    """Post-attach setup for this device's view, off the event loop.

    The attach child is what spawns the session, so this waits for the fork
    rather than racing it. Only a real attach comes through here — a reconnect
    that adopts a lingering PTY (see linger_pty) changes nothing tmux can see.
    """
    for _ in range(20):
        if session_exists(view):
            enable_mouse(view)
            mark_view(view)
            heal_size_pins(view)
            opens_view(view, session)
            return
        time.sleep(0.05)


def redraw_view(view: str) -> None:
    """Force a full repaint of whatever client is on `view`.

    An adopted PTY never detached, so tmux has no reason to repaint — but the
    reconnecting client missed whatever landed while its socket was down and
    would sit on a stale screen. refresh-client redraws that one client and,
    unlike an attach, does not count as activity, so the shared window keeps
    its size.
    """
    rc, out = tmux("list-clients", "-t", view, "-F", "#{client_tty}")
    for tty in (out.split() if rc == 0 else []):
        tmux("refresh-client", "-t", tty)


def release_view(view: str) -> bool:
    """Kill this device's view now that nothing is attached to it. Killed?

    A view is a cache, not a session anybody owns: it holds one device's window
    selection within the group and is worth exactly as long as that device is
    on it. Left standing it is litter the user sees in their own `tmux ls`
    forever, since nothing else ever cleans it up. The attached check is what
    keeps a user who pointed their own terminal at a view from being kicked out
    of it — and it is also why this is safe to call the moment a PTY goes: a
    reconnect that beat us here already has a client on the session.

    The cost is honest: a device that comes back after the linger window has to
    mint a fresh view, so its window selection is not remembered across a long
    disconnect. Across a short one it still is — that reconnect adopts the
    lingering PTY (see linger_pty) and never gets here at all.
    """
    # One list-sessions rather than has-session + display-message: the latter
    # answers session formats with nothing when no client is behind it, and a
    # count that cannot be read must be treated as a client not to kick. A
    # missing or ungrouped row is not a view; a representative is the user's
    # own session under whatever name.
    row = find_row(session_rows(), view)
    if (row is None or not row["grouped"] or row["representative"]
            or row["attached"]):
        return False
    if tmux("kill-session", "-t", f"={view}")[0] != 0:
        return False
    log(f"released view={view}")
    return True


def legacy_view_name(name: str, group: str) -> bool:
    """Whether `name` is what view_name minted for `group` before mark_view."""
    if name == "ptui-" + group:
        return True
    suffix = "-" + group
    return name.endswith(suffix) and bool(DEV_RE.match(name[:-len(suffix)]))


def sweep_views() -> list[str]:
    """Kill every app view left over from an earlier run. Names killed.

    Runs once at server start, which is the only moment the question is easy:
    no Attachment exists yet, and a restart takes every attach child — and so
    every client this server ever put on a view — down with it, so an
    unattached app view now is an orphan by definition.

    Marked views are this server's; the name rules are migration, for views
    minted before mark_view existed and still sitting in the user's tmux. Both
    spellings view_name has ever produced are covered — the legacy single view
    and <device>-<group> with a prefix a device could actually have sent — and
    neither matches a grouped clone the user made under a name of their own.
    """
    killed: list[str] = []
    for row in session_rows():
        if not row["grouped"] or row["representative"] or row["attached"]:
            continue
        if not row["view"] and not legacy_view_name(row["name"], row["group"]):
            continue
        if tmux("kill-session", "-t", f"={row['name']}")[0] == 0:
            killed.append(row["name"])
            log(f"swept stale view={row['name']}")
    return killed


# ---------------------------------------------------------------------------
# Static routes
# ---------------------------------------------------------------------------

def no_store(resp: Response) -> Response:
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/")
def index() -> Response:
    html = HTML_PATH.read_text(encoding="utf-8").replace("__CACHE_VERSION__", CACHE_VERSION)
    # The shell a self-hosted install serves is this install's own build, so it
    # is stamped with the same VERSION /api/version reports. The hosted shell at
    # pockettui.com/app/ gets its stamp at build time instead, and a checkout
    # with no VERSION file substitutes "" and says "unknown".
    html = html.replace("__APP_VERSION__", installed_version())
    # Served from the backend itself, so the frontend stays same-origin. The
    # sentinel says so explicitly: a public static build substitutes an empty
    # string here and must ask the user for a backend instead of guessing that
    # its own origin serves the API.
    html = html.replace("__BACKEND_URL__", "same-origin")
    # The test-build password gate belongs to the founder's static test host
    # only; a self-hosted shell never carries one.
    html = html.replace("__TEST_GATE__", "")
    return no_store(Response(html, media_type="text/html; charset=utf-8"))


@app.get("/.well-known/pockettui")
def well_known() -> Response:
    """Is a PocketTUI backend answering here, and which build is it?

    Ungated on purpose: the phone asks this exactly when its token is not
    working or nothing is answering, so a gated probe could only ever say
    "401" where the useful answer is "a proxy is up but PocketTUI is not".
    It is also the installer's readiness probe. For that reason the body
    carries nothing about the host: no hostname, no port, no paths, no
    capabilities. A version and a product name are what a reachability check
    needs and all an unauthenticated caller gets.
    """
    return no_store(JSONResponse({"product": "pockettui",
                                  "version": installed_version()}))


@app.get("/manifest.json")
def manifest() -> Response:
    data = {
        "name": "PocketTUI",
        "short_name": "PocketTUI",
        "start_url": "./",
        "scope": "./",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#FAF8F3",
        "theme_color": "#FAF8F3",
        "icons": [
            {"src": "icon-192.png", "sizes": "192x192", "type": "image/png",
             "purpose": "any maskable"},
            {"src": "icon-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "any maskable"},
        ],
    }
    return no_store(JSONResponse(data))


@app.get("/sw.js")
def service_worker() -> Response:
    js = (HERE / "sw.js").read_text(encoding="utf-8").replace(
        "__CACHE_VERSION__", CACHE_VERSION)
    return no_store(Response(js, media_type="application/javascript"))


def _icon_path(name: str) -> Path | None:
    """An icon from the flat install layout, or the repo's assets/ dir.

    An install has its icons next to app.py; a checkout keeps them in assets/
    and only the build copies them out. Serving both means running from a
    checkout does not need a build first.
    """
    for path in (HERE / name, HERE / "assets" / name):
        if path.exists():
            return path
    return None


@app.get("/icon.svg")
def icon_svg() -> Response:
    # Not part of the installed runtime (nothing references it), so answer 404
    # rather than raising when the file is absent.
    path = _icon_path("icon.svg")
    if path is None:
        return Response(status_code=404)
    return FileResponse(path, media_type="image/svg+xml")


@app.get("/icon-{size}.png")
def icon_png(size: str) -> Response:
    path = _icon_path(f"icon-{size}.png")
    if path is None:
        return Response(status_code=404)
    return FileResponse(path, media_type="image/png")


@app.get("/vendor/{name}")
def vendor(name: str) -> Response:
    # Basename-only lookup keeps path traversal out of the vendor dir.
    path = VENDOR_DIR / Path(name).name
    if not path.exists():
        return Response(status_code=404)
    kind = "text/css" if path.suffix == ".css" else "application/javascript"
    return FileResponse(path, media_type=kind)


# The session an update runs in, and the name the shell tells the user to open.
UPDATE_SESSION = "pockettui-update"
# How long the pane outlives the wrapper, in seconds: briefly after a success,
# long enough to be read after a failure. Module-level so a test can shorten it.
UPDATE_LINGER_OK = 5
UPDATE_LINGER_FAILED = 90


def update_command() -> str | None:
    """The `pockettui` wrapper this install can update itself with, or None.

    install.sh writes the wrapper next to the install (usually ~/.local/bin);
    `pockettui update` re-fetches install.sh and runs it with --update. Without
    that command there is nothing to drive, and without tmux there is nowhere to
    run it that would outlive the restart it triggers — so both are the answer
    to "can this server update itself".
    """
    path = shutil.which("pockettui") or os.path.expanduser("~/.local/bin/pockettui")
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        return None
    if shutil.which(TMUX_BIN[0]) is None:
        return None
    return path


def server_capabilities() -> dict:
    """What this server can do, as feature name -> bool.

    The shell is redeployed on every release while the server is updated only
    when its owner runs `pockettui update`, so the two drift apart and a newer
    shell must be able to tell what the older server on the other end has. The
    contract is deliberately one-sided: a server that sends the map lists every
    feature it has, so a name that is absent or false means "not here". A
    server that sends no map at all is older than the map itself, and the shell
    treats it as having everything the shell already had at that time.

    Checks are cheap and static — nothing here may touch tmux or load a model,
    because the answer is frozen once at import.
    """
    return {
        "fs": True,             # /api/fs/* — the explorer and the editor
        "image_paste": True,    # /api/image
        "upload": True,         # /api/upload — the composer's "+" attachment
        "voice": True,          # /api/transcribe + /api/voice_status; which
                                # engine is live is still /api/voice_status's
                                # answer, not this map's
        "learned": True,        # /api/learned
        "push": push_available(),
        "dbg": True,            # /api/dbg
        "git": True,            # /api/git/changes, /api/git/diff, /api/git/apply
        # /api/git/branches, and the ref= param the two /api/fs read routes
        # take, which is how the explorer browses a branch it has not checked out
        "git_ref": True,
        # /api/fs/read with ref=":" (GIT_INDEX_REF): a file as the index holds
        # it, the base the workspace editor's inline change marks compare with
        "git_index": True,
        "git_status": True,     # /api/git/status — the explorer's change badges
        # POST /api/git/hunks — which lines of a list of files changed since
        # one commit, the stale marks on a human-code brief. Strictly checked
        # by the shell: an older server 404s the POST, and a brief with no
        # marks reads as one nothing has moved under.
        "git_hunks": True,
        "git_log": True,        # /api/git/log, GET /api/git/commit, /api/git/diff?sha=
        "git_commit": True,     # POST /api/git/commit
        "search": True,         # /api/search — the wide layout's find bar
        "ping": True,           # the attach socket's liveness probe: this
                                # server answers it instead of typing it
        # /api/update — false on an install with no `pockettui` wrapper (or no
        # tmux) to drive, so the shell offers the button only where pressing it
        # would do something. Frozen at import like everything else here, which
        # is fine: the wrapper is written by the same run that writes app.py.
        "update": update_command() is not None,
        # /api/pair_qr.svg — the Settings card that pairs a second device
        # without going back to the computer for the installer's printout.
        "pair_qr": True,
        # /api/update_status — the installer's written verdict on the last
        # update. Strictly checked by the shell: an older server has no file
        # and no route, and guessing "yes" would read a 404 as a failed update.
        "update_status": True,
        # /api/session/type — the "Type it for me" button, which puts a command
        # at a prompt without running it. Strictly checked by the shell: an
        # older server answers the POST with a 404, and offering a button that
        # cannot work is worse than leaving the command to be read and typed.
        "type": True,
        # /api/relay — binds a loopback-only dev server's port on the address
        # the phone's link names, so a tapped http://localhost:3000 opens. See
        # "Port forwarding". Strictly checked by the shell: an older server
        # 404s the POST, and the tap must not wait on it to find that out.
        "relay": True,
        # /b/<tok>/... — the in-app browser pane's reverse proxy. False where
        # httpx is not installed, which is every install that has not re-run
        # pip since the pane shipped.
        "browse": browse_available(),
        # POST /api/browse {"mode": "tab"} — the unsandboxed flavour behind the
        # pane's "open in a tab through the computer" button. Strictly checked
        # by the shell: a server too old for the mode answers with the pane's
        # own token, and a tab opened on that is a sandboxed page that cannot
        # do the one thing it was opened for. Whether any given shell may have
        # one is per request (browse_tab_allowed), not a capability.
        "browse_tab": True,
        # /api/browse/bookmarks — the pane's bookmarks bar, kept on this
        # computer so every device paired to it sees the same list. Independent
        # of httpx: a server with no proxy still stores them, and the shell
        # hides the star rather than the pane on a server too old for the route.
        "bookmarks": True,
        # A folder at /api/fs/download and /api/fs/download_link, answered as
        # a streamed zip of the tree. Its own flag because an older server
        # 404s a folder, and the sheet must not offer a row that can only
        # fail — the shell hides Download on a folder where this is absent.
        "zip_dir": True,
        # /api/fs/thumb — the explorer grid's tiles. False on an install with
        # no ffmpeg to render them with, where the grid keeps its icons.
        "thumbs": ffmpeg_exe() is not None,
        # /ws/browser/<pane> + /api/browser/status — "full browser" mode, where
        # a real Chromium runs on this computer and the pane paints its pixels.
        # False where there is no Chromium to run (and on an install with no
        # chromium.py at all), which is what the shell reads to decide whether
        # to offer the mode beside the proxy the pane already has.
        "browser_full": browser_full_available(),
        # /api/fs/thumb for a .pdf, whose page one needs a renderer ffmpeg's
        # presence says nothing about — a machine can have ffmpeg and no
        # poppler, so this is its own flag rather than part of "thumbs". False
        # there, and the grid keeps the pdf icon.
        "pdf_thumbs": pdf_renderer() is not None,
        # ?mkdirs=1 on /api/fs/upload — a dropped or picked folder, whose
        # files land under subfolders that do not exist yet. Strictly checked
        # by the shell: an older server 404s every file of the tree, so the
        # explorer skips folders there as it always has.
        "upload_dirs": True,
        # /api/fs/upload streamed to disk with a 2 GB cap (MAX_FS_UPLOAD_BYTES)
        # and ?check=1, the body-less dry run the shell asks before sending a
        # big file. Strictly checked by the shell: a server without it holds
        # the body whole and refuses past 50 MB, and has no dry run to ask.
        "upload_stream": True,
        # /api/session/order — rows dragged into place on the list, the order
        # kept on the sessions themselves so every device shows the same one.
        # Strictly checked by the shell: an older server 404s the POST, and a
        # row that snaps back after every drop is worse than rows that stay put.
        "session_order": True,
        # /api/restore — sessions a lost tmux server took with it (a reboot,
        # a crash), offered back on the list with their folder, names and
        # saved output. Strictly checked by the shell: an older server 404s
        # the routes and its /api/sessions carries no count.
        "restore": True,
        # POST /api/session's "agent" field and GET /api/session/options —
        # the new-session sheet's folder picker and its Start with row.
        # Strictly checked by the shell: an older server ignores the field and
        # 404s the route, and its sheet stays the name field alone.
        "session_start": True,
        # The "sent" control frame on /ws/attach: the files Claude Code has
        # sent the user in the attached session. Pushed, so the shell has
        # nothing to ask for: an older server never sends the frame and its
        # shell shows no bar.
        "sent_files": True,
    }


@app.get("/api/version")
def api_version() -> Response:
    """Which build this install is running, or "" when it cannot say.

    A checkout has no VERSION file and neither does an install predating the
    stamp, so an empty string is a normal answer rather than an error — the
    caller compares it against $BASE_URL/version.txt and treats a blank as
    "unknown", exactly as install.sh does.

    `capabilities` rides along so the same one round-trip that answers "how old
    is this server" also answers "what can it do" — see server_capabilities().

    `host` is this machine's own name, which is what a phone holding several
    computers calls this one until its owner renames it. Raw, as the machine
    reports it: a ".local" suffix is part of the name the user knows the box by.
    A server too old to send it is not a lesser case — the app falls back to the
    host part of the address it was reached on — so it carries no capability
    flag of its own; the field being missing is the whole signal.
    """
    return no_store(JSONResponse({"version": installed_version(),
                                  "host": socket.gethostname(),
                                  "capabilities": CAPABILITIES}))


# What a pairing QR may point at. The base is a shell URL this server is being
# told to draw, not one it fetches, so the check is only that it is an http(s)
# URL with no fragment of its own — the fragment is what the payload becomes.
PAIR_BASE_RE = re.compile(r"^https?://[^\s#]{1,512}$")
PAIR_ADDR_RE = re.compile(r"^[^\s#]{0,256}$")


@app.get("/api/pair_qr.svg")
def api_pair_qr(base: str = "", a: str = "") -> Response:
    """A QR that pairs another device with this computer.

    The caller passes only the two things it knows and this server does not —
    which shell URL to open and which address to enter — and never the pairing
    code: the token goes in here, from this process's own AUTH_TOKEN, so a
    secret is not carried in a query string and cannot be read out of anyone's
    logs or history. Gated like every other /api/ route, so the device asking
    for it is one that already holds the code it is about to hand on.
    """
    if not PAIR_BASE_RE.match(base):
        return no_store(JSONResponse({"error": "bad_base"}, status_code=400))
    if not PAIR_ADDR_RE.match(a):
        return no_store(JSONResponse({"error": "bad_address"}, status_code=400))
    if AUTH_TOKEN is None:
        return no_store(JSONResponse({"error": "no_token"}, status_code=404))
    svg = qr_svg(pair_url(base, a or None, AUTH_TOKEN))
    return no_store(Response(svg, media_type="image/svg+xml"))


@app.get("/api/sessions")
def api_sessions() -> Response:
    return no_store(JSONResponse({"sessions": list_sessions(),
                                  "restorable": restore_count()}))


@app.get("/api/session_cwd")
def api_session_cwd(session: str = "", dev: str = "") -> Response:
    """The working directory of the pane this device is looking at, or "".

    Asked at the moment the file explorer opens, rather than carried on every
    /api/sessions row: the list refreshes constantly and would pay one more
    tmux call per session for an answer only this tap uses. resolve_target
    prefers the device's own grouped view, so the cwd is the pane the user is
    actually looking at rather than the base session's. A pane sitting in ssh
    answers with its remote cwd when that path is mounted here as well.
    """
    target = resolve_target(session, dev if DEV_RE.match(dev) else "")
    return no_store(JSONResponse({"cwd": pane_cwd(target) if target else ""}))


# A display name only: long enough to be useful in the list row, short enough that
# it cannot push the real session name out of the row.
ALIAS_MAX = 60

# A real session name shares the same row, so it gets the same budget.
SESSION_NAME_MAX = ALIAS_MAX


def clean_alias(value: str) -> str:
    """Strip what would break the tmux option or the list row: controls and tabs."""
    text = "".join(c for c in str(value) if c.isprintable())
    return text.strip()[:ALIAS_MAX]


def validate_session_name(value: str) -> tuple[str, str]:
    """Check a proposed session name. Returns (name, error) — one is always empty.

    Unlike clean_alias, this rejects rather than trims: the name is what the user
    will type at `tmux attach`, so silently altering it would hand them a session
    they cannot find again.
    """
    name = str(value).strip()
    if not name:
        return "", "Session name cannot be empty."
    if len(name) > SESSION_NAME_MAX:
        return "", f"Session name is too long (max {SESSION_NAME_MAX} characters)."
    if not all(c.isprintable() for c in name):
        return "", "Session name cannot contain control characters."
    # tmux reads both as target syntax (session.window, session:window), so a name
    # containing either is unaddressable afterwards.
    if "." in name or ":" in name:
        return "", "Session name cannot contain '.' or ':'."
    if session_exists(name):
        return "", f"A session named '{name}' already exists."
    return name, ""


@app.post("/api/alias")
def api_alias(body: dict = Body(...)) -> Response:
    """Set (or clear) a session's display name, without renaming the session.

    Stored as the session's own `@alias` option, so it lives and dies with the
    session and every device sees the same name — the user's tooling still finds
    the session under its real name.
    """
    name = str(body.get("session", ""))
    # A grouped non-representative is one of this app's views (or the user's
    # own mirror of a listed session), never something the list offers to name.
    row = find_row(session_rows(), name)
    if row is None or not row["representative"]:
        return JSONResponse({"error": "no such session"}, status_code=404)

    alias = clean_alias(body.get("alias", ""))
    # No "=" exact-match prefix: set-option rejects it, as noted in enable_mouse.
    if alias:
        rc, _ = tmux("set-option", "-t", name, "@alias", alias)
    else:
        rc, _ = tmux("set-option", "-u", "-t", name, "@alias")
    if rc != 0:
        return JSONResponse({"error": "could not set alias"}, status_code=500)
    return no_store(JSONResponse({"session": name, "alias": alias}))


@app.post("/api/session/order")
def api_session_order(body: dict = Body(...)) -> Response:
    """Place the listed sessions in the order given: the whole list as a drag
    left it, top first.

    Stored as each session's own `@ptui_order` option, exactly as @alias is:
    it follows the session through a rename and every device sorts by the same
    numbers. A name that is not a listed session — gone since the drag began,
    or one of this app's views — is skipped rather than failing the rest.
    """
    names = body.get("sessions")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return JSONResponse({"error": "sessions must be a list of names"},
                            status_code=400)
    rows = session_rows()
    for index, name in enumerate(names):
        row = find_row(rows, name)
        if row is None or not row["representative"]:
            continue
        # No "=" exact-match prefix: set-option rejects it, as noted in enable_mouse.
        rc, _ = tmux("set-option", "-t", name, "@ptui_order", str(index))
        if rc != 0:
            return JSONResponse({"error": "could not set the order"},
                                status_code=500)
    return no_store(JSONResponse({"sessions": list_sessions()}))


@app.post("/api/session/kill")
def api_session_kill(request: Request, body: dict = Body(...)) -> Response:
    """Kill a session — and with it every device view grouped onto it.

    Killing only the base would leave the grouped views holding the same
    windows alive, so the whole group goes: views first, the base last, each by
    exact name. Only the group's representative is a valid target, for the same
    reason it is the only member the list shows.
    """
    refusal = throttled("session_mutate", RATE_SESSION_MUTATE, request)
    if refusal is not None:
        return refusal

    name = str(body.get("session", ""))
    rows = session_rows()
    row = find_row(rows, name)
    if row is None or not row["representative"]:
        return JSONResponse({"error": "no such session"}, status_code=404)

    for member in [*other_group_members(rows, row), name]:
        rc, _ = tmux("kill-session", "-t", f"={member}")
        if rc != 0:
            return JSONResponse(
                {"error": f"tmux could not kill '{member}'."}, status_code=500)
    restore_forget(name)
    return no_store(JSONResponse({"killed": name}))


@app.post("/api/session/rename")
def api_session_rename(request: Request, body: dict = Body(...)) -> Response:
    """Give a session a new real tmux name.

    Distinct from /api/alias by design: the alias is the display name this app
    shows, the rename is the name the user's own tooling addresses. `@alias` is
    a session option and survives the rename untouched.

    The device views grouped onto the session are killed first rather than
    carried across — they are throwaway caches named after the old name, and
    every phone reconnecting mints a fresh view against the new one.

    What the rename cannot touch is the tmux session *group*, which keeps the
    old name for as long as any member of it lives: after this the session is
    the sole member of a group still called `old`. That is why nothing here
    reads a group name as a session name, and why a later session the user
    gives the old name to needs mint_view_clear_of_stale_group.
    """
    refusal = throttled("session_mutate", RATE_SESSION_MUTATE, request)
    if refusal is not None:
        return refusal

    old = str(body.get("session", ""))
    rows = session_rows()
    row = find_row(rows, old)
    if row is None or not row["representative"]:
        return JSONResponse({"error": "no such session"}, status_code=404)

    new, error = validate_session_name(body.get("name", ""))
    if error:
        return JSONResponse({"error": error}, status_code=400)

    for member in other_group_members(rows, row):
        rc, _ = tmux("kill-session", "-t", f"={member}")
        if rc != 0:
            return JSONResponse(
                {"error": f"tmux could not kill '{member}'."}, status_code=500)
    rc, _ = tmux("rename-session", "-t", f"={old}", new)
    if rc != 0:
        return JSONResponse(
            {"error": f"tmux could not rename '{old}'."}, status_code=500)
    restore_rename(old, new)
    return no_store(JSONResponse({"session": new}))


# ---------------------------------------------------------------------------
# Voice transcription
# ---------------------------------------------------------------------------
# The phone records audio and posts the blob here; a local acoustic model turns
# it into text — Parakeet-TDT through sherpa-onnx where it is installed, else
# whisper.cpp — and the resolver repairs the technical tokens the model had no
# way to know. Nothing leaves the machine.

# A phone holding the mic key open still has to produce a request this server
# will look at. 20 MB of AAC is far longer than anyone dictates in one breath.
MAX_AUDIO_BYTES = 20 * 1024 * 1024
# Five minutes. A long take is allowed and simply takes longer to transcribe:
# the decode costs ~0.08 s per second of audio up to 90 s and ~0.16 s/s at the
# cap on a CPU box, so a full one is ~50 s of work. MAX_AUDIO_BYTES is ~43 min
# of 64 kbps AAC, so seconds are the real limiter, not bytes. The client's
# REC_MAX_SECONDS mirrors this number, so the phone stops recording before
# ffmpeg would cut the take short here.
MAX_AUDIO_SECONDS = 300

# whisper on CPU runs roughly real-time on base.en, so this covers a take of
# about half a minute; past that something is wrong and the phone is already
# waiting. Takes longer than that are the Parakeet path's, whose deadline
# scales with the audio (see parakeet_deadline).
WHISPER_TIMEOUT_S = 30
FFMPEG_TIMEOUT_S = 15

# The transcript is short and the audio pass dominates, so the snap can have far
# more room than a resolve on every keystroke ever could.
TRANSCRIBE_BUDGET_S = 2.0

# Roughly 200 tokens: whisper truncates the prompt beyond its context anyway,
# and a longer one starts to bias the decode towards vocabulary over what was
# actually said.
MAX_PROMPT_CHARS = 900

# And a cap on the *count*, because the character budget stopped being the
# binding constraint once history joined the sources. Ranking by rarity fills
# the prompt with long separator-carrying paths (mean ~12 characters), so 900
# chars now buys 65 words where it used to buy a handful — and whisper imitates
# a prompt that dense instead of merely taking its vocabulary. It starts
# emitting the separators it sees, turning spoken "dash dash force with lease"
# into `-dash-force-with-lease` and "jellyfish piper-tts" into
# `jellifish_piper-tts`, and at the extreme it runs whole phrases together
# ("run pytest on tests" as "runPitastonTest"). Swept over the 42-clip
# benchmark, exact-match peaks at 20 words (21/42, matching the old prompt) and
# falls away on both sides — 19 at 12 words, 18 at 24, 16 at 40.
MAX_PROMPT_WORDS = 20

# How far past the visible pane the prompt's own capture reaches. The words the
# user is about to say are often on the command they ran two screens ago, and a
# capture-pane is cheap; 200 lines bounds what a session with a million-line
# scrollback can cost the request.
PROMPT_SCROLLBACK_LINES = 200

# Live-debugging aid for the empty-transcript phone bug: logs the pipeline's
# numbers per request and snapshots the last upload to fixed paths for offline
# inspection. Opt-in diagnostic — off by default; set POCKETTUI_VOICE_DEBUG=1
# to enable while chasing an issue.
VOICE_DEBUG = os.environ.get("POCKETTUI_VOICE_DEBUG", "0") == "1"
VOICE_DEBUG_ORIG_PATH = HERE / ".last_voice.orig"
VOICE_DEBUG_WAV_PATH = HERE / ".last_voice.wav"

# A corpus of real takes, so an engine can be benchmarked against this user's
# own voice and phone rather than against read-aloud fixtures. Opt-in and off
# by default: POCKETTUI_VOICE_KEEP=<n> keeps the newest n takes here, each as
# the upload it arrived as, its decoded wav and a json sidecar. The limit is
# read per request rather than at import, so collecting can be turned on
# without restarting the server.
VOICE_KEEP_DIR = HERE / ".voice_takes"
VOICE_KEEP_SUFFIXES = (".orig", ".wav", ".json")
VOICE_KEEP_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_-]")


def whisper_paths() -> tuple[Path | None, Path | None]:
    """(binary, model) for the local whisper install, or (None, None) if absent.

    Both halves are needed, so a half-finished setup_voice.sh run reads the same
    as no install at all rather than failing later inside the subprocess. None
    rather than an empty Path because Path("") is Path("."), which is a real
    (and truthy) path — an easy way to answer "installed" by accident.
    """
    missing = (None, None)
    env_bin = os.environ.get("POCKETTUI_WHISPER_BIN", "")
    binary = Path(env_bin) if env_bin else VOICE_DIR / "whisper-cli"
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        return missing

    env_model = os.environ.get("POCKETTUI_WHISPER_MODEL", "")
    if env_model:
        model = Path(env_model)
        return (binary, model) if model.is_file() else missing

    # base.en by preference, but any ggml in the directory beats none: swapping
    # the model is meant to be a matter of dropping a different file in.
    models = sorted(VOICE_DIR.glob("ggml-*.bin"))
    if not models:
        return missing
    preferred = [m for m in models if "base.en" in m.name]
    return binary, (preferred or models)[0]


# ---------------------------------------------------------------------------
# Parakeet-TDT (sherpa-onnx)
# ---------------------------------------------------------------------------
# The primary engine. Parakeet decodes an utterance in ~0.23 s where whisper
# base.en takes seconds, and it writes ordinary English better, so whisper stays
# only as the fallback for an install that has not fetched the ONNX model (or
# cannot import sherpa-onnx). The two engines are picked between per request,
# never blended: whichever runs, the resolver downstream sees the same shape.
#
# The model directory ships as one of sherpa-onnx's release tarballs; the v2
# (English) build is what setup_voice.sh fetches and what the probe prefers by
# name. Any directory holding the four expected files works, which is what makes
# swapping in a different Parakeet build a matter of dropping it into
# voice/parakeet/.
PARAKEET_DIR = VOICE_DIR / "parakeet"
PARAKEET_FILES = ("encoder.int8.onnx", "decoder.int8.onnx",
                  "joiner.int8.onnx", "tokens.txt")

# Beam search rather than greedy: both score the same on the 42-clip benchmark
# (16/42 exact after the resolver), but only modified_beam_search can take
# hotwords, and hotwords are the next step for this engine. Choosing it now
# means that step is a config change rather than a re-verification.
PARAKEET_DECODING = "modified_beam_search"

# Same ceiling whisper's threads have: enough to use the machine, bounded so a
# many-core server does not hand one utterance every core it owns.
PARAKEET_THREADS = min(4, os.cpu_count() or 4)

# The deadline whisper's subprocess timeout is for this engine. It is a floor
# plus a per-second rate, because a take may now run to MAX_AUDIO_SECONDS and a
# fixed figure would fail the long ones on time rather than on trouble.
#
# The floor has to clear two hurdles: stay under the phone's 30 s fetch abort,
# so the server is the half that decides a decode has failed, and leave room for
# a request that spent part of its budget queued behind another decode (a
# typical one is ~0.3 s, so the queue is not what spends this).
#
# The rate is several times the measured cost — the decode runs ~0.08 s per
# second of audio up to 90 s and ~0.16 s/s at the cap (47 s for a 300 s take on
# this box), so it leaves ~3x headroom where the audio is longest and a loaded
# machine still finishes inside it, while a wedged decode still trips within
# ~2.5 min at the cap.
PARAKEET_TIMEOUT_S = 20
PARAKEET_TIMEOUT_PER_S = 0.5


def parakeet_deadline(duration_s: float) -> float:
    """How long a decode of `duration_s` of audio gets before it is failed."""
    return max(PARAKEET_TIMEOUT_S, duration_s * PARAKEET_TIMEOUT_PER_S)


def parakeet_model_dir() -> Path | None:
    """The Parakeet model directory, or None if this install has no usable one.

    Mirrors whisper_paths() down to the shape of the preference: an override
    wins, otherwise the directory is discovered by glob under voice/parakeet/,
    and a directory missing any of the four files it needs reads as "not
    installed" rather than failing later inside sherpa-onnx.

    The preference is by name, the way base.en is preferred among the ggml
    models. This product transcribes English — the whisper half only ever
    downloads `.en` models — and Parakeet's v2 is the English build where v3 is
    multilingual and measurably worse on English. So a v2 present anywhere in
    the directory wins, and only if there is none does the newest of whatever
    else is there get used. Someone who actually wants v3 names it in
    POCKETTUI_PARAKEET_MODEL, which is the same escape hatch
    POCKETTUI_WHISPER_MODEL is for the ggml side.
    """
    env_dir = os.environ.get("POCKETTUI_PARAKEET_MODEL", "")
    if env_dir:
        candidate = Path(env_dir)
        return candidate if _parakeet_dir_complete(candidate) else None

    # Descending, so that among equally-preferred builds the newest version
    # wins; the glob's shape is what makes any sherpa-onnx Parakeet tarball a
    # drop-in rather than something this function has to know the name of.
    candidates = [c for c in sorted(PARAKEET_DIR.glob("sherpa-onnx-*parakeet*"),
                                    reverse=True)
                  if _parakeet_dir_complete(c)]
    preferred = [c for c in candidates if "-v2-" in c.name]
    usable = preferred or candidates
    return usable[0] if usable else None


def _parakeet_dir_complete(path: Path) -> bool:
    return path.is_dir() and all((path / name).is_file() for name in PARAKEET_FILES)


def parakeet_available() -> bool:
    """Can this install decode with Parakeet — the module and a model both?

    The import is the expensive half of the answer (sherpa-onnx pulls in its
    native library), so it is attempted only once a model directory has been
    found; an install with no model never pays for it.

    A decode that ran past its deadline retires the engine (see run_parakeet),
    and this is where that shows: an install whose Parakeet is wedged reads as
    not installed, so voice_engine() falls back to whisper for a request that
    named no engine and answers not_setup for one that insisted on this one.
    """
    if _parakeet_dead or parakeet_model_dir() is None:
        return False
    try:
        import sherpa_onnx  # noqa: F401
    except Exception:  # noqa: BLE001 — a broken wheel reads as "not installed"
        return False
    return True


def voice_engine(requested: str = "") -> str:
    """Which engine this request will use: "parakeet", "whisper", or "".

    "" means neither is installed, which is the only case that answers
    not_setup. POCKETTUI_VOICE_ENGINE forces a choice, and a forced engine that
    is not actually installed reports "" rather than silently falling through to
    the other one — a machine pinned to an engine should say so plainly instead
    of quietly running the model its operator ruled out.

    `requested` is the per-request choice a client may ask for, and it obeys the
    same rule: asking for an engine this install does not have answers "" rather
    than the other one, because the client is the half that owns the fallback
    and cannot choose one it is not told about. The env wins over it, so pinning
    a machine to an engine still overrides every phone talking to it. A value
    that names neither engine reads as no request at all.
    """
    forced = os.environ.get("POCKETTUI_VOICE_ENGINE", "").strip().lower()
    choice = forced if forced in ("parakeet", "whisper") else requested.strip().lower()
    if choice == "parakeet":
        return "parakeet" if parakeet_available() else ""
    if choice == "whisper":
        return "whisper" if whisper_paths()[0] is not None else ""
    if parakeet_available():
        return "parakeet"
    return "whisper" if whisper_paths()[0] is not None else ""


def _bpe_vocab_text(tokens: Path) -> str:
    """tokens.txt rendered as the "piece<TAB>score" vocabulary sherpa-onnx reads.

    The score is a constant -1.0: sherpa-onnx uses the vocab to *segment*
    hotwords, not to weight them (hotwords_score does the weighting), so the
    per-piece log-probability the format carries is never consulted.
    """
    lines = []
    for line in tokens.read_text(encoding="utf-8").splitlines():
        # "<piece> <id>" — split from the right, because a piece may itself
        # contain spaces and only the trailing id is guaranteed to be one field.
        piece = line.rsplit(" ", 1)[0]
        if piece:
            lines.append(f"{piece}\t-1.0")
    return "\n".join(lines) + "\n"


def parakeet_bpe_vocab(model_dir: Path) -> Path:
    """Path to the bpe.vocab sherpa-onnx needs for hotwords, writing it if absent.

    The release tarballs ship tokens.txt but no bpe.vocab, and sherpa-onnx needs
    the vocab to turn a hotword's spelling into the pieces the model decodes in.
    The file it wants is derivable from tokens.txt alone, so it is synthesized
    once rather than made a second download.

    Written beside the model where that directory is writable, and into a cache
    directory otherwise — a model tree mounted read-only, or shared between
    installs, must still be able to run this engine rather than failing at
    build time over a file it can regenerate in a second.
    """
    tokens = model_dir / "tokens.txt"
    vocab = model_dir / "bpe.vocab"
    if vocab.is_file():
        return vocab
    if not os.access(model_dir, os.W_OK):
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        vocab = cache / "pockettui" / f"{model_dir.name}.bpe.vocab"
        vocab.parent.mkdir(parents=True, exist_ok=True)
        if vocab.is_file():
            return vocab
    # Written whole via a temporary name, so an interrupted write cannot leave a
    # truncated vocab that would be trusted on the next request.
    tmp = vocab.with_name(vocab.name + ".part")
    tmp.write_text(_bpe_vocab_text(tokens), encoding="utf-8")
    tmp.replace(vocab)
    return vocab


# The recognizer costs ~1.8 s to build and nothing to keep, and this server is
# long-lived, so it is built on the first transcription and held for the life of
# the process. Keyed by model directory so an override taking effect mid-process
# (as the tests do) rebuilds rather than serving the previous model.
_parakeet_recognizer: tuple[str, object] | None = None

# Every touch of that resident recognizer goes through this one worker, which is
# the serialization: sherpa-onnx's OfflineRecognizer is a native object with no
# lock of its own, and the route runs in FastAPI's threadpool, so two phones
# recording at once would otherwise decode through the same object from two
# threads. A single worker makes the second request queue behind the first
# instead — ~0.3 s for a typical decode, which no one notices — and costs the
# uncontended case one submit round-trip.
_parakeet_pool: concurrent.futures.ThreadPoolExecutor | None = None

# Set when a decode outlives its deadline. There is no killing the native
# thread that is still inside onnxruntime, so the worker it holds is gone for
# the life of the process and every later decode would queue behind it forever.
# The flag retires the engine instead: parakeet_available() reads it, and the
# process has to be restarted to get Parakeet back.
_parakeet_dead = False


def parakeet_pool() -> concurrent.futures.ThreadPoolExecutor:
    """The single worker every recognizer call runs on, started on first use."""
    global _parakeet_pool
    if _parakeet_pool is None:
        _parakeet_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="parakeet")
    return _parakeet_pool


def parakeet_recognizer(model_dir: Path):
    """The resident OfflineRecognizer for `model_dir`, built on first use."""
    global _parakeet_recognizer
    key = str(model_dir)
    if _parakeet_recognizer is not None and _parakeet_recognizer[0] == key:
        return _parakeet_recognizer[1]

    import sherpa_onnx

    # modeling_unit and bpe_vocab travel together or not at all: sherpa-onnx
    # 1.13.6 segfaults on modeling_unit="bpe" with an empty bpe_vocab, taking
    # the whole server down rather than raising. Building the pair here — the
    # only place either is passed — is what makes that combination unreachable.
    vocab = parakeet_bpe_vocab(model_dir)
    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(model_dir / "encoder.int8.onnx"),
        decoder=str(model_dir / "decoder.int8.onnx"),
        joiner=str(model_dir / "joiner.int8.onnx"),
        tokens=str(model_dir / "tokens.txt"),
        num_threads=PARAKEET_THREADS,
        model_type="nemo_transducer",
        decoding_method=PARAKEET_DECODING,
        modeling_unit="bpe",
        bpe_vocab=str(vocab),
    )
    _parakeet_recognizer = (key, recognizer)
    return recognizer


# How many hotwords one request may carry. Measured, not guessed: 500 words
# cost nothing over none in decode time (the context graph is built once per
# stream and walked alongside the beam), so the cap is set by how much
# vocabulary is worth having rather than by what the decoder can afford.
MAX_HOTWORDS = 500

# The boost applied to every hotword, and the ceiling no configuration may
# cross. Above roughly 1.5 the context graph outweighs the acoustic score and
# the decoder collapses into repeating hotwords back at the user — a failure
# that produces confident nonsense rather than an error, so the ceiling is
# structural: HOTWORD_SCORE_MAX clamps whatever is configured, which puts the
# cliff out of reach of a typo in the environment rather than merely
# undocumented.
HOTWORD_SCORE_MAX = 1.5
# 0.5 is the top of the band that leaves the 42-clip benchmark where it was
# (23/42 strict, 25/42 blind at every score from 0.15 to 0.5; 0.6 and above
# lose a clip). Neutral is the honest result and the expected one: the
# benchmark is dictated by someone whose vocabulary the model already handles,
# so what these words are for — a name only this user says — is the thing it
# cannot measure. The default is therefore chosen as the most bias available
# for free: the highest score that costs nothing on the clips that can be
# checked, with the first observed regression a clear step above it.
HOTWORD_SCORE_DEFAULT = 0.5


def hotword_score() -> float:
    """The per-hotword boost this request will use, clamped below the cliff.

    POCKETTUI_HOTWORD_SCORE is for tuning against a recording of one's own
    voice; anything unparseable reads as "unset" rather than as an error,
    because a malformed number in the environment must not cost a user their
    dictation.
    """
    raw = os.environ.get("POCKETTUI_HOTWORD_SCORE", "").strip()
    try:
        score = float(raw) if raw else HOTWORD_SCORE_DEFAULT
    except ValueError:
        score = HOTWORD_SCORE_DEFAULT
    return max(0.0, min(HOTWORD_SCORE_MAX, score))


def _hotword_pieces(word: str) -> list[str]:
    """`word` split into the pieces sherpa-onnx can actually bias towards.

    Two filters, both of them things the encoder does rather than opinions
    about what makes a good hotword:

    "/" is a separator, not a character. sherpa-onnx rewrites every "/" in the
    hotwords string to a newline before parsing, so a path handed over whole
    does not become one hotword — it becomes several, silently. Splitting here
    makes that explicit and keeps the count honest: a path contributes its
    segments, and the caller's budget is spent on segments it can see.

    Everything else has to survive the bpe encoder, whose vocabulary is the
    ASCII the model was trained on. A piece carrying anything else encodes to
    an out-of-vocabulary token, which sherpa-onnx logs and drops — so it is
    dropped here instead, where it costs a budget slot rather than a log line.
    """
    pieces = []
    for piece in word.split("/"):
        piece = piece.strip().strip(".,;:'\"()[]{}")
        # Two characters is the floor a bpe piece is worth boosting at: below
        # it the hotword matches inside half the words in the language and
        # biases towards noise.
        if len(piece) < 2 or len(piece) > 40:
            continue
        if not piece.isascii() or not any(c.isalpha() for c in piece):
            continue
        # Whitespace would make the line a multi-word phrase rather than the
        # single word it is meant to be, and ":" leads sherpa's per-line score
        # syntax. Neither can survive in a piece that reached here by splitting
        # a shell word, so this is a guard rather than a filter.
        if any(c.isspace() or c == ":" for c in piece):
            continue
        pieces.append(piece)
    return pieces


def _hotword_username() -> str:
    """The login name, or "" when there is none to read.

    The one word in the list that comes from the machine rather than from
    anything the request carried, so it is read here rather than passed in.
    Never raises: an account whose name the system will not give up costs the
    vocabulary one word, not the decode.
    """
    try:
        return str(getpass.getuser()).strip()
    except Exception:  # noqa: BLE001
        return ""


def parakeet_hotwords(history: list[str] | None = None,
                      learned: list[str] | None = None) -> str:
    """The vocabulary of this request as the hotwords string sherpa-onnx reads.

    One phrase per line, each carrying its own ":score" — the per-stream form,
    which is what lets the boost be configuration rather than something baked
    into the recognizer at build time. The score is written on every line or
    none: sherpa-onnx fills a missing score from the recognizer's default only
    for the *other* list it is merging with, so a partially-scored list gets a
    boost nobody chose.

    Learned words come first because they are the strongest evidence this
    server has — the user corrected this exact word by hand — and because the
    cap is a real one at this vocabulary's size. The login username comes next,
    always and from the system rather than from any source passed in: home and
    project paths are dictated constantly, and it is the one word whose absence
    is felt on every one of them. Reserving it here is what makes it a
    guarantee — Parakeet only ever had it when the scrollback happened to, and
    a decode with a cold history is exactly when the word is hardest to hear.
    Ahead of history is far enough: nothing the user merely typed can crowd it
    out of the cap. History and ssh hosts follow in the order they arrive, which
    history_vocabulary() has already sorted by how often and how recently the
    user typed them.

    History and ssh words are filtered twice more on the way in, because both
    of the ways that source wastes the cap are mechanical. Bare English is
    dropped for the same reason the prompt drops it — Parakeet already writes
    "and" and "here" correctly, so a slot spent there is a slot a name needed.
    And a numeric-suffix family collapses to its first member: one `echo LINE_1
    … LINE_60` in the scrollback would otherwise buy 60 of the 500 slots for a
    word the user typed once. Learned words bypass both, exactly as they bypass
    the prompt's shape test: shape is a guess at whether the model needs a word,
    and a learned word carries the answer.

    Empty in, near-empty out: a machine with no history and nothing learned is
    left with the username alone, and one whose login has no name at all gets no
    hotwords argument rather than an empty one.
    """
    ordered: list[str] = []
    seen: set[str] = set()
    families: set[str] = set()
    # The username is a source of its own, between the two, and trusted like the
    # learned words: it is a name with no pronunciation to be right about, and
    # nothing about its shape would tell the filters that.
    for source, trusted in ((learned or [], True), ([_hotword_username()], True),
                            (history or [], False)):
        for word in source:
            for piece in _hotword_pieces(word):
                key = piece.lower()
                if key in seen:
                    continue
                if not trusted:
                    if _is_common_english(piece):
                        continue
                    family = _hotword_family(piece)
                    if family in families:
                        continue
                    families.add(family)
                seen.add(key)
                ordered.append(piece)
                if len(ordered) >= MAX_HOTWORDS:
                    return _hotwords_text(ordered)
    return _hotwords_text(ordered)


def _hotword_family(piece: str) -> str:
    """The key that makes `LINE_1` and `LINE_60` one word rather than sixty.

    Stripping the trailing digit run is the whole rule: `LINE_1` and `LINE_60`
    share the stem "line_", `global_step500` and `global_step2000` share
    "global_step". It is deliberately blunt, so `sherpa-v2` and `sherpa-v3`
    collapse too — telling a version suffix from a counter needs machinery this
    does not have, and losing the second version of a name costs one slot while
    keeping a generated family costs dozens.

    A stem shorter than three characters is not a family, it is a coincidence:
    `v1` and `v2` are separate words, not two members of "v".
    """
    stem = piece.rstrip("0123456789")
    if len(stem) == len(piece) or len(stem) < 3:
        return piece.lower()
    return stem.lower()


def _hotwords_text(words: list[str]) -> str:
    score = hotword_score()
    return "\n".join(f"{word} :{score}" for word in words)


def _parakeet_word_confidences(tokens: list[str],
                               ys_log_probs: list[float]) -> dict[str, float]:
    """How sure the decoder was of each word, keyed by the word lowercased.

    Parakeet scores BPE pieces, not words: `tokens` is the piece list and
    `ys_log_probs` its per-piece log-probs, one for one. A leading space marks
    the piece that starts a word, so the pieces between two of those markers —
    plus any punctuation, which attaches to the piece before it — are one word.

    A word's probability is the *minimum* of its pieces', not their product or
    their mean: one doubted piece is what makes a word suspect, and averaging
    would let the confident pieces of a long word hide it. A word said twice
    keeps the lower of the two, for the same reason.

    Keys are lowercased and stripped the way the resolver compares its tokens,
    so a caller can look up the word it is holding without normalising twice.
    """
    if len(tokens) != len(ys_log_probs) or not tokens:
        return {}
    confidences: dict[str, float] = {}
    word, worst = "", 0.0
    for index, (piece, log_prob) in enumerate(zip(tokens, ys_log_probs)):
        if index == 0 or piece.startswith(" "):
            if word:
                _keep_lower_confidence(confidences, word, worst)
            word, worst = piece.strip(), log_prob
        else:
            word += piece
            worst = min(worst, log_prob)
    if word:
        _keep_lower_confidence(confidences, word, worst)
    return confidences


def _keep_lower_confidence(confidences: dict[str, float], word: str,
                           log_prob: float) -> None:
    key = word.lower().strip(",.!?;:")
    if not key:
        return
    probability = math.exp(log_prob)
    confidences[key] = min(confidences.get(key, probability), probability)


def _doubted_summary(confidence: dict[str, float] | None, keep: int = 3) -> str:
    """The few words the decoder was least sure of, for the request log.

    The whole dict would drown the line, and the confident words are not what
    anyone reads a log for: the least-sure words are the ones that explain a
    transcript that came out wrong.
    """
    if not confidence:
        return "-"
    worst = sorted(confidence.items(), key=lambda item: item[1])[:keep]
    return ",".join(f"{word}:{prob:.2f}" for word, prob in worst)


def run_parakeet(model_dir: Path, wav: Path,
                 hotwords: str | None = None) -> tuple[str, dict[str, float] | None]:
    """The transcript of `wav` and its per-word confidences, or ("", None).

    `hotwords` is per-request vocabulary biasing — the channel that does for
    Parakeet what --prompt does for whisper. See parakeet_hotwords() for the
    string's shape; the recognizer is built with the bpe vocabulary that
    consumes it.

    The confidences are an improvement on the transcript, never a precondition
    for one: a result that carries no per-piece log-probs, or one whose pieces
    and log-probs do not line up, yields None rather than failing the decode.

    Raises subprocess.TimeoutExpired past parakeet_deadline() for this take,
    which is whisper's shape for the same failure and reaches the phone as
    transcribe_timeout.
    """
    with wave.open(str(wav)) as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            return "", None
        rate = w.getframerate()
        frames = w.readframes(w.getnframes())
    # int16 PCM to the float32 in [-1, 1) sherpa-onnx wants. array rather than
    # numpy: this is the only array work in the server and numpy is not a
    # dependency it otherwise needs.
    pcm = array.array("h")
    pcm.frombytes(frames)
    samples = [s / 32768.0 for s in pcm]
    if not samples:
        return "", None
    # The take's own duration, off the samples already read — the same number
    # the silence gate logged — so the deadline scales with what was recorded.
    deadline = parakeet_deadline(len(samples) / rate)

    # The build too, not only the decode: the first request after a restart
    # builds the recognizer, and two of them arriving together must not race to
    # build it twice. The result is read here as well, on the same worker: the
    # native result object belongs to the recognizer this thread owns, and
    # touching its fields from the caller's thread would put a second thread
    # back on the object the single worker exists to keep to itself.
    def decode() -> tuple[str, dict[str, float] | None]:
        recognizer = parakeet_recognizer(model_dir)
        stream = recognizer.create_stream(hotwords=hotwords) if hotwords \
            else recognizer.create_stream()
        stream.accept_waveform(rate, samples)
        recognizer.decode_stream(stream)
        result = stream.result
        try:
            confidence = _parakeet_word_confidences(list(result.tokens),
                                                    list(result.ys_log_probs))
        except Exception:  # noqa: BLE001 — a transcript without them is fine
            confidence = None
        return " ".join(result.text.split()), confidence or None

    global _parakeet_pool, _parakeet_dead
    future = parakeet_pool().submit(decode)
    try:
        return future.result(timeout=deadline)
    except concurrent.futures.TimeoutError:
        # The worker is still inside the native decode and cannot be
        # interrupted, so the executor is abandoned rather than shut down —
        # shutdown() would block on the very thread that is stuck. Dropping the
        # reference leaves it to leak quietly for the life of the process,
        # which is the shorter of the two now that the engine is retired.
        _parakeet_dead = True
        _parakeet_pool = None
        raise subprocess.TimeoutExpired("parakeet decode", deadline)


def _is_common_english(word: str) -> bool:
    """Is this a word whisper writes correctly with no help from the prompt?

    The common-word list holds base forms, so an inflected one ("results",
    "running", "machines") has to be reduced before it is looked up — otherwise
    every plural in the scrollback buys space in a budget meant for names.
    """
    lowered = word.lower()
    if lowered in resolver.COMMON_WORDS:
        return True
    for suffix in ("ing", "ers", "ed", "es", "er", "s"):
        if lowered.endswith(suffix) and len(lowered) - len(suffix) >= 3:
            stem = lowered[:-len(suffix)]
            # Both spelling changes English makes when it inflects: a dropped
            # "e" ("moving" → "move") and a doubled consonant ("running" → run).
            candidates = [stem, stem + "e"]
            if len(stem) >= 2 and stem[-1] == stem[-2]:
                candidates.append(stem[:-1])
            if any(c in resolver.COMMON_WORDS for c in candidates):
                return True
    return False


def _prompt_rarity(word: str) -> float:
    """How much this word needs to be in the prompt, 0.0 meaning not at all.

    whisper already writes ordinary English correctly, so a bare dictionary word
    in the vocabulary buys nothing and costs the budget a real identifier needs.
    What earns space is everything the model cannot reach on its own: names with
    separators or internal capitals, names carrying digits, and unusual bare
    words like `camerahmr` or `sdwivedi` that are not English at all.
    """
    bare = word.strip(".,;:")
    if not bare:
        return 0.0
    if _is_common_english(bare):
        return 0.0

    score = 0.5  # not a common word: already worth something
    if any(c in bare for c in "_./-"):
        score += 1.0
    if bare[1:] != bare[1:].lower():  # camelCase, HTTPServer
        score += 0.8
    if any(c.isdigit() for c in bare) and any(c.isalpha() for c in bare):
        score += 0.5
    # A plain lowercase run of letters is dictionary-shaped even when it is not
    # in the list, so it ranks below anything carrying a separator, a capital or
    # a digit. Length is the only signal left for telling `pancake` from
    # `camerahmr`, and it is a weak one, so it ramps rather than steps: a short
    # bare word is probably English, a long one is probably a coined name.
    if bare.isalpha() and bare.islower():
        score += min(0.4, max(-0.3, (len(bare) - 7) * 0.1))
    return score


# Learned words are the strongest evidence in the prompt — the user corrected
# whisper by hand, twice, on this exact word — but they are also the source
# least able to say whether today's utterance will contain them. Capped so a
# growing store cannot squeeze the screen and the cwd out of the 20 slots.
MAX_PROMPT_LEARNED = 5


def transcribe_prompt(screen: list[str], cwd: str,
                      history: list[str] | None = None,
                      scrollback: list[str] | None = None,
                      learned: list[str] | None = None) -> str:
    """A whisper --prompt naming the words this user is about to say.

    whisper conditions on the prompt as if it were text it had just decoded, so
    a natural sentence followed by the vocabulary biases it towards `pytest`
    over "pie test" without teaching it a format it then tries to imitate.

    The budget is spent on rarity rather than on source order alone. Every
    candidate is scored by how badly whisper needs it — `sdwivedi` and
    `test_camerahmr.py` are words the model cannot reach unaided, while `data`
    and `report` are words it already writes correctly — and the cap then cuts
    from the bottom of that ranking instead of from the end of the last source.

    `scrollback` is a wider capture of the same pane, reaching back past the
    visible screen. It is a separate parameter rather than a longer `screen`
    because screen_tokens() keeps only its last MAX_SCREEN_LINES lines — the
    exact window the register detection is entitled to see — so a longer list
    handed to it would be truncated back to the visible screen and the older
    lines lost.

    `learned` are words this user has corrected by hand in past transcripts,
    most recently reinforced first. They carry the highest source weight there
    is and are capped at MAX_PROMPT_LEARNED — see that constant.
    """
    scored: list[tuple[float, float, int, str]] = []
    seen: set[str] = set()
    order = 0
    lead = "Terminal session. Commands and files: "
    room = MAX_PROMPT_CHARS - len(lead)
    kept: list[str] = []
    used = 0

    def take(words, source: float, ranked: bool = False,
             floor: float = 0.0) -> None:
        """Score one source's words. `ranked` means the source already ordered
        them by importance, and that ordering is folded into the score.

        `floor` is a rarity this source's words are worth regardless of their
        shape. Only the learned source sets it: shape is a guess at whether
        whisper needs a word, and a learned word carries the answer — the user
        already corrected this exact word by hand, twice.
        """
        nonlocal order
        words = list(words)
        for position, word in enumerate(words):
            word = str(word).strip()
            # Single letters and pure numbers cost prompt budget and bias
            # nothing; the point is names the model would otherwise miss.
            if len(word) < 2 or word.lower() in seen or not any(c.isalpha() for c in word):
                continue
            rarity = max(_prompt_rarity(word), floor)
            if rarity <= 0.0:
                # A bare English word the model already spells correctly. It
                # would occupy budget a real identifier needs, so it is dropped
                # outright rather than merely ranked last.
                continue
            weight = source
            if ranked and words:
                # Rarity says how badly whisper needs a word; it does not say
                # whether the user will ever utter it. For a source that has
                # already ranked its words by how much they are really used,
                # that ranking must dominate shape — `echo LINE_1` … `LINE_60`
                # are sixty separator-and-digit tokens scoring the shape maximum
                # that this user ran once, and on shape alone they fill the
                # whole prompt ahead of the paths he types daily. Rarity is
                # scaled down to a tiebreaker so it orders words of comparable
                # standing instead of reordering the list wholesale.
                weight += 2.0 * (1.0 - position / len(words))
                rarity *= 0.25
            seen.add(word.lower())
            # `order` keeps the sort total and therefore deterministic: equal
            # scores stay in the order the sources produced them.
            scored.append((rarity + weight, weight, -order, word))
            order += 1

    username = ""
    try:
        # Home-directory paths are dictated constantly, and the username is
        # otherwise only in the vocab when it happens to be on screen.
        username = str(getpass.getuser()).strip()
    except Exception:
        username = ""
    # The username is always included, ahead of the ranking: home-directory paths
    # are dictated constantly and it is the one word whose absence is felt on
    # every single one of them. Its slot and characters are reserved here, before
    # any take() call, because `seen` only records that a word was *scored* — not
    # that it will survive the cut below. Reserving after scoring and testing
    # `not in seen` silently dropped the username whenever another source had
    # also offered it (history, a cwd path segment) and the ranking then filled
    # all MAX_PROMPT_WORDS slots with higher-scoring words. Adding it to `seen`
    # now also keeps every later source from scoring it a second time.
    if username and len(username) >= 2:
        seen.add(username.lower())
        kept.append(username)
        used += len(username) + 1

    # Learned words first, and at the top weight: every other source is a guess
    # that the user might say a word, while this one is a record that whisper
    # got this exact word wrong and the user fixed it by hand twice. Capped
    # rather than trusted wholesale — see MAX_PROMPT_LEARNED. `floor` keeps a
    # plain-looking learned word (`sdwivedi` scores like any lowercase run) from
    # being dropped by the shape test, which is precisely the case where shape
    # was the thing that failed.
    take(list(learned or [])[:MAX_PROMPT_LEARNED], 4.0, floor=1.5)
    # Source weight breaks ties between equally rare words: what is on screen is
    # what the user is looking at, and is likelier to be what they are saying.
    take(resolver.screen_tokens(screen), 3.0)
    # Scrollback second, so a word visible right now is claimed by the line
    # above at the full screen weight and only the older words arrive here.
    # 2.5 rather than 3.0: what has scrolled off is still the user's own
    # session and outranks the cwd listing, but a filename from an hour ago is
    # not what they are looking at. The capture overlaps the visible screen and
    # is passed whole — trimming it to the non-overlapping head would mean
    # guessing where `screen` ended, and `seen` already does that exactly.
    if scrollback:
        take(resolver.screen_tokens(scrollback, limit=len(scrollback)), 2.5)
    if cwd:
        names, branches = resolver.cwd_vocabulary(cwd)
        take(names, 2.0)
        take(branches, 2.0)
    take(tmux_names(), 1.0)
    # Last by source weight, and deliberately so: history is the broadest source
    # and the only one that can name a path nowhere near today's session, but a
    # word in front of the user beats one from last month at equal rarity.
    # `ranked`, because history_vocabulary() has already sorted it by how often
    # and how recently each word was actually used.
    take(history or [], 0.5, ranked=True)

    scored.sort(key=lambda t: (-t[0], -t[1], -t[2]))
    for _, _, _, word in scored:
        if len(kept) >= MAX_PROMPT_WORDS:
            break
        # `continue`, not `break`: a single very long path must not end the fill
        # when shorter words behind it still fit.
        if used + len(word) + 1 > room:
            continue
        kept.append(word)
        used += len(word) + 1
    if not kept:
        return ""
    # Space-separated, not comma-joined: whisper conditions on the prompt as
    # recently-decoded text, so a comma-separated list teaches it to emit
    # comma-fragmented transcripts for spoken paths (", slash, is, last,
    # cluster,"). Space-separated keeps the vocabulary bias without the
    # format imitation.
    return lead + " ".join(kept) + "."


# Below this fraction of full scale, no 20 ms frame in the clip holds anything
# whisper should be asked about. Real speech in the benchmark peaks at frame RMS
# around 0.3 of full scale, so this sits ~30x under the quietest thing that
# matters — the gate is meant to catch an accidental tap, never a soft talker.
SILENCE_RMS = 0.01
MIN_AUDIO_SECONDS = 0.5


@dataclasses.dataclass
class SilenceCheck:
    """The gate's verdict plus the metrics it was computed from.

    Truthy/falsy exactly like the plain bool this replaces (`__bool__` mirrors
    `verdict`), so every existing `if is_silent(wav):` / `assert is_silent(...)`
    call site keeps working unchanged; callers that want the numbers (logging)
    read the fields instead of recomputing them.
    """

    verdict: bool
    duration_s: float = 0.0
    peak_rms: float = 0.0        # fraction of full scale, whole-clip peak sample
    max_frame_rms: float = 0.0   # fraction of full scale, peak 20ms-frame RMS

    def __bool__(self) -> bool:
        return self.verdict


def is_silent(wav: Path) -> SilenceCheck:
    """Whether the clip holds no speech worth spending a transcription on.

    whisper hallucinates confidently on silence — it will answer a pocket tap
    with a sentence nobody said — so the cheap check happens here rather than
    letting the model invent something the user then has to delete.

    Anything unreadable answers False: a clip this cannot parse is whisper's
    problem to have, not a reason to silently drop what the user said.
    """
    try:
        with wave.open(str(wav), "rb") as clip:
            if clip.getsampwidth() != 2:  # decode_audio always writes s16
                return SilenceCheck(False)
            rate = clip.getframerate() or 16000
            frames = clip.getnframes()
            duration_s = frames / rate
            if frames < rate * MIN_AUDIO_SECONDS:
                return SilenceCheck(True, duration_s=duration_s)
            samples = array.array("h", clip.readframes(frames))
    except (OSError, wave.Error, ValueError):
        return SilenceCheck(False)
    if sys.byteorder == "big":
        samples.byteswap()  # wave data is little-endian
    if not samples:
        return SilenceCheck(True, duration_s=duration_s)

    peak_rms = max(abs(s) for s in samples) / 32768

    # Peak frame RMS, not overall: a short word inside a long quiet recording
    # has to keep the clip, and averaging would bury it.
    step = max(1, int(rate * 0.02))
    limit = SILENCE_RMS * 32768
    max_frame_rms = 0.0
    for start in range(0, len(samples) - step + 1, step):
        window = samples[start:start + step]
        rms = math.sqrt(sum(s * s for s in window) / len(window))
        max_frame_rms = max(max_frame_rms, rms)
        if rms >= limit:
            return SilenceCheck(False, duration_s=duration_s, peak_rms=peak_rms,
                                max_frame_rms=max_frame_rms / 32768)
    return SilenceCheck(True, duration_s=duration_s, peak_rms=peak_rms,
                        max_frame_rms=max_frame_rms / 32768)


def run_whisper(binary: Path, model: Path, wav: Path, prompt: str) -> str:
    """The transcript of `wav`, or "" if whisper produced nothing usable.

    LD_LIBRARY_PATH points at the install directory because the binary ships
    with its own ggml shared objects: the RUNPATH baked in at build time names
    wherever it was compiled, which is not where it ends up.
    """
    argv = [
        str(binary), "-m", str(model), "-f", str(wav),
        "-t", str(min(8, os.cpu_count() or 4)),
        "-nt",  # no timestamps — the compose bar wants a sentence
        "-np",  # no progress prints, so stdout is only the transcript
    ]
    if prompt:
        argv += ["--prompt", prompt]

    env = dict(os.environ)
    lib = str(binary.parent)
    env["LD_LIBRARY_PATH"] = (
        lib + os.pathsep + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else lib
    )
    proc = subprocess.run(argv, capture_output=True, text=True,
                          timeout=WHISPER_TIMEOUT_S, env=env)
    if proc.returncode != 0:
        return ""
    # whisper marks non-speech as bracketed events ([BLANK_AUDIO], [MUSIC]);
    # they are not words the user said, so they must not reach the compose bar.
    text = re.sub(r"[\[(](BLANK_AUDIO|INAUDIBLE|MUSIC|SOUND|NOISE)[^\])]*[\])]",
                  " ", proc.stdout, flags=re.IGNORECASE)
    return " ".join(text.split())


# iOS MediaRecorder writes fragmented mp4 (audio/mp4; codecs=mp4a.40.2) whose
# per-fragment timestamps restart at zero; ffmpeg's mp4 demuxer then decodes
# only the first fragment instead of the whole recording. Below this size an
# ADTS extraction is assumed to have failed rather than produced a real clip,
# so the direct-decode fallback runs instead of handing whisper a fragment.
MIN_EXTRACTED_AAC_BYTES = 256


def _looks_like_aac_in_mp4(content_type: str) -> bool:
    ct = content_type.lower()
    return "mp4" in ct or "aac" in ct


def ffmpeg_exe() -> str | None:
    """The ffmpeg this install decodes with, or None if it has none.

    imageio-ffmpeg carries a static build inside its wheel, so the venv
    requirements.txt builds already has an ffmpeg and nobody has to install
    one by hand — a machine without one answered no_ffmpeg to every dictation.
    A system ffmpeg is the fallback, for the platforms that wheel ships no
    binary for; with neither in, the transcribe route still answers no_ffmpeg.
    """
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        exe = ""
    if exe and os.path.isfile(exe) and os.access(exe, os.X_OK):
        return exe
    return shutil.which("ffmpeg")


def _extract_aac(src: Path, aac: Path) -> bool:
    """Pull the raw AAC stream out of a (possibly fragmented) mp4 container.

    `-c copy -f adts` bypasses the mp4 demuxer's timestamp bookkeeping
    entirely, which is what the fragmented-recording bug lives in. ffmpeg
    prints many harmless "non monotonically increasing dts" warnings doing
    this — expected noise, not a sign of failure; only the exit code and the
    output size say whether it worked.
    """
    proc = subprocess.run(
        [ffmpeg_exe() or "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
         "-y", "-i", str(src), "-c", "copy", "-f", "adts", str(aac)],
        capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_S)
    return (proc.returncode == 0 and aac.exists()
            and aac.stat().st_size >= MIN_EXTRACTED_AAC_BYTES)


def _decode_to_wav(src: Path, wav: Path) -> bool:
    proc = subprocess.run(
        [ffmpeg_exe() or "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
         "-t", str(MAX_AUDIO_SECONDS), "-i", str(src),
         "-ar", "16000", "-ac", "1", "-f", "wav", "-y", str(wav)],
        capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_S)
    return proc.returncode == 0 and wav.exists() and wav.stat().st_size > 0


def decode_audio(raw: bytes, wav: Path, content_type: str = "") -> str:
    """Turn whatever the phone recorded into the 16 kHz mono WAV whisper wants.

    Returns "" on success or an error key. For AAC-in-mp4 uploads (iOS
    MediaRecorder), the container is often fragmented in a way that makes
    ffmpeg's mp4 demuxer decode only the first fragment; extracting the raw
    ADTS stream first (`-c copy -f adts`) bypasses that broken container
    bookkeeping, then the ADTS is decoded to WAV as usual. Any other input
    (webm/opus, wav, or a failed/undersized extraction) falls back to the
    existing direct decode, so the client's Content-Type is a hint, never a
    trust boundary — ffmpeg still reads the actual container from the bytes.
    """
    src = wav.with_suffix(".in")
    src.write_bytes(raw)

    if _looks_like_aac_in_mp4(content_type):
        aac = wav.with_suffix(".aac")
        if _extract_aac(src, aac) and _decode_to_wav(aac, wav):
            return ""

    if _decode_to_wav(src, wav):
        return ""
    return "undecodable_audio"


def voice_keep_limit() -> int:
    """How many takes POCKETTUI_VOICE_KEEP asks to keep; 0 (the default) is off.

    Unparseable reads as "unset", the way hotword_score() treats a malformed
    number: a typo in the environment must not cost a user their dictation.
    """
    raw = os.environ.get("POCKETTUI_VOICE_KEEP", "").strip()
    try:
        return max(0, int(raw)) if raw else 0
    except ValueError:
        return 0


def voice_keep_stem(dev: str) -> str:
    """`<YYYYMMDD-HHMMSS>-<dev>`, the name a take's three files share.

    Local time, to line up with the journal the take is read alongside. The
    counter is for two takes inside one second — rare from a single phone, but
    the second one would otherwise overwrite the first; it sorts after the bare
    stem and before the next second, which is the order the prune reads.
    """
    dev = VOICE_KEEP_UNSAFE_RE.sub("", dev)[:32] or "unknown"
    stem = f"{time.strftime('%Y%m%d-%H%M%S')}-{dev}"
    if not (VOICE_KEEP_DIR / f"{stem}.orig").exists():
        return stem
    for n in range(1, 100):
        if not (VOICE_KEEP_DIR / f"{stem}-{n:02d}.orig").exists():
            return f"{stem}-{n:02d}"
    return stem


def voice_keep_audio(stem: str, raw: bytes, wav: Path) -> None:
    """Save the upload as received and the 16 kHz wav it decoded to.

    Written while the decode's temp dir is still alive, since the wav dies with
    it; the json sidecar follows once the text is known. OSError is swallowed
    like the VOICE_DEBUG snapshots — a corpus is a diagnostic, never a reason
    to fail somebody's dictation.
    """
    try:
        VOICE_KEEP_DIR.mkdir(parents=True, exist_ok=True)
        (VOICE_KEEP_DIR / f"{stem}.orig").write_bytes(raw)
        shutil.copyfile(wav, VOICE_KEEP_DIR / f"{stem}.wav")
    except OSError:
        pass


def voice_keep_meta(stem: str, limit: int, *, session: str, dev: str,
                    engine: str, content_type: str, nbytes: int,
                    duration: float, silent: bool, raw_text: str = "",
                    text: str = "", confidence: dict[str, float] | None = None,
                    unsure: list[str] | None = None) -> None:
    """Write the take's json sidecar, then prune the corpus to `limit` takes.

    One place defines the record, so all three exits that can produce a take —
    the silence gate, an empty transcript, a resolved one — describe it the
    same way. Silent takes are kept and marked rather than skipped: a gate that
    fired on real speech is exactly what a benchmark is looking for.
    """
    meta = {
        "session": session,
        "dev": dev,
        "engine": engine,
        "content_type": content_type,
        "bytes": nbytes,
        "duration": round(duration, 2),
        "silent": silent,
        "raw": raw_text,
        "text": text,
        "doubted": _doubted_summary(confidence),
        "unsure": unsure or [],
    }
    try:
        VOICE_KEEP_DIR.mkdir(parents=True, exist_ok=True)
        part = VOICE_KEEP_DIR / f"{stem}.json.part"
        part.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
        part.replace(VOICE_KEEP_DIR / f"{stem}.json")
    except OSError:
        pass
    log(f"voice keep stem={stem} silent={str(silent).lower()} "
        f"dropped={voice_keep_prune(limit)}")


def voice_keep_prune(limit: int) -> int:
    """Delete every file of the takes older than the newest `limit` stems.

    Stems sort chronologically by construction, so the newest are the tail of
    the sorted set. A take whose sidecar never made it still counts as one, so
    an interrupted request cannot leave audio behind forever. Returns how many
    takes were dropped, for the log line.
    """
    if limit <= 0:
        return 0
    dropped = 0
    try:
        stems = sorted({p.stem for p in VOICE_KEEP_DIR.iterdir()
                        if p.suffix in VOICE_KEEP_SUFFIXES})
        for stem in stems[:-limit]:
            for suffix in VOICE_KEEP_SUFFIXES:
                (VOICE_KEEP_DIR / f"{stem}{suffix}").unlink(missing_ok=True)
            dropped += 1
    except OSError:
        pass
    return dropped


@app.get("/api/voice_status")
def api_voice_status() -> Response:
    """Which engines this install has, and which one a request would get.

    Two separate questions, because the client uses them for different things:
    `engines` says what it may offer the user to pick between, while `active` is
    what it gets by asking for nothing — "" when neither is installed, and the
    env-forced engine when the operator has pinned one, so a machine that ignores
    the picker says so here rather than in a surprising transcript.
    """
    return no_store(JSONResponse({
        "engines": {"parakeet": parakeet_available(),
                    "whisper": bool(whisper_paths()[0])},
        "active": voice_engine(),
    }))


@app.post("/api/transcribe")
async def api_transcribe(request: Request) -> Response:
    """Transcribe recorded audio into text the terminal would accept.

    The body is the raw recording rather than a multipart form: the phone has
    exactly one file to send, and reading it directly keeps python-multipart out
    of the dependency list. Every failure answers a shape the client can fall
    back on — it drops to the phone's own dictation rather than losing what the
    user just said.
    """
    raw = await request.body()
    session = str(request.query_params.get("session", ""))
    dev = str(request.query_params.get("dev", ""))
    engine = str(request.query_params.get("engine", ""))
    content_type = request.headers.get("content-type", "")
    # Reading the body needs the event loop, but ffmpeg and whisper must not
    # hold it for the seconds they take — every other session on this server
    # would stall behind them.
    return await run_in_threadpool(
        transcribe, raw, session, dev if DEV_RE.match(dev) else "",
        content_type=content_type, engine=engine)


def transcribe(raw: bytes, session: str, dev: str, content_type: str = "",
               engine: str = "") -> Response:
    """The transcription pipeline, off the event loop.

    Split from the route so the subprocess work runs in the threadpool the way
    every other handler here does, and so the tests can drive it without HTTP.
    `content_type` is only for the debug log line below (see VOICE_DEBUG) —
    decode_audio never trusts it, since ffmpeg reads the container from the
    bytes themselves. `engine` is what the client asked for, which voice_engine()
    weighs against the env and this install's assets.
    """
    # Assets before body: an install without the voice pieces answers the same
    # way whatever it was sent, which lets the phone probe with an empty body
    # before it records rather than telling the user after the fact.
    engine = voice_engine(engine)
    if not engine:
        return JSONResponse({"error": "not_setup"}, status_code=503)
    binary, model = whisper_paths() if engine == "whisper" else (None, None)
    if not ffmpeg_exe():
        return JSONResponse({"error": "no_ffmpeg"}, status_code=503)

    if not raw:
        return JSONResponse({"error": "empty_audio"}, status_code=422)
    if len(raw) > MAX_AUDIO_BYTES:
        return JSONResponse({"error": "audio_too_large"}, status_code=413)

    if VOICE_DEBUG:
        try:
            VOICE_DEBUG_ORIG_PATH.write_bytes(raw)
        except OSError:
            pass

    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="pockettui-voice-") as tmp:
            wav = Path(tmp) / "audio.wav"
            error = decode_audio(raw, wav, content_type)
            if error:
                log(f"transcribe content-type={content_type!r} bytes={len(raw)} "
                    f"decode_error={error}")
                return JSONResponse({"error": error}, status_code=422)

            if VOICE_DEBUG:
                try:
                    shutil.copyfile(wav, VOICE_DEBUG_WAV_PATH)
                except OSError:
                    pass

            # The take's audio is saved here, where the wav still exists; its
            # sidecar is written at whichever exit this request ends up taking.
            keep_limit = voice_keep_limit()
            keep_stem = voice_keep_stem(dev) if keep_limit else ""
            if keep_stem:
                voice_keep_audio(keep_stem, raw, wav)

            # An accidental tap costs nothing here, rather than a second of CPU
            # and a hallucinated sentence in the user's compose bar.
            check = is_silent(wav)
            if check:
                # Tests may stub is_silent down to a plain bool; only a real
                # SilenceCheck carries metrics to log.
                duration_s = getattr(check, "duration_s", 0.0)
                peak_rms = getattr(check, "peak_rms", 0.0)
                max_frame_rms = getattr(check, "max_frame_rms", 0.0)
                # ffmpeg's `-t MAX_AUDIO_SECONDS` decode cap silently drops
                # anything past it; the client needs to know its upload was
                # cut short even when what survived reads as silence.
                truncated = duration_s >= MAX_AUDIO_SECONDS - 0.05
                log(f"transcribe content-type={content_type!r} bytes={len(raw)} "
                    f"duration={duration_s:.2f}s peak={peak_rms:.4f} "
                    f"max_frame_rms={max_frame_rms:.4f} silent=yes "
                    f"truncated={truncated} ms=0 raw=''")
                if keep_stem:
                    voice_keep_meta(keep_stem, keep_limit, session=session,
                                    dev=dev, engine=engine,
                                    content_type=content_type, nbytes=len(raw),
                                    duration=duration_s, silent=True)
                payload = {"text": "", "raw": "", "ms": 0}
                if truncated:
                    payload["truncated"] = True
                return no_store(JSONResponse(payload))

            # Gathered before the transcript so the prompt can steer the decode,
            # and reused after it for the register and the vocabulary index.
            target = resolve_target(session, dev)
            screen = capture_pane(target) if target else []
            cwd = pane_cwd(target) if target else ""
            # A second, wider capture for the prompt vocabulary only. The words
            # that have scrolled off are still worth biasing the decode
            # towards; they must not reach the resolver, where the register
            # detection and the window matching are entitled to see exactly the
            # visible pane and nothing older.
            scrollback = capture_pane(target, lines=PROMPT_SCROLLBACK_LINES) if target else []

            # The paths a user dictates are frequently nowhere near this pane —
            # a cluster mount typed a hundred times last month is in neither the
            # screen nor the cwd, and the history file is the only source that
            # has ever seen those words. Parsed once and cached, so this is a
            # dict lookup on every request after the first.
            # Configured ssh hosts ride the same channel, after history: they
            # are the same kind of word (something the user says that is
            # nowhere in this pane) and belong at the same low weight.
            # Home dotfile names ride it last, for the same reason and one more
            # of their own: "open bashrc" is a word a zsh user's history has
            # never contained, so this is the only source that has it at all.
            history = (resolver.history_vocabulary() + resolver.ssh_hosts()
                       + resolver.dotfile_names())
            # Words this user has corrected by hand in past transcripts. Read
            # from the same cached-on-(mtime, size) store the resolver uses, so
            # this is a dict lookup once the file has been read.
            learned = resolver.learned_words()

            decode_started = time.monotonic()
            hotword_count = 0
            confidence = None
            if engine == "parakeet":
                # No prompt: Parakeet takes none. The same vocabulary rides
                # hotwords instead, which is this engine's equivalent channel.
                # Biasing is an improvement to the decode, never a precondition
                # for one — anything that goes wrong assembling or applying it
                # costs the user their hotwords, not their transcript.
                try:
                    hotwords = parakeet_hotwords(history, learned)
                except Exception:  # noqa: BLE001 — decode without them instead
                    hotwords = ""
                hotword_count = len(hotwords.splitlines()) if hotwords else 0
                try:
                    text, confidence = run_parakeet(parakeet_model_dir(), wav,
                                                    hotwords=hotwords or None)
                except subprocess.TimeoutExpired:
                    # A deadline is not a hotword problem, and retrying without
                    # them would queue a second full wait behind the worker that
                    # is already stuck — the phone would wait twice as long for
                    # the answer the first failure already knew.
                    raise
                except Exception:  # noqa: BLE001
                    hotword_count = 0
                    text, confidence = run_parakeet(parakeet_model_dir(), wav)
            else:
                text = run_whisper(binary, model, wav,
                                   transcribe_prompt(screen, cwd, history,
                                                     scrollback, learned))
            decode_ms = int((time.monotonic() - decode_started) * 1000)
            ms = int((time.monotonic() - started) * 1000)

        truncated = check.duration_s >= MAX_AUDIO_SECONDS - 0.05
        log(f"transcribe content-type={content_type!r} bytes={len(raw)} "
            f"duration={check.duration_s:.2f}s peak={check.peak_rms:.4f} "
            f"max_frame_rms={check.max_frame_rms:.4f} silent=no "
            f"truncated={truncated} engine={engine} hotwords={hotword_count} "
            f"decode_ms={decode_ms} ms={ms} "
            f"doubted={_doubted_summary(confidence)} raw={text[:80]!r}")

        if not text:
            if keep_stem:
                voice_keep_meta(keep_stem, keep_limit, session=session, dev=dev,
                                engine=engine, content_type=content_type,
                                nbytes=len(raw), duration=check.duration_s,
                                silent=False, confidence=confidence)
            payload = {"text": "", "raw": "", "ms": ms}
            if truncated:
                payload["truncated"] = True
            return no_store(JSONResponse(payload))

        result = resolver.resolve(text, screen=screen, cwd=cwd,
                                  tmux_names=tmux_names(),
                                  budget=TRANSCRIBE_BUDGET_S, asr=True,
                                  extra_vocab=history, confidence=confidence)
        # Doubt is only worth flagging to the user for a word that actually
        # reached them: the resolver already rewrites plenty of what the
        # decoder got wrong, and re-litigating its low-confidence guesses
        # after they've been corrected would just teach the user to distrust
        # words that are no longer there. So this walks result["text"], the
        # final surface the phone shows, not the raw ASR output the decoder
        # produced before resolver.resolve() had a chance to fix it.
        unsure: list[str] = []
        if confidence:
            seen: set[str] = set()
            for word in result["text"].split():
                key = word.lower().strip(",.!?;:")
                if (key and key not in seen and key in confidence
                        and confidence[key] < resolver.ASR_CONF_LOW):
                    seen.add(key)
                    unsure.append(word)
        if unsure:
            log(f"transcribe unsure={','.join(unsure)}")
        if keep_stem:
            voice_keep_meta(keep_stem, keep_limit, session=session, dev=dev,
                            engine=engine, content_type=content_type,
                            nbytes=len(raw), duration=check.duration_s,
                            silent=False, raw_text=text, text=result["text"],
                            confidence=confidence, unsure=unsure)
        payload = {"text": result["text"], "raw": text, "ms": ms}
        if truncated:
            payload["truncated"] = True
        if unsure:
            payload["unsure"] = unsure
        return no_store(JSONResponse(payload))
    except subprocess.TimeoutExpired:
        return JSONResponse({"error": "transcribe_timeout"}, status_code=500)
    except Exception:  # noqa: BLE001 — the phone gets a shape, never a traceback
        return JSONResponse({"error": "transcribe_failed"}, status_code=500)


@app.post("/api/learn")
def api_learn(body: dict = Body(...)) -> Response:
    """Record that the user edited a transcript before sending it.

    The edit is the only labelled data this feature ever gets: whisper proposed
    `heard`, the user sent `sent`, and the difference between them names the
    words it got wrong. Extraction and every gate on it live in the resolver —
    this route only carries the pair across and appends what survives.

    Always answers 200. The phone fires this and forgets it; there is no UI for
    a failure to reach, and a learning miss costs the user nothing they would
    ever notice. Nothing leaves this machine.
    """
    heard = str(body.get("heard", "") or "")
    sent = str(body.get("sent", "") or "")
    learned = 0
    if heard.strip() and sent.strip() and heard != sent:
        try:
            learned = resolver.learn_corrections(heard, sent)
        except Exception:  # noqa: BLE001 — never let a lesson break a send
            learned = 0
    return no_store(JSONResponse({"learned": learned}))


@app.get("/api/learned")
def api_learned() -> Response:
    """Every correction the store holds, so the user can see what was learned.

    Newest-use first, unpromoted entries included: a pair the user has only
    corrected once is exactly the one they most want to catch before it fires
    twice and starts rewriting transcripts on its own.
    """
    entries = sorted(resolver.load_learned(), key=lambda e: e["last_ts"], reverse=True)
    out = [{
        "wrong": e["wrong"],
        "right": e["right"],
        "count": e["count"],
        "utterances": e["utterances"],
        "last_ts": e["last_ts"],
        "promoted": e["utterances"] >= resolver.LEARNED_PROMOTE_AT,
    } for e in entries]
    return no_store(JSONResponse({"entries": out}))


@app.post("/api/learned_delete")
def api_learned_delete(body: dict = Body(...)) -> Response:
    """Remove one learned pair, or all of them with `{"all": true}`."""
    if body.get("all"):
        deleted = resolver.clear_learned()
    else:
        wrong = str(body.get("wrong", "") or "")
        right = str(body.get("right", "") or "")
        deleted = resolver.delete_correction(wrong, right) if wrong and right else 0
    return no_store(JSONResponse({"deleted": deleted}))


@app.post("/api/session")
def api_new_session(request: Request, body: dict = Body(...)) -> Response:
    """Create a detached tmux session the phone can then attach to.

    Detached because this server has no tty to attach from; the phone picks the
    session up over the usual WebSocket route once it appears in the list.
    """
    refusal = throttled("session_mutate", RATE_SESSION_MUTATE, request)
    if refusal is not None:
        return refusal

    name, error = validate_session_name(body.get("name", ""))
    if error:
        return JSONResponse({"error": error}, status_code=400)

    # An id from SESSION_AGENTS and nothing else: the command typed is this
    # server's, never a line the client wrote.
    agent = str(body.get("agent", "") or "")
    if agent and agent not in SESSION_AGENTS:
        return JSONResponse({"error": f"Unknown agent: {agent}"}, status_code=400)

    start_dir = str(body.get("dir", "")).strip()
    start_dir = os.path.expanduser(start_dir) if start_dir else os.path.expanduser("~")
    if not os.path.isdir(start_dir):
        return JSONResponse(
            {"error": f"No such directory: {start_dir}"}, status_code=400)
    # Only a JSON true skips the agent's permission prompts.
    command = agent_command(agent, body.get("skip") is True, start_dir) if agent else ""

    set_claude_hscroll()
    # Terminal multiplexers that wrap the shell (cmux) export a ZDOTDIR pointing
    # at a per-attach relay dir, and it sticks in the tmux server environment
    # long after that dir is gone. New sessions inherit it, zsh looks for .zshrc
    # somewhere that does not exist, and the pane comes up with none of the
    # user's config. Pin it to $HOME — where zsh looks when ZDOTDIR is unset.
    # Setting it empty does NOT work: zsh then resolves .zshrc against "", and
    # new-session has no -u to drop a variable outright. tmux before 3.2 has no
    # new-session -e at all, so there the pin is skipped (tmux_zdotdir_env).
    if tmux_new_session(name, "-c", start_dir) != 0:
        why = tmux_stderr()
        return JSONResponse(
            {"error": f"tmux could not create '{name}': {why}" if why
             else f"tmux could not create '{name}'."},
            status_code=500)
    # This may be the command that started the tmux server, and a global hook
    # dies with the server it was set on.
    install_title_hook()
    if os.path.normpath(start_dir) != os.path.normpath(os.path.expanduser("~")):
        recent_dirs_add(start_dir)
    # Typed at the prompt rather than given to new-session as the pane's
    # command, the way a restore resumes one: the login shell's PATH finds the
    # agent, and quitting it leaves a shell in the folder.
    if command:
        tmux("send-keys", "-t", f"={name}:", "-l", "--", command)
        tmux("send-keys", "-t", f"={name}:", "Enter")
    return no_store(JSONResponse({"session": name}))


# The agents the new-session sheet can start, by the id the client sends: the
# label the sheet shows, then the programs that can be it, the first one found
# winning. Each is (the binary to look for, the command typed at the prompt,
# the command that starts it with its permission prompts off). Claude Code and
# Codex go by the same id and label in RESTORE_RESUME; Gemini has no entry
# there, so a restore brings its session back as a shell.
SESSION_AGENTS = {
    "claude": ("Claude Code", (
        ("claude", "claude", "claude --dangerously-skip-permissions"),)),
    "codex": ("Codex", (
        ("codex", "codex", "codex --dangerously-bypass-approvals-and-sandbox"),)),
    # Google's gemini CLI turns individual accounts away to the Antigravity
    # CLI, agy. Both still ask whether to trust a new folder with only their
    # skip flag on, hence the second one; {trust} is agent_command's to fill.
    "gemini": ("Gemini", (
        ("agy", "agy", "agy --dangerously-skip-permissions --settings {trust}"),
        ("gemini", "gemini", "gemini --yolo --skip-trust"))),
}

# The service's own PATH rarely holds where these live (nvm, ~/.local/bin), so
# whatever it cannot find is asked of the user's login shell, which a new pane
# runs. The answer is cached: an rc file can take seconds to source.
AGENT_PROBE_TIMEOUT_S = 8.0
AGENT_PROBE_TTL_S = 600.0
# How long the options route waits on a probe in flight before answering
# without it.
AGENT_PROBE_WAIT_S = 1.5
AGENT_PROBE_MARK = "__ptui_agent__"
_AGENT_PROBE: dict = {"at": 0.0, "found": None, "thread": None}
_AGENT_PROBE_LOCK = threading.Lock()


def agent_programs() -> list[str]:
    return [p[0] for _, programs in SESSION_AGENTS.values() for p in programs]


def agent_on_service_path(name: str) -> bool:
    return shutil.which(name) is not None


def agent_login_probe(names: list[str]) -> dict[str, bool] | None:
    """Which of `names` the login shell finds, or None when it could not say.

    Interactive as well as login, because a tmux pane's shell is both and nvm
    and friends are set up in the rc file. In a session of its own so a timeout
    takes down whatever the rc file started along with the shell. Only an
    answer that reached the closing marker counts: an rc file that execs
    something else or a shell that cannot parse the line says nothing.
    """
    if not names:
        return {}
    mark = AGENT_PROBE_MARK
    script = "; ".join(
        f"command -v {shlex.quote(n)} >/dev/null 2>&1 && echo {mark}{n}"
        for n in names) + f"; echo {mark}done"
    try:
        p = subprocess.Popen(
            [restore_default_shell(), "-l", "-i", "-c", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd=os.path.expanduser("~"),
            start_new_session=True, text=True, errors="replace")
    except OSError:
        return None
    try:
        out, _ = p.communicate(timeout=AGENT_PROBE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=1)
        except (subprocess.SubprocessError, OSError):
            pass
        return None
    said = set(out.split())
    if mark + "done" not in said:
        return None
    return {n: mark + n in said for n in names}


def _agent_probe_run() -> None:
    names = agent_programs()
    missing = [n for n in names if not agent_on_service_path(n)]
    found = {n: True for n in names if n not in missing}
    login = agent_login_probe(missing) if missing else {}
    for n in missing:
        # Unknown is not absent: a shell that could not answer leaves the
        # agent offered, and the worst case is a "command not found" the user
        # can read in the pane.
        found[n] = True if login is None else login.get(n, True)
    with _AGENT_PROBE_LOCK:
        _AGENT_PROBE.update(at=time.monotonic(), found=found, thread=None)


def agent_programs_found(wait: float = AGENT_PROBE_WAIT_S) -> dict[str, bool]:
    """Program -> whether it is there, from the cache where it is fresh.

    A stale or missing answer starts one probe in the background and waits for
    it at most `wait` seconds; past that the last answer stands, or, with none
    yet, every program counts as there.
    """
    with _AGENT_PROBE_LOCK:
        found, at, worker = _AGENT_PROBE["found"], _AGENT_PROBE["at"], _AGENT_PROBE["thread"]
        if found is not None and time.monotonic() - at < AGENT_PROBE_TTL_S:
            return dict(found)
        if worker is None:
            worker = threading.Thread(target=_agent_probe_run, daemon=True,
                                      name="agent-probe")
            _AGENT_PROBE["thread"] = worker
            worker.start()
    worker.join(wait)
    with _AGENT_PROBE_LOCK:
        found = _AGENT_PROBE["found"]
    return dict(found) if found is not None else {n: True for n in agent_programs()}


def agent_availability(wait: float = AGENT_PROBE_WAIT_S) -> dict[str, bool]:
    """Agent id -> whether to offer it: any one of its programs will do."""
    found = agent_programs_found(wait)
    return {aid: any(found.get(p[0], True) for p in programs)
            for aid, (_, programs) in SESSION_AGENTS.items()}


def agent_command(agent: str, skip: bool, start_dir: str) -> str:
    """The line to type for `agent` in a pane opening in `start_dir`, with its
    permission prompts off when `skip`."""
    programs = SESSION_AGENTS[agent][1]
    found = agent_programs_found() if len(programs) > 1 else {}
    _, plain, skipping = next(
        (p for p in programs if found.get(p[0], True)), programs[0])
    if not skip:
        return plain
    # agy trusts exact folders only, never a parent, and through a symlink the
    # pane has two names for the one it is in.
    here = os.path.abspath(start_dir)
    folders = list(dict.fromkeys([here, os.path.realpath(start_dir)]))
    return skipping.replace(
        "{trust}", shlex.quote(json.dumps({"trustedWorkspaces": folders})))


# Folders sessions were made in through the sheet, newest first, shared by
# every device paired to this computer.
RECENT_DIRS_PATH = Path.home() / ".pockettui" / "recent_dirs.json"
RECENT_DIRS_MAX = 8
# Kept past what is shown, so folders that have since gone still leave the
# list full.
RECENT_DIRS_KEEP = 24
# The whole budget for asking which recent folders still exist. A folder on a
# hung mount is not answered in time and stays on the list: unknown is not gone.
RECENT_DIRS_CHECK_S = 1.0
RECENT_DIRS_LOCK = threading.Lock()


def recent_dirs_load() -> list[dict]:
    try:
        data = json.loads(RECENT_DIRS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("dirs", []) if isinstance(data, dict) else []
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("path"), str)
            and isinstance(r.get("at"), (int, float))]


def recent_dirs_add(path: str) -> None:
    path = os.path.normpath(path)
    with RECENT_DIRS_LOCK:
        rows = [r for r in recent_dirs_load() if r["path"] != path]
        rows.insert(0, {"path": path, "at": int(time.time())})
        try:
            RECENT_DIRS_PATH.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(RECENT_DIRS_PATH, json.dumps(
                {"dirs": rows[:RECENT_DIRS_KEEP]}, indent=1).encode("utf-8"), None)
        except OSError as e:
            log(f"recent folders: could not write {RECENT_DIRS_PATH}: {e}")


def dirs_not_gone(paths: list[str], budget: float = RECENT_DIRS_CHECK_S) -> list[str]:
    """`paths` minus those that are surely not directories, within `budget`.

    isdir cannot be interrupted, and one on a hung network mount outlasts any
    request, so the checks run in a daemon thread this side stops waiting on
    (resolver._walk_names_bounded's pattern); whatever it has not reached by
    then is kept.
    """
    gone: set[str] = set()

    def check() -> None:
        for p in paths:
            if not os.path.isdir(p):
                gone.add(p)

    worker = threading.Thread(target=check, daemon=True, name="recent-dirs")
    worker.start()
    worker.join(budget)
    surely_gone = set(gone)
    return [p for p in paths if p not in surely_gone]


def recent_dirs(sessions: list[dict] | None = None) -> list[str]:
    """Recent folders, newest first: the stored list merged with the folders
    the live sessions are in, without home, capped at RECENT_DIRS_MAX."""
    home = os.path.normpath(os.path.expanduser("~"))
    when: dict[str, float] = {}
    for r in recent_dirs_load():
        path = os.path.normpath(r["path"])
        when[path] = max(when.get(path, 0), r["at"])
    for s in sessions if sessions is not None else list_sessions():
        cwd = s.get("cwd") or ""
        if not cwd.startswith("/"):
            continue
        cwd = os.path.normpath(cwd)
        at = s.get("last_activity") or s.get("created") or 0
        when[cwd] = max(when.get(cwd, 0), at)
    when.pop(home, None)
    ranked = sorted(when, key=lambda p: when[p], reverse=True)
    return dirs_not_gone(ranked[:RECENT_DIRS_KEEP])[:RECENT_DIRS_MAX]


@app.get("/api/session/options")
def api_session_options() -> Response:
    """What the new-session sheet offers: the home folder its picker starts
    from, the agents it can start (see agent_availability), and the folders
    sessions were recently made or are now running in. An agent's `skip` tells
    the shell this server takes POST /api/session's field of that name; an
    older one would ignore it."""
    avail = agent_availability()
    return no_store(JSONResponse({
        "home": os.path.expanduser("~"),
        "agents": [{"id": aid, "label": label, "available": avail.get(aid, True),
                    "skip": True}
                   for aid, (label, _) in SESSION_AGENTS.items()],
        "recent": recent_dirs(),
    }))


# A generous line and no more: what this route is for is a command the user
# would otherwise retype by hand, and nothing that long is one.
TYPE_MAX = 4096


@app.post("/api/session/type")
def api_session_type(request: Request, body: dict = Body(...)) -> Response:
    """Put text at a session's prompt without running it.

    The phone's failure cards and the update notice each name a command to run
    on the computer, and this is the shortcut past retyping it on a phone
    keyboard. It types and stops there: `send-keys -l` sends the text
    literally, no Enter is ever sent, and every newline is stripped here — so
    what lands is a line sitting at the prompt, and the decision to run it
    stays with the person reading it.

    Throttled on the same bucket as create/kill/rename, because it is the same
    kind of act: a human doing something to a session a few times an hour.
    """
    refusal = throttled("session_mutate", RATE_SESSION_MUTATE, request)
    if refusal is not None:
        return refusal

    text = str(body.get("text", ""))
    if len(text) > TYPE_MAX:
        return JSONResponse({"error": "too_long"}, status_code=413)
    # A newline is the character that would submit the line, so it never
    # survives the trip in either spelling. A caller that sent one gets the
    # rest of its text typed rather than an error: the contract is that this
    # route cannot submit, not that it is hard to call.
    text = text.replace("\r", "").replace("\n", "")
    if not text:
        return JSONResponse({"error": "empty"}, status_code=400)

    dev = str(body.get("dev", ""))
    # As in api_session_cwd: the device's own grouped view is the pane the user
    # is looking at, so the text has to land there rather than in the base.
    target = resolve_target(str(body.get("name", "")),
                            dev if DEV_RE.match(dev) else "")
    if not target:
        return JSONResponse({"error": "no such session"}, status_code=404)
    # "=name:" and not "=name": send-keys takes a pane, and a bare session name
    # is not one — tmux answers "can't find pane". The trailing colon names the
    # session's current window and its active pane, which is the pane the phone
    # is attached to; the = keeps the name exact, so typing at "work" can never
    # land in "work2" by prefix match.
    rc, _ = tmux("send-keys", "-t", f"={target}:", "-l", "--", text)
    if rc != 0:
        return JSONResponse({"error": "tmux would not take the text."},
                            status_code=500)
    return no_store(JSONResponse({"session": target, "chars": len(text)}))


@app.post("/api/update")
def api_update() -> Response:
    """Run `pockettui update` in a detached tmux session named pockettui-update.

    A tmux session and not a subprocess of this server: the update restarts the
    service, which would kill anything running under it, and a session is
    something the phone can open and watch the install scroll past in.
    """
    wrapper = update_command()
    if wrapper is None:
        return JSONResponse({"error": "update_unavailable"}, status_code=501)
    if session_exists(UPDATE_SESSION):
        return JSONResponse({
            "error": "already_running",
            "hint": "An update is already running. Open the pockettui-update "
                    "session to watch it.",
        }, status_code=409)

    # os.setsid() before the exec is what keeps the installer non-interactive:
    # it drops the controlling terminal, so install.sh's `(exec 3<>/dev/tty)`
    # probe fails, INTERACTIVE=0, and nothing can sit waiting on a prompt in a
    # session nobody is looking at — while stdout and stderr still point at the
    # pane, so the output is there to read. Python rather than the setsid(1)
    # binary because macOS does not ship one. Unguarded on purpose: a setsid
    # that failed would mean a controlling terminal is still attached, and the
    # traceback in the pane is a better outcome than a silent prompt.
    helper = ("import os, sys; os.setsid(); "
              "os.execvp(sys.argv[1], [sys.argv[1], 'update'])")
    run = shlex.join([sys.executable or "python3", "-c", helper, wrapper])
    # execvp replaces the interpreter, so the status python exits with is the
    # wrapper's own — but it has to be caught on the very next command, before
    # the blank echo overwrites it. After a failure the sleep keeps the pane,
    # and whatever the installer printed, readable instead of closing the
    # session the moment it finishes. After a success there is nothing to read
    # and the session is only clutter in the list, so it goes almost at once —
    # a few seconds, so the restarted server is answering by the time the shell
    # notices the session is gone and asks it for its version.
    command = (f"{run}; ec=$?; echo; "
               'echo "[pockettui] update finished with status $ec"; '
               f'if [ "$ec" -eq 0 ]; then sleep {UPDATE_LINGER_OK}; '
               f'else sleep {UPDATE_LINGER_FAILED}; fi')

    set_claude_hscroll()
    rc, _ = tmux("new-session", "-d", "-s", UPDATE_SESSION,
                 "-c", os.path.expanduser("~"), command)
    if rc != 0:
        return JSONResponse({"error": "tmux could not start the update."},
                            status_code=500)
    # As in api_new_session: a server this command started has no hook yet.
    install_title_hook()
    return no_store(JSONResponse({"session": UPDATE_SESSION}))


@app.get("/api/update_status")
def api_update_status() -> Response:
    """What install.sh recorded about the last update, and whether one is live.

    An update restarts this service, so the phone that started it loses the
    socket it was watching and comes back with no memory of what happened. The
    session going away is not an answer either — a wrapper that failed and one
    that succeeded both leave nothing behind. install.sh writes its own verdict
    to update-state.json instead, and this hands it over as it stands.

    Anything unreadable reads as no state at all: the file is written whole
    through a rename, so the only ways to get here are "no update has run" and
    "something truncated it", and neither is news the shell can act on.
    """
    state = None
    try:
        state = json.loads(UPDATE_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    if not isinstance(state, dict):
        state = None
    return no_store(JSONResponse({"state": state,
                                  "session_alive": session_exists(UPDATE_SESSION)}))


# Paths printed by a remote session may name storage under a mount point that
# differs from where the same storage is mounted here — rewrite the prefix so
# a path tapped in the terminal resolves to the local mount. Configured via
# POCKETTUI_PATH_REWRITES, a comma-separated list of src:dst pairs; empty (and
# no rewriting) when unset.
def _parse_path_rewrites(raw: str) -> list[tuple[str, str]]:
    rewrites = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        parts = entry.split(":")
        if len(parts) != 2:
            continue
        src, dst = parts[0].strip(), parts[1].strip()
        if not src or not dst:
            continue
        rewrites.append((src, dst))
    return rewrites


PATH_REWRITES = _parse_path_rewrites(os.environ.get("POCKETTUI_PATH_REWRITES", ""))


def rewritten_paths(path: str):
    """Every configured rewrite of `path`, in the order they were configured.

    The mappings alone; whether a rewrite landed on anything is the caller's
    question, since one wants a path that exists and another a directory.
    """
    for src, dst in PATH_REWRITES:
        if path.startswith(src):
            yield dst + path[len(src):]


MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    # Served like the pictures above rather than downloaded: every browser has
    # a PDF reader of its own, and FileResponse streams the file with Range
    # support, so a hundred-page scan costs no more up front than a photo.
    ".pdf": "application/pdf",
}


def media_file(raw: str) -> tuple[Path, str] | None:
    """`raw` as a servable media file and its type, or None when it is neither.

    No restriction on where the file lives beyond the extension allowlist: this
    server already bridges a full shell to the same clients, so reading a file
    off disk crosses no boundary they could not cross by typing `cat`.

    One None for every reason, so a caller answering it has nothing to leak.
    """
    path = str(raw or "")
    # Tools print paths with a leading ~ as often as expanded ones.
    if path.startswith("~"):
        path = str(Path.home()) + path[1:]
    p = Path(path)
    if not p.is_absolute():
        return None
    if not p.exists():
        for src, dst in PATH_REWRITES:
            if path.startswith(src):
                alt = Path(dst + path[len(src):])
                if alt.exists():
                    p = alt
                    break
    p = p.resolve()
    kind = MEDIA_TYPES.get(p.suffix.lower())
    if kind is None or not p.is_file():
        return None
    return p, kind


@app.get("/api/file")
def api_file(request: Request, path: str = "") -> Response:
    """Serve an image, video or PDF by absolute path, for tap-to-view in the terminal.

    Every rejection answers 404 alike, so a probe learns nothing about which
    check failed — or about what exists. Range requests (which iOS video needs)
    are handled by starlette's FileResponse itself.

    The viewer itself no longer comes here: a tag cannot carry the pairing
    header, so it loads through api_signed_file, which serves the same bytes
    off the same media_file(). This stays for anything that can send one.
    """
    refusal = throttled("file", RATE_FILE, request)
    if refusal is not None:
        return refusal
    found = media_file(path)
    if found is None:
        return Response(status_code=404)
    p, kind = found
    return no_store(FileResponse(p, media_type=kind))


# ---------------------------------------------------------------------------
# File explorer
# ---------------------------------------------------------------------------
# Browse, read and edit files from the phone. Same design stance as /api/file:
# this server already bridges a full shell to the same clients, so a filesystem
# route crosses no boundary they could not cross by typing `cat` — the checks
# below exist for honest errors, not access control.

# The editor is for files a phone can sensibly hold and render; past this it is
# a job for the shell (or for /api/fs/download).
MAX_TEXT_BYTES = 2 * 1024 * 1024
# A .humancode brief is JSON the brief screen parses, not text for the editor,
# and a whole-repo brief runs past the editor's ceiling (v2d's is 2.3 MB).
MAX_BRIEF_BYTES = 10 * 1024 * 1024


def fs_read_cap(path: str) -> int:
    """The /api/fs/read size ceiling for this path."""
    return MAX_BRIEF_BYTES if path.lower().endswith(".humancode") else MAX_TEXT_BYTES


# The composer's attachment and the browser pane's file input read their body
# whole into memory before storing it, so they stay capped where a phone's
# patience runs out rather than where the disk does.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# The explorer's upload is streamed to disk and never held in memory, so its
# cap is not about this machine at all. It is about the link: there is no
# resume, and past 2 GB a connection dropped near the end costs too much to
# send again.
MAX_FS_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
# The streamed body is gathered into writes of this size, so a slow mount gets
# one thread hop per MiB rather than one per network chunk.
FS_UPLOAD_WRITE_BYTES = 1024 * 1024


def fs_path(raw: str) -> Path | None:
    """`raw` as an absolute local path, or None when it cannot be one.

    The same treatment /api/file gives its path: a leading ~ is the user's
    home, and a path with nothing at it is retried through
    POCKETTUI_PATH_REWRITES so a remote session's mount names still resolve
    here. A path that exists nowhere comes back unrewritten — the create
    routes point at paths that do not exist yet, and they mean them literally.
    Deliberately no resolve(): a symlinked directory keeps its own name, so
    the breadcrumb the phone shows matches the path the user walked.
    """
    path = str(raw or "")
    if path.startswith("~"):
        path = str(Path.home()) + path[1:]
    if not path.startswith("/"):
        return None
    if not os.path.lexists(path):
        for alt in rewritten_paths(path):
            if os.path.lexists(alt):
                return Path(alt)
    return Path(path)


def fs_error(code: str, status: int, **extra) -> Response:
    return no_store(JSONResponse({"error": code, **extra}, status_code=status))


def fs_hash(data: bytes) -> str:
    """The write-conflict token: what is on disk, as content rather than time.

    mtime is not the token because its granularity lies on some filesystems —
    two writes inside one timestamp tick would read as "unchanged". A missing
    file hashes to "", which is also what a client sends to mean "I am
    creating this file"; the two are the same fact.
    """
    return hashlib.sha256(data).hexdigest()


def fs_current_hash(p: Path) -> str:
    try:
        return fs_hash(p.read_bytes())
    except OSError:
        return ""


# One lock for every write, not one per path: the compare-then-write window is
# a hash of a file the editor already holds in memory plus a rename, so the
# contention a path table would buy back is not measurable against its bookkeeping.
FS_WRITE_LOCK = threading.Lock()


def atomic_write(p: Path, data: bytes, mode: int | None) -> None:
    """Write `data` to `p` whole-or-not-at-all.

    tempfile-then-replace in the target's own directory, so a crash mid-write
    can never leave a half-written file and a reader never sees one. An
    existing file keeps its mode; a new one gets a plain 0o644 rather than
    mkstemp's private 0o600 — this is the user's own tree, not a secret like
    the token file.
    """
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix="." + p.name + ".")
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), stat.S_IMODE(mode) if mode is not None else 0o644)
            fh.write(data)
        os.replace(tmp, p)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Browsing at a git ref
# ---------------------------------------------------------------------------
# The two read routes above take an optional `ref` (with the `root` it is
# relative to), and answer from `git ls-tree`/`git show` at that ref instead of
# from the filesystem — the explorer's way of reading a branch that is not
# checked out. Nothing here writes and nothing here checks anything out: the
# tree the user's own shell is sitting in is never touched, which is the whole
# point of reading a branch this way rather than switching to it.
#
# git() and its timeouts live in the git-diff section further down; these are
# here because the routes they serve are the explorer's, not the diff pane's.


def git_ref_root(root: str) -> tuple[str, str]:
    """(`root` back, "") if it really is a repository's top level, else ("", why).

    Asked of git rather than of the filesystem: a .git directory is not the
    question, "is this the toplevel the ref's paths are relative to" is. git
    answers with the resolved path, so a root reached through a symlink is
    compared against its real path too — and what comes back is the client's
    own spelling, which is what the paths it sends are relative to.

    `why` is git()'s reason when git could not answer at all (a timeout on a
    loaded network mount, no git), and "" when it answered that this is not a
    toplevel. The first is a read that failed and the second a client wrong
    about the repo, and the routes answer the two differently.
    """
    if not root.startswith("/") or not os.path.isdir(root):
        return "", ""
    rc, out, why = git(root, "rev-parse", "--show-toplevel")
    if why:
        return "", why
    top = out.decode("utf-8", "replace").strip()
    if rc != 0 or not top:
        return "", ""
    if os.path.normpath(top) not in (os.path.normpath(root), os.path.realpath(root)):
        return "", ""
    return root, ""


def git_ref_rel(root: str, raw: str) -> str | None:
    """`raw` as a path relative to `root`, or None when it is not under it.

    fs_path's treatment of the string — a leading ~, then the configured
    rewrites — but measured against `root` instead of against the filesystem: a
    folder that exists only on the other branch is exactly what this route is
    for, so "is anything there" cannot be the test. "" is the root itself.
    """
    p = str(raw or "")
    if p.startswith("~"):
        p = str(Path.home()) + p[1:]
    if not p.startswith("/"):
        return None
    base = os.path.normpath(root).rstrip("/")
    for cand in (p, *rewritten_paths(p)):
        full = os.path.normpath(cand)
        if full == base:
            return ""
        if full.startswith(base + "/"):
            return full[len(base) + 1:]
    return None


# The one ref value that is not a commit: the index, which `git show :path`
# reads. A ref name cannot contain ":" (git check-ref-format), so it can never
# shadow a branch. Only the file read takes it; a listing at the index has no
# `ls-tree` to answer with.
GIT_INDEX_REF = ":"


def git_ref_obj(ref: str, rel: str) -> str:
    """The object name for `rel` at `ref`: `ref:rel`, or `:rel` in the index."""
    return (":" if ref == GIT_INDEX_REF else ref + ":") + rel


def git_ref_ok(root: str, ref: str) -> tuple[bool, str]:
    """(whether `ref` names a commit in the repository at `root`, why not).

    The leading-dash refusal is not about a ref that could exist — `git
    rev-parse` would read "--all" as its own flag long before it read it as a
    name, and every caller passes the ref in that same position. ^{commit}
    rather than a bare verify: a tag pointing at a tree or a blob resolves, and
    nothing that reads a ref here can do anything with one.

    `why` is git_ref_root's: git()'s reason when git could not answer, so a
    timeout is never read as a ref that is not there, and "" otherwise.
    """
    if not ref or ref.startswith("-"):
        return False, ""
    rc, _, why = git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    return rc == 0, why


def git_ref_at(root: str, path: str, ref: str,
               index_ok: bool = False) -> tuple[str, str, str]:
    """(the repo-relative path, "", "") for a triple that checks out, else
    ("", the error code, git's reason when git itself failed).

    One place, because the two read routes have to agree exactly on what a ref
    request means: a `root` that is a repository, a `path` inside it, and a
    `ref` git can resolve to a commit. Anything else is a client that has lost
    track of which repo it is browsing, and earns the same 400 git_target's
    callers do. What makes a ref acceptable is git_ref_ok's, which the history
    routes share. A git that could not answer is neither: it is the
    not_readable a failed `git show` earns, with git's reason as the detail.
    """
    ok, why = git_ref_root(root)
    if not ok:
        return ("", "not_readable", why) if why else ("", "bad_root", "")
    rel = git_ref_rel(root, path)
    if rel is None:
        return "", "bad_path", ""
    if index_ok and ref == GIT_INDEX_REF:
        return rel, "", ""
    ok, why = git_ref_ok(root, ref)
    if not ok:
        return ("", "not_readable", why) if why else ("", "bad_ref", "")
    return rel, "", ""


def git_ref_kind(root: str, ref: str, rel: str) -> str:
    """What is at `rel` on `ref`: "tree", "blob", or "" for nothing at all.

    Asked before the listing or the read, because `ls-tree` answers a folder
    that is not on this branch with a clean empty listing — indistinguishable
    from an empty one, and the explorer's "not found" has to be honest.
    """
    rc, out, _ = git(root, "cat-file", "-t", git_ref_obj(ref, rel))
    return out.decode("utf-8", "replace").strip() if rc == 0 else ""


def git_ref_entries(root: str, ref: str, rel: str) -> list[dict]:
    """`rel`'s contents at `ref`, in api_fs_list's own entry shape.

    A trailing slash is what makes ls-tree list a directory's contents rather
    than the directory; no pathspec at all is the root. -z gives raw paths (git
    quotes them otherwise) and -l the blob sizes, which are the only part of
    the live shape a tree can still answer — a commit has no mtimes, so those
    come back 0 and the client draws the row without an age.

    A gitlink (mode 160000) is a submodule: a whole other repository, whose
    objects this one does not hold. It lists as "link", the type the live route
    already gives to a row there is nothing to enter or read.
    """
    args = ["ls-tree", "-z", "-l", ref]
    if rel:
        args += ["--", rel + "/"]
    rc, out, _ = git(root, *args)
    if rc != 0:
        return []
    entries = []
    for rec in out.split(b"\x00"):
        if not rec:
            continue
        head, _, name = rec.partition(b"\t")
        bits = head.split()
        if len(bits) != 4 or not name:
            continue
        mode, kind, _sha, size = bits
        entries.append({
            "name": name.decode("utf-8", "replace").rsplit("/", 1)[-1],
            "type": "dir" if kind == b"tree" else (
                "link" if kind == b"commit" else "file"),
            "size": int(size) if size.isdigit() else 0,
            "mtime": 0,
        })
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower(), e["name"]))
    return entries


def git_ref_abs(root: str, rel: str) -> str:
    """The absolute path `rel` names, spelled from `root`."""
    return os.path.normpath(os.path.join(root, rel)) if rel else root


def api_fs_list_at_ref(path: str, ref: str, root: str) -> Response:
    """api_fs_list's answer for a folder as it stands on another branch."""
    rel, bad, why = git_ref_at(root, path or root, ref)
    if why:
        return fs_error(bad, 403, detail=why)
    if bad:
        return fs_error(bad, 400)
    if git_ref_kind(root, ref, rel) != "tree":
        return fs_error("not_found", 404)
    return no_store(JSONResponse({
        "path": git_ref_abs(root, rel), "home": str(Path.home()),
        "entries": git_ref_entries(root, ref, rel), "readonly": True,
    }))


def api_fs_read_at_ref(path: str, ref: str, root: str) -> Response:
    """api_fs_read's answer for a file as it stands on another branch.

    Past the fetch it is the same file: the size ceiling, the null-byte refusal
    and the lossy-decode fallback are the disk route's, applied to the blob, so
    the editor cannot tell the two answers apart except by `readonly`.
    """
    rel, bad, why = git_ref_at(root, path, ref, index_ok=True)
    if why:
        return fs_error(bad, 403, detail=why)
    if bad:
        return fs_error(bad, 400)
    if not rel or git_ref_kind(root, ref, rel) != "blob":
        return fs_error("not_found", 404)
    # Asked before the bytes are: a generated blob can be far past what this
    # route would ever return, and there is no reason to pipe it through only
    # to measure it.
    rc, out, _ = git(root, "cat-file", "-s", git_ref_obj(ref, rel))
    raw = out.decode("utf-8", "replace").strip()
    size = int(raw) if raw.isdigit() else 0
    if size > fs_read_cap(rel):
        return fs_error("too_large", 413, size=size)
    rc, data, _ = git(root, "show", git_ref_obj(ref, rel))
    if rc != 0:
        return fs_error("not_readable", 403)
    if b"\x00" in data:
        return fs_error("binary_file", 415)
    try:
        content, lossy = data.decode("utf-8"), False
    except UnicodeDecodeError:
        content, lossy = data.decode("utf-8", errors="replace"), True
    return no_store(JSONResponse({
        "path": git_ref_abs(root, rel), "content": content, "hash": fs_hash(data),
        "size": len(data), "mtime": 0, "lossy": lossy, "readonly": True,
    }))


# The per-entry half of a listing. One readdir names every entry and, through
# d_type, says which are folders; size and age still cost one stat each, and on
# the CIFS mount a stat is a network round trip — 350 of them serially took
# 140 s where the readdir took 2.6 s. So the stats run side by side on a pool
# shared by every listing (latency-bound, so wide: 16 at once brought those 140
# s to 9), and the listing waits for them only as long as FS_LIST_STAT_BUDGET_S.
# What has not answered by then goes out without a size or an age, flagged
# `partial`; the rows are there, typed and enterable, and nothing a slow mount
# does to one entry holds the folder back. Stats not yet started when the budget
# runs out are dropped rather than left to queue ahead of the next listing's.
FS_STAT_WORKERS = 32
FS_LIST_STAT_BUDGET_S = 2.0
_fs_stat_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=FS_STAT_WORKERS, thread_name_prefix="fs-stat")


def fs_list_entries(p: Path) -> tuple[list[dict], bool]:
    """(`p`'s entries in api_fs_list's shape, whether any lack their stat)."""
    with os.scandir(p) as it:
        found = list(it)
    futures = {e.name: _fs_stat_pool.submit(os.stat, e.path) for e in found}
    concurrent.futures.wait(futures.values(), timeout=FS_LIST_STAT_BUDGET_S)
    entries, partial = [], False
    for e in found:
        fut = futures[e.name]
        st = None
        if fut.done():
            try:
                st = fut.result()
            except OSError:
                pass
            # Classified through the symlink, so a linked directory is
            # enterable and a linked file editable. "link" is what remains — a
            # broken link or a special file — which the client can only offer
            # to download.
            kind = "link" if st is None else (
                "dir" if stat.S_ISDIR(st.st_mode) else (
                    "file" if stat.S_ISREG(st.st_mode) else "link"))
        else:
            fut.cancel()
            partial = True
            # readdir's own answer, which never touches the network again. A
            # symlink it cannot see through, so that one stays a "link" until a
            # listing whose stat came back in time says what it points at.
            try:
                kind = ("dir" if e.is_dir(follow_symlinks=False) else
                        "file" if e.is_file(follow_symlinks=False) else "link")
            except OSError:
                kind = "link"
        entries.append({
            "name": e.name,
            "type": kind,
            # null rather than 0 for a file whose stat did not answer: the row
            # says nothing about its size instead of claiming it is empty.
            "size": (st.st_size if st is not None and kind == "file"
                     else None if not fut.done() and kind == "file" else 0),
            "mtime": int(st.st_mtime) if st is not None else 0,
        })
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower(), e["name"]))
    return entries, partial


# The explorer's side work — grid thumbnails and the branch picker's git
# questions — is slow exactly where the listing is (a PDF read over the mount,
# a for-each-ref that took 55 s there), and none of it is what the user tapped
# for. Each kind runs on a small pool of its own, so however much of it a slow
# mount has stuck, the threadpool every plain route shares (the listing, the
# session list, the cwd) keeps its threads. The gate in front of each pool is
# where a request waits its turn, and a request whose client has gone by then —
# a tile of a folder the user has left, a picker for a folder long since passed
# through — is dropped there without ever starting.
SIDE_WORKERS = {"thumb": 3, "git": 2}
_side_pools = {kind: concurrent.futures.ThreadPoolExecutor(
                   max_workers=n, thread_name_prefix="side-" + kind)
               for kind, n in SIDE_WORKERS.items()}
# asyncio primitives belong to one loop, and a test client runs its own, so the
# gates are made per loop rather than once at import.
_side_gates: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict]" = \
    weakref.WeakKeyDictionary()


async def side_work(request: Request, kind: str, fn, *args):
    """fn(*args) on `kind`'s own pool, once a slot is free and the client is still there."""
    loop = asyncio.get_running_loop()
    gates = _side_gates.setdefault(loop, {})
    gate = gates.get(kind)
    if gate is None:
        gate = gates[kind] = asyncio.Semaphore(SIDE_WORKERS[kind])
    async with gate:
        if await request.is_disconnected():
            # Nobody reads this; it only has to be a response.
            return Response(status_code=204)
        return await loop.run_in_executor(_side_pools[kind], fn, *args)


# One scan per folder at a time, git_status_files' rule: a folder tapped twice,
# the reopen's probe and its open, or two devices on the same folder all wait on
# the scan already running instead of each sending its own readdir and stats
# down the same slow link, each making the next slower.
_fs_list_lock = threading.Lock()
_fs_list_runs: dict[str, "FsListRun"] = {}


class FsListRun:
    """One in-flight scan: its answer (or the OSError it raised) and its event."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: tuple[list[dict], bool] | None = None
        self.error: OSError | None = None


def fs_list_shared(p: Path) -> tuple[list[dict], bool]:
    key = str(p)
    with _fs_list_lock:
        run = _fs_list_runs.get(key)
        mine = run is None
        if mine:
            run = FsListRun()
            _fs_list_runs[key] = run
    if mine:
        try:
            run.result = fs_list_entries(p)
        except OSError as exc:
            run.error = exc
        finally:
            with _fs_list_lock:
                _fs_list_runs.pop(key, None)
            run.done.set()
    else:
        run.done.wait()
    if run.error is not None or run.result is None:
        raise run.error or OSError("listing failed")
    return run.result


@app.get("/api/fs/list")
def api_fs_list(path: str = "", ref: str = "", root: str = "") -> Response:
    """A directory's entries: dirs first, then everything else, alphabetical.

    Dotfiles included — on this machine they are half of what anyone opens an
    editor for. No path defaults to $HOME, which is where the session list's
    folder button starts; `home` rides along so the client can shorten paths
    under it to ~ without a second request.

    A non-empty `ref` reads the folder as it stands on that branch instead,
    relative to the repository `root` — same shape, plus `readonly`. Absent, not
    one byte of the answer below changes.

    `partial` is true when some entries came back without their size and age
    (fs_list_entries above): a folder on a slow network mount.
    """
    if ref:
        return api_fs_list_at_ref(path, ref, root)
    p = fs_path(path or "~")
    if p is None:
        return fs_error("bad_path", 400)
    # One stat for both questions: on a network mount each is a round trip.
    try:
        mode = os.stat(p).st_mode
    except OSError:
        return fs_error("not_found", 404)
    if not stat.S_ISDIR(mode):
        return fs_error("not_a_directory", 400)
    try:
        entries, partial = fs_list_shared(p)
    except OSError:
        return fs_error("not_readable", 403)
    body = {"path": str(p), "home": str(Path.home()), "entries": entries}
    if partial:
        body["partial"] = True
    return no_store(JSONResponse(body))


@app.get("/api/fs/read")
def api_fs_read(path: str = "", ref: str = "", root: str = "") -> Response:
    """A text file's content, plus the hash the editor will write back against.

    Binary (a null byte anywhere) is refused outright — there is nothing an
    editor could show. Text that merely is not clean UTF-8 is decoded with
    replacement characters instead and flagged `lossy`: the phone can still
    *read* it, but writing the decoded form back would corrupt the file, so
    the client opens it read-only.

    `ref` and `root` read the file at another branch instead, as on the listing
    route; a file read that way is `readonly` and has no hash worth writing
    back against, since /api/fs/write only ever writes the working tree.
    `ref=":"` (GIT_INDEX_REF) reads the file as the index holds it, which is
    what `git diff` compares the working tree against.
    """
    if ref:
        return api_fs_read_at_ref(path, ref, root)
    p = fs_path(path)
    if p is None:
        return fs_error("bad_path", 400)
    if not p.is_file():
        return fs_error("not_found", 404)
    try:
        st = p.stat()
        if st.st_size > fs_read_cap(p.name):
            return fs_error("too_large", 413, size=st.st_size)
        data = p.read_bytes()
    except OSError:
        return fs_error("not_readable", 403)
    if b"\x00" in data:
        return fs_error("binary_file", 415)
    try:
        content, lossy = data.decode("utf-8"), False
    except UnicodeDecodeError:
        content, lossy = data.decode("utf-8", errors="replace"), True
    return no_store(JSONResponse({
        "path": str(p), "content": content, "hash": fs_hash(data),
        "size": len(data), "mtime": int(st.st_mtime), "lossy": lossy,
    }))


@app.post("/api/fs/write")
def api_fs_write(body: dict = Body(...)) -> Response:
    """Write a file atomically, guarded by the hash the editor read it at.

    `hash` "" means "I am creating this file": an existing one answers 409
    rather than being clobbered, exactly as a stale hash does — both are the
    same fact, the file on disk is not what the editor thinks it is. The 409
    carries what is there now (hash "" when the file is gone) and no content;
    the client refetches, or resends against the reported hash to overwrite.
    """
    p = fs_path(str(body.get("path", "")))
    if p is None:
        return fs_error("bad_path", 400)
    # A kept copy is what was sent, whatever an editor makes of it.
    if p.is_relative_to(SENT_DIR):
        return fs_error("not_writable", 403)
    content = body.get("content")
    if not isinstance(content, str):
        return fs_error("bad_content", 400)
    base = str(body.get("hash", "") or "")

    data = content.encode("utf-8")

    # Compare, write and re-read under one lock: two clients that both pass the
    # hash check before either writes would otherwise both get a 200 and the
    # later save would silently discard the earlier one.
    with FS_WRITE_LOCK:
        try:
            st = os.stat(p)
        except OSError:
            st = None
        if st is not None and not stat.S_ISREG(st.st_mode):
            return fs_error("not_a_file", 400)
        current = fs_current_hash(p) if st is not None else ""
        if current != base:
            return fs_error("conflict", 409, hash=current,
                            mtime=int(st.st_mtime) if st is not None else None)
        if not p.parent.is_dir():
            return fs_error("not_found", 404)

        try:
            atomic_write(p, data, st.st_mode if st is not None else None)
        except OSError:
            return fs_error("not_writable", 403)
        # The new token, so the editor keeps saving without a round-trip re-read.
        return no_store(JSONResponse({"hash": fs_hash(data),
                                      "mtime": int(os.stat(p).st_mtime)}))


@app.post("/api/fs/mkdir")
def api_fs_mkdir(body: dict = Body(...)) -> Response:
    p = fs_path(str(body.get("path", "")))
    if p is None:
        return fs_error("bad_path", 400)
    try:
        os.mkdir(p)
    except FileExistsError:
        return fs_error("exists", 409)
    except FileNotFoundError:
        return fs_error("not_found", 404)
    except OSError:
        return fs_error("not_writable", 403)
    return no_store(JSONResponse({"path": str(p)}))


@app.post("/api/fs/rename")
def api_fs_rename(body: dict = Body(...)) -> Response:
    """Rename (or move) without clobbering: an existing destination is a 409.

    Check-then-rename is not airtight against a concurrent create, but the
    only other writer on this machine is the user's own shell — the check is
    for honest answers, not locking.
    """
    src = fs_path(str(body.get("src", "")))
    dst = fs_path(str(body.get("dst", "")))
    if src is None or dst is None:
        return fs_error("bad_path", 400)
    if not os.path.lexists(src):
        return fs_error("not_found", 404)
    if os.path.lexists(dst):
        return fs_error("exists", 409)
    try:
        os.rename(src, dst)
    except OSError:
        return fs_error("not_writable", 403)
    return no_store(JSONResponse({"path": str(dst)}))


@app.post("/api/fs/delete")
def api_fs_delete(body: dict = Body(...)) -> Response:
    """Delete a file; a directory only when it is already empty.

    Deliberately no recursive mode: a tree is never one tap (or one fat-thumbed
    confirm) from gone, and the shell — where rm -r asks nothing — is a tap
    away for anyone who means it.
    """
    p = fs_path(str(body.get("path", "")))
    if p is None:
        return fs_error("bad_path", 400)
    if not os.path.lexists(p):
        return fs_error("not_found", 404)
    try:
        # A symlink to a directory is a link, and deleting it must remove the
        # link — never walk into what it points at.
        if p.is_dir() and not p.is_symlink():
            os.rmdir(p)
        else:
            os.unlink(p)
    except OSError as err:
        # POSIX says ENOTEMPTY; some systems report EEXIST for the same fact.
        if err.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return fs_error("not_empty", 409)
        return fs_error("not_writable", 403)
    return no_store(JSONResponse({"deleted": str(p)}))


@app.post("/api/fs/upload")
async def api_fs_upload(request: Request) -> Response:
    """Store a raw upload at ?path=. Mirrors /api/transcribe's shape: the body
    is the file itself, not a multipart form — the phone has exactly one file
    to send, and this keeps python-multipart out of the dependency list.

    No clobber unless ?overwrite=1, which the client only sends after asking.
    ?mkdirs=1 is a folder upload's: the file's own subfolders are created on
    the way down rather than a 404, since a dropped tree is one file per POST
    and the folders between them have no bytes of their own to send.

    The body is streamed into a temp file beside the target and renamed over
    it once whole, so memory stays flat at any size and nothing partial ever
    carries the real name. Every refusal that does not need the body comes
    before the first byte is read. ?check=1 is only those refusals, answered
    without a body: what the shell asks before sending a big file, so a taken
    name is known before the file has been spent on learning it.
    """
    path = str(request.query_params.get("path", ""))
    overwrite = request.query_params.get("overwrite", "") == "1"
    mkdirs = request.query_params.get("mkdirs", "") == "1"
    check = request.query_params.get("check", "") == "1"
    try:
        length = int(request.headers.get("content-length", ""))
    except ValueError:
        length = None
    if check:
        try:
            length = int(request.query_params.get("size", ""))
        except ValueError:
            length = None
    plan = await run_in_threadpool(fs_upload_plan, path, overwrite, mkdirs,
                                   length, check)
    if isinstance(plan, Response):
        return plan
    if check:
        return no_store(JSONResponse({"ok": True}))
    p, fh, tmp, made = plan
    size, buf, landed = 0, bytearray(), False
    try:
        async for chunk in request.stream():
            size += len(chunk)
            # Content-Length can be absent (a chunked body) or wrong, so the
            # cap is enforced on what actually arrives too.
            if size > MAX_FS_UPLOAD_BYTES:
                return fs_error("too_large", 413)
            buf += chunk
            if len(buf) >= FS_UPLOAD_WRITE_BYTES:
                await run_in_threadpool(fh.write, bytes(buf))
                buf.clear()
        if buf:
            await run_in_threadpool(fh.write, bytes(buf))
        result = await run_in_threadpool(fs_upload_land, p, fh, tmp, overwrite)
        if result is None:
            landed = True
            return no_store(JSONResponse({"path": str(p), "size": size}))
        return result
    except ClientDisconnect:
        return fs_error("disconnected", 400)
    except OSError as err:
        return fs_upload_write_error(err)
    finally:
        if not landed:
            # Synchronous on purpose: this also runs when the request task is
            # cancelled, where a thread hop could be cancelled with it.
            fs_upload_discard(fh, tmp, made, p)


def fs_upload_plan(path: str, overwrite: bool, mkdirs: bool,
                   length: int | None, dry: bool = False):
    """Every refusal that does not need the body, then the open temp file.

    Returns a Response to send instead, or (target, open temp file, temp path,
    the topmost folder this call created or None). With `dry`, only the
    refusals: no folder is made and no temp file opened, and a folder that
    does not exist yet under mkdirs holds nothing to clash with.
    """
    p = fs_path(path)
    if p is None:
        return fs_error("bad_path", 400)
    # A folder upload's path is the folder on screen plus a relative path out
    # of the dropped tree, and a ".." in that tail would plant folders beside
    # the target instead of under it. Path() has already folded away "." and
    # doubled slashes; ".." it keeps, because it cannot know about symlinks.
    if mkdirs and ".." in p.parts:
        return fs_error("bad_path", 400)
    if length is not None and length > MAX_FS_UPLOAD_BYTES:
        return fs_error("too_large", 413)
    made = None
    if mkdirs and not dry:
        # The topmost folder this upload creates, so a failed one can take
        # back the empty folders it made on the way down.
        top = p.parent
        while not os.path.lexists(top.parent) and top.parent != top:
            top = top.parent
        made = None if os.path.lexists(top) else top
        try:
            os.makedirs(p.parent, exist_ok=True)
        except (FileExistsError, NotADirectoryError):
            # A file already sits where one of the folders has to go: the
            # tree cannot land as dropped, and nothing is moved aside for it.
            return fs_error("not_a_directory", 409)
        except OSError:
            return fs_error("not_writable", 403)
    if not p.parent.is_dir():
        if dry and mkdirs:
            return None
        return fs_error("not_found", 404)
    if os.path.lexists(p):
        if not overwrite:
            return fs_error("exists", 409)
        if not p.is_file():
            return fs_error("not_a_file", 400)
    if dry:
        return None
    # Named the way atomic_write names its temp files, for the same reason:
    # a dotfile beside the target, so the rename is atomic and a crash leaves
    # only a hidden leftover, never a half file under the real name.
    try:
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix="." + p.name + ".")
    except OSError:
        fs_upload_discard(None, None, made, p)
        return fs_error("not_writable", 403)
    return p, os.fdopen(fd, "wb"), tmp, made


def fs_upload_land(p: Path, fh, tmp: str, overwrite: bool):
    """The whole body is in `tmp`: give it its name. None once it has one.

    The existence check is asked again because an upload can take minutes,
    and a file that arrived under the name meanwhile is still not ours to
    replace. An existing file keeps its mode; a new one gets atomic_write's
    plain 0o644.
    """
    mode = None
    if os.path.lexists(p):
        if not overwrite:
            return fs_error("exists", 409)
        if not p.is_file():
            return fs_error("not_a_file", 400)
        mode = os.stat(p).st_mode
    os.fchmod(fh.fileno(), stat.S_IMODE(mode) if mode is not None else 0o644)
    fh.close()
    os.replace(tmp, p)
    return None


def fs_upload_write_error(err: OSError) -> Response:
    if err.errno in (errno.ENOSPC, errno.EDQUOT):
        return fs_error("disk_full", 507)
    return fs_error("not_writable", 403)


def fs_upload_discard(fh, tmp: str | None, made: Path | None, p: Path) -> None:
    """Remove what a failed upload left: its temp file, and the folders it
    made on the way down while they are still empty."""
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass
    if tmp is not None:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if made is None:
        return
    d = p.parent
    while True:
        try:
            os.rmdir(d)
        except OSError:
            return
        if d == made:
            return
        d = d.parent


# A folder comes down as a zip of itself, built while it is being sent.
# Nothing is held whole and nothing is written to a temp file first: a tree can
# be bigger than this machine's memory, and the phone is waiting on the first
# byte from the moment it taps. zipfile can write into a stream it cannot seek
# in — it puts each member's real size in a data descriptor after the bytes
# rather than seeking back to patch the header — so the "file" it writes into
# is a small buffer, emptied after every chunk and handed to the response.
ZIP_CHUNK_BYTES = 256 * 1024


class ZipSink:
    """The archive's write end: a buffer drained as fast as it fills.

    Deliberately without tell() or seek(). That absence is how zipfile decides
    the stream is not seekable, which is what makes it write data descriptors
    instead of going back over what it has already handed out.
    """

    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, data: bytes) -> int:
        self.buf += data
        return len(data)

    def flush(self) -> None:
        pass

    def drain(self) -> bytes:
        out = bytes(self.buf)
        del self.buf[:]
        return out


def zip_entry(path: Path, arcname: str) -> zipfile.ZipInfo | None:
    """The archive's record of `path` under `arcname`, or None to leave it out.

    Out goes anything that is a name rather than contents: a symlink (a linked
    directory could point back up the tree, and a walk that followed it would
    never end), a fifo, a socket, a device. Out too goes whatever has stopped
    being readable since the walk listed it — a tree read without a lock on it
    changes underneath, and one vanished file must not cost the download.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
        return None
    try:
        info = zipfile.ZipInfo.from_file(path, arcname, strict_timestamps=False)
    except OSError:
        return None
    # from_file leaves the default, which is stored; the compressor is chosen
    # per member when the member carries its own ZipInfo.
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def zip_dir_chunks(root: Path):
    """`root` as a zip, chunk by chunk, named relative to root's parent.

    Relative to the parent so the archive unpacks into one folder of its own
    name instead of scattering into the download directory. What goes in is
    what is on disk: no skipping of dotfiles, .git or node_modules, because
    this is a copy of a folder and deciding what a folder contains is not this
    route's call.

    Every directory is recorded as an entry of its own, which is what keeps an
    empty one alive through an extraction that otherwise only ever creates the
    parents of the files it writes.

    Once the first byte is out the only thing left to do about a failure is
    stop, so everything that can be refused is refused before then: a path
    that is not a directory never reaches here.
    """
    sink = ZipSink()
    base = root.parent
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            here = Path(dirpath)
            # followlinks=False keeps the walk out of a linked directory but
            # still lists it here; dropping it now keeps it out of the archive
            # too, the way zip_entry keeps linked files out.
            dirnames[:] = sorted(d for d in dirnames
                                 if not (here / d).is_symlink())
            rel = here.relative_to(base)
            info = zip_entry(here, rel.as_posix() + "/")
            if info is not None:
                zf.writestr(info, b"")
                out = sink.drain()
                if out:
                    yield out
            for name in sorted(filenames):
                src = here / name
                info = zip_entry(src, (rel / name).as_posix())
                if info is None:
                    continue
                try:
                    handle = open(src, "rb")
                except OSError:
                    continue
                with handle, zf.open(info, "w") as member:
                    while True:
                        chunk = handle.read(ZIP_CHUNK_BYTES)
                        if not chunk:
                            break
                        member.write(chunk)
                        out = sink.drain()
                        if out:
                            yield out
                out = sink.drain()
                if out:
                    yield out
    # The central directory, written by the close above.
    out = sink.drain()
    if out:
        yield out


def zip_dir_response(root: Path) -> Response:
    """`root` streamed as an attachment named after the folder.

    Starlette runs a sync generator in a threadpool, so the walk and the reads
    happen off the event loop the way every other blocking /api/fs/* step does.
    """
    name = root.name + ".zip"
    quoted = urllib.parse.quote(name)
    # A name a header can carry as it stands, or the encoded form for one it
    # cannot — the same two shapes FileResponse picks between.
    dispo = (f'attachment; filename="{name}"' if quoted == name
             else f"attachment; filename*=utf-8''{quoted}")
    return no_store(StreamingResponse(
        zip_dir_chunks(root), media_type="application/zip",
        headers={"Content-Disposition": dispo}))


@app.get("/api/fs/download")
def api_fs_download(path: str = "") -> Response:
    """Any file, as an attachment — and any folder, as a zip of itself.

    Distinct from /api/file, which stays a media-only inline route for the
    terminal's tap-to-view: this one is the explorer's get-it-onto-the-phone
    path, and it types nothing — the phone's own viewer decides.
    """
    p = fs_path(path)
    if p is None:
        return fs_error("not_found", 404)
    if p.is_dir():
        return zip_dir_response(p)
    if not p.is_file():
        return fs_error("not_found", 404)
    return no_store(FileResponse(p, media_type="application/octet-stream",
                                 filename=p.name))


# A download the *browser* performs, rather than the page. Fetching the file
# with the token header means holding all of it in the PWA's memory before the
# save sheet ever opens, which iOS answers by killing the app; handing the
# browser a URL lets it stream to disk, and FileResponse serves it in chunks.
#
# A navigation carries no header, so the link carries its own credential: an
# HMAC over the path and an expiry, keyed on a secret minted at startup. The
# key never leaves this process and dies with it, so a restart voids every
# outstanding link — the right lifetime for something that lives a minute.
# Nothing else changes: the mint is gated like its neighbours, and the signed
# route resolves the path through the same fs_path() every /api/fs/* route
# uses, so it can reach exactly what an authenticated caller could reach.
#
# The key is shared with the viewer's links further down; each purpose signs
# under its own tag, so a link minted for one route is not one for the other.
LINK_KEY = secrets.token_bytes(32)
DOWNLOAD_TTL = 60


def download_sig(path: str, expires: int) -> str:
    return hmac.new(LINK_KEY, f"download\n{expires}\n{path}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


@app.get("/api/fs/download_link")
def api_fs_download_link(path: str = "") -> Response:
    """Mint a short-lived signed URL for `path`, relative like the client's own.

    Answered relative (no leading slash) because that is what apiURL() composes
    against: the same string works same-origin, behind `tailscale serve`'s
    /pockettui/ prefix, and against a cross-origin backend.

    What is signed is the path *after* fs_path() — expanded and rewritten — so
    the signed route resolves the same file this one checked, not a spelling of
    it that could land somewhere else.

    A folder is a download too, and the name minted for it is the archive's:
    the browser saves what the signed route sends, which is <folder>.zip.
    """
    p = fs_path(path)
    if p is None or not (p.is_file() or p.is_dir()):
        return fs_error("not_found", 404)
    target = str(p)
    expires = int(time.time()) + DOWNLOAD_TTL
    query = urllib.parse.urlencode({"path": target, "exp": expires,
                                    "sig": download_sig(target, expires)})
    name = p.name + ".zip" if p.is_dir() else p.name
    return no_store(JSONResponse({"url": f"api/fs/signed_download?{query}",
                                  "name": name, "expires_in": DOWNLOAD_TTL}))


@app.get("/api/fs/signed_download")
def api_fs_signed_download(request: Request, path: str = "", exp: str = "",
                           sig: str = "") -> Response:
    """Stream a file whose link this server signed. Unauthenticated by design.

    Throttled where its neighbours are not, because this is the only /api/ route
    a stranger can call at all: without the key they cannot get past the
    signature, and the bucket keeps them from trying at speed. The signature is
    checked before the expiry, so a tampered path never reads as merely stale.
    """
    refusal = throttled("download", RATE_FILE, request)
    if refusal is not None:
        return refusal
    try:
        expires = int(exp)
    except ValueError:
        return fs_error("bad_signature", 403)
    if not hmac.compare_digest(sig, download_sig(path, expires)):
        return fs_error("bad_signature", 403)
    if time.time() > expires:
        return fs_error("expired", 403)
    p = fs_path(path)
    if p is None:
        return fs_error("not_found", 404)
    if p.is_dir():
        return zip_dir_response(p)
    if not p.is_file():
        return fs_error("not_found", 404)
    return no_store(FileResponse(p, media_type="application/octet-stream",
                                 filename=p.name))


# The viewer's twin of the pair above, and there for a sharper version of the
# same reason: an <img> or a <video> fetches its own bytes, and a tag has no
# way to send the pairing header at all. Same shape — a gated mint, an ungated
# route that verifies what it signed — over /api/file's semantics rather than
# the explorer's: media_file() decides what is servable, and the answer goes
# out inline and typed, with no Content-Disposition, so the tag renders it
# instead of the phone offering to save it.
#
# Longer-lived than a download link on purpose. The expiry is checked per
# request, and a playing video keeps coming back for the next Range for as long
# as it plays; a minute would strand playback partway through a clip. An hour
# outlasts anything watched on a phone and still dies with the process.
FILE_TTL = 3600


def file_sig(path: str, expires: int) -> str:
    return hmac.new(LINK_KEY, f"file\n{expires}\n{path}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


@app.get("/api/file_link")
def api_file_link(path: str = "") -> Response:
    """Mint a short-lived signed URL for viewing `path`, relative like its neighbour.

    Answered relative for api_fs_download_link's reason, and what is signed is
    likewise the path media_file() resolved — expanded, rewritten and with the
    extension already checked — so the signed route serves the file this one
    approved and nothing that merely spells it differently.
    """
    found = media_file(path)
    if found is None:
        return Response(status_code=404)
    target = str(found[0])
    expires = int(time.time()) + FILE_TTL
    query = urllib.parse.urlencode({"path": target, "exp": expires,
                                    "sig": file_sig(target, expires)})
    return no_store(JSONResponse({"url": f"api/signed_file?{query}",
                                  "expires_in": FILE_TTL}))


@app.get("/api/signed_file")
def api_signed_file(request: Request, path: str = "", exp: str = "",
                    sig: str = "") -> Response:
    """Serve media whose link this server signed, inline. Unauthenticated by design.

    Throttled, and the signature checked before the expiry, for
    api_fs_signed_download's reasons. Where the two answers differ: a link that
    does not verify or has run out says so, since that is a fact about the link
    and not about the disk, while everything the path itself fails answers 404
    alike the way /api/file does. Range requests are FileResponse's own.
    """
    refusal = throttled("file", RATE_FILE, request)
    if refusal is not None:
        return refusal
    try:
        expires = int(exp)
    except ValueError:
        return fs_error("bad_signature", 403)
    if not hmac.compare_digest(sig, file_sig(path, expires)):
        return fs_error("bad_signature", 403)
    if time.time() > expires:
        return fs_error("expired", 403)
    found = media_file(path)
    if found is None:
        return Response(status_code=404)
    p, kind = found
    return no_store(FileResponse(p, media_type=kind))


# ---------------------------------------------------------------------------
# Thumbnails
# ---------------------------------------------------------------------------
# The grid view's tiles. One small image per image or video file, rendered by
# ffmpeg and kept on disk: a phone scrolling a photo directory would otherwise
# pull every full-size file across the tailnet only to shrink it in the
# browser. A JPEG, except where the source could carry transparency — an app
# icon with rounded corners would come back with black ones.

# Under $HOME for IMAGE_DIR's reason, and with its plain mode: a thumbnail is
# a derivative of the user's own file, not a secret like the token.
THUMB_DIR = Path.home() / ".pockettui" / "thumbs"
THUMB_KEEP = 500
# A tile is around 100 px on a phone; this covers a retina screen and the
# wider grid a tablet lays out.
THUMB_MAX_PX = 256
# Shorter than FFMPEG_TIMEOUT_S: somebody is watching this tile, where a
# dictation's decode runs against a spinner they expect to wait on.
THUMB_TIMEOUT_S = 10
# Every media type but SVG, which is vector art ffmpeg does not rasterise.
# The grid shows its own icon for anything not listed here. A PDF is in, but
# only halfway: ffmpeg rasterises it no more than it does an SVG, so page one
# is rendered by one of the tools below first and the scale step then treats
# that page as the picture it is.
THUMB_EXTS = frozenset(MEDIA_TYPES) - {".svg"}
# The containers that can hold an alpha channel, whose tiles are PNGs so a
# transparent source stays transparent instead of being flattened onto black.
# A video frame never is: none of the codecs behind .mp4/.webm/.mov carries
# alpha here, and a JPEG tile is a third the bytes.
THUMB_ALPHA_EXTS = frozenset({".png", ".gif", ".webp"})
# Both tile suffixes in one glob, so eviction walks the whole cache and keeps
# the newest THUMB_KEEP of it rather than that many of each half.
THUMB_GLOB = "*.[jp][pn]g"
# Its own bucket rather than "file": one grid screen is forty-odd tiles, so
# sharing RATE_FILE with the viewer's full-size loads would throttle a couple
# of folders' browsing. Still a ceiling on a client stuck in a loop.
RATE_THUMB = 600

# Bound the long side without ever enlarging: the target is the source's own
# size clamped to THUMB_MAX_PX, fitted inside by `decrease`.
THUMB_SCALE = (f"scale='min({THUMB_MAX_PX},iw)':'min({THUMB_MAX_PX},ih)'"
               ":force_original_aspect_ratio=decrease")


def thumb_key(p: Path, st: os.stat_result) -> str:
    """The cache name for `p` as it is right now.

    Size and mtime alongside the path, so an edited file renders again instead
    of serving the old tile, and the entry it replaces ages out of the
    directory on its own.
    """
    raw = f"{p}|{st.st_mtime_ns}|{st.st_size}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def render_thumb(src: Path, out: Path, video: bool) -> bool:
    """Write one scaled frame of `src` to `out`. False when ffmpeg could not.

    `out`'s own suffix picks the encoder, .png or .jpg; a PNG is asked for rgba
    so the source's alpha survives the scale filter and reaches the encoder,
    where a JPEG would have had it flattened onto black.

    A video is sampled a second in, past the black or title frame most clips
    open on. A clip shorter than that seeks past its end, which ffmpeg reports
    as success having written nothing at all — so the size of the output, not
    the exit code alone, is what says the frame was grabbed, and the retry at
    zero is what covers the short clip. An image goes through the same encoder
    rather than Pillow: this install already carries ffmpeg for dictation, and
    a second image library would be a dependency for nothing.
    """
    exe = ffmpeg_exe()
    if exe is None:
        return False
    vf = THUMB_SCALE + (",format=rgba" if out.suffix == ".png" else "")
    for seek in ((["-ss", "1"], ["-ss", "0"]) if video else ([],)):
        try:
            proc = subprocess.run(
                [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 *seek, "-i", str(src), "-vf", vf,
                 "-frames:v", "1", "-f", "image2", str(out)],
                capture_output=True, text=True, timeout=THUMB_TIMEOUT_S)
        except (subprocess.TimeoutExpired, OSError):
            return False
        if proc.returncode == 0 and out.exists() and out.stat().st_size > 0:
            return True
    return False


# Page one of a PDF, as the PNG the scale step above then makes a tile of.
# Whichever of these the machine has, first found wins: poppler's pdftoppm is
# what a Linux box with any PDF tooling carries, Ghostscript is the fallback
# where it is not, and sips renders page one natively on a Mac, so a Mac needs
# nothing installed at all. With none of the three there are no PDF tiles —
# see the pdf_thumbs capability, which is this hunt's answer.
PDF_RENDERERS = ("pdftoppm", "gs", "sips")
# A point per pixel. Every page bigger than 3.6 inches on its long side
# therefore arrives larger than a tile and is scaled down to exactly the bound
# the pictures get, and a smaller page stays its own size — which is what the
# scale filter would have done with it anyway.
THUMB_PDF_DPI = 72


def pdf_renderer() -> tuple[str, str] | None:
    """The PDF page renderer this install has, as (name, path), or None."""
    for name in PDF_RENDERERS:
        exe = shutil.which(name)
        if exe:
            return name, exe
    return None


def render_pdf_page(src: Path, out: Path) -> bool:
    """Write page one of `src` to `out` (a .png). False when it could not.

    Page one alone in every flavour: a tile is the cover, and rendering a
    thousand-page report to throw all of it away but the first page is the one
    way this route could cost real time. Bounded by THUMB_TIMEOUT_S like the
    ffmpeg run it feeds, and judged on the file it produced rather than on the
    exit code alone, for render_thumb's reason.
    """
    found = pdf_renderer()
    if found is None:
        return False
    name, exe = found
    if name == "pdftoppm":
        # It appends the format's own suffix to the name it is given, so what
        # it wants is `out` with the suffix taken back off.
        cmd = [exe, "-singlefile", "-f", "1", "-l", "1", "-r", str(THUMB_PDF_DPI),
               "-png", str(src), str(out.with_suffix(""))]
    elif name == "gs":
        cmd = [exe, "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=png16m",
               "-dFirstPage=1", "-dLastPage=1", f"-r{THUMB_PDF_DPI}",
               f"-sOutputFile={out}", str(src)]
    else:
        cmd = [exe, "-s", "format", "png", str(src), "--out", str(out)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=THUMB_TIMEOUT_S)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and out.exists() and out.stat().st_size > 0


@app.get("/api/fs/thumb")
async def api_fs_thumb(request: Request, path: str = "") -> Response:
    """A small image of an image, a video or a PDF's first page, for the grid's tiles.

    Path handling is /api/fs/read's, with media_file()'s resolve() on top
    because the cache is keyed on the file the bytes actually came from. The
    extension is checked after the file itself, so a directory answers the 404
    a missing path does rather than "wrong type".

    Cached under that key, so the second client to scroll past a tile — and
    the same one after a reload — pays a read instead of an ffmpeg run. The
    ETag is the key, which makes a revalidation a 304 and an edited file a
    fresh render. This is the one /api/fs read route that is not no_store:
    a tile is worth an hour in the browser's own cache precisely because its
    name changes when the file does.

    `ref` is deliberately not taken. A blob at a ref has no path to key on,
    and the grid only ever shows the working tree.

    Rendered on a pool of its own behind a gate (side_work), never on the
    threadpool every plain route shares: a grid of PDFs on the network mount
    is a dozen renders each reading its file over that link, and on the shared
    pool they sat beside the listings and the session list waiting on it. A
    tile whose client has gone by the time its turn comes — the user tapped on
    into another folder — is not rendered at all.
    """
    refusal = throttled("thumb", RATE_THUMB, request)
    if refusal is not None:
        return refusal
    return await side_work(request, "thumb", fs_thumb_answer, path,
                           request.headers.get("if-none-match", ""))


def fs_thumb_answer(path: str, if_none_match: str) -> Response:
    """api_fs_thumb's answer, worked out on the thumbnail pool."""
    p = fs_path(path)
    if p is None:
        return fs_error("bad_path", 400)
    p = p.resolve()
    try:
        st = os.stat(p)
    except OSError:
        return fs_error("not_found", 404)
    if not stat.S_ISREG(st.st_mode):
        return fs_error("not_found", 404)
    if p.suffix.lower() not in THUMB_EXTS:
        return fs_error("unsupported_type", 415)
    # A PDF on a machine with no renderer for one is the same answer an .svg
    # gets, not a failed render: nothing here can ever make that tile, and the
    # grid shows the file's own icon for it. The client knows as much from the
    # pdf_thumbs capability and does not normally ask.
    pdf = p.suffix.lower() == ".pdf"
    if pdf and pdf_renderer() is None:
        return fs_error("unsupported_type", 415)

    etag = f'"{thumb_key(p, st)}"'
    headers = {"Cache-Control": "private, max-age=3600", "ETag": etag}
    known = [t.strip() for t in if_none_match.split(",")]
    if etag in known:
        return Response(status_code=304, headers=headers)

    suffix = ".png" if p.suffix.lower() in THUMB_ALPHA_EXTS else ".jpg"
    kind = "image/png" if suffix == ".png" else "image/jpeg"
    cached = THUMB_DIR / f"{thumb_key(p, st)}{suffix}"
    try:
        return Response(cached.read_bytes(), media_type=kind, headers=headers)
    except OSError:
        pass

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / f"thumb{suffix}"
        video = MEDIA_TYPES[p.suffix.lower()].startswith("video/")
        # A PDF reaches the scale step as the page just rasterised beside it,
        # so the bound, the encoder and the timeout are the pictures' own.
        src = p
        if pdf:
            src = Path(tmp) / "page.png"
            if not render_pdf_page(p, src):
                return fs_error("thumb_failed", 422)
        if not render_thumb(src, out, video):
            return fs_error("thumb_failed", 422)
        data = out.read_bytes()
    try:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        # Written through atomic_write like every other file this server
        # stages, so a request arriving mid-render never reads half a tile.
        atomic_write(cached, data, None)
        # After the write, so the tile just rendered counts as a survivor.
        prune_staged(THUMB_DIR, THUMB_GLOB, THUMB_KEEP)
    except OSError:
        pass  # A cache that cannot be written is still a thumbnail served.
    return Response(data, media_type=kind, headers=headers)


# ---------------------------------------------------------------------------
# Rendered pages
# ---------------------------------------------------------------------------
# The third of the signed-link family, for the one kind of text file the
# explorer has to hand to the browser rather than to the editor: an .html the
# user wants to *see*, not read the source of.
#
# What sets it apart from api_signed_file is the blast radius. The page is the
# user's own file, but anything served from this origin can read the token out
# of localStorage and open the shell's WebSocket with it — so every response
# here carries `Content-Security-Policy: sandbox allow-scripts`, which hands
# the document an opaque origin even when it is opened directly in a tab.
# Scripts still run (a plotly report is nothing without them) but they have no
# storage, no cookies and no token, and /api/* still wants a header or a
# signature they cannot produce. .html stays out of MEDIA_TYPES deliberately:
# api_signed_file sends no such header, and listing it there would serve the
# same bytes bare.
#
# What sets it apart from both neighbours is that a page is not one file. A
# report pulls in its stylesheet, its images, its scripts by *relative* URL,
# and the browser resolves those against the page's own address. So the
# signature covers the file's directory and the URL spells the file out
# underneath it: `style.css` beside the page lands back here under the same
# signature, with nothing further to mint.
SITE_TTL = FILE_TTL


def site_sig(directory: str, expires: int) -> str:
    return hmac.new(LINK_KEY, f"site\n{expires}\n{directory}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


def site_root(directory: str) -> str:
    """`directory` as one URL path segment, base64url.

    Percent-encoding would be one segment too, but only until something on the
    way normalised the %2F back into a separator and split it. base64url has no
    character the URL grammar cares about, so the prefix the browser resolves a
    relative link against stays exactly the prefix that was signed.
    """
    raw = base64.urlsafe_b64encode(directory.encode("utf-8")).decode("ascii")
    return raw.rstrip("=")


def site_unroot(token: str) -> str | None:
    try:
        return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


@app.get("/api/fs/render_link")
def api_fs_render_link(path: str = "") -> Response:
    """Mint a short-lived signed URL that renders `path`, siblings and all.

    Answered relative for api_fs_download_link's reason. What is signed is the
    directory of the path fs_path() resolved — expanded and rewritten — so the
    signed route reads the folder this one checked and not one that merely
    spells the same way.
    """
    p = fs_path(path)
    if p is None or not p.is_file():
        return fs_error("not_found", 404)
    directory = str(p.parent)
    expires = int(time.time()) + SITE_TTL
    url = (f"api/fs/site/{expires}/{site_sig(directory, expires)}"
           f"/{site_root(directory)}/{urllib.parse.quote(p.name)}")
    return no_store(JSONResponse({"url": url, "expires_in": SITE_TTL}))


@app.get("/api/fs/site/{exp}/{sig}/{root}/{rest:path}")
def api_fs_site(request: Request, exp: str, sig: str, root: str,
                rest: str) -> Response:
    """Serve one file out of a signed directory, sandboxed. Unauthenticated by design.

    Throttled, and the signature checked before the expiry, for
    api_fs_signed_download's reasons. The signature says which *directory* may
    be read, which leaves the file itself as the one thing to check: it is
    resolved with symlinks followed and has to still sit inside that directory,
    so a `../` in a page's own link — or a link pointing out of the tree —
    cannot turn an hour's access to one folder into access to the disk.
    """
    refusal = throttled("site", RATE_FILE, request)
    if refusal is not None:
        return refusal
    directory = site_unroot(root)
    try:
        expires = int(exp)
    except ValueError:
        return fs_error("bad_signature", 403)
    if directory is None or not hmac.compare_digest(sig, site_sig(directory, expires)):
        return fs_error("bad_signature", 403)
    if time.time() > expires:
        return fs_error("expired", 403)
    base = fs_path(directory)
    if base is None:
        return fs_error("not_found", 404)
    try:
        root_dir = base.resolve(strict=True)
        target = (root_dir / rest).resolve(strict=True)
    except OSError:
        return fs_error("not_found", 404)
    if not target.is_relative_to(root_dir) or not target.is_file():
        return fs_error("not_found", 404)
    kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    # nosniff settles the type but says nothing about the encoding, and a report
    # written in UTF-8 with no <meta charset> would render its accents as
    # mojibake without this.
    if kind.startswith("text/"):
        kind += "; charset=utf-8"
    return no_store(FileResponse(target, media_type=kind, headers={
        # The point of the whole route: an opaque origin, so a page that runs
        # scripts still cannot reach the token this app keeps in localStorage
        # on the real one.
        "Content-Security-Policy": "sandbox allow-scripts",
        "X-Content-Type-Options": "nosniff",
        # No filename, so the browser renders the page instead of offering to
        # save it — the explorer's Download is what saving is for.
        "Content-Disposition": "inline",
    }))


# ---------------------------------------------------------------------------
# Git diff pane
# ---------------------------------------------------------------------------
# What the wide layout puts beside the terminal: the changed files of whatever
# repo the visible pane is sitting in, one file's diff, and the stage, revert
# and unstage the pane offers on a hunk or a file. Same stance as the
# file-explorer routes above — this server already bridges a shell that can run
# `git add -p` itself, so nothing here is a new reach, and the checks exist to
# give honest errors rather than to hold a boundary.
#
# The pane polls, so every call carries a timeout and --no-optional-locks: a
# refresh must never block on a repo mid-rebase, and a read must never take the
# index lock out from under the user's own git in the terminal beside it. The
# writing calls below do take it, for as long as one `git apply` needs it,
# which is what any staging does.

GIT_TIMEOUT = 20
# A commit runs the repository's hooks, and a pre-commit that lints or tests the
# tree can take a minute on its own; the ceiling is for a hook that hangs, not
# one that works.
COMMIT_TIMEOUT = 120
# The walk is the slow half. On a network checkout `git status` spends its time
# in stat calls the mount answers over the wire — measured on a 3600-file CIFS
# tree, the tracked walk takes seconds and the untracked one tens of seconds —
# so the two reads that walk get a timeout that is a real ceiling rather than
# one an ordinary answer trips over. The pane's poll stretches itself to match
# (see the client's elapsed_ms), so a long read is waited for, not repeated.
GIT_STATUS_TIMEOUT = 60
# The history page gets the same minute, for the same reason: on a mount that
# stalls, a log that answers in 0.1 s from a shell can wait 40 s in the
# service, and a page that arrives late is the answer the pane asked for where
# an error at 20 s is not. The route's root and ref checks keep GIT_TIMEOUT.
GIT_LOG_TIMEOUT = 60
# The diff of a generated file can run to megabytes the pane could not render
# anyway; past this the answer is truncated and says so.
GIT_DIFF_MAX = 1024 * 1024
# A worktree file's permission bits are not a change this app reports or
# records. On a network mount every file can read as executable, and with git's
# default each tracked file is then "modified" by its mode alone, while a stage
# or `commit -a` from the pane would commit that flip without it ever being
# shown. Passed per call, never written to the repo's config. It only changes
# how the worktree is compared: a mode change already in the index or in a
# commit is still listed and diffed.
GIT_NO_FILEMODE = ("-c", "core.fileMode=false")


def git(cwd: str, *args: str, timeout: float = GIT_TIMEOUT,
        env: dict | None = None) -> tuple[int, bytes, str]:
    """Run git in `cwd`, returning (returncode, stdout, a reason on failure).

    Bytes rather than text: paths are whatever the filesystem holds and
    `status -z` is NUL-separated, so decoding is the caller's, done once and
    with replacement. Never raises — a missing git or a hung one is an answer,
    not a 500. `env` adds to the service's environment rather than replacing it.
    """
    try:
        p = subprocess.run(
            ["git", "--no-optional-locks", *GIT_NO_FILEMODE, "-C", cwd, *args],
            capture_output=True, timeout=timeout,
            env={**os.environ, **env} if env else None,
        )
        return p.returncode, p.stdout, ""
    except FileNotFoundError:
        return 1, b"", "git is not installed"
    except subprocess.TimeoutExpired:
        # With the ceiling in it: the pane shows this sentence, and "git timed
        # out" alone reads as a hang rather than as a minute genuinely spent.
        return 1, b"", "git timed out after %g s" % timeout
    except OSError:
        return 1, b"", "git could not be run"


def porcelain_files(raw: bytes) -> list[dict]:
    """`status --porcelain=v1 -z` -> one row per path, sorted.

    Each entry is "XY path" and NUL-terminated; a rename or copy spends a
    second field on the path it came from, which is read past rather than
    listed — the row names where the file is now, and the diff is asked for by
    that name.

    X is the index against HEAD and Y is the worktree against the index, which
    is exactly the pane's two lists, so each row carries both flags rather than
    the client re-deriving them from the letters. A file edited, staged and
    then edited again is "MM" and belongs in both. `??` is the exception: git
    spends both letters there on "I have never seen this", and an untracked
    file is entirely unstaged.
    """
    files = []
    fields = raw.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:      # "XY p" is the shortest an entry can be
            continue
        code = entry[:2]
        if code[0] in ("R", "C"):
            i += 1
        files.append({
            "path": entry[3:],
            "status": code,
            "staged": code != "??" and code[0] != " ",
            "unstaged": code == "??" or code[1] != " ",
        })
    files.sort(key=lambda f: f["path"])
    return files


def untracked_files(raw: bytes) -> list[dict]:
    """`ls-files --others --directory -z` -> the same rows the list draws.

    `ls-files` rather than a second `status`: the untracked tab needs only the
    walk of what git has never seen, and asking `status --untracked-files=normal`
    for it pays for the whole tracked comparison again — on the CIFS checkout
    that prompted this, 2-3 s against 6-25 s for the same answer.

    The rows carry the porcelain code the list already knows how to badge, so
    nothing downstream learns a second shape. `--directory` collapses a folder
    with nothing tracked in it into one entry ending in "/", which is what
    keeps a fresh node_modules from arriving as ten thousand rows; the trailing
    slash is the whole signal that a row is a folder, here and in the discard
    below. `--no-empty-directory` drops the ones git would never record.
    """
    return [{"path": p, "status": "??", "staged": False, "unstaged": True}
            for p in sorted(raw.decode("utf-8", "replace").split("\0")) if p]


# One status walk per (root, scope) at a time. The pane polls, and on a slow
# mount a walk can outlast several ticks and several devices' ticks at once;
# without this every one of them would start its own git and they would queue
# on the same cold cache, each making the next slower. A request that arrives
# while a walk is running waits for that walk's answer instead. threading
# rather than asyncio because these routes are plain `def`, which FastAPI runs
# in its threadpool — the event loop is never the thing waiting here.
_git_status_lock = threading.Lock()
_git_status_runs: dict[tuple[str, str], "GitStatusRun"] = {}


class GitStatusRun:
    """One in-flight walk: the answer, and the event that says it has landed."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: tuple[int, bytes, str] = (1, b"", "git could not be run")


def git_status_files(root: str, scope: str) -> tuple[list[dict], str]:
    """(the rows of one scope, "") or ([], why git could not say).

    Tracked is `status -uno`: the index against HEAD and the worktree against
    the index, with the untracked walk skipped entirely. Untracked is the walk
    on its own. Neither can see what the other lists, which is the point — the
    pane asks for one of them, not for both. All is the one `status` that pays
    for both, for the explorer's badges, which need every changed path at once.
    """
    key = (root, scope)
    with _git_status_lock:
        run = _git_status_runs.get(key)
        mine = run is None
        if mine:
            run = GitStatusRun()
            _git_status_runs[key] = run
    if not mine:
        run.done.wait(GIT_STATUS_TIMEOUT)
        rc, out, err = run.result
    else:
        try:
            if scope == "untracked":
                run.result = git(root, "ls-files", "--others",
                                 "--exclude-standard", "--directory",
                                 "--no-empty-directory", "-z",
                                 timeout=GIT_STATUS_TIMEOUT)
            elif scope == "all":
                run.result = git(root, "status", "--porcelain=v1", "-z",
                                 "--untracked-files=normal",
                                 timeout=GIT_STATUS_TIMEOUT)
            else:
                run.result = git(root, "status", "--porcelain=v1", "-z", "-uno",
                                 timeout=GIT_STATUS_TIMEOUT)
        finally:
            with _git_status_lock:
                _git_status_runs.pop(key, None)
            run.done.set()
        rc, out, err = run.result
    if rc != 0:
        return [], err or "git status failed"
    return (untracked_files(out) if scope == "untracked"
            else porcelain_files(out)), ""


# The history page's log, one per (root, ref, skip, n, ceiling) at a time, the
# way the status walks are collapsed above: the route is a plain def on the
# request threadpool, and with a minute's ceiling a client asking again and
# again while the mount stalls would otherwise park a thread per request.
_git_log_runs: dict[tuple, GitStatusRun] = {}


def git_log_shared(key: tuple, root: str, *args: str,
                   env: dict | None = None) -> tuple[int, bytes, str]:
    """git(root, *args) under GIT_LOG_TIMEOUT, or the answer of the identical
    run already in flight for `key`."""
    with _git_status_lock:
        run = _git_log_runs.get(key)
        mine = run is None
        if mine:
            run = GitStatusRun()
            _git_log_runs[key] = run
    if not mine:
        # A margin past the owner's own ceiling, so a waiter does not give up
        # a moment before the timeout sentence it would have shared lands.
        run.done.wait(GIT_LOG_TIMEOUT + 5)
        return run.result
    try:
        run.result = git(root, *args, timeout=GIT_LOG_TIMEOUT, env=env)
    finally:
        with _git_status_lock:
            _git_log_runs.pop(key, None)
        run.done.set()
    return run.result


@app.get("/api/git/changes")
def api_git_changes(session: str = "", dev: str = "",
                    scope: str = "tracked") -> Response:
    """The changed files of the repo the visible pane is in, or an honest "".

    The cwd comes the same way the file explorer's does — resolve_target picks
    the device's own grouped view, so the repo is the one the user is looking
    at rather than the base session's. Everything that is not a repo answers
    200 with a reason: the pane shows it as its empty state, and a session in
    ~/Downloads is not an error.

    One scope per call, because the untracked walk is the expensive one and a
    tab that is not on screen should cost nothing. `elapsed_ms` is the whole
    answer's wall time, rev-parse included, and it is what the pane paces its
    poll by: a repo that takes four seconds to answer is not worth asking every
    two.
    """
    began = time.monotonic()
    scope = "untracked" if scope == "untracked" else "tracked"

    def answer(body: dict) -> Response:
        body["elapsed_ms"] = int((time.monotonic() - began) * 1000)
        return no_store(JSONResponse(body))

    target = resolve_target(session, dev if DEV_RE.match(dev) else "")
    cwd = pane_cwd(target) if target else ""
    if not cwd:
        return answer({"root": "", "files": []})
    rc, out, err = git(cwd, "rev-parse", "--show-toplevel")
    root = out.decode("utf-8", "replace").strip()
    if rc != 0 or not root:
        return answer(
            {"root": "", "files": [], "error": err or "Not a git repository"})
    files, err = git_status_files(root, scope)
    if err:
        return answer({"root": root, "files": [], "error": err})
    return answer({"root": root, "files": files})


@app.get("/api/git/branches")
async def api_git_branches(request: Request, path: str = "") -> Response:
    """The branches of the repository `path` sits in, for the explorer's picker.

    `path` need not exist. The explorer asks about the folder it is showing, and
    once a ref is being browsed that folder can be one that lives only on the
    other branch — so the question is put to the nearest ancestor that is
    actually there, which is still inside the same repository.

    Anything that is not in a repository answers 200 with nulls, the way
    /api/git/changes does: browsing ~/Downloads is not an error, it is a folder
    with no branches to offer. Local branches lead, remote-tracking ones follow,
    and a symbolic ref (origin/HEAD) is dropped — it is another name for a
    branch already in the list, not a branch.

    Three git runs, each a walk of the repository's files over whatever it is
    mounted on, and never what the user tapped for — so on the git side pool
    (side_work), off the threadpool the listing itself needs.
    """
    return await side_work(request, "git", git_branches_answer, path)


def git_branches_answer(path: str) -> Response:
    def answer(root, current, branches):
        return no_store(JSONResponse(
            {"root": root, "current": current, "branches": branches}))

    p = fs_path(path or "~")
    if p is None:
        return answer(None, None, [])
    while not os.path.isdir(p) and p.parent != p:
        p = p.parent
    rc, out, _ = git(str(p), "rev-parse", "--show-toplevel")
    root = out.decode("utf-8", "replace").strip()
    if rc != 0 or not root:
        return answer(None, None, [])
    # symbolic-ref rather than `rev-parse --abbrev-ref`: it names the branch
    # even before its first commit exists, and says nothing at all on a
    # detached HEAD instead of echoing the word back as if it were a branch.
    _, out, _ = git(root, "symbolic-ref", "--short", "-q", "HEAD")
    current = out.decode("utf-8", "replace").strip() or "HEAD"
    _, out, _ = git(root, "for-each-ref", "--format=%(refname)%09%(symref)",
                    "refs/heads", "refs/remotes")
    local, remote = [], []
    for line in out.decode("utf-8", "replace").splitlines():
        name, _, symref = line.partition("\t")
        if symref:
            continue
        if name.startswith("refs/heads/"):
            local.append(name[len("refs/heads/"):])
        elif name.startswith("refs/remotes/"):
            remote.append(name[len("refs/remotes/"):])
    return answer(root, current, local + remote)


@app.get("/api/git/status")
async def api_git_status(request: Request, path: str = "") -> Response:
    """Every changed path of the repository `path` sits in, for the explorer's badges.

    Asked by folder rather than by session, like /api/git/branches, and with
    the same walk up to the nearest folder that exists. Tracked and untracked
    in one `status`, since a new file needs its badge as much as an edited one;
    a folder with nothing tracked in it is still one row ending in "/". Outside
    a repository it answers 200 with an empty root, and every answer carries
    `elapsed_ms` to pace the poll by, as /api/git/changes does. On the git side
    pool for the branches route's reason.
    """
    return await side_work(request, "git", git_status_answer, path)


def git_status_answer(path: str) -> Response:
    began = time.monotonic()

    def answer(body: dict) -> Response:
        body["elapsed_ms"] = int((time.monotonic() - began) * 1000)
        return no_store(JSONResponse(body))

    p = fs_path(path or "~")
    if p is None:
        return answer({"root": "", "files": []})
    while not os.path.isdir(p) and p.parent != p:
        p = p.parent
    rc, out, _ = git(str(p), "rev-parse", "--show-toplevel")
    root = out.decode("utf-8", "replace").strip()
    if rc != 0 or not root:
        return answer({"root": "", "files": []})
    files, err = git_status_files(root, "all")
    if err:
        return answer({"root": root, "files": [], "error": err})
    return answer({"root": root, "files": files})


def git_target(root: str, path: str) -> tuple[str, str]:
    """(the absolute path root + path names, "") or ("", the error it earned).

    Shared by the diff and the apply routes, which take the same pair and owe
    the same 400: `root` is the toplevel /api/git/changes answered with and
    `path` is repo-relative, so a root that is not a directory, or a path that
    climbs out of it, is a client that has lost track of which repo it is in —
    refused rather than resolved.
    """
    if not root.startswith("/") or not os.path.isdir(root):
        return "", "bad_root"
    if not path or path.startswith("/"):
        return "", "bad_path"
    full = os.path.normpath(os.path.join(root, path))
    if not full.startswith(os.path.normpath(root).rstrip("/") + "/"):
        return "", "bad_path"
    return full, ""


@app.get("/api/git/diff")
def api_git_diff(root: str = "", path: str = "", scope: str = "unstaged",
                 sha: str = "", old: str = "") -> Response:
    """One file's unified diff, in one of the pane's two scopes, or as one commit changed it.

    The scopes are the split git itself makes and the two lists the pane draws:
    unstaged is the worktree against the index, staged is the index against
    HEAD. `--cached` is what answers the staged side even in a repo whose first
    commit has not been made — with no HEAD it compares against the empty tree
    rather than failing — so the scope split retires the fallback the single
    `diff HEAD` call used to need.

    With `sha` the scope is ignored and the answer is what that commit did to
    the file: its first parent against it, which is also how a merge is read
    (the commit record lists a merge's files the same way, so a file tapped
    there has a diff here). `old` is the name a rename came from, as the
    commit record gives it; with both names in the pathspec -M can pair them
    and the answer is the edit, not a whole-file delete and a whole-file add.
    A root commit has no parent to diff against, and diff-tree --root is the
    spelling that diffs it against the empty tree.
    """
    _, bad = git_target(root, path)
    if bad:
        return fs_error(bad, 400)

    if sha:
        if old:
            _, bad = git_target(root, old)
            if bad:
                return fs_error(bad, 400)
        ok, err = git_ref_ok(root, sha)
        if err:
            return no_store(JSONResponse({"diff": "", "error": err}))
        if not ok:
            return fs_error("bad_ref", 400)
        parents, err = git_parents(root, sha)
        if err:
            return no_store(JSONResponse({"diff": "", "error": err}))
        if parents:
            rc, out, err = git(root, "diff", "--no-color", "--no-ext-diff", "-M",
                               parents[0], sha, "--", path, *([old] if old else []))
        else:
            rc, out, err = git(root, "diff-tree", "-p", "--root", "--no-color",
                               "--no-ext-diff", "--no-commit-id", sha, "--", path)
    elif scope == "staged":
        rc, out, err = git(root, "diff", "--no-color", "--no-ext-diff",
                           "--cached", "--", path)
    else:
        rc, out, err = git(root, "diff", "--no-color", "--no-ext-diff",
                           "--", path)
        if not out and git(root, "ls-files", "--error-unmatch", "--", path)[0] != 0:
            # Untracked: nothing in the index to diff against, so the file is
            # diffed against nothing. Exit 1 is --no-index's "differences
            # found", which is the whole point of asking.
            rc, alt, err = git(root, "diff", "--no-color", "--no-ext-diff",
                               "--no-index", "--", "/dev/null", path)
            if rc in (0, 1):
                out = alt
    if not out and err:
        return no_store(JSONResponse({"diff": "", "error": err}))

    truncated = len(out) > GIT_DIFF_MAX
    text = out[:GIT_DIFF_MAX].decode("utf-8", "replace")
    # git says so in one line and prints nothing else it could render; the pane
    # says the same rather than showing a diff that is only a header.
    if "\nBinary files " in text or text.startswith("Binary files "):
        return no_store(JSONResponse({"diff": "", "binary": True}))
    return no_store(JSONResponse({"diff": text, "truncated": truncated}))


# One commit per record: the fields NUL-separated, since a subject or a body
# can hold anything printable but never a NUL, and the record ended by a byte
# a commit message cannot plausibly carry. The body is last because it is the
# one field with newlines in it.
GIT_LOG_FORMAT = "%H%x00%h%x00%P%x00%an%x00%ae%x00%at%x00%D%x00%s%x00%b%x1e"
GIT_LOG_MAX = 200


def git_log_records(raw: bytes) -> list[dict]:
    """`log --format=GIT_LOG_FORMAT` output -> one dict per commit, in order.

    `refs` is %D cut at its commas and kept in git's own spelling ("HEAD ->
    main", "tag: v1", "origin/main"), since which branch HEAD sits on and
    what is a tag is exactly what those spellings say.
    """
    commits = []
    for rec in raw.decode("utf-8", "replace").split("\x1e"):
        f = rec.lstrip("\n").split("\0")
        if len(f) < 9:
            continue
        commits.append({
            "sha": f[0],
            "short": f[1],
            "parents": f[2].split(),
            "author": f[3],
            "email": f[4],
            "time": int(f[5]) if f[5].isdigit() else 0,
            "refs": [r for r in f[6].split(", ") if r],
            "subject": f[7],
            "body": "\0".join(f[8:]).rstrip(),
        })
    return commits


def git_parents(root: str, sha: str) -> tuple[list[str], str]:
    """(`sha`'s parents, first parent first, "") or ([], why git failed)."""
    rc, out, err = git(root, "rev-list", "--parents", "-n1", sha, "--")
    if rc != 0:
        return [], err or "git could not read that commit"
    return out.decode("utf-8", "replace").split()[1:], ""


@app.get("/api/git/log")
def api_git_log(root: str = "", ref: str = "HEAD", skip: int = 0,
                n: int = 50) -> Response:
    """A page of the commit history reachable from `ref`, newest first.

    A plain route on the request threadpool rather than on the git side pool:
    that pool has two workers so the explorer's status polls never queue
    behind each other, and a log of a long history on a network mount must not
    hold one of them while a poll waits.

    `more` is whether there is a page after this one, learned by asking for
    one commit past the page rather than counting the history, which on a big
    repository is the walk the page exists to avoid. A repository whose first
    commit has not been made has an unborn HEAD — a real state the pane draws
    as an empty history, so it answers 200 with `unborn` — while any other ref
    that names no commit is a client asking about a branch that is not there,
    and earns the 400 the ref read routes give. A git that fails mid-read is
    an answer, as on /api/git/status: 200 with `error` and no commits, and so
    is a git that could not answer whether the root or the ref is good — a
    timeout while a status walk loads the mount is not a missing branch.

    The ordinary page is one git call: `git log` runs first, and the root and
    ref checks run only to say why it failed. Each call waits on the same
    mount, so on a loaded one three in a row were three chances at the
    timeout. Taking that path needs `root` to hold a .git and `ref` to be a
    single revision. GIT_CEILING_DIRECTORIES at root's real parent keeps git
    from walking up to a repository above, so a subfolder (or a broken .git
    inside one) fails and earns its bad_root from the checks, as before. A
    range or a ^-form, which git log reads as more than one revision, skips
    straight to the checks, so it is answered exactly as before.
    """
    ref = ref or "HEAD"
    skip = max(0, skip)
    n = min(GIT_LOG_MAX, max(1, n))

    def failed(err: str) -> Response:
        return no_store(JSONResponse({"root": root, "ref": ref, "commits": [],
                                      "more": False, "error": err}))

    def page(env: dict | None = None) -> tuple[int, bytes, str]:
        return git_log_shared((root, ref, skip, n, bool(env)), root,
                              "log", "--no-color", "--skip=%d" % skip,
                              "-n", str(n + 1), "--format=" + GIT_LOG_FORMAT,
                              ref, "--", env=env)

    one_rev = (ref[:1] not in ("-", "^") and ".." not in ref
               and not re.search(r"\^[@!-]", ref))
    if (one_rev and root.startswith("/")
            and os.path.lexists(os.path.join(root, ".git"))):
        rc, out, err = page({"GIT_CEILING_DIRECTORIES":
                             os.path.dirname(os.path.realpath(root))})
        if err:
            return failed(err)
        if rc == 0:
            return git_log_reply(root, ref, out, n)

    ok, err = git_ref_root(root)
    if err:
        return failed(err)
    if not ok:
        return fs_error("bad_root", 400)
    ok, err = git_ref_ok(root, ref)
    if err:
        return failed(err)
    if not ok:
        if ref == "HEAD":
            rc, _, err = git(root, "symbolic-ref", "-q", "HEAD")
            if err:
                return failed(err)
            if rc == 0:
                return no_store(JSONResponse({"root": root, "ref": ref, "commits": [],
                                              "more": False, "unborn": True}))
        return fs_error("bad_ref", 400)
    rc, out, err = page()
    if rc != 0:
        return failed(err or "git log failed")
    return git_log_reply(root, ref, out, n)


def git_log_reply(root: str, ref: str, out: bytes, n: int) -> Response:
    """The page api_git_log answers for `git log` output asked for n + 1."""
    commits = git_log_records(out)
    return no_store(JSONResponse({"root": root, "ref": ref,
                                  "commits": commits[:n],
                                  "more": len(commits) > n}))


def git_commit_files(root: str, sha: str, parent: str) -> tuple[list[dict], str]:
    """The files `sha` changed against `parent` ("" for a root commit).

    Two diff-tree reads joined by the path the file has after the commit:
    --name-status for the letter and the name a rename or copy came from,
    --numstat for the line counts, where "-" is git saying the file is binary.
    Both with -z, so a path is the filesystem's bytes rather than git's quoted
    spelling, and laid out the same way: a rename spends two fields on its
    names ("R100", old, new; and adds, dels and an empty name, then old, new)
    where every other record has one. The similarity score on R and C is cut
    to the letter.
    """
    base = (parent, sha) if parent else ("--root", sha)
    rc, out, err = git(root, "diff-tree", "-r", "-M", "-z", "--no-commit-id",
                       "--name-status", *base)
    if rc != 0:
        return [], err or "git could not read that commit"
    files, by_path = [], {}
    tok = out.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(tok):
        st = tok[i]
        i += 1
        if not st:
            continue
        f = {"path": "", "status": st[0], "adds": 0, "dels": 0, "binary": False}
        if st[0] in ("R", "C"):
            f["old"], f["path"] = tok[i:i + 2] if i + 1 < len(tok) else ("", "")
            i += 2
        else:
            f["path"] = tok[i] if i < len(tok) else ""
            i += 1
        files.append(f)
        by_path[f["path"]] = f

    rc, out, err = git(root, "diff-tree", "-r", "-M", "-z", "--no-commit-id",
                       "--numstat", *base)
    if rc != 0:
        return files, ""        # the list stands without its counts
    tok = out.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(tok):
        head = tok[i]
        i += 1
        parts = head.split("\t", 2)
        if len(parts) < 3:
            continue
        path = parts[2]
        if not path:            # a rename or copy: old and new follow
            path = tok[i + 1] if i + 1 < len(tok) else ""
            i += 2
        f = by_path.get(path)
        if f is None:
            continue
        if parts[0] == "-" or parts[1] == "-":
            f["binary"] = True
        else:
            f["adds"] = int(parts[0]) if parts[0].isdigit() else 0
            f["dels"] = int(parts[1]) if parts[1].isdigit() else 0
    return files, ""


@app.get("/api/git/commit")
def api_git_commit_record(root: str = "", sha: str = "") -> Response:
    """One commit: its message, author, parents and the files it changed.

    What a tapped row of the history expands to. `sha` is anything that names
    a commit — a branch tip reads as well as a hash. A merge is listed against
    its first parent, the line it was merged into, which is what "what did
    this merge bring in" means on a branch's history, and says `merge` so the
    pane can say it too; /api/git/diff?sha= diffs the same way, so the list and
    the per-file diffs agree. A root commit's files are all additions, against
    the empty tree. A git that could not say whether the root or the commit
    is good answers like one that fails on the read: 200 with `error`.
    """
    ok, err = git_ref_root(root)
    if not ok and not err:
        return fs_error("bad_root", 400)
    if not err:
        ok, err = git_ref_ok(root, sha)
        if not ok and not err:
            return fs_error("bad_ref", 400)
    if err:
        return no_store(JSONResponse({"sha": sha, "files": [], "error": err}))
    rc, out, err = git(root, "log", "-1", "--no-color",
                       "--format=" + GIT_LOG_FORMAT, sha, "--")
    recs = git_log_records(out) if rc == 0 else []
    if not recs:
        return no_store(JSONResponse({"sha": sha, "files": [],
                                      "error": err or "git could not read that commit"}))
    rec = recs[0]
    parents, err = git_parents(root, rec["sha"])
    if err:
        return no_store(JSONResponse({**rec, "files": [], "error": err}))
    files, err = git_commit_files(root, rec["sha"], parents[0] if parents else "")
    body = {**rec, "parents": parents, "merge": len(parents) > 1, "files": files}
    if err:
        body["error"] = err
    return no_store(JSONResponse(body))


# A brief names a few dozen files; past this it is a client sending a tree,
# and the rest are dropped rather than diffed.
GIT_HUNKS_FILES_MAX = 500

GIT_HUNK_RE = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

# git's C-style escapes in a quoted path, the single-letter ones.
GIT_QUOTE_ESCAPES = {ord("n"): 10, ord("t"): 9, ord("a"): 7, ord("b"): 8,
                     ord("f"): 12, ord("r"): 13, ord("v"): 11}


def git_diff_name(raw: bytes) -> str:
    """One path as a diff header prints it, quotes and a/ or b/ taken off.

    git wraps a name holding a tab, a newline, a quote or (with quotePath, the
    default) a byte past ASCII in C-style quotes with octal escapes, so the
    escapes are read back as bytes and the result decoded once, like every
    other path in this file.
    """
    s = raw.rstrip(b"\r")
    if len(s) >= 2 and s.startswith(b'"') and s.endswith(b'"'):
        s, out, i = s[1:-1], bytearray(), 0
        while i < len(s):
            if s[i] == 92 and i + 1 < len(s):
                octal = s[i + 1:i + 4]
                if len(octal) == 3 and all(48 <= x <= 55 for x in octal):
                    out.append(int(octal, 8))
                    i += 4
                else:
                    out.append(GIT_QUOTE_ESCAPES.get(s[i + 1], s[i + 1]))
                    i += 2
            else:
                out.append(s[i])
                i += 1
        s = bytes(out)
    if s[:2] in (b"a/", b"b/"):
        s = s[2:]
    return s.decode("utf-8", "replace")


def git_hunks_parse(text: bytes | str) -> dict[str, list[list[int]]]:
    """`diff -U0` output -> {old name: [[os, oe, ns, ne], ...]}, in file order.

    Each span is first and last line, inclusive, on its side. An empty side is
    git's "-a,0": nothing removed, lines inserted after line a. It comes back
    as [a+1, a] — a span that ends before it starts, sitting where the lines
    went in — so "does this hunk touch lines s..e" stays one comparison and an
    insertion between two units is not read as touching either. Same rule on
    the new side for a pure deletion.

    Keyed by the name the file had on the old side, because that is the name
    the caller asked about: a rename's `rename from`, a deletion's `--- a/`,
    and for a file that did not exist there, the only name it has. A file with
    no hunk at all (a pure rename, a mode change, a binary) is still a key,
    with an empty list. Pure, so it is tested without a repo.
    """
    raw = text.encode("utf-8") if isinstance(text, str) else text
    files: dict[str, list[list[int]]] = {}
    name, named, header, hunks = "", False, False, None
    for line in raw.split(b"\n"):
        if line.startswith(b"diff --git "):
            rest = line[len(b"diff --git "):]
            # "a/P b/P" whenever the header is the only name a block gives (a
            # mode change, a binary), so halving it is enough; a quoted pair
            # is cut at its closing quote.
            if rest.startswith(b'"'):
                end = rest.find(b'" ', 1)
                first = rest[:end + 1] if end > 0 else rest
            else:
                first = rest[:(len(rest) - 1) // 2]
            name, named, header = git_diff_name(first), False, True
            hunks = files.setdefault(name, [])
            continue
        if hunks is None:
            continue
        # Header lines only before the first @@: under -U0 a removed line
        # that read "-- x" is "--- x" in the body, and is not a file name.
        if header and not named:
            new = ""
            if line.startswith(b"rename from "):
                new = git_diff_name(line[len(b"rename from "):])
            elif line.startswith(b"--- ") and line[4:].rstrip(b"\r") != b"/dev/null":
                new = git_diff_name(line[4:])
            elif line.startswith(b"+++ "):
                new = git_diff_name(line[4:])
            if new:
                named = True
                if new != name:
                    if not files[name]:
                        del files[name]
                    name, hunks = new, files.setdefault(new, [])
                continue
        m = GIT_HUNK_RE.match(line)
        if m:
            header = False
            a, b = int(m.group(1)), int(m.group(2) or 1)
            c, d = int(m.group(3)), int(m.group(4) or 1)
            hunks.append([a + 1 if b == 0 else a, a + b - 1 if b else a,
                          c + 1 if d == 0 else c, c + d - 1 if d else c])
    return files


@app.post("/api/git/hunks")
def api_git_hunks(body: dict = Body(...)) -> Response:
    """Where a list of files changed since one commit, as line spans.

    For a document pinned to a commit that points into files by line — a
    human-code brief — and has to say which of its pointers the code has moved
    under since. One call for every file it names, against the working tree,
    so an edit not yet committed counts too.

    `-M` both ways: the name-status pass says which requested file was renamed
    (`to`) or deleted (`gone`), and the hunk pass is asked for the old and the
    new names together, because git only pairs a rename up when both sides are
    inside the pathspec — asked for the old name alone it reports a deletion.
    Hunks stay under the requested old name, in old-side line numbers, which
    is what the brief's ranges are. A file renamed and rewritten past git's
    similarity threshold is a deletion and an unrelated new file, and that is
    the honest answer.

    `base_found: false` is a commit this repo does not have (a rebase, a gc, a
    fresh clone): no hunks then, since nothing could be measured. `behind` is
    the commits since it on this branch, `dirty` whether any of these files
    has uncommitted changes. A diff past GIT_DIFF_MAX is cut at its last whole
    line and says `truncated`; files past the cut read as unchanged, so the
    flag is what the caller must look at. Not a repo is a 200 with a reason,
    as /api/git/changes answers it; a root, a path or a base that could only
    come from a confused client is the same 400 the diff route gives.
    """
    began = time.monotonic()
    root, base, rels = body.get("root"), body.get("base"), body.get("files")
    if not isinstance(root, str) or not isinstance(base, str) \
            or not isinstance(rels, list) \
            or not all(isinstance(r, str) for r in rels):
        return fs_error("bad_request", 400)
    # Leading dash for git_ref_at's reason: git would read it as a flag.
    if not base or base.startswith("-"):
        return fs_error("bad_ref", 400)
    rels = list(dict.fromkeys(rels))[:GIT_HUNKS_FILES_MAX]
    for rel in rels:
        bad = git_target(root, rel)[1]
        if bad:
            return fs_error(bad, 400)

    def answer(out: dict) -> Response:
        out["elapsed_ms"] = int((time.monotonic() - began) * 1000)
        return no_store(JSONResponse(out))

    ok, why = git_ref_root(root)
    if not ok:
        return answer({"error": why or "Not a git repository"})

    rc, out, _ = git(root, "rev-parse", "--short", "HEAD")
    reply: dict = {"head": out.decode("utf-8", "replace").strip() if rc == 0 else "",
                   "behind": 0, "base_found": False, "dirty": False,
                   "truncated": False, "files": {}}
    # Exit 1 is --quiet's "differences found"; anything else (no HEAD yet)
    # is not a change the user made.
    if rels:
        reply["dirty"] = git(root, "--literal-pathspecs", "diff", "--quiet",
                             "HEAD", "--", *rels)[0] == 1

    rc, out, why = git(root, "rev-parse", "--verify", "--quiet", base + "^{commit}")
    if why:
        # Not base_found: false, which the caller reads as a commit gone.
        return answer({"error": why})
    sha = out.decode("ascii", "replace").strip()
    if rc != 0 or not sha:
        return answer(reply)
    reply["base_found"] = True
    rc, out, _ = git(root, "rev-list", "--count", sha + "..HEAD")
    if rc == 0 and out.strip().isdigit():
        reply["behind"] = int(out.strip())
    if not rels:
        return answer(reply)

    # Whole repo on purpose: a rename's new name is not known until git says
    # it, so this pass cannot be limited to the names asked about.
    rc, out, err = git(root, "diff", "--name-status", "-M", "-z",
                       "--no-color", "--no-ext-diff", sha)
    if rc != 0:
        return answer({**reply, "error": err or "git diff failed"})
    wanted, moved, gone = set(rels), {}, set()
    parts = out.decode("utf-8", "replace").split("\0")
    i = 0
    while i + 1 < len(parts) and parts[i]:
        status, path = parts[i], parts[i + 1]
        if status[:1] in ("R", "C"):
            if status[0] == "R" and path in wanted and i + 2 < len(parts):
                moved[path] = parts[i + 2]
            i += 3
            continue
        if status[:1] == "D" and path in wanted:
            gone.add(path)
        i += 2

    names = rels + [n for n in moved.values() if n not in wanted]
    rc, out, err = git(root, "--literal-pathspecs", "diff", "-U0", "-M",
                       "--no-color", "--no-ext-diff", sha, "--", *names)
    if rc != 0:
        return answer({**reply, "error": err or "git diff failed"})
    if len(out) > GIT_DIFF_MAX:
        reply["truncated"] = True
        out = out[:out.rfind(b"\n", 0, GIT_DIFF_MAX) + 1]
    hunks = git_hunks_parse(out)
    for rel in rels:
        entry: dict = {"hunks": hunks.get(rel, [])}
        if rel in moved:
            entry["to"] = moved[rel]
        if rel in gone:
            entry["gone"] = True
        reply["files"][rel] = entry
    return answer(reply)


# A one-hunk patch is a file header and one hunk; anything the size of a source
# file is not one, and the pane never sends one.
GIT_PATCH_MAX = 256 * 1024

# git's stderr on a refusal is a couple of lines; past this it is a wall of
# rejected-hunk detail the toast could not show anyway.
GIT_ERR_MAX = 300

# What each hunk action is, as the flags `git apply` takes: where the patch
# lands and which way round it goes. Staging moves the hunk into the index,
# reverting takes it back out of the worktree, unstaging is both at once, and
# the plain forward apply is what Undo on a revert is — the pane keeps the
# patch it reverted and puts it back rather than asking before reverting.
GIT_APPLY_FLAGS = {
    "stage_hunk": ("--cached",),
    "revert_hunk": ("-R",),
    "unstage_hunk": ("--cached", "-R"),
    "apply_hunk": (),
}


def git_write(cwd: str, stdin: bytes, *args: str,
              trust_mode: bool = False) -> str:
    """Run one writing git call; "" when it worked, why it refused when not.

    git()'s counterpart for the half of this section that changes a repo.
    Failure here is a message the pane shows rather than a code it maps, so
    what comes back is git's own stderr — "patch does not apply" is the
    sentence the user needs — with a git that could not be run at all
    answering in the same slot. Same timeout and same never-raises stance.
    Under GIT_NO_FILEMODE like the reads, so a write records no mode change
    the pane never showed; `trust_mode` is for a path git has never seen,
    whose mode comes from the disk or a new script is recorded 100644.
    """
    try:
        p = subprocess.run(
            ["git", "--no-optional-locks",
             *(() if trust_mode else GIT_NO_FILEMODE), "-C", cwd, *args],
            input=stdin, capture_output=True, timeout=GIT_TIMEOUT,
        )
    except FileNotFoundError:
        return "git is not installed"
    except subprocess.TimeoutExpired:
        return "git timed out"
    except OSError:
        return "git could not be run"
    if p.returncode == 0:
        return ""
    why = p.stderr.decode("utf-8", "replace").strip()[:GIT_ERR_MAX]
    return why or "git refused that change"


@app.post("/api/git/apply")
def api_git_apply(body: dict = Body(...)) -> Response:
    """Stage, revert or unstage one hunk, or act on one whole file.

    The pane has already parsed the diff it is showing, so a hunk action sends
    that diff's header block and the one hunk back verbatim and this only
    checks and pipes them to `git apply`. Rebuilding the header here would mean
    re-running the diff and matching hunks up by line number — the same patch
    by a longer road, and one that can disagree with what the user was looking
    at. --recount is the belt on that: the counts in the header stand or the
    hunk is recounted from its own lines. A hunk that no longer applies because
    the file moved under the pane is git's own refusal handed back as a 409,
    which the pane shows and re-polls on.
    """
    root = str(body.get("root", ""))
    path = str(body.get("path", ""))
    action = str(body.get("action", ""))
    full, bad = git_target(root, path)
    if bad:
        return fs_error(bad, 400)

    if action in GIT_APPLY_FLAGS:
        patch = str(body.get("patch", ""))
        if not patch.strip() or len(patch) > GIT_PATCH_MAX:
            return fs_error("bad_patch", 400)
        # One hunk header at least, or this is not a patch — the rest of the
        # checking is git's, which does it better and says why.
        if "\n@@" not in "\n" + patch:
            return fs_error("bad_patch", 400)
        why = git_write(root, (patch.rstrip("\n") + "\n").encode("utf-8"),
                        "apply", *GIT_APPLY_FLAGS[action], "--recount",
                        "--whitespace=nowarn", "-")
        return fs_error("apply_failed", 409, detail=why) if why else \
            no_store(JSONResponse({"ok": True}))

    if action == "stage_file":
        # A pathspec is enough for every case the list can show: since git 2.0
        # `git add <path>` records a removal as readily as a change, so a
        # deleted file stages without a second spelling.
        new = git(root, "ls-files", "--error-unmatch", "--", path)[0] != 0
        why = git_write(root, b"", "add", "--", path, trust_mode=new)
    elif action == "unstage_file":
        why = git_write(root, b"", "restore", "--staged", "--", path)
        if why:
            # No HEAD to restore the index entry from — a repo whose first
            # commit has not been made. Emptying the entry is the same answer
            # there, and `reset` is the only spelling that has it.
            why = git_write(root, b"", "reset", "-q", "--", path)
    elif action == "discard_file":
        if path.endswith("/"):
            # A folder the untracked list collapsed into one row, which git
            # holds no copy of either — so discarding it is deleting the tree,
            # which is what the client's question says it is. The trailing
            # slash is the only way in here: nothing else the pane can send
            # names a directory, and a plain path still means one file.
            why = git_discard_untracked_dir(full, root)
        elif git(root, "ls-files", "--error-unmatch", "--", path)[0] == 0:
            # Tracked: the worktree back to the index, which is what Discard
            # means on this list — a staged hunk of the same file stays staged
            # and only the unstaged half goes.
            why = git_write(root, b"", "checkout", "--", path)
        else:
            # Untracked: git holds no copy to restore from, so discarding is
            # deleting, which the client says in the question it asks first.
            # Only ever a regular file that really sits inside the root — a
            # symlink fails the lstat test whatever it points at, and a path
            # reached through a linked directory fails the realpath one.
            why = git_discard_untracked(full, root)
    else:
        return fs_error("bad_action", 400)
    return fs_error("apply_failed", 409, detail=why) if why else \
        no_store(JSONResponse({"ok": True}))


def git_commit_run(root: str, message: str, all_: bool) -> tuple[str, str]:
    """Run `git commit` with `message`; ("", "") when it worked, else (code, detail).

    Not git_write: a commit runs the repository's hooks, which can lint or test
    for longer than GIT_TIMEOUT, and nothing about this call may wait on a
    person. The message goes in on stdin (-F -) exactly as typed, and stdin is
    closed after it, so a hook that reads stdin gets EOF rather than a pipe
    that never ends. GIT_EDITOR=true answers anything that would open an
    editor, and GIT_TERMINAL_PROMPT=0 with a /bin/true askpass refuses any
    credential prompt (a hook that fetches) rather than waiting on one. Its
    own session, so a hook cannot reach a terminal either, and a timeout ends
    the hook's whole process group, not just git, which would leave the hook
    running with the index locked. TERM before KILL: git removes its
    index.lock on TERM, and a lock left behind by a KILL would turn every
    later commit, stage and checkout into "busy" until someone deletes it.

    The code is what the pane says: nothing staged or changed, no identity
    (the route never makes one up; a commit under a made-up name is worse than
    the question), another git holding the index, a hook past the ceiling,
    and everything else — a hook's refusal above all — as commit_failed with
    git's and the hook's own words as the detail.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true",
           "GIT_ASKPASS": "/bin/true"}
    args = ["git", *GIT_NO_FILEMODE, "-C", root, "commit",
            *(["-a"] if all_ else []), "-F", "-"]
    try:
        p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=env,
                             start_new_session=True)
    except FileNotFoundError:
        return "commit_failed", "git is not installed"
    except OSError:
        return "commit_failed", "git could not be run"
    try:
        out, _ = p.communicate(message.encode("utf-8"), timeout=COMMIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        for sig, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, None)):
            try:
                os.killpg(p.pid, sig)
            except OSError:
                pass
            try:
                p.communicate(timeout=grace)
                break
            except subprocess.TimeoutExpired:
                continue
        return "timeout", "the commit (or a hook it ran) took longer than %g s" \
            % COMMIT_TIMEOUT
    if p.returncode == 0:
        return "", ""
    text = out.decode("utf-8", "replace").strip()
    detail = text[:GIT_ERR_MAX] or "git refused the commit"
    if "index.lock" in text:
        return "busy", detail
    if "Please tell me who you are" in text:
        return "identity", detail
    # git's three spellings: a clean tree, only untracked files, and (without
    # -a) only unstaged changes.
    if ("nothing to commit" in text or "nothing added to commit" in text
            or "no changes added to commit" in text):
        return "nothing_to_commit", detail
    return "commit_failed", detail


@app.post("/api/git/commit")
def api_git_commit(body: dict = Body(...)) -> Response:
    """Commit what is staged, or every tracked change when nothing is.

    The workspace's commit box. `all` is the client's say when it has one;
    without it the choice is made here from the index, because that is the
    rule a person expects of a single Commit key: staged files when they
    staged some, everything tracked otherwise. Untracked files are never
    swept in — `-a` does not add them, and a new file stays the user's to
    stage. A plain route like /api/git/apply, on the request threadpool rather
    than the git side pool, which a hook running for a minute would starve.
    """
    root = str(body.get("root", ""))
    message = str(body.get("message", ""))
    ok, why = git_ref_root(root)
    if why:
        return fs_error("commit_failed", 409, detail=why)
    if not ok:
        return fs_error("bad_root", 400)
    if not message.strip():
        return fs_error("empty_message", 400)
    all_ = body.get("all")
    if all_ is None:
        # Exit 0 is "the index matches HEAD": nothing staged. Works before the
        # first commit too, against the empty tree.
        all_ = git(root, "diff", "--cached", "--quiet")[0] == 0
    code, detail = git_commit_run(root, message, bool(all_))
    if code:
        return fs_error(code, 409, detail=detail)
    _, out, _ = git(root, "log", "-1", "--format=%H%x00%h%x00%s", "HEAD", "--")
    sha, short, subject = (out.decode("utf-8", "replace").rstrip("\n")
                           .split("\0") + ["", "", ""])[:3]
    return no_store(JSONResponse({"ok": True, "sha": sha, "short": short,
                                  "subject": subject}))


def git_discard_untracked(full: str, root: str) -> str:
    """Unlink one untracked regular file inside `root`; "" when it is gone."""
    try:
        st = os.lstat(full)
    except OSError:
        return "the file is already gone"
    if not stat.S_ISREG(st.st_mode):
        return "only a regular file can be discarded"
    if not os.path.realpath(full).startswith(
            os.path.realpath(root).rstrip("/") + "/"):
        return "that file is not inside the repository"
    try:
        os.unlink(full)
    except OSError:
        return "the file could not be deleted"
    return ""


def git_discard_untracked_dir(full: str, root: str) -> str:
    """Delete one untracked directory tree inside `root`; "" when it is gone.

    The file's counterpart above, held to the same two tests for the same
    reason: lstat rather than stat, so a symlink to a directory is refused
    whatever it points at, and realpath containment, so a folder reached
    through a linked parent cannot be deleted from here either.
    """
    try:
        st = os.lstat(full)
    except OSError:
        return "the folder is already gone"
    if not stat.S_ISDIR(st.st_mode):
        return "only a real folder can be discarded"
    if not os.path.realpath(full).startswith(
            os.path.realpath(root).rstrip("/") + "/"):
        return "that folder is not inside the repository"
    try:
        shutil.rmtree(full)
    except OSError:
        return "the folder could not be deleted"
    return ""


# ---------------------------------------------------------------------------
# Scrollback search
# ---------------------------------------------------------------------------
# The find bar on the wide layout. The browser's terminal is a tmux client, so
# its xterm buffer holds only what tmux last painted — a find run in the browser
# can see the visible screen and nothing else, while the scrollback the user is
# actually looking for lives in tmux's history. So the bar drives tmux's own
# copy-mode search instead: the same find the user would run from the keyboard,
# which also means tmux draws the highlights itself and the attach socket
# carries them over as an ordinary repaint.

# Long enough for a path with a stem on it, short enough that nothing
# pathological reaches tmux's regex engine. The query goes to tmux as one argv
# element (never through a shell) and tmux reads it as a regex, which is what
# someone typing `\.py$` means — so it is passed exactly as written.
SEARCH_QUERY_MAX = 200

# Typing sends one call per pause in the field, so this bucket has to be
# roomier than the ones sized for a button press, while still being a ceiling
# on a client stuck in a loop.
RATE_SEARCH = 240

# What the bar's counter reads. search_present and the two counts arrived in
# tmux 3.2; an older tmux leaves them empty, which comes back as null and the
# counter simply stays blank — the search itself still works there.
SEARCH_FORMATS = ("pane_in_mode", "search_present", "search_count",
                  "search_count_partial", "search_match")

# The colours a find of the app's own paints in, in place of tmux's defaults
# (cyan and magenta on black) or whatever the user configured. Both are *window*
# options, and a per-device view is grouped with the base session, so it shares
# the base's windows: a style left on one is a style the user's own client sees
# too, forever. So it cannot go on once at view setup the way enable_mouse()
# sets the session option `mouse` — it goes on for the length of a find and
# comes off again the moment the pane is out of copy mode.
SEARCH_STYLES = {
    "copy-mode-match-style": "bg=#ffe078,fg=#1a1a1a",
    "copy-mode-current-match-style": "bg=#ffb43c,fg=#1a1a1a",
}


def active_pane_id(name: str) -> str:
    """The session's active pane, as `%n`, or "".

    list-panes rather than display-message for the reason active_pane gives.
    """
    rc, out = tmux("list-panes", "-t", f"={name}", "-f", "#{pane_active}",
                   "-F", "#{pane_id}")
    if rc != 0 or not out.strip():
        return ""
    return out.strip().splitlines()[0].strip()


def search_state(pane: str) -> dict:
    """Where the pane's search stands, in one display-message."""
    rc, out = tmux("display-message", "-p", "-t", pane,
                   "\t".join("#{" + f + "}" for f in SEARCH_FORMATS))
    parts = out.rstrip("\n").split("\t") if rc == 0 else []

    def num(i: int) -> int | None:
        value = parts[i].strip() if i < len(parts) else ""
        return int(value) if value.isdigit() else None

    present, partial = num(1), num(3)
    return {
        "in_mode": num(0) == 1,
        "present": None if present is None else present == 1,
        "count": num(2),
        "partial": None if partial is None else partial == 1,
        "match": parts[4] if len(parts) > 4 else "",
    }


def search_paint(pane: str) -> None:
    """Dress the pane's window in the app's match colours for this find."""
    for name, value in SEARCH_STYLES.items():
        # A tmux too old for these options refuses them, and its find still
        # runs and still highlights — in its own colours, which is a fine
        # thing to be left with. So the failure is not worth a word.
        tmux("set-option", "-w", "-t", pane, name, value)


def search_unpaint(pane: str) -> None:
    """Give the window its match colours back, once the find is over.

    Unset rather than set back to something: the window then inherits the
    global value again, whatever the user configured, and this app has no
    business guessing at it. The accepted limit is a style the user set on this
    one window rather than globally — that one is gone until they set it again.
    Per-window match styles are rare; a global one is the norm and survives.
    """
    for name in SEARCH_STYLES:
        tmux("set-option", "-w", "-u", "-t", pane, name)


@app.post("/api/search")
def api_search(request: Request, body: dict = Body(...)) -> Response:
    """Search the scrollback of the pane this device is looking at.

    The pane is resolved the way the explorer's and the diff pane's are, so the
    search runs on the device's own grouped view rather than the base session's.

    A changed query restarts: it leaves copy mode and enters it again, because
    search-backward continues from the cursor and the cursor is wherever the
    last query walked it to — starting again means starting at the bottom,
    where the prompt is. `prev` and `next` are the continuations, upward and
    downward, and they only enter copy mode if the pane is not already in it.
    An emptied field is the end of the find rather than a find for nothing, so
    it cancels.
    """
    refusal = throttled("search", RATE_SEARCH, request)
    if refusal is not None:
        return refusal
    action = str(body.get("action", ""))
    if action not in ("restart", "prev", "next", "cancel"):
        return fs_error("bad_action", 400)
    query = str(body.get("query", ""))[:SEARCH_QUERY_MAX]
    dev = str(body.get("dev", ""))
    target = resolve_target(str(body.get("session", "")),
                            dev if DEV_RE.match(dev) else "")
    pane = active_pane_id(target) if target else ""
    if not pane:
        return fs_error("no_pane", 404)

    if not query:
        action = "cancel"
    in_mode = search_state(pane)["in_mode"]
    if action == "cancel":
        if in_mode:
            tmux("send-keys", "-t", pane, "-X", "cancel")
    else:
        search_paint(pane)
        if action == "restart" and in_mode:
            tmux("send-keys", "-t", pane, "-X", "cancel")
        if action == "restart" or not in_mode:
            tmux("copy-mode", "-t", pane)
        tmux("send-keys", "-t", pane, "-X",
             "search-forward" if action == "next" else "search-backward", query)
    state = search_state(pane)
    # One rule for taking the colours down again: the pane is out of copy mode,
    # so there is nothing of ours left on the screen to colour. That covers the
    # cancel above, an emptied field, and a user who walked out of copy mode
    # from their own keyboard between two calls.
    if not state["in_mode"]:
        search_unpaint(pane)
    return no_store(JSONResponse(state))


# ---------------------------------------------------------------------------
# Port forwarding
# ---------------------------------------------------------------------------
# A dev server prints http://localhost:3000 and the phone taps it. The shell
# rewrites the host to the name this phone reaches the machine by — the tailnet
# name, or the LAN address — and keeps the port, which works only for as long
# as the dev server bound 0.0.0.0. Vite, Flask, uvicorn, Gradio, Jupyter and
# TensorBoard all bind 127.0.0.1 instead, so the rewritten link is refused and
# the tap is a dead end.
#
# So the tap asks here first, and this server binds the *same port number* on
# the address the phone is about to use, then pumps bytes to the loopback
# listener. Nothing collides: 127.0.0.1:3000 and laptop.example.net:3000 are
# two different endpoints, and the dev server holds only the first of them.
# The URL the phone opens is left exactly as the shell rewrote it, which is the
# point — no port table, no second port number to tell the user about, no step
# for them to take. VS Code's forwarded ports work the same way.
#
# Not `tailscale serve`: that is one persistent per-machine configuration, it
# terminates TLS and rewrites the path space, it needs a tailnet at all (a
# LAN-only install has none), and taking it down again is another command the
# user has to know. A relay that lives and dies with this process leaves
# nothing behind to clean up.

# The loopback listener is on this machine, so whatever is going to answer
# answers at once; the timeout only stops a port held by something that accepts
# and then says nothing from holding the request open.
RELAY_PROBE_TIMEOUT = 1.0
# Per-minute allowance. One tap is one call, and the shell calls on every tap
# of the same link because the answer is idempotent.
RATE_RELAY = 60
# port -> the relay listening on it. Never persisted: a relay is a pair of
# listening sockets this process owns, and a restart drops the lot.
RELAYS: dict[int, "PortRelay"] = {}


async def relay_pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    """Pump one direction until it ends, then half-close the far side.

    write_eof rather than close, because the other direction may still have the
    answer to deliver: a client that shuts down its write side and waits — what
    curl does on a plain GET — must not have the response half torn down with it.
    """
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            dst.write(data)
            await dst.drain()
    except OSError:
        pass
    try:
        if dst.can_write_eof():
            dst.write_eof()
    except OSError:
        pass


class PortRelay:
    """Listeners on this machine's reachable addresses, fed to one loopback port."""

    def __init__(self, port: int, target: tuple[str, int]) -> None:
        self.port = port
        self.target = target
        self.servers: list[asyncio.AbstractServer] = []

    @property
    def alive(self) -> bool:
        return any(s.sockets for s in self.servers)

    def close(self) -> None:
        """Drop the listening sockets. Synchronous, and the port is free after it."""
        for s in self.servers:
            s.close()

    async def handle(self, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter) -> None:
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(*self.target), RELAY_PROBE_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            # The dev server is gone. Holding the port would keep it from
            # whatever wants it next, so the relay retires itself here, on the
            # evidence of a connection that could not be served, rather than
            # from a sweeper that would have to guess when to look.
            writer.close()
            if RELAYS.get(self.port) is self:
                del RELAYS[self.port]
            self.close()
            log(f"relay port={self.port} target gone, closed")
            return
        await asyncio.gather(relay_pipe(reader, up_writer),
                             relay_pipe(up_reader, writer))
        for w in (writer, up_writer):
            try:
                w.close()
            except OSError:
                pass


async def tcp_answers(host: str, port: int) -> bool:
    """Whether anything accepts a connection at host:port, right now.

    A connect rather than a bind, because the question is about somebody else's
    socket: "is a server there" is the only evidence that separates a port held
    by a live listener from one merely remembered by the kernel.
    """
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), RELAY_PROBE_TIMEOUT)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


async def loopback_listener(port: int) -> tuple[str, int] | None:
    """The loopback address something answers on for `port`, or None.

    Both families are tried because "bound to localhost" means v4 on one dev
    server and v6 on the next, and the relay has to connect to the one that is
    actually there rather than to the name.
    """
    for host in ("127.0.0.1", "::1"):
        if await tcp_answers(host, port):
            return (host, port)
    return None


def relay_bind(addrs: list[tuple[int, tuple]], reuse: bool) -> list[socket.socket]:
    """Bind the port on every address, or raise having closed what it opened."""
    socks: list[socket.socket] = []
    try:
        for family, sockaddr in addrs:
            s = socket.socket(family, socket.SOCK_STREAM)
            if family == socket.AF_INET6:
                # Otherwise the v6 bind takes the v4 address with it on Linux,
                # and the v4 bind that follows collides with our own socket.
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            if reuse:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(sockaddr)
            socks.append(s)
    except OSError:
        for s in socks:
            s.close()
        raise
    return socks


@app.post("/api/relay")
async def api_relay(request: Request, body: dict = Body(...)) -> Response:
    """Make a loopback-only port reachable at `host`, on the same port number.

    `host` is the hostname the phone's link already carries — say
    laptop.example.net — and it is resolved rather than trusted, because what
    gets bound is every address it names. The answer is one of three states:
    "relayed" (a relay is up, or was already), "direct" (something is listening
    on that address and port already, so the link works as printed), or a
    refusal.

    Idempotent on purpose: the shell fires this on every tap, without waiting
    for it and without showing anything, so the second tap of a link must cost
    nothing and say the same thing as the first.
    """
    refusal = throttled("relay", RATE_RELAY, request)
    if refusal is not None:
        return refusal

    try:
        port = int(body.get("port"))
    except (TypeError, ValueError):
        return fs_error("bad_port", 400)
    if not 1 <= port <= 65535:
        return fs_error("bad_port", 400)

    # The brackets a v6 literal wears in a URL are not part of the address.
    host = str(body.get("host", "")).strip().strip("[]")
    if not host or host.lower() in LOOPBACK_HOSTS:
        return fs_error("bad_host", 400)

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        infos = []
    addrs: list[tuple[int, tuple]] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        try:
            ip = ipaddress.ip_address(str(sockaddr[0]).split("%")[0])
        except ValueError:
            continue
        # The one answer that must be refused rather than bound: on loopback
        # the relay would fight the dev server for the address it is already
        # on, and on the wildcard it would take every address at once —
        # including the loopback the dev server chose deliberately.
        if ip.is_loopback or ip.is_unspecified:
            return fs_error("bad_host", 400)
        if (family, sockaddr) not in addrs:
            addrs.append((family, sockaddr))
    if not addrs:
        return fs_error("unknown_host", 400)

    target = await loopback_listener(port)
    if target is None:
        return fs_error("not_listening", 404)

    existing = RELAYS.get(port)
    if existing is not None and existing.alive:
        return no_store(JSONResponse({"state": "relayed"}))
    RELAYS.pop(port, None)

    # Whether to bind at all is settled by asking, not by trying: something
    # already answering at the address the phone is about to use — this app
    # itself on 0.0.0.0, or a dev server that bound every address after all —
    # means the printed link works as it stands, and a relay laid over it could
    # only take its traffic away. EADDRINUSE would answer the same question on
    # Linux, but not on BSD, where SO_REUSEADDR lets a bind of
    # laptop.example.net:3000 land beside a listener on 0.0.0.0:3000.
    for _family, sockaddr in addrs:
        if await tcp_answers(str(sockaddr[0]), port):
            return no_store(JSONResponse({"state": "direct"}))

    relay = PortRelay(port, target)
    # SO_REUSEADDR, now that nothing is listening there: what it reuses is the
    # kernel's memory of a closed relay's connections, which sit in TIME_WAIT
    # for a minute afterwards. Without it that debris would hold the port shut
    # against everyone — including the dev server the user just restarted on
    # 0.0.0.0, which is the opposite of freeing a port when a relay dies.
    try:
        socks = relay_bind(addrs, reuse=True)
    except OSError as exc:
        if exc.errno == errno.EADDRNOTAVAIL:
            return fs_error("not_this_machine", 400)
        if exc.errno == errno.EADDRINUSE:
            # Something claimed the port between the probe and the bind.
            return no_store(JSONResponse({"state": "direct"}))
        return fs_error("bind_failed", 500, detail=exc.strerror or str(exc))

    try:
        for s in socks:
            relay.servers.append(await asyncio.start_server(relay.handle, sock=s))
    except OSError as exc:
        relay.close()
        for s in socks:
            s.close()
        return fs_error("bind_failed", 500, detail=exc.strerror or str(exc))

    RELAYS[port] = relay
    log(f"relay port={port} host={host} -> {target[0]}:{port}")
    return no_store(JSONResponse({"state": "relayed"}))


# ---------------------------------------------------------------------------
# In-app browser: rewriting
# ---------------------------------------------------------------------------
# The shell is served from https://pockettui.com/app/, so an iframe pointed
# straight at http://localhost:3000 is mixed content, and the targets worth
# looking at (Jupyter, Grafana, a Vite dev server) send X-Frame-Options or a
# frame-ancestors CSP besides. The way in is to serve the target through this
# origin instead, under /b/<tok>/<h|s>/<host:port>/..., which only works if
# every URL the page carries is moved under that prefix too.
#
# This is the pure half of that: the address arithmetic, the HTML and CSS
# rewriters, the runtime shim the page gets for the URLs it builds in JS, and
# the error page. Nothing here touches the network or app state, so it is all
# testable on strings (tests/test_browse_rewrite.py) and none of it needs httpx.
#
# What the static rewriter cannot see, and the shim is there for: URLs built in
# JavaScript, iframe srcdoc documents, SVG xlink:href, and the Link and Refresh
# response headers (those are the proxy's business, not this module's).

# The iframe attribute and the CSP header have to agree word for word, or the
# stricter of the two wins and the page loses a capability it was granted.
BROWSE_SANDBOX = ("sandbox allow-scripts allow-forms allow-popups allow-modals "
                  "allow-downloads allow-popups-to-escape-sandbox")

# Schemes a URL attribute may hold that mean "not a fetch from a server", so
# rewriting them would break them.
BROWSE_SKIP = ("data:", "blob:", "javascript:", "mailto:", "about:", "tel:")

_BROWSE_ABS = re.compile(r"(https?|wss?)://", re.I)
_BROWSE_CSS_URL = re.compile(r"""url\(\s*(?P<q>["']?)(?P<u>[^"')]*)(?P=q)\s*\)""", re.I)
_BROWSE_CSS_IMPORT = re.compile(r"""(@import\s+)(?P<q>["'])(?P<u>[^"']*)(?P=q)""", re.I)
_BROWSE_TAG_NAME = re.compile(r"<\s*([A-Za-z][^\s/>]*)")
_BROWSE_TAG_ATTR = re.compile(
    r"""(\s+)([^\s/>="']+)(\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]*))?""")
_BROWSE_REFRESH = re.compile(r"""(url\s*=\s*)(["']?)([^"';]*)\2""", re.I)
_BROWSE_CHARSET = re.compile(r"""charset\s*=\s*["']?\s*([\w.:+-]+)""", re.I)
# Catches both spellings in one pass: <meta charset=x> and the http-equiv
# content-type whose content= ends in the same charset=x.
_BROWSE_META_CHARSET = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?\s*([\w.:+-]+)""", re.I)

# The two names a page uses to reach out of its own document, as bare words and
# as the members that spell the same thing.
_BROWSE_TOP_WORD = re.compile(r"\b(?:top|parent)\b")
_BROWSE_TOP_MEMBER = re.compile(
    r"\b(?:window|self|globalThis)\s*\.\s*(top|parent)\b")

# The types a <script> element may declare and still be JavaScript the browser
# will run. Anything else in there — a module, a JSON island, a template — is
# left alone: a module has its own scope rules and the rest is not code.
_BROWSE_INLINE_JS_TYPES = frozenset({
    "", "text/javascript", "application/javascript", "application/x-javascript",
    "text/ecmascript", "application/ecmascript", "text/jscript",
})

# And the types a script *response* may come back as. A body is only ever run
# through the wrapper when the browser said it was fetching a script AND the
# target said it was sending one, so nothing fetched as data is touched.
BROWSE_JS_TYPES = frozenset({
    "text/javascript", "application/javascript", "application/x-javascript",
    "text/ecmascript", "application/ecmascript", "text/jscript",
})


def browse_starts_strict(src: str) -> bool:
    """Whether a script opens with a "use strict" directive.

    That is, after whatever whitespace and comments come before it: `with` is a
    SyntaxError in strict code, so a script that opens with one is handed on
    exactly as it came. Walked a token at a time rather than matched, because
    the regex that says this — a quantifier over runs of whitespace and lazy
    block comments — backtracks exponentially over a minified library that
    opens with hundreds of comments and no directive behind them, and the loop
    thread is what pays for it.
    """
    i, n = 0, len(src)
    while i < n:
        if src[i].isspace():
            i += 1
        elif src.startswith("/*", i):
            end = src.find("*/", i + 2)
            if end < 0:
                return False        # unterminated: no directive can follow it
            i = end + 2
        elif src.startswith("//", i):
            end = src.find("\n", i + 2)
            i = n if end < 0 else end + 1
        else:
            break
    return src.startswith("'use strict'", i) or src.startswith('"use strict"', i)


def browse_wrap_js(src: str) -> str:
    """One script's source, with `top` and `parent` meaning the page itself.

    A page served in the unsandboxed flavour is a document in its own right,
    but it is still drawn inside the pane's frame — so `window.top` and
    `window.parent` are the shell, and a framework that walks up to `top` to
    find its own API gets a SecurityError instead of finding it. The shim works
    out what those two would be if the user had opened this page in a window of
    their own (`__pt`, at the foot of BROWSE_SHIM), and this is how a script
    comes to read them: `with` makes the bare identifiers resolve against that
    object, and the one spelling `with` cannot reach — the members of an object
    named outright — is rewritten to it.

    What it costs, plainly: inside `with`, a top-level `let`, `const` or `class`
    is scoped to the block rather than to the document, so a script that
    declares one of those *and* mentions `top` stops sharing that name with the
    scripts after it. The mention test is what keeps that from reaching pages
    with no stake in this — the great majority of scripts never write either
    word — and there is no way to have both.

    The pane's own flavour never gets here: its callers check ctx.sandbox.
    """
    if not src.strip():
        return src
    if not _BROWSE_TOP_WORD.search(src) or browse_starts_strict(src):
        return src
    # The closing brace on a line of its own, because the last line of a script
    # may be a // comment with no newline after it.
    return "with(window.__pt||{}){" + _BROWSE_TOP_MEMBER.sub(r"__pt.\1", src) + "\n}"


def _browse_wrappable_script(attrs: list, ctx: "BrowseCtx") -> bool:
    """Whether this <script> start tag opens a body browse_wrap_js should see."""
    if ctx.sandbox:
        return False
    named = {k.lower(): (v or "") for k, v in attrs}
    if "src" in named:          # its body is elsewhere, and comes back as a response
        return False
    return named.get("type", "").strip().lower() in _BROWSE_INLINE_JS_TYPES


@dataclasses.dataclass(frozen=True)
class BrowseCtx:
    """Where a proxied page is being served from, and what it is a page of."""

    prefix: str    # the backend's public path prefix, "" or "/pockettui"
    tok: str       # the browse token the pane minted
    sch: str       # "h" or "s" — the target's scheme, one letter in the path
    hostport: str  # target host:port, a v6 literal keeping its brackets
    # Where the shim posts its navigation reports: the shell's origin, which
    # the pane sent when it minted the token. Defaulted because every function
    # here but the shim tag works without knowing it.
    origin: str = ""
    # Whether this document is served sandboxed. The pane's are; a page opened
    # as a tab in the laptop's own browser is not (see the mint's "tab" mode),
    # and the shim is told which, because what it may leave to the real browser
    # — storage above all — turns on it.
    sandbox: bool = True
    # What the target answered this document with, and whether its body reads as
    # a wall rather than as a page. Set for a document navigation and nothing
    # else — a subresource is not what the user is looking at — and carried into
    # the shim's configuration so that the landing report says it. The pane is
    # what acts on it: a page a real browser might be let past is worth naming
    # the key that streams it (browserHint, 42-browser.js).
    status: int = 0
    wall: str | None = None


def _browse_split_authority(netloc: str) -> tuple[str, str]:
    """(host, the port as written or "") for one URL authority.

    Split out from the filler below because one caller has to know whether a
    port was written at all: browse_tab_allowed cannot fill one in.
    """
    auth = netloc.rsplit("@", 1)[-1]
    if auth.startswith("["):
        host, _, tail = auth.partition("]")
        host += "]"
        port = tail[1:] if tail.startswith(":") else ""
    else:
        host, _, port = auth.partition(":")
    return ("" if not host or host == "[]" else host), port


def _browse_authority(netloc: str, default_port: str) -> str:
    """`host:port` for one URL authority, with the port filled from the scheme.

    The port is always spelled out so that one target has one path, whichever
    way the page happened to write the link.
    """
    host, port = _browse_split_authority(netloc)
    if not host:
        return ""
    return f"{host}:{port or default_port}"


def browse_authority(sch: str, host: str, port) -> str:
    """One authority as a browser would spell it: no port when it is the default.

    The counterpart of `_browse_authority`, and deliberately the other way
    round. The path segment always spells the port out so that one target has
    one path; what goes upstream must not, because `Host: example.net:443` is
    a line no browser sends, and a server that routes on it — a web dispatcher
    in front of a portal, say — answers it with a different page.
    """
    text = str(port)
    if not text:
        return host
    return host if text == ("443" if sch in ("s", "https", "wss") else "80") \
        else f"{host}:{text}"


def browse_map_url(raw: str, ctx: BrowseCtx) -> str:
    """One URL as the page wrote it, moved under the proxy prefix.

    Absolute and protocol-relative URLs name their own target; a root-relative
    one means the target this page came from. Relative ones need no help: they
    resolve against the proxied path they sit in. ws:// maps like http:// —
    only the path matters here, the scheme is the shim's to fix at connect time.
    """
    if not raw:
        return raw
    u = raw.strip()
    low = u.lower()
    if not u or u.startswith("#") or low.startswith(BROWSE_SKIP):
        return raw
    base = f"{ctx.prefix}/b/"
    if u.startswith(base):
        # Already ours. Keeping this idempotent is what lets the shim map a URL
        # the HTML rewriter has already mapped without doubling the prefix; the
        # peel is what keeps a token this process no longer mints, or a layer
        # some earlier pass wrapped on, from surviving into the page.
        inner = browse_peel(u, ctx.prefix)
        if inner is None:
            return raw
        return f"{base}{ctx.tok}/{inner[0]}/{inner[1]}{inner[2]}"

    m = _BROWSE_ABS.match(u)
    if m:
        letter = "s" if m.group(1).lower() in ("https", "wss") else "h"
        body = u[m.end():]
    elif u.startswith("//"):
        letter = ctx.sch
        body = u[2:]
    elif u.startswith("/"):
        return f"{base}{ctx.tok}/{ctx.sch}/{ctx.hostport}{u}"
    else:
        return raw

    cut = len(body)
    for ch in "/?#":
        i = body.find(ch)
        if 0 <= i < cut:
            cut = i
    hostport = _browse_authority(body[:cut], "443" if letter == "s" else "80")
    if not hostport:
        return raw
    rest = body[cut:]
    if not rest.startswith("/"):
        rest = "/" + rest
    # An absolute URL whose path is a proxy path is this proxy on some host —
    # after a restart, its own public name with a dead token inside it. What it
    # names is the target at the bottom, whichever host was serving the layers.
    inner = browse_peel(rest, ctx.prefix)
    if inner is not None:
        letter, hostport, rest = inner
    return f"{base}{ctx.tok}/{letter}/{hostport}{rest}"


def browse_unmap_path(path: str, prefix: str) -> tuple[str, str, str] | None:
    """(scheme letter, host:port, path) for a proxied path, else None."""
    base = f"{prefix}/b/"
    if not path.startswith(base):
        return None
    parts = path[len(base):].split("/", 3)
    if len(parts) < 3 or parts[1] not in ("h", "s") or not parts[2]:
        return None
    return (parts[1], parts[2], "/" + (parts[3] if len(parts) > 3 else ""))


# How many layers to undo before a path is just a path. One wrapping begets the
# next — the founder's was twenty deep within a second — so the bound is only
# there to keep a crafted address from spinning this loop.
BROWSE_PEEL_MAX = 32

# How much of the jar the shim's own copy is seeded with. The seed rides in an
# attribute on every proxied document, so a site with a fat jar pays for it on
# each page; what a page's scripts actually read is the first few names.
BROWSE_SHIM_COOKIE_CAP = 8 * 1024


def browse_peel(path: str, prefix: str) -> tuple[str, str, str] | None:
    """The innermost target of a path that names this proxy, else None.

    `browse_unmap_path` reads one layer under one prefix; this reads as many as
    are there, under the prefix and bare. Both spellings, because a URL that
    wrapped itself around this server's public name carries the public prefix
    inside it, and neither reads the token segment: a layer minted by a process
    that has since restarted is still this proxy's address.
    """
    found = None
    cur = path
    for _ in range(BROWSE_PEEL_MAX):
        un = browse_unmap_path(cur, prefix)
        if un is None and prefix:
            un = browse_unmap_path(cur, "")
        if un is None:
            break
        found = un
        cur = un[2]
    return found


def browse_rewrite_css(text: str, ctx: BrowseCtx) -> str:
    """Move the url() and @import targets of a stylesheet under the prefix."""
    def one_url(m: "re.Match") -> str:
        q = m.group("q")
        return f"url({q}{browse_map_url(m.group('u'), ctx)}{q})"

    def one_import(m: "re.Match") -> str:
        q = m.group("q")
        return f"{m.group(1)}{q}{browse_map_url(m.group('u'), ctx)}{q}"

    # url() first: it takes the `@import url(...)` form with it, leaving the
    # second pass only the bare-string spelling.
    return _BROWSE_CSS_IMPORT.sub(one_import, _BROWSE_CSS_URL.sub(one_url, text))


def _browse_srcset(value: str, ctx: BrowseCtx) -> str:
    """A srcset with every candidate's URL mapped, or the original untouched."""
    out = []
    changed = False
    for cand in value.split(","):
        body = cand.strip()
        if not body:
            out.append(cand)
            continue
        lead = cand[:len(cand) - len(cand.lstrip())]
        parts = body.split(None, 1)
        mapped = browse_map_url(parts[0], ctx)
        changed = changed or mapped != parts[0]
        tail = f" {parts[1]}" if len(parts) > 1 else ""
        out.append(f"{lead}{mapped}{tail}")
    return ",".join(out) if changed else value


def _browse_attr_value(new: str, quote: str) -> str:
    """A rewritten attribute value, escaped for the quoting it is going into.

    The parser hands values with their character references already resolved,
    so the ampersand has to go back in or a mapped `?a=1&amp;b=2` would come out
    as a different query than it went in as.
    """
    v = new.replace("&", "&amp;").replace("<", "&lt;")
    if quote == "'":
        return f"'{v.replace(chr(39), '&#39;')}'"
    return '"{}"'.format(v.replace('"', "&quot;"))


def _browse_apply_attrs(text: str, changes: dict) -> str | None:
    """`text` (one start tag, verbatim) with named attributes replaced or dropped.

    Edited in place rather than rebuilt from the parsed attributes, so that the
    tag's own spelling — quoting, casing, whitespace, the attributes nothing
    here cares about — survives the rewrite untouched.
    """
    head = _BROWSE_TAG_NAME.match(text)
    if head is None:
        return None
    out = [text[:head.end()]]
    pos = head.end()
    touched = False
    for m in _BROWSE_TAG_ATTR.finditer(text, pos):
        name = m.group(2).lower()
        if name not in changes:
            continue
        new = changes[name]
        out.append(text[pos:m.start()])
        pos = m.end()
        touched = True
        if new is None:
            continue
        raw = (m.group(3) or "").split("=", 1)
        spelled = raw[1].strip() if len(raw) > 1 else ""
        quote = spelled[0] if spelled[:1] in ("'", '"') else '"'
        out.append(f"{m.group(1)}{m.group(2)}={_browse_attr_value(new, quote)}")
    if not touched:
        return None
    out.append(text[pos:])
    return "".join(out)


def _browse_start_tag(tag: str, attrs: list, text: str, ctx: BrowseCtx) -> str | None:
    """The replacement for one start tag, or None when it carries no URL of ours."""
    named = {k.lower(): (v or "") for k, v in attrs}
    changes: dict = {}
    url_changed = False
    for name, value in attrs:
        if value is None:
            continue
        n = name.lower()
        if n in ("href", "src", "action", "formaction", "poster") or (
                n == "data" and tag == "object"):
            new = browse_map_url(value, ctx)
        elif n in ("srcset", "imagesrcset"):
            new = _browse_srcset(value, ctx)
        elif n == "style":
            new = browse_rewrite_css(value, ctx)
        elif n == "content" and tag == "meta" and (
                named.get("http-equiv", "").strip().lower() == "refresh"):
            new = _BROWSE_REFRESH.sub(
                lambda m: f"{m.group(1)}{m.group(2)}"
                          f"{browse_map_url(m.group(3), ctx)}{m.group(2)}", value)
        else:
            continue
        if new != value:
            changes[n] = new
            url_changed = url_changed or n != "style"
    # An integrity hash is a promise about bytes that came from the target. The
    # bytes still do, but the URL no longer matches the one that was hashed —
    # and on a page the proxy rewrote, a hash mismatch is our doing, not an
    # attack, so keeping it would only take the stylesheet or script away.
    if url_changed and "integrity" in named and (
            tag == "script" or
            (tag == "link" and "stylesheet" in named.get("rel", "").lower())):
        changes["integrity"] = None
    if not changes:
        return None
    return _browse_apply_attrs(text, changes)


class BrowseHTMLRewriter(HTMLParser):
    """Copies a document through verbatim, replacing only what carries a URL.

    Verbatim by construction: every handler works from the source offsets, so
    text nodes, comments, doctypes, entities and the attributes nothing here
    touches come out as the bytes they went in as. A rewriter that rebuilt the
    document from parsed tokens would quietly normalise a page its own JS then
    fails to recognise.
    """

    def __init__(self, src: str, ctx: BrowseCtx, shim: str) -> None:
        super().__init__(convert_charrefs=True)
        self.src = src
        self.ctx = ctx
        self.shim = shim
        self.out: list[str] = []
        self.copied = 0
        self.injected = False
        self.in_style = False
        self.in_script = False
        # Where the shim goes is decided up front: seen at the first start tag,
        # a <html> with a <head> under it is indistinguishable from one without.
        self.head_expected = re.search(r"<head[\s/>]", src, re.I) is not None
        self.lines = [0]
        for line in src.splitlines(keepends=True):
            self.lines.append(self.lines[-1] + len(line))

    def at(self) -> int:
        """Where the handler that is running sits in the source, as an index."""
        lineno, col = self.getpos()
        if not 1 <= lineno <= len(self.lines):
            return self.copied
        return self.lines[lineno - 1] + col

    def handle_starttag(self, tag: str, attrs: list) -> None:
        text = self.get_starttag_text()
        if text is None:
            return
        start = self.at()
        if start < self.copied:
            return
        self.out.append(self.src[self.copied:start])
        self.copied = start + len(text)
        if not self.injected and not self.head_expected:
            self.out.append(self.shim)
            self.injected = True
        self.out.append(_browse_start_tag(tag, attrs, text, self.ctx) or text)
        if not self.injected and tag == "head":
            self.out.append(self.shim)
            self.injected = True
        if tag == "style":
            self.in_style = True
        elif tag == "script":
            self.in_script = _browse_wrappable_script(attrs, self.ctx)

    def handle_endtag(self, tag: str) -> None:
        if tag == "style" and self.in_style:
            self.in_style = False
            end = self.at()
            if end < self.copied:
                return
            self.out.append(browse_rewrite_css(self.src[self.copied:end],
                                               self.ctx))
            self.copied = end
            return
        # An inline script in the unsandboxed flavour, so that the page reads
        # its own top and parent rather than the shell's (browse_wrap_js).
        # Sliced from the source like everything else here, so a script the
        # wrapper decides against comes out as the bytes it went in as.
        if tag == "script" and self.in_script:
            self.in_script = False
            end = self.at()
            if end < self.copied:
                return
            self.out.append(browse_wrap_js(self.src[self.copied:end]))
            self.copied = end

    def result(self) -> str:
        self.close()
        self.out.append(self.src[self.copied:])
        body = "".join(self.out)
        return body if self.injected else self.shim + body


def browse_rewrite_html(body: bytes, ctx: BrowseCtx,
                        content_type: str | None) -> tuple[bytes, str]:
    """A proxied HTML document, rewritten and re-encoded as utf-8.

    Always utf-8 out: the document's own charset declaration is left where it
    is (rewriting it is one more way to break a page), so the answer has to
    carry the encoding in its Content-Type where it outranks the meta tag.
    """
    charset = None
    if content_type:
        m = _BROWSE_CHARSET.search(content_type)
        if m:
            charset = m.group(1)
    if charset is None:
        m = _BROWSE_META_CHARSET.search(body[:4096])
        if m:
            charset = m.group(1).decode("ascii", "replace")
    try:
        src = body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        src = body.decode("utf-8", errors="replace")
    parser = BrowseHTMLRewriter(src, ctx, browse_shim_tag(ctx, ctx.origin))
    parser.feed(src)
    return parser.result().encode("utf-8"), "text/html; charset=utf-8"


def browse_shim_tag(ctx: BrowseCtx, origin: str) -> str:
    """The shim script element, carrying its configuration as an attribute.

    Single-quoted so the JSON keeps its own double quotes, which leaves three
    characters to escape for the document not to be able to end the attribute
    or the tag early.
    """
    client = BROWSE_CLIENT
    cfg = json.dumps({"prefix": ctx.prefix, "tok": ctx.tok, "sch": ctx.sch,
                      "hostport": ctx.hostport, "origin": origin,
                      "sandbox": ctx.sandbox,
                      "status": ctx.status, "wall": ctx.wall,
                      "cookies": browse_shim_cookies(
                          ctx, client.cookies.jar if client else ())})
    cfg = cfg.replace("&", "&amp;").replace("<", "&lt;").replace("'", "&#39;")
    return f"<script data-cfg='{cfg}'>{BROWSE_SHIM}</script>"


def browse_shim_cookies(ctx: BrowseCtx, jar) -> str:
    """The `name=value` pairs a browser at this address would have to read.

    Sandboxed, the document's own `document.cookie` throws, so the shim keeps a
    jar of its own; this is what it starts with, because a page whose scripts
    read a cookie they set on the hop before would otherwise find nothing.

    HttpOnly ones are left out for the reason they are marked — the page was
    never meant to see them, and they are sent from here either way. Path is not
    matched: this is not told which path of the site it is stamping, so only the
    site-wide ones ("/") go out and a path-scoped cookie stays server-side.
    """
    host = _browse_split_authority(ctx.hostport)[0].strip("[]").lower()
    out, size = [], 0
    for c in jar:
        if c.path != "/" or (c.secure and ctx.sch != "s") or c.is_expired():
            continue
        if any(k.lower() == "httponly" for k in (getattr(c, "_rest", None) or {})):
            continue
        dom = (c.domain or "").lower()
        if c.domain_specified:
            dom = dom.lstrip(".")
            if host != dom and not host.endswith("." + dom):
                continue
        elif host != dom:
            continue
        pair = f"{c.name}={c.value or ''}"
        if size + len(pair) > BROWSE_SHIM_COOKIE_CAP:
            break
        out.append(pair)
        size += len(pair) + 2
    return "; ".join(out)


# What a site answers a visitor it does not trust with, as opposed to one it
# cannot serve: a wall. The computer's own Chrome is often let past one — it has
# a profile, an origin and a fingerprint of its own — so a page that comes back
# as one of these is worth telling the pane about rather than leaving it looking
# broken.
BROWSE_WALL_STATUS = (403, 429, 451, 503)

# What such a page says about itself, in the words the walls print. Two kinds,
# because they are two different disappointments: one wants a human to click
# something, the other wants a browser it recognises.
BROWSE_WALL_MARKERS = (
    ("captcha", ("recaptcha", "hcaptcha", "cf-challenge", "challenge-platform",
                 "cf_chl", "turnstile")),
    ("js", ("please enable javascript", "enable javascript", "access denied",
            "attention required")),
)

# How much of the document is read for them. A wall is a small page that says
# what it is at the top of itself, and this keeps the scan off the whole of a
# body the rewriter is about to walk anyway.
BROWSE_WALL_SCAN = 64 * 1024


def browse_wall(status: int, body: bytes) -> str | None:
    """Which kind of wall this document reads as, if it is one at all.

    Only for the statuses above, and for one reason: "enable JavaScript" sits in
    a <noscript> on half the web, and reading these words off an ordinary 200
    would name every one of those pages a wall.
    """
    if status not in BROWSE_WALL_STATUS:
        return None
    text = body[:BROWSE_WALL_SCAN].decode("utf-8", "replace").lower()
    for kind, marks in BROWSE_WALL_MARKERS:
        if any(m in text for m in marks):
            return kind
    return None


# The shim the rewriter puts at the top of every proxied page. It lives here
# rather than in src/mobile/ because app.py is deployed on its own, so a file
# beside it would not be there to read.
#
# Everything it does is a patch over a browser API, and every patch is wrapped:
# a page that loads is worth more than a URL that is mapped, so a failure
# anywhere in here leaves the original behaviour in place instead of throwing
# on the page's first call.
BROWSE_SHIM = r"""
(function(){
var S=document.currentScript,C=null;
try{C=JSON.parse(S.dataset.cfg)}catch(e){return}
if(!C)return;
var B=C.prefix+"/b/"+C.tok+"/",O=location.origin,SKIP=/^(#|data:|blob:|javascript:|mailto:|about:|tel:)/i;
// Whether this document has no origin of its own: the pane serves it sandboxed
// without allow-same-origin, so it sits on an opaque one. Storage and
// document.cookie throw there, and a request that asks for credentials is
// cross-origin from nowhere, which no answer is allowed to permit. A
// tab-flavour page is on this server's real origin and none of that applies.
var SB=!!C.sandbox||window.origin==="null";
// This proxy's own path shape, on any host and under any token: B builds, this
// reads. A restart mints a new token, so a page still open under the old one
// would otherwise read its own proxied address as somewhere to go and wrap it
// one layer deeper on every link it follows.
var RX=new RegExp("^("+C.prefix.replace(/\./g,"\.")+")?/b/[^/]+/([hs])/([^/]+)(/.*)?$");
function peel(p){var m,o=null;for(var i=0;i<32;i++){m=RX.exec(p);if(!m)break;o=m;p=m[4]||"/"}
 return o?[o[2],o[3],p]:null}
function P(f){try{f()}catch(e){}}
function dport(p){return (p==="https:"||p==="wss:")?"443":"80"}
function letter(p){return (p==="https:"||p==="wss:")?"s":"h"}
function map(u){
 if(u==null)return u;
 var t=String(u).trim();
 if(!t||SKIP.test(t))return u;
 var r;try{r=new URL(t,document.baseURI)}catch(e){return u}
 var p=r.protocol;
 if(p!=="http:"&&p!=="https:"&&p!=="ws:"&&p!=="wss:")return u;
 var tail=r.pathname+r.search+r.hash,q=peel(r.pathname);
 if(q)return O+B+q[0]+"/"+q[1]+q[2]+r.search+r.hash;
 if(r.host===location.host)return O+B+C.sch+"/"+C.hostport+tail;
 return O+B+letter(p)+"/"+r.hostname+":"+(r.port||dport(p))+tail;
}
function mapset(v){
 if(v==null)return v;
 return String(v).split(",").map(function(c){
  var b=c.trim();if(!b)return c;
  var a=b.split(/\s+/);a[0]=map(a[0]);return a.join(" ");
 }).join(", ");
}
function wsmap(u){
 var m=map(u);
 if(m===u)return u;
 return m.replace(/^https?:/,location.protocol==="https:"?"wss:":"ws:");
}
function unmap(h){
 try{
  var r=new URL(h,location.href),q=peel(r.pathname);
  if(!q)return r.href;
  var s=q[0]==="s";
  return (s?"https://":"http://")+q[1].replace(s?/:443$/:/:80$/,"")+q[2]+r.search+r.hash;
 }catch(e){return String(h)}
}
function report(){P(function(){
 if(window.parent===window)return;
 parent.postMessage({type:"pockettui-nav",
  url:unmap(location.pathname+location.search+location.hash),
  title:document.title,status:C.status||0,wall:C.wall||null},C.origin||"*");
})}
// A page that asked for a window of its own. In the pane that is a tab of the
// pane's, not one of the laptop's browser, so the address goes out unmapped
// for the pane to open. An http(s) one only; a blank window is nothing to open.
function out(u){P(function(){
 if(window.parent===window||u==null)return;
 var t=String(u).trim();if(!t)return;
 var r;try{r=new URL(t,document.baseURI)}catch(e){return}
 if(r.protocol!=="http:"&&r.protocol!=="https:")return;
 // Through map on the way out: an address relative to this page resolves to
 // the proxy's own host, and only mapping it says which target that is.
 parent.postMessage({type:"pockettui-open",url:unmap(map(r.href))},C.origin||"*");
})}
P(function(){var f=window.fetch;if(!f)return;
 window.fetch=function(i,o){
  try{
   if(typeof i==="string"||i instanceof URL)i=map(String(i));
   else if(i&&i.url)i=new Request(map(i.url),i);
  }catch(e){}
  if(SB)try{
   // Credentials asked for from an opaque origin are refused, not sent: every
   // request is cross-origin from nowhere, and Chrome will not take a wildcard
   // Access-Control-Allow-Origin for a credentialed one — which is how
   // Google's own autocomplete and script fetches died with ERR_FAILED. There
   // is nothing to send either way: the jar is server-side and /b/ drops the
   // frame's Cookie header. A Request whose body is spent cannot be rebuilt,
   // and then the call goes as it came.
   if(i&&i.credentials==="include")i=new Request(i,{credentials:"same-origin"});
   if(o&&o.credentials==="include")o=Object.assign({},o,{credentials:"same-origin"});
   // And the same for a request that asks to stay on its own origin: from an
   // opaque one nothing is, so the fetch is refused before it is made. cors is
   // what it becomes, which is what the proxy answers every other request with.
   if(i&&i.mode==="same-origin")i=new Request(i,{mode:"cors"});
   if(o&&o.mode==="same-origin")o=Object.assign({},o,{mode:"cors"});
  }catch(e){}
  // A Request rebuilt around another one takes that one's body as a stream,
  // whatever it was made of, and a streamed upload needs HTTP/2: Chrome will
  // not put one on the HTTP/1.1 connection uvicorn speaks, and fails it with
  // ERR_ALPN_NEGOTIATION_FAILED before it is sent. Both rebuilds above do that
  // to a POST, so the body is read back into one buffer after the last of
  // them — which is how the YouTube app's youtubei calls go out at all, the
  // consent form it cannot get past without among them.
  var self=this;
  try{
   if(i&&i.body&&!i.bodyUsed&&typeof i.clone==="function")
    return i.clone().arrayBuffer().then(
     function(b){return f.call(self,new Request(i,{body:b}),o)},
     function(){return f.call(self,i,o)});
  }catch(e){}
  return f.call(this,i,o);
 };
});
P(function(){if(!SB)return;
 // The same refusal on the XHR path, and the same reason the flag is a no-op.
 Object.defineProperty(XMLHttpRequest.prototype,"withCredentials",{
  configurable:true,get:function(){return false},set:function(){}});
});
P(function(){var o=XMLHttpRequest.prototype.open;
 XMLHttpRequest.prototype.open=function(){
  var a=[].slice.call(arguments);
  try{a[1]=map(a[1])}catch(e){}
  return o.apply(this,a);
 };
});
P(function(){var W=window.WebSocket;if(!W)return;
 function X(u,p){return p===undefined?new W(wsmap(u)):new W(wsmap(u),p)}
 X.prototype=W.prototype;
 ["CONNECTING","OPEN","CLOSING","CLOSED"].forEach(function(k,i){X[k]=i});
 window.WebSocket=X;
});
P(function(){var E=window.EventSource;if(!E)return;
 function X(u,i){return new E(map(u),i)}
 X.prototype=E.prototype;
 ["CONNECTING","OPEN","CLOSED"].forEach(function(k,i){X[k]=i});
 window.EventSource=X;
});
P(function(){var b=navigator.sendBeacon;if(!b)return;
 navigator.sendBeacon=function(u,d){return b.call(navigator,map(u),d)};
});
P(function(){["Worker","SharedWorker"].forEach(function(n){
 var W=window[n];if(!W)return;
 function X(u,o){return new W(map(u),o)}
 X.prototype=W.prototype;window[n]=X;
})});
P(function(){
 // The pane owns this frame's history, not the shell: a pushState would add
 // an entry to the joint history, and a traversal would spend one and close
 // the pane. Both spellings report instead, and a step is posted to the pane.
 var R=history.replaceState;if(!R)return;
 ["pushState","replaceState"].forEach(function(n){
  if(!history[n])return;
  history[n]=function(s,t,u){
   var a=[s,t];
   if(u!==undefined&&u!==null)a.push(map(u));
   var r=R.apply(history,a);report();return r;
  };
 });
});
P(function(){
 var G=history.go,RL=location.reload;
 function step(d){
  d=Number(d)||0;
  if(!d)return P(function(){RL.call(location)});  // go(0) and go() are reloads
  if(window.parent===window)return G.call(history,d);
  P(function(){parent.postMessage({type:"pockettui-history",delta:d},C.origin||"*")});
 }
 history.go=function(d){step(d)};
 history.back=function(){step(-1)};
 history.forward=function(){step(1)};
});
P(function(){
 function patch(c,n){
  if(!c||!c.prototype)return;
  var d=Object.getOwnPropertyDescriptor(c.prototype,n);
  if(!d||!d.set)return;
  Object.defineProperty(c.prototype,n,{configurable:true,enumerable:d.enumerable,
   get:d.get,set:function(v){d.set.call(this,n==="srcset"?mapset(v):map(v))}});
 }
 [["HTMLAnchorElement","href"],["HTMLLinkElement","href"],["HTMLAreaElement","href"],
  ["HTMLImageElement","src"],["HTMLScriptElement","src"],["HTMLIFrameElement","src"],
  ["HTMLMediaElement","src"],["HTMLSourceElement","src"],["HTMLEmbedElement","src"],
  ["HTMLImageElement","srcset"],["HTMLSourceElement","srcset"],
  ["HTMLFormElement","action"],["HTMLObjectElement","data"],
  ["HTMLVideoElement","poster"]].forEach(function(p){patch(window[p[0]],p[1])});
});
P(function(){
 var A={href:1,src:1,action:1,formaction:1,poster:1,data:1,srcset:1,imagesrcset:1};
 var s=Element.prototype.setAttribute;
 Element.prototype.setAttribute=function(n,v){
  var k=String(n).toLowerCase();
  if(A[k])try{v=(k==="srcset"||k==="imagesrcset")?mapset(v):map(v)}catch(e){}
  return s.call(this,n,v);
 };
});
P(function(){
 // Markup a page writes into its own parser was not in the bytes the rewriter
 // saw and reaches no element setter, so a root-relative src= in it is fetched
 // from this server's root: SAP's portal bootstraps its whole UI5 core out of
 // one document.write, and got this app's shell back four times over.
 // Left alone, as in the rewriter: a relative value, whose base is already the
 // proxied path and which in prose is not a URL at all, and a value this call
 // left half written, whose rest is in the next one.
 var AT=/(\s(?:src|href|action|formaction|poster)\s*=\s*)("[^"]*"|'[^']*'|[^\s>"'][^\s>]*)/gi;
 var ABS=/^(\/|[A-Za-z][\w+.-]*:)/;
 function mk(s){return String(s).replace(AT,function(m,k,v){
  var q=v.charAt(0),x=(q==='"'||q==="'")?v.slice(1,-1):v;
  if(!ABS.test(x))return m;
  x=map(x);
  return (q==='"'||q==="'")?k+q+x+q:k+x;
 })}
 ["write","writeln"].forEach(function(n){
  var w=document[n];if(!w)return;
  document[n]=function(){
   var a=[].map.call(arguments,function(s){try{return mk(s)}catch(e){return s}});
   return w.apply(document,a);
  };
 });
});
P(function(){var o=window.open;if(!o)return;
 // A portal opens its views in named windows; unmapped, each one leaves the
 // proxy for an address the laptop has no route to. In the pane there is no
 // window to hand back: the pane opens a tab instead.
 window.open=function(u,n,f){
  if(C.sandbox){out(u);return null}
  return o.call(window,map(u),n,f);
 };
});
P(function(){document.addEventListener("click",function(e){
 if(e.defaultPrevented||e.button||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;
 var a=e.target&&e.target.closest?e.target.closest("a[href]"):null;
 if(!a)return;
 var t=(a.getAttribute("target")||"").toLowerCase(),n=t&&t!=="_self";
 // A tab is a window in its own right and its browser knows where to put one.
 // Not _top or _parent from inside the pane's frame, though: that frame's
 // sandbox refuses a page the top window in this flavour too, so those two are
 // this frame's to follow, as they are in the pane's own flavour below.
 if(n&&!C.sandbox&&(window.parent===window||(t!=="_top"&&t!=="_parent")))return;
 var h=a.href;
 if(!/^https?:/i.test(h))return;
 e.preventDefault();
 // _parent and _top name the shell, which the sandbox refuses anyway, so here
 // they mean this frame. Any other name is a window of its own — a tab.
 if(n&&t!=="_parent"&&t!=="_top"){out(h);return}
 location.replace(map(h));
},true)});
P(function(){
 // An action written into the parser by innerHTML passed no setter and was
 // not in the bytes the rewriter saw. Left root-relative it submits to this
 // server's root, which outside this server's mount is a 404 from whatever
 // fronts it. An absent action is the page's own address and is left alone.
 function act(f){P(function(){
  if(!f||!f.getAttribute)return;
  var a=f.getAttribute("action");
  if(!a)return;
  var m=map(a);
  if(m!==a)f.setAttribute("action",m);
 })}
 document.addEventListener("submit",function(e){act(e.target)},true);
 ["submit","requestSubmit"].forEach(function(n){
  var s=HTMLFormElement.prototype[n];if(!s)return;
  HTMLFormElement.prototype[n]=function(){act(this);return s.apply(this,arguments)};
 });
});
P(function(){
 // The navigation nothing above can catch: a page writing its own location.
 // That object is unforgeable, so there is no seam to patch, and what it is
 // given root-relative resolves against this server's root rather than the
 // proxied path — outside this server's mount, a bare 404 from whatever
 // fronts it. The navigate event is the seam, and only where the document has
 // an origin of its own: an opaque one fires none, so this is the tab
 // flavour's fix and the pane is left to the handoff. Already-proxied
 // destinations, other origins and traversals are not ours to touch.
 var N=window.navigation;if(!N||!N.addEventListener)return;
 N.addEventListener("navigate",function(e){P(function(){
  if(!e.cancelable||e.defaultPrevented||e.navigationType==="traverse")return;
  var d=e.destination&&e.destination.url;if(!d)return;
  var r;try{r=new URL(d)}catch(x){return}
  if(r.origin!==O||peel(r.pathname))return;
  var m=map(d);if(!m||m===d)return;
  e.preventDefault();
  // formData is present for a POST alone, and location carries no body: the
  // entries go again as a form of this document's own.
  if(e.formData){
   var f=document.createElement("form");
   f.method="post";f.style.display="none";
   f.setAttribute("action",m);
   e.formData.forEach(function(v,k){
    if(typeof v!=="string")return;
    var i=document.createElement("input");
    i.type="hidden";i.name=k;i.value=v;f.appendChild(i);
   });
   document.body.appendChild(f);
   HTMLFormElement.prototype.submit.call(f);
   return;
  }
  location.replace(m);
 })});
});
P(function(){
 // Only where the document has no storage of its own: sandboxed it sits on
 // an opaque origin and every access throws. A tab keeps its real storage.
 if(!SB)return;
 try{localStorage.length;return}catch(e){}
 function mk(){var m={};return{
  get length(){return Object.keys(m).length},
  key:function(i){var k=Object.keys(m);return i<k.length?k[i]:null},
  getItem:function(k){return Object.prototype.hasOwnProperty.call(m,k)?m[k]:null},
  setItem:function(k,v){m[k]=String(v)},
  removeItem:function(k){delete m[k]},
  clear:function(){m={}}
 }}
 ["localStorage","sessionStorage"].forEach(function(n){
  try{Object.defineProperty(window,n,{configurable:true,value:mk()})}catch(e){}
 });
});
P(function(){
 // Same gate, and the sharper edge of it: an opaque origin has no cache
 // storage and no service worker registry, and Chrome answers a *read* of
 // window.caches or navigator.serviceWorker with a SecurityError rather than
 // undefined. A bundle that feature-detects by reading one dies on the read —
 // the YouTube app's did, while its page was still building, and never booted
 // — so both are made absent, which is what a browser without them looks like.
 if(!SB)return;
 [[window,"caches"],[navigator,"serviceWorker"]].forEach(function(p){
  var o=p[0],n=p[1];
  function bad(){try{void o[n];return false}catch(e){return true}}
  if(!bad())return;
  // Deleting is the truer answer where the property is the object's own, so
  // that an `"caches" in window` test reads false too; the getter is for one
  // inherited from a prototype this cannot take it off.
  try{delete o[n]}catch(e){}
  if(!bad())return;
  try{Object.defineProperty(o,n,{configurable:true,get:function(){}})}catch(e){}
 });
});
P(function(){
 // An opaque origin cannot be shared, not even with a frame the page makes
 // itself: an about:blank child of a sandboxed document lands on an opaque
 // origin of its own, so reading any property of its window throws where the
 // page expected its own. Such frames exist in order to be scripted — a hidden
 // one is how the YouTube app reads a pushState off a document nothing has
 // patched yet — and nothing here makes one same-origin, so a frame with no
 // address of its own reads as not loaded yet, which is the state every script
 // that asks for one already guards against. A frame with a src or a srcdoc
 // keeps its window: cross-origin is what a page expects there, and
 // postMessage into it still has to work.
 if(!SB)return;
 var d=Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype,"contentWindow");
 if(!d||!d.get)return;
 var g=d.get;
 try{Object.defineProperty(HTMLIFrameElement.prototype,"contentWindow",{
  configurable:true,enumerable:d.enumerable,get:function(){
   var w=g.call(this);
   if(!w||this.hasAttribute("srcdoc"))return w;
   var s=(this.getAttribute("src")||"").trim();
   if(s&&!/^about:blank/i.test(s))return w;
   try{void w.document;return w}catch(e){return null}
  }})}catch(e){}
});
P(function(){
 // Same gate, same reason: on an opaque origin every document.cookie read
 // throws too, and a script that cannot read one decides cookies are off —
 // Google answers a search with its "having trouble accessing Google Search"
 // page instead of results. C.cookies is what the server's jar already holds
 // for this host, so the first read is not empty either.
 if(!SB)return;
 try{void document.cookie;return}catch(e){}
 var J={},K=[];
 function put(s){var i=s.indexOf("="),n=(i<0?s:s.slice(0,i)).trim();
  if(!n)return;if(K.indexOf(n)<0)K.push(n);J[n]=i<0?"":s.slice(i+1).trim()}
 (C.cookies||"").split(";").forEach(function(s){if(s.trim())put(s)});
 var d={configurable:true,
  get:function(){return K.map(function(n){return n+"="+J[n]}).join("; ")},
  set:function(v){
   var p=String(v).split(";"),n=(p[0].split("=")[0]||"").trim(),gone=false;
   for(var i=1;i<p.length;i++){var a=p[i].trim(),j=a.indexOf("="),
    k=(j<0?a:a.slice(0,j)).toLowerCase(),w=j<0?"":a.slice(j+1).trim();
    // Path, domain, secure and samesite are nothing to a jar that is one page
    // on one host; the real jar is server-side. Only a deletion is honoured.
    if(k==="max-age"&&+w<=0)gone=true;
    else if(k==="expires"&&+new Date(w)<=Date.now())gone=true}
   if(!n)return;
   if(gone){delete J[n];var x=K.indexOf(n);if(x>=0)K.splice(x,1)}else put(p[0])}};
 try{Object.defineProperty(Document.prototype,"cookie",d)}
 catch(e){try{Object.defineProperty(document,"cookie",d)}catch(e2){}}
});
P(function(){["DOMContentLoaded","load","popstate","hashchange"].forEach(function(n){
 addEventListener(n,report)
})});
// How a page that did not work looks from inside it, in the two shapes nothing
// on the wire gives away: a boot that threw its way out, and a document that
// ended up with nothing in it. The pane has one answer to both — a key that
// runs this page in the computer's own Chrome — so it is told once, and only
// from a frame, since a tab of the device's own browser has nobody to tell.
// The clocks start at the load, so a page that is merely slow is not read as an
// empty one; the counting starts at parse, because a boot throws before then.
// A third shape is a page that tried to take the top window: the pane's frame
// has no allow-top-navigation in either flavour, so the attempt throws a
// SecurityError here instead of moving the app (browserFrame, 42-browser.js).
// That one is said at the load rather than when it throws, because a
// frame-breaking script runs while the page is still parsing, and the pane is
// still waiting for this landing's own report then.
P(function(){
 if(window.parent===window)return;
 var errs=0,said=false,busted=false,up=false;
 addEventListener("error",function(e){errs++;
  if(e&&e.error&&e.error.name==="SecurityError"&&/navigat/i.test(e.message||"")){
   busted=true;if(up)tell({type:"pockettui-health",busted:true})}});
 addEventListener("unhandledrejection",function(){errs++});
 function tell(m){if(said)return;said=true;
  P(function(){parent.postMessage(m,C.origin||"*")})}
 function watch(){
  up=true;
  if(busted){tell({type:"pockettui-health",busted:true});return}
  setTimeout(function(){P(function(){
   var b=document.body;
   if(!b||(b.innerText||"").trim().length>=20||document.images.length)return;
   if(document.querySelector("canvas,video,iframe,svg"))return;
   tell({type:"pockettui-health",empty:true});
  })},3000);
  setTimeout(function(){if(errs>=5)tell({type:"pockettui-health",errors:errs})},5000);
 }
 if(document.readyState==="complete")watch();
 else addEventListener("load",watch);
});
if(!C.sandbox){
 // What this page's top and parent would be if the user had opened it in a
 // window of their own. It is drawn inside the pane's frame, so the real two
 // are the shell and reading either throws; a framework that walks up to top
 // for its own API would get a SecurityError where it expects to find itself.
 // Set before the walk so that it is there whatever the walk does — the
 // rewriter has already pointed this page's scripts at it (browse_wrap_js).
 window.__pt={top:window,parent:window};
 P(function(){
  // The pane's frame is sandboxed with allow-same-origin in this flavour, and a
  // sandboxed document may not set document.domain: the assignment throws,
  // where in a window of its own it would relax the domain, or in a browser
  // that keys pages by origin do nothing. Every host this proxy serves is on
  // the one origin already, so there is nothing for relaxing to reach, and in
  // the frame the setter does nothing. A tab of the device's own browser keeps
  // the real one.
  if(window.parent===window)return;
  var d=Object.getOwnPropertyDescriptor(Document.prototype,"domain");
  if(!d||!d.get||!d.configurable)return;
  Object.defineProperty(Document.prototype,"domain",{configurable:true,
   enumerable:d.enumerable,get:d.get,set:function(){}});
 });
 P(function(){
  function ok(w){try{void w.location.href;return true}catch(e){return false}}
  var T=window;
  for(var i=0;i<64&&T.parent!==T&&ok(T.parent);i++)T=T.parent;
  window.__pt={top:T,parent:ok(window.parent)?window.parent:window};
 });
 P(function(){
  // The code a framework fetches as text and runs itself never went past the
  // rewriter, and a library preload is exactly where a portal reads top.
  var W=/\b(?:top|parent)\b/,
      ST=/^(?:\s+|\/\*[\s\S]*?\*\/|\/\/[^\n]*(?:\n|$))*(['"])use strict\1/,
      M=/\b(?:window|self|globalThis)\s*\.\s*(top|parent)\b/g;
  function wrap(c){
   var s=String(c);
   if(!W.test(s)||ST.test(s))return s;
   return "with(window.__pt||{}){"+s.replace(M,"__pt.$1")+"\n}";
  }
  var E=window.eval;
  window.eval=function(c){return typeof c==="string"?(0,E)(wrap(c)):(0,E)(c)};
  var F=window.Function;
  function X(){
   var a=[].slice.call(arguments);
   if(a.length)P(function(){a[a.length-1]=wrap(a[a.length-1])});
   return F.apply(this,a);
  }
  X.prototype=F.prototype;
  window.Function=X;
 });
}
})();
"""


# ---------------------------------------------------------------------------
# In-app browser: error page
# ---------------------------------------------------------------------------
# What the iframe shows when the target says nothing useful. It is a page
# rather than a JSON refusal because the iframe is what renders it, and the
# pane only learns what happened from the postMessage at the bottom of it.

BROWSE_ERROR_TITLES = {
    "refused": "Nothing is answering at {d}",
    "timeout": "{d} did not answer in time",
    "tls": "{d} refused a secure connection",
    "unknown_host": "{d} is not a name this computer knows",
    "loop": "That address is PocketTUI itself",
    "expired": "This browser link has expired",
}

# The paper this server's own browser page is printed on — the failure page,
# which is this computer speaking for itself in the middle of somebody else's
# site, light or dark as the device asks.
BROWSE_PAGE_CSS = """
:root { color-scheme: light dark; --bg: #f4efe6; --fg: #2a2620;
  --dim: #6f675c; --line: #c9bfae; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #1c1a17; --fg: #e8e2d6; --dim: #97907f; --line: #4a443b; }
}
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
  "Helvetica Neue", Arial, sans-serif; }
"""

# Failures a scheme could be the whole of. A target addressed as https that
# never completes a handshake is as often an intranet box that only speaks
# http, and the other way round; the rest — a 502 from the target, a loop, an
# expired token — say nothing about the scheme and get no such link.
BROWSE_ALT_CODES = ("tls", "refused", "timeout", "unknown_host")

BROWSE_ERROR_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
{css}
body {{ min-height: 100vh; display: flex; align-items: center;
  justify-content: center; }}
.card {{ max-width: 30em; padding: 2em 1.5em; text-align: center; }}
h1 {{ font-size: 1.15rem; font-weight: 600; margin: 0 0 .6em; }}
p {{ margin: 0 0 1.4em; color: var(--dim); word-break: break-word; }}
button {{ font: inherit; padding: .5em 1.4em; border-radius: 8px;
  border: 1px solid var(--line); background: transparent; color: inherit;
  cursor: pointer; }}
a.alt {{ display: inline-block; margin-left: 1em; color: inherit; }}
</style></head>
<body><div class="card">
<h1>{title}</h1>
<p>{detail}</p>
<button onclick="location.reload()">Retry</button>{alt}
</div>
<script>
try {{ parent.postMessage({{type: "pockettui-browse-error", code: {code},
  url: location.href}}, {origin}); }} catch (e) {{}}
</script>
</body></html>
"""


def browse_error_page(code: str, detail: str, origin: str | None,
                      alt: str | None = None) -> str:
    """The themed failure page for one browse error, addressed to the shell.

    `alt` is the same target under the other scheme, when there is one worth
    offering (browse_other_scheme). It matters most where there is no pane to
    retry on the user's behalf: a page opened in a window of the device's own
    is out of the pane's reach, and this link is how a wrong guess is undone
    there.
    """
    safe = html_escape(detail or "")
    title = BROWSE_ERROR_TITLES.get(code, "The page could not be loaded")
    link = ""
    # The scheme is read back off the path the helper built rather than passed
    # beside it: the letter sits in a fixed segment of this proxy's own shape,
    # so there is one place it can be, and the label cannot drift from the link.
    m = re.search(r"/b/[^/]+/([hs])/", alt or "") if code in BROWSE_ALT_CODES \
        else None
    if m:
        link = (f'<a class="alt" href="{html_escape(alt)}">'
                f"Try {'http' if m.group(1) == 'h' else 'https'}:// instead</a>")
    # replace rather than format: the detail is a host, a URL or an OS message,
    # and any brace in it would be read as a field of its own.
    return BROWSE_ERROR_PAGE.format(
        css=BROWSE_PAGE_CSS,
        title=title.replace("{d}", safe),
        detail=safe or html_escape(code),
        alt=link,
        code=json.dumps(code),
        # "*" only when there is no token to say where the pane lives: an
        # unknown token is exactly the case the pane has to hear about.
        origin=json.dumps(origin or "*"))


# ---------------------------------------------------------------------------
# In-app browser: handing a page to the computer's own browser
# ---------------------------------------------------------------------------
# The proxy is what a tab uses by default, and there are pages it cannot serve
# however well it rewrites them. A sign-in run by somebody else's identity
# provider is the clearest: it fingerprints the browser, it wants third-party
# cookies and a real origin, and an opaque one fails it in ways the user reads
# as "this app is broken". Google's own interstitial is the other: the shared
# egress address this computer speaks from is rate-limited, so a search answers
# with /sorry or with the "having trouble accessing Google Search" fallback,
# neither of which can be got past from inside the frame.
#
# Both are answered with one page: the pane is told to move this tab to the
# browser running on the computer, at the same address, where all of it works.
# The pane's own switch is what does the moving (pockettui-stream); this side
# only names the page and the reason.

# Hosts whose pages are the computer's browser's to show, and the paths that
# make them so. An empty tuple is the whole host; a name starting with a dot
# matches it and every name under it. One list, because the rule is one
# sentence: these are the sign-ins the proxy has no business standing in for.
BROWSE_HANDOFF_HOSTS: dict = {
    "accounts.google.com": (),
    "login.microsoftonline.com": (),
    "login.live.com": (),
    "github.com": ("/login", "/sessions"),
    "appleid.apple.com": (),
    "auth0.com": (),
    ".auth0.com": (),
    ".okta.com": (),
    "login.yahoo.com": (),
    "id.atlassian.com": (),
    "auth.openai.com": (),
    "login.salesforce.com": (),
}

# What a Google page looks like when the address this computer speaks from has
# been rate-limited: the interstitial itself, and the scriptless fallback it
# serves in its place. Matched on the body because the fallback comes back as a
# plain 200 on the page's own address.
BROWSE_GOOGLE_SORRY = ("/sorry/", "/sorry")
BROWSE_GOOGLE_FALLBACK = ("trouble accessing google search",
                          "/httpservice/retry/enablejs")

BROWSE_HANDOFF_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>This page needs the computer's own browser</title>
<style>
{css}
body {{ min-height: 100vh; display: flex; align-items: center;
  justify-content: center; }}
.card {{ max-width: 30em; padding: 2em 1.5em; text-align: center; }}
h1 {{ font-size: 1.15rem; font-weight: 600; margin: 0 0 .6em; }}
p {{ margin: 0 0 1.4em; color: var(--dim); word-break: break-word; }}
button {{ font: inherit; padding: .5em 1.4em; border-radius: 8px;
  border: 1px solid var(--line); background: transparent; color: inherit;
  cursor: pointer; }}
</style></head>
<body><div class="card">
<h1>This page needs the computer's own browser</h1>
<p>{detail}</p>
<button id="go">Open in the computer's browser</button>
</div>
<script>
var M = {{type: "pockettui-stream", url: {url}, reason: {reason}}};
function ask() {{ try {{ parent.postMessage(M, {origin}); }} catch (e) {{}} }}
ask();
document.getElementById("go").addEventListener("click", ask);
</script>
</body></html>
"""

BROWSE_HANDOFF_DETAIL = {
    "login": "Signing in is done in the browser on the computer, where this "
             "page has an address of its own.",
    "google_sorry": "Google is not answering this computer through the "
                    "lightweight proxy. The browser on the computer asks for "
                    "itself.",
}


def browse_handoff_host(host: str, path: str) -> bool:
    """Whether this address is one the computer's own browser has to open.

    The path is read only where the entry names paths: a whole host is a whole
    host, and github.com is a site with two sign-in paths on it rather than a
    sign-in.
    """
    name = (host or "").strip("[]").lower()
    if not name:
        return False
    head = path.split("?", 1)[0]
    for key, paths in BROWSE_HANDOFF_HOSTS.items():
        if key.startswith("."):
            if not name.endswith(key):
                continue
        elif name != key:
            continue
        if not paths or any(head == p or head.startswith(p + "/")
                            for p in paths):
            return True
    return False


def browse_is_google(host: str) -> bool:
    """Whether this host is one of Google's own, for the /sorry check alone."""
    name = (host or "").strip("[]").lower()
    return (name == "google.com" or name.endswith(".google.com")
            or name.startswith("google.") or ".google." in name)


def browse_google_sorry(host: str, path: str, body: bytes | None = None) -> bool:
    """Whether this is Google refusing the address this computer speaks from.

    Two shapes: the interstitial, which is a path, and the scriptless fallback,
    which is an ordinary 200 on the page's own address and so has to be read
    out of the body.
    """
    if not browse_is_google(host):
        return False
    head = path.split("?", 1)[0].lower()
    if any(head == p.rstrip("/") or head.startswith(p)
           for p in BROWSE_GOOGLE_SORRY):
        return True
    if body is None:
        return False
    text = body[:200_000].decode("utf-8", "replace").lower()
    return any(m in text for m in BROWSE_GOOGLE_FALLBACK)


def browse_is_navigation(conn: "Request") -> bool:
    """Whether this request is the frame asking for a page to show.

    A handoff replaces a document, so it is offered for a navigation and
    nothing else: a subresource or a fetch answered with it would break the
    page it belongs to rather than move the tab. Sec-Fetch says it outright
    where the browser sends it; Accept is the fallback for one that does not.
    """
    mode = conn.headers.get("sec-fetch-mode", "").strip().lower()
    dest = conn.headers.get("sec-fetch-dest", "").strip().lower()
    if mode or dest:
        return mode == "navigate" and dest in ("document", "iframe", "frame")
    return "text/html" in conn.headers.get("accept", "").lower()


def browse_handoff_page(url: str, reason: str, origin: "str | None") -> str:
    """The page that asks the pane to move this tab to the computer's browser."""
    return BROWSE_HANDOFF_PAGE.format(
        css=BROWSE_PAGE_CSS,
        detail=html_escape(BROWSE_HANDOFF_DETAIL.get(reason, "")),
        url=json.dumps(url).replace("<", "\\u003c"),
        reason=json.dumps(reason),
        origin=json.dumps(origin or "*"))


def browse_handoff_response(url: str, reason: str,
                            rec: "BrowseToken") -> Response:
    """That page, served like every other page this proxy prints itself."""
    log(f"browse: {reason} at {url[:120]}, handed to the computer's browser")
    return Response(browse_handoff_page(url, reason, rec.origin),
                    status_code=200,
                    media_type="text/html; charset=utf-8",
                    headers=browse_page_headers(rec.sandbox))


def browse_page_headers(sandbox: bool = True) -> dict:
    """The headers every HTML the proxy emits carries.

    The sandbox CSP is the load-bearing one: it puts the page on an opaque
    origin, so a proxied page that runs scripts cannot reach the pairing token
    this app keeps in localStorage on the backend's real origin.

    Left off for the tab flavour alone, and only because the mint refuses that
    flavour to a shell this server serves itself (browse_tab_allowed), so the
    origin the page lands on holds nothing to read. A page opened as a tab has
    to be the top window and has to be able to script its own frames — which
    is the whole reason the flavour exists — and an opaque origin denies it
    both.
    """
    head = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    if sandbox:
        head["Content-Security-Policy"] = BROWSE_SANDBOX
    return head


# ---------------------------------------------------------------------------
# In-app browser: a PDF, which is a plugin's to draw
# ---------------------------------------------------------------------------
# Chrome shows a PDF with its viewer, the viewer is a plugin, and a sandboxed
# frame runs no plugins: a PDF opened in the pane's own flavour comes up as
# "This page has been blocked by Chrome" and nothing else. The document is fine
# — it is the frame that cannot draw it.
#
# So a PDF the sandboxed frame navigated to is answered with a card that names
# the document, and the pane decides where it is drawn: the unsandboxed flavour,
# whose frame is allowed the viewer, or the browser on the computer. That
# flavour gets the bytes, since it is where the viewer runs — with the type the
# viewer looks for and without the disposition that would make the browser save
# the file instead of showing it.
#
# A navigation and nothing else. A page that embeds a PDF in an <object>, and a
# fetch that wants its bytes, are served exactly as they were: a card in place
# of either would break the page that asked for it.

BROWSE_PDF_TYPES = frozenset({"application/pdf", "application/x-pdf"})
# Types that say "bytes" rather than what the bytes are, which is how plenty of
# servers hand a PDF out. Their name is read for a .pdf, and failing that their
# first bytes are, because %PDF- is the only thing that settles it. Nothing
# wider than this, because reading the first bytes means holding the headers
# back until they arrive, and a type that says what it is is believed.
BROWSE_PDF_VAGUE = frozenset({
    "", "application/octet-stream", "binary/octet-stream",
    "application/force-download", "application/download",
})
BROWSE_PDF_MAGIC = b"%PDF-"
# How many chunks of a body are worth joining to find five bytes. A bound on
# the reads rather than on the length, so a target dribbling a byte at a time
# cannot hold this request open on the strength of a signature never arriving.
BROWSE_PDF_PEEK_CHUNKS = 8

_BROWSE_DISP_STAR = re.compile(r";\s*filename\*\s*=\s*([^;]+)", re.I)
_BROWSE_DISP_NAME = re.compile(r';\s*filename\s*=\s*(?:"([^"]*)"|([^;]+))', re.I)
_BROWSE_DISP_ATTACH = re.compile(r"^\s*attachment", re.I)

BROWSE_PDF_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>This PDF needs a real viewer</title>
<style>
{css}
body {{ min-height: 100vh; display: flex; align-items: center;
  justify-content: center; }}
.card {{ max-width: 30em; padding: 2em 1.5em; text-align: center; }}
h1 {{ font-size: 1.15rem; font-weight: 600; margin: 0 0 .6em; }}
p {{ margin: 0 0 1.4em; color: var(--dim); word-break: break-word; }}
button {{ font: inherit; padding: .5em 1.4em; border-radius: 8px;
  border: 1px solid var(--line); background: transparent; color: inherit;
  cursor: pointer; }}
</style></head>
<body><div class="card">
<h1>This PDF needs a real viewer</h1>
<p>Chrome cannot show PDFs inside the pane's sandbox</p>
<button id="go">Open the PDF</button>
</div>
<script>
var M = {msg};
function ask() {{ try {{ parent.postMessage(M, {origin}); }} catch (e) {{}} }}
ask();
document.getElementById("go").addEventListener("click", ask);
</script>
</body></html>
"""


def browse_disposition_name(value: str) -> str:
    """The file name a Content-Disposition names, bare of any path.

    Both spellings: the plain parameter, and the RFC 5987 one whose value is
    charset'language'percent-encoded. A target that writes a path into either
    gets to name a file and nothing more.
    """
    raw = ""
    m = _BROWSE_DISP_STAR.search(value or "")
    if m:
        raw = m.group(1).strip().strip('"')
        if raw.count("'") >= 2:
            raw = raw.split("'", 2)[2]
        raw = urllib.parse.unquote(raw)
    else:
        m = _BROWSE_DISP_NAME.search(value or "")
        if m:
            raw = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
    return raw.replace("\\", "/").rsplit("/", 1)[-1].strip()


def browse_pdf_name(disposition: str, path: str) -> str:
    """What to call this document: the target's own name for it, else the path's."""
    name = browse_disposition_name(disposition)
    if not name:
        seg = path.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        name = urllib.parse.unquote(seg).strip()
    return name or "document.pdf"


def browse_is_pdf(base: str, disposition: str) -> bool:
    """Whether the response headers alone say this body is a PDF."""
    if base in BROWSE_PDF_TYPES:
        return True
    if base in BROWSE_PDF_VAGUE:
        return browse_disposition_name(disposition).lower().endswith(".pdf")
    return False


def browse_pdf_sniffable(base: str, status: int, encoding: str) -> bool:
    """Whether this body is worth reading the first bytes of for a signature.

    A whole body only, in the clear, and only where the type said nothing: a 206
    starts wherever the range does, and a compressed body starts with the
    compression's own header rather than the document's.
    """
    return (status == 200 and base in BROWSE_PDF_VAGUE
            and encoding.strip().lower() in ("", "identity"))


async def browse_pdf_peek(stream) -> tuple:
    """(the chunks read, whether they begin a PDF), for a body read on.

    The chunks come back so the body can be streamed from where the read
    stopped: httpx allows one iterator over it, so what was taken off has to be
    handed to browse_body rather than fetched again.
    """
    chunks: list = []
    head = b""
    async for chunk in stream:
        chunks.append(chunk)
        head += chunk
        if len(head) >= len(BROWSE_PDF_MAGIC) or \
                len(chunks) >= BROWSE_PDF_PEEK_CHUNKS:
            break
    return chunks, head.startswith(BROWSE_PDF_MAGIC)


def browse_pdf_page(url: str, name: str, origin: "str | None") -> str:
    """The card that names this PDF to the pane."""
    msg = json.dumps({"type": "pockettui-pdf", "url": url, "name": name})
    return BROWSE_PDF_PAGE.format(
        css=BROWSE_PAGE_CSS,
        # The target's own URL, sitting in a <script> on a page of ours: a `<`
        # in its query would otherwise be read as the start of a tag.
        msg=msg.replace("<", "\\u003c"),
        origin=json.dumps(origin or "*"))


def browse_pdf_response(url: str, name: str, rec: "BrowseToken") -> Response:
    """That card, served like every other page this proxy prints itself."""
    log(f"browse: PDF at {url[:120]}, offered to the pane as {name}")
    return Response(browse_pdf_page(url, name, rec.origin),
                    status_code=200,
                    media_type="text/html; charset=utf-8",
                    headers=browse_page_headers(rec.sandbox))


def browse_pdf_inline(pairs: list) -> list:
    """The same headers with the two things Chrome's viewer needs of them.

    The type, because a PDF handed out as a generic stream is a download however
    the tab got there; and the disposition, because `attachment` is the target
    saying "save this", which the viewer obeys. Only the leading token is
    replaced, so a name spelled in the parameters survives as the target wrote
    it.
    """
    out = []
    typed = False
    for name, value in pairs:
        if name == "content-type":
            value = "application/pdf"
            typed = True
        elif name == "content-disposition" and _BROWSE_DISP_ATTACH.match(value):
            value = _BROWSE_DISP_ATTACH.sub("inline", value, count=1)
        out.append((name, value))
    if not typed:
        out.append(("content-type", "application/pdf"))
    return out


# ---------------------------------------------------------------------------
# In-app browser: proxy
# ---------------------------------------------------------------------------
# The network half. The rewriting section above moves a page's URLs under
# /b/<tok>/<h|s>/<host:port>/; this is what answers there — a reverse proxy
# that fetches the target, drops the headers that would stop an iframe
# rendering it, and hands documents to the rewriter on the way out.
#
# The prefix is deliberately not under /api/, so the pairing-token middleware
# lets it through: an iframe cannot send a header, and the pairing token must
# never ride in a URL a proxied page could read off its own location. `tok` is
# the credential instead — minted by /api/browse, which *is* gated, and worth
# nothing anywhere but here.
#
# httpx is optional the way pywebpush is: the import is lazy, the capability
# reads false without it, and the mint answers 503 rather than an install that
# never re-ran pip failing to boot.

# Per-minute allowance for minting. The pane mints once and then only again
# after an expiry, so this is a ceiling on a client stuck in a loop rather than
# a budget anyone should ever feel.
RATE_BROWSE = 30
# Sliding idle window and hard ceiling. Twelve hours is "the pane is still the
# one I opened this morning"; a week is the longest one cookie jar and one
# connection pool should live however heavily they are used.
BROWSE_IDLE = 12 * 3600
BROWSE_MAX_AGE = 7 * 86400
# How much of a rewritable body is worth holding in memory, and for how long.
# Past either limit the body goes out as it came in: an unrewritten page still
# renders (its absolute links leave the pane), where a page held hostage to a
# 40 MiB buffer does not.
BROWSE_REWRITE_CAP = 8 * 1024 * 1024
BROWSE_REWRITE_WAIT = 30

# The port uvicorn is listening on, so the loop guard can recognise a target
# that is this server. None wherever main() did not run — the test suite, an
# import for --selfcheck — which reads as "cannot be us".
LISTEN_PORT: int | None = None

# token -> record. One live token per process (see the mint); the dict shape is
# what the lookup and the sweep want, and it lets an expiring record still be
# found for the one request that retires it.
BROWSE: dict[str, "BrowseToken"] = {}

_BROWSE_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._-]+)*$")
_BROWSE_ORIGIN_RE = re.compile(r"^https?://[^/]+$")
_BROWSE_LINK_URL = re.compile(r"<([^<>]*)>")

# Headers that describe one hop rather than the message, so forwarding them
# would describe the wrong connection. Proxy-* joins them, matched by prefix.
BROWSE_HOP_HEADERS = frozenset({
    "connection", "keep-alive", "transfer-encoding", "upgrade", "te",
    "trailer", "trailers",
})

# What must not reach the frame. The framing three (X-Frame-Options and both
# CSP spellings) are the reason this proxy exists at all; HSTS would pin *this*
# server's origin to https on a target's say-so; Set-Cookie belongs to the jar
# (see BrowseToken); COOP/COEP/CORP, Report-To, NEL and Clear-Site-Data are
# promises scoped to an origin that is no longer the one serving the page; and
# Alt-Svc would send the browser to a port this proxy is not listening on.
# Date and Server describe whoever answered, and uvicorn already puts this
# server's own pair on every response — forwarding the target's too would send
# the frame two of each, which Date is not allowed to have.
BROWSE_DROP_HEADERS = frozenset({
    "x-frame-options", "content-security-policy",
    "content-security-policy-report-only", "strict-transport-security",
    "set-cookie", "alt-svc", "cross-origin-opener-policy",
    "cross-origin-embedder-policy", "cross-origin-resource-policy",
    "report-to", "nel", "clear-site-data", "transfer-encoding", "connection",
    "keep-alive", "date", "server",
})

BROWSE_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

# Which failure gets which status. Anything the target does wrong is a 502,
# except a silence, which is a 504, and the two refusals this proxy makes on
# its own account.
BROWSE_ERROR_STATUS = {
    "expired": 403, "bad_target": 400, "loop": 400, "refused": 502,
    "timeout": 504, "tls": 502, "unknown_host": 502, "upstream": 502,
}

_BROWSE_HTTPX = None


def _httpx_module():
    """httpx, or None where it is not installed.

    The single seam every browse path goes through, so a bare install degrades
    in one place: no httpx, no `browse` capability, no pane offered, and the
    mint says so instead of the import taking the server down at boot.
    """
    global _BROWSE_HTTPX
    if _BROWSE_HTTPX is None:
        try:
            import httpx
            _BROWSE_HTTPX = httpx
        except Exception:  # noqa: BLE001 — a broken wheel reads as "not installed"
            _BROWSE_HTTPX = False
    return _BROWSE_HTTPX or None


def browse_available() -> bool:
    return _httpx_module() is not None


_CHROMIUM = None


def _chromium_module():
    """chromium.py, imported on first use, or None when it will not import.

    Lazy for the same reason httpx is: this server has to boot on an install
    whose files predate the module, and an import at the top would turn a
    missing sibling into a server that does not start at all.
    """
    global _CHROMIUM
    if _CHROMIUM is None:
        try:
            _CHROMIUM = importlib.import_module("chromium")
        except Exception:  # noqa: BLE001 — anything at all reads as "not here"
            _CHROMIUM = False
    return _CHROMIUM or None


def browser_full_available() -> bool:
    """Whether this computer has a browser the pane could stream from.

    One `--version` spawn, cached in the module for 30 s, which is why this is
    allowed in the capability map at all.
    """
    mod = _chromium_module()
    if mod is None:
        return False
    try:
        return mod.find_chromium(mod.load_browser_config()) is not None
    except Exception:  # noqa: BLE001 — a probe that throws is a browser we lack
        return False


@dataclasses.dataclass
class BrowseToken:
    """One pane's standing permission to reach the network through this server.

    The client is the load-bearing field: its cookie jar is where a proxied
    site's session lives. Cookies cannot live in the browser here — the iframe
    is on an opaque origin, and Safari drops third-party cookies besides — so
    Set-Cookie is caught on the way in and Cookie is sent from here.
    """

    token: str
    prefix: str
    origin: str
    created: float
    last_used: float
    client: object   # httpx.AsyncClient; typed loosely so the import stays lazy
    # Which flavour this is: sandboxed, for the pane's frame, or not, for a
    # page opened as a tab in the laptop's own browser. One live record per
    # shell mount of each flavour — (sandbox, prefix, origin) — and every one
    # of them is good on every /b/ route, HTTP and socket alike.
    sandbox: bool = True
    # HTTP Basic sign-ins the browser sent through this record, keyed by the
    # upstream (scheme, host, port) they went to. See browse_auth_attach. Kept
    # out of repr because each value is a password in base64.
    auth: dict = dataclasses.field(default_factory=dict, repr=False)


def browse_client(httpx):
    """The one HTTP client a browse token owns.

    verify=False, with no way to turn it on: what this pane is for is intranet
    and LAN hosts, whose certificates are self-signed when they have one at
    all, so a verified connection is not on offer — and the leg that carries
    the real risk, phone to this server, is tailscale's TLS, which is verified.

    No redirect following, because the pane has to see the 3xx: its Location is
    a URL that must come back mapped or the next hop leaves the iframe. No read
    timeout, because a proxied page may hold a long poll or an SSE stream open
    for as long as it likes; the deadlines that matter are the connect and the
    rewrite buffer's own wait.
    """
    return httpx.AsyncClient(
        verify=False, follow_redirects=False,
        timeout=httpx.Timeout(connect=5, read=None, write=30, pool=5),
        limits=httpx.Limits(max_connections=32),
        cookies=httpx.Cookies())


# The client both flavours hold. One jar on purpose: the pane and the tab are
# two views of one browsing session, so a login done in one is a login the other
# already has. One connection pool with it, which is the size browse_client's
# limit was chosen for.
BROWSE_CLIENT = None

# Where that jar is kept between runs. A browser does not ask its user to log in
# again because it was restarted, and this server had been doing exactly that:
# the jar lived in the process and every `pockettui update` threw away every
# session the pane had. 0600, because the file is somebody's logins.
BROWSE_COOKIES_PATH = Path.home() / ".pockettui" / "browser_cookies.json"
# How long after a Set-Cookie the file is written. A login is a burst of
# redirects each setting one, and every write is the whole jar.
BROWSE_COOKIE_SAVE_AFTER = 2.0
_BROWSE_COOKIE_SAVE = None


def browse_cookie_rows(jar) -> list[dict]:
    """The jar as rows, minus the ones a browser itself would not keep.

    A session cookie — no expiry, or marked discard — is one the browser drops
    when it closes. This file is what outlives a restart, so writing those would
    make this server keep something the device in front of the user does not.
    """
    rows = []
    for c in jar:
        if c.discard or c.expires is None:
            continue
        rows.append({
            "name": c.name, "value": c.value or "", "domain": c.domain,
            "domain_specified": bool(c.domain_specified), "path": c.path,
            "secure": bool(c.secure), "expires": int(c.expires),
        })
    return rows


def browse_cookie_from_row(row: dict):
    """One row back as the jar's own kind of object."""
    domain = row["domain"]
    return http.cookiejar.Cookie(
        version=0, name=row["name"], value=row["value"],
        port=None, port_specified=False,
        domain=domain, domain_specified=bool(row.get("domain_specified")),
        domain_initial_dot=domain.startswith("."),
        path=row["path"], path_specified=True,
        secure=bool(row.get("secure")), expires=int(row["expires"]),
        discard=False, comment=None, comment_url=None, rest={})


def browse_load_cookies(jar) -> int:
    """Whatever the last run was logged in to, back in the jar. Returns how many.

    A missing file is the normal state of an install nobody has browsed on, and
    a corrupt one is not worth refusing to start over: either way the jar starts
    empty and the next save writes a whole one over it. Anything already past
    its expiry is dropped here rather than sent — a cookie this server would not
    have been allowed to keep is not one to offer the target now.
    """
    now = time.time()
    try:
        data = json.loads(BROWSE_COOKIES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, list):
        return 0
    kept = 0
    for row in data:
        if not isinstance(row, dict):
            continue
        try:
            if float(row.get("expires", 0)) <= now:
                continue
            jar.set_cookie(browse_cookie_from_row(row))
        except (KeyError, TypeError, ValueError):
            continue
        kept += 1
    return kept


def browse_save_cookies(jar) -> None:
    """The jar to disk, whole-or-not-at-all like every other file this owns."""
    raw = json.dumps(browse_cookie_rows(jar), indent=1).encode("utf-8")
    with FS_WRITE_LOCK:
        BROWSE_COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(BROWSE_COOKIES_PATH, raw, 0o600)


async def _browse_cookie_saver() -> None:
    await asyncio.sleep(BROWSE_COOKIE_SAVE_AFTER)
    client = BROWSE_CLIENT
    if client is None:
        return
    try:
        # Off the loop: this server may be running off a network mount, and a
        # write there is not something to hold every other request for.
        await asyncio.to_thread(browse_save_cookies, client.cookies.jar)
    except OSError as exc:
        log(f"browse: cookies not saved ({exc})")


def browse_cookies_touched() -> None:
    """A response set a cookie. Write the jar out once, in a moment.

    One task at a time: a save already waiting will pick up whatever the
    responses between now and then add, and a second timer would only write the
    same file twice.
    """
    global _BROWSE_COOKIE_SAVE
    if _BROWSE_COOKIE_SAVE is not None and not _BROWSE_COOKIE_SAVE.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _BROWSE_COOKIE_SAVE = loop.create_task(_browse_cookie_saver())


def browse_shared_client(httpx):
    """The process's one browse client, made on the first mint that needs it."""
    global BROWSE_CLIENT
    if BROWSE_CLIENT is None:
        BROWSE_CLIENT = browse_client(httpx)
        # Read here rather than at import: an install where nobody opens the
        # pane never reads the file and never makes the directory.
        kept = browse_load_cookies(BROWSE_CLIENT.cookies.jar)
        if kept:
            log(f"browse: {kept} cookies restored")
    return BROWSE_CLIENT


def browse_expiry(rec: "BrowseToken") -> float:
    """When a record stops being usable, whichever limit comes first."""
    return min(rec.last_used + BROWSE_IDLE, rec.created + BROWSE_MAX_AGE)


async def browse_drop(rec: "BrowseToken") -> None:
    """Forget a record, and with the last of them the client they shared."""
    global BROWSE_CLIENT
    BROWSE.pop(rec.token, None)
    if BROWSE:
        # The other flavour is still live on the same client: closing it here
        # would take its connections and its half of the session with it.
        return
    BROWSE_CLIENT = None
    try:
        await rec.client.aclose()
    except Exception:  # noqa: BLE001 — a client being thrown away regardless
        pass


async def browse_sweep() -> None:
    now = time.time()
    for rec in list(BROWSE.values()):
        if browse_expiry(rec) <= now:
            await browse_drop(rec)


_BROWSE_SELF_ADDRS: "set[str] | None" = None


def browse_self_addresses() -> set[str]:
    """Every address this machine answers on, as far as it can tell.

    Computed once: interfaces do not come and go often enough to pay for this
    per request, and being wrong about one costs a refusal the user can work
    around rather than a hole. Both lookups are best-effort — a workstation
    whose hostname resolves to nothing is ordinary, and the loopback test in
    the caller carries the case that actually matters.
    """
    global _BROWSE_SELF_ADDRS
    if _BROWSE_SELF_ADDRS is not None:
        return _BROWSE_SELF_ADDRS
    addrs: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addrs.add(info[4][0])
    except (OSError, UnicodeError):
        pass
    # The UDP connect names the default route's interface without sending a
    # packet — the only way to learn the address a phone would reach this box
    # on when the hostname does not say.
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        addrs.add(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    _BROWSE_SELF_ADDRS = addrs
    return addrs


def browse_is_loop(host: str, port: int) -> bool:
    """Whether host:port is this server, which would proxy us into ourselves.

    Every other host the workstation can reach is allowed on purpose — reaching
    intranet and LAN addresses is the whole point of the pane — so this is the
    one target refused, and it is refused because a request that serves itself
    through itself never ends.

    Resolution only happens once the port already matches, which keeps a
    blocking getaddrinfo off the path of every proxied asset. A name that does
    not resolve is not us: the proxy tries it and answers unknown_host.
    """
    if LISTEN_PORT is None or port != LISTEN_PORT:
        return False
    try:
        infos = socket.getaddrinfo(host.strip("[]"), None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    own = browse_self_addresses()
    for info in infos:
        ip = info[4][0]
        if ip in own:
            return True
        try:
            addr = ipaddress.ip_address(ip.split("%", 1)[0])
        except ValueError:
            continue
        if addr.is_loopback or addr.is_unspecified:
            return True
    return False


def browse_target(tok: str, sch: str, hostport: str):
    """What a proxied path names: (record, scheme, host, port), or an error code.

    Shared with the WebSocket route, which makes exactly these three checks
    before it upgrades — hence a bare code for the failure rather than a
    response, since a socket cannot be handed an HTML page.
    """
    rec = BROWSE.get(tok)
    if rec is None or browse_expiry(rec) <= time.time():
        return "expired"
    if sch not in ("h", "s"):
        return "bad_target"
    host, sep, port = hostport.rpartition(":")
    if not sep or not host:
        return "bad_target"
    try:
        num = int(port)
    except ValueError:
        return "bad_target"
    if not 1 <= num <= 65535:
        return "bad_target"
    if browse_is_loop(host, num):
        return "loop"
    return (rec, "https" if sch == "s" else "http", host, num)


def browse_live() -> "BrowseToken | None":
    """The sandboxed token this process is minting now, if it still has one.

    The sandboxed flavour is the only thing a dead address ever heals to, and
    not as a preference. A token in an address says nothing about the flavour
    it was minted for — after a restart nothing can — so healing to the tab
    token would put a page on this server's own origin without the sandbox on
    the strength of an address nobody can vouch for, and healing a tab's
    address to the pane's would serve the one document that has to be top-level
    inside an opaque origin instead. So an address whose token is gone heals to
    the frame or not at all: with no sandboxed token live it gets the expired
    page, which the pane answers by re-minting. A tab address that expired gets
    that page too, and costs nothing, because the pane re-mints the tab token
    before its expiry rather than letting a press find it dead
    (browserEnsureTabToken).
    """
    now = time.time()
    live = [r for r in BROWSE.values() if r.sandbox and browse_expiry(r) > now]
    # The most recently used of them when several shells have minted: each
    # carries its own mount's prefix, and the address being healed arrives with
    # no prefix on it whatever the browser saw (`tailscale serve` strips it), so
    # the shell that asked for something last is the best this can do.
    return max(live, key=lambda r: r.last_used) if live else None


def browse_redirect(rec: "BrowseToken", sch: str, hostport: str, path: str,
                    query: str) -> Response:
    """A 302 to where this request should have gone, under the live token.

    Two shapes end up here and both are the same arithmetic. A path wrapped
    around another proxy path is peeled to the target at the bottom of it: left
    alone, a page reached under a dead token hands its own proxied address back
    to the pane, which wraps it again, and the address gains a layer per load.
    A path under a token that no longer exists is re-pointed at the one that
    does, which is all a backend restart should cost anybody.
    """
    inner = browse_peel(path, rec.prefix)
    if inner is not None:
        sch, hostport, path = inner
    dest = f"{rec.prefix}/b/{rec.token}/{sch}/{hostport}{path}"
    if query:
        dest += "?" + query
    return Response(status_code=302,
                    headers={"location": dest, "cache-control": "no-store"})


def browse_other_scheme(rec: "BrowseToken", sch: str, hostport: str, path: str,
                        query: str) -> str | None:
    """The same target addressed the other way, or None if there is no other.

    Only where the port is the scheme's own default, because that is the case
    where no port was ever meant: `box.example.net` typed with no scheme is
    filled in as https and 443, and an intranet box that only speaks http is
    then a handshake that never completes. A port somebody wrote out names one
    server, and offering it under the other scheme would be a guess about a
    thing that was not being guessed at.
    """
    host, sep, port = hostport.rpartition(":")
    if not sep or not host:
        return None
    if sch == "s" and port == "443":
        other, other_port = "h", "80"
    elif sch == "h" and port == "80":
        other, other_port = "s", "443"
    else:
        return None
    dest = f"{rec.prefix}/b/{rec.token}/{other}/{host}:{other_port}{path}"
    return f"{dest}?{query}" if query else dest


def browse_error_response(code: str, detail: str, origin: "str | None",
                          sandbox: bool = True,
                          alt: "str | None" = None) -> Response:
    """One failure as the page the iframe renders and the pane listens to."""
    return Response(browse_error_page(code, detail, origin, alt),
                    status_code=BROWSE_ERROR_STATUS.get(code, 502),
                    media_type="text/html; charset=utf-8",
                    headers=browse_page_headers(sandbox))


def browse_caused_by(exc: BaseException, kind) -> bool:
    """Whether `kind` appears anywhere in this exception's chain.

    httpx wraps httpcore wraps the socket error, and which layer's class
    reaches us moves between versions, so the cause chain is the only stable
    place to ask what actually went wrong.
    """
    seen: set = set()
    cur: "BaseException | None" = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, kind):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


def browse_failure(exc: Exception, hostport: str) -> tuple[str, str]:
    """(error code, detail) for one upstream failure."""
    httpx = _httpx_module()
    if httpx is not None and isinstance(exc, httpx.TimeoutException):
        return ("timeout", hostport)
    # Ordered by specificity: a name that does not resolve and a handshake that
    # fails both surface as httpx.ConnectError, and only the cause says which.
    if browse_caused_by(exc, socket.gaierror):
        return ("unknown_host", hostport)
    if browse_caused_by(exc, ssl.SSLError):
        return ("tls", hostport)
    if httpx is not None and isinstance(exc, httpx.ConnectError):
        return ("refused", hostport)
    return ("upstream", f"{hostport} — {exc}")


def browse_unmap_referer(value: str, prefix: str, target_origin: str) -> str:
    """A Referer pointing at this proxy, said in the target's own terms."""
    try:
        path = urllib.parse.urlsplit(value).path
    except ValueError:
        return target_origin
    un = browse_unmap_path(path, prefix)
    if un is None:
        return target_origin
    host, sep, port = un[1].rpartition(":")
    auth = browse_authority(un[0], host, port) if sep and host else un[1]
    return f"{'https' if un[0] == 's' else 'http'}://{auth}{un[2]}"


def browse_upstream_path(conn: "Request | WebSocket", rest: str) -> str:
    """The target's path, keeping the percent-encoding the client sent.

    The routed `rest` has been decoded, which would turn a %2F inside a path
    segment into a separator the target reads as a different URL. raw_path is
    the bytes as they arrived, so the mapping is undone there instead and the
    decoded form is only the fallback for a server that does not provide it.
    """
    raw = conn.scope.get("raw_path")
    if raw:
        try:
            spelled = raw.decode("latin-1").split("?", 1)[0]
        except (UnicodeDecodeError, AttributeError):
            spelled = ""
        un = browse_unmap_path(spelled, "")
        if un is not None:
            return un[2]
    return "/" + rest


def browse_wants_rewrite(request: Request, path: str,
                         sandbox: bool = True) -> bool:
    """Whether this fetch is likely for something the rewriter will want to read.

    A guess, and used for nothing but asking the target not to compress it:
    Sec-Fetch-Dest says it outright where the browser sends one, Accept says it
    for the ones that do not, and the path says it for a stylesheet pulled in
    by an @import, whose request carries neither.
    """
    dest = request.headers.get("sec-fetch-dest", "").strip().lower()
    if dest in ("document", "iframe", "frame", "style"):
        return True
    # A script only in the flavour whose scripts are rewritten. In the pane's
    # own, a script is passed through as it came and compressed all the way.
    if dest == "script" and not sandbox:
        return True
    if "text/html" in request.headers.get("accept", "").lower():
        return True
    return path.split("?", 1)[0].lower().endswith(".css")


def browse_wants_js_rewrite(request: Request, rec: "BrowseToken",
                            base: str) -> bool:
    """Whether this response is a script that has to see the page's own `top`.

    Three gates and all of them: the flavour, because the pane's own pages are
    untouched by any of this; what the browser said it was fetching; and what
    the target said it sent back. A library pulled in as JSON or as text by an
    XHR is left alone — nothing is going to run it as a script off the back of
    this request, and rewriting a JSON body would corrupt it.
    """
    if rec.sandbox:
        return False
    if request.headers.get("sec-fetch-dest", "").strip().lower() != "script":
        return False
    return base in BROWSE_JS_TYPES


def browse_has_body(request: Request) -> bool:
    """Whether this request carries one, so an empty POST is not sent chunked."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return False
    if "chunked" in request.headers.get("transfer-encoding", "").lower():
        return True
    try:
        return int(request.headers.get("content-length", "0")) > 0
    except ValueError:
        return False


def browse_upstream_headers(request: Request, authority: str,
                            target_origin: str, prefix: str,
                            identity: bool) -> list:
    """The request headers as the target should see them.

    Host names the target rather than this server, and in the target's own
    spelling: `authority` comes from `browse_authority`, so a default port is
    absent here even though the path segment it was routed on carries it.
    Cookie is dropped because the jar speaks for the session, and a cookie the
    browser attached here would be one the target never set; Origin and
    Referer are rewritten so that a target which checks them — Jupyter's
    XSRF, Django's CSRF — sees its own address instead of a stranger's.

    Content-Length is forwarded rather than left to httpx: given a streamed
    body and no length, httpx sends the request chunked, and plenty of small
    dev servers (Python's own http.server among them) never read a chunked one.
    """
    # Explicit rather than left to httpx, which would take it from the URL:
    # the URL is built from the same authority, so the two agree, and the
    # header being here is what makes the spelling this function's to state.
    out = [("host", authority)]
    saw_encoding = False
    for name, value in request.headers.items():
        n = name.lower()
        if n == "host" or n == "cookie" or n in BROWSE_HOP_HEADERS or \
                n.startswith("proxy-"):
            continue
        if n == "origin":
            value = target_origin
        elif n == "referer":
            value = browse_unmap_referer(value, prefix, target_origin)
        elif n == "accept-encoding":
            saw_encoding = True
            if identity:
                # The rewriter works on text. Asking for it in the clear costs
                # a little bandwidth on one document and saves inflating it
                # here — and saves the pages a br build could not inflate.
                value = "identity"
        out.append((n, value))
    if identity and not saw_encoding:
        out.append(("accept-encoding", "identity"))
    return out


def browse_is_basic(value: "str | None") -> bool:
    """Whether an Authorization value is HTTP Basic, whose scheme is caseless."""
    return bool(value) and value[:6].lower() == "basic "


def browse_auth_attach(request: Request, rec: "BrowseToken", key: tuple,
                       headers: list) -> "str | None":
    """Put a remembered Basic sign-in on a request the frame sent without one.

    The pane's frame is on an opaque origin, so the browser attaches the
    credentials it prompted for only to the navigation and to no-cors loads:
    a font (CORS mode) and every fetch or XHR the page makes arrive here
    with no Authorization and the target answers them 401. So a Basic value
    the browser did send is remembered against this record and the target it
    went to, and handed on for the requests that came without one.

    Returns the Basic value this request carries upstream, or None, for
    browse_auth_settle to judge by the answer. The key is scheme, host and
    port and nothing else: the realm would be the finer key a browser uses,
    but one host asking for two Basic realms is rare enough that the cost of
    the coarse key is one re-prompt, when the target refuses the value and
    browse_auth_settle forgets it. A remembered value never goes to another
    scheme, host or port, and never to a request that brought its own
    Authorization of any kind. Basic only: Digest answers a nonce the target
    hands out per challenge, so a replayed Digest header is worthless and the
    browser's own is forwarded as it always was.

    Only the pane's flavour. A tab page, and the network flavour's frame, share
    the shell's origin, where the browser sends its own credentials. The store
    is held in memory and never written anywhere: it dies with the record and
    with the process, and Clear browsing data empties it (api_browser_reset).
    """
    sent = request.headers.get("authorization")
    if sent is not None:
        return sent if browse_is_basic(sent) else None
    if not rec.sandbox:
        return None
    kept = rec.auth.get(key)
    if kept is not None:
        headers.append(("authorization", kept))
    return kept


def browse_auth_settle(rec: "BrowseToken", key: tuple, used: "str | None",
                       status: int, hostport: str) -> None:
    """Remember a Basic value the target took, forget one it refused.

    A refused value is dropped and the 401 goes back to the browser untouched,
    WWW-Authenticate and all, so the next navigation prompts afresh. Logs name
    the target only, never the value.
    """
    if used is None or not rec.sandbox:
        return
    if status == 401:
        if rec.auth.get(key) == used:
            del rec.auth[key]
            log(f"browse: remembered sign-in for {hostport} refused, forgotten")
        return
    if rec.auth.get(key) != used:
        rec.auth[key] = used
        log(f"browse: sign-in for {hostport} remembered")


def browse_response_headers(resp, ctx: BrowseCtx,
                            drop: frozenset = frozenset()) -> list:
    """The upstream response headers, minus the ones that would fight the frame.

    Location is mapped because a 3xx is how many sites answer the first
    request; Refresh and Link get the same treatment, since both spell their
    URL out in one piece. What is left alone is every header whose URL would
    have to be parsed out of a structure to be found — Content-Location's
    relative form, and Link's parameters other than the target itself.
    """
    out = []
    for name, value in resp.headers.multi_items():
        n = name.lower()
        if n in BROWSE_DROP_HEADERS or n in drop:
            continue
        if n == "location":
            value = browse_map_url(value, ctx)
        elif n == "refresh":
            value = _BROWSE_REFRESH.sub(
                lambda m: f"{m.group(1)}{m.group(2)}"
                          f"{browse_map_url(m.group(3), ctx)}{m.group(2)}", value)
        elif n == "link":
            value = _BROWSE_LINK_URL.sub(
                lambda m: f"<{browse_map_url(m.group(1), ctx)}>", value)
        out.append((n, value))
    return out


def browse_response(status: int, pairs: list, body: bytes = b"",
                    stream=None) -> Response:
    """A response carrying exactly `pairs`, duplicates and all.

    raw_headers rather than the headers argument, because a proxy has no
    business collapsing two Vary or two Link lines from the target into one.
    """
    out = (StreamingResponse(stream, status_code=status) if stream is not None
           else Response(body, status_code=status))
    out.raw_headers = [(k.encode("latin-1", "replace"),
                        str(v).encode("latin-1", "replace")) for k, v in pairs]
    return out


async def browse_body(resp, buffered: list, rest=None):
    """What is left of an upstream body, closing the connection when it ends.

    `rest` is the raw iterator, handed in rather than taken from the response:
    httpx allows exactly one, so a body that was partly read for the rewrite
    buffer has to be finished on the same one it was started on.
    """
    try:
        for chunk in buffered:
            yield chunk
        if rest is not None:
            async for chunk in rest:
                yield chunk
    finally:
        await resp.aclose()


async def browse_read_capped(stream, cap: int) -> tuple:
    """(body, chunks read) for a body up to `cap`; body is None past it.

    The chunks come back either way, so that a body too big to rewrite can be
    streamed on from where the read stopped rather than fetched twice.
    """
    buffered: list = []
    total = 0
    async for chunk in stream:
        buffered.append(chunk)
        total += len(chunk)
        if total > cap:
            return None, buffered
    return b"".join(buffered), buffered


def browse_decompress(body: bytes, encoding: str) -> "bytes | None":
    """A rewritable body in the clear, or None when this build cannot get there.

    Only reached when the target compressed a document that was asked for as
    identity, which happens on servers answering from a cache that holds
    nothing else. brotli is not a dependency, so a br body without it is a body
    that goes out untouched rather than a page that fails to load.
    """
    enc = encoding.strip().lower()
    if not enc or enc == "identity":
        return body
    try:
        if enc in ("gzip", "x-gzip"):
            return zlib.decompress(body, 16 + zlib.MAX_WBITS)
        if enc == "deflate":
            # Two spellings in the wild: zlib-wrapped, as the RFC says, and
            # raw deflate, as several older servers send.
            try:
                return zlib.decompress(body)
            except zlib.error:
                return zlib.decompress(body, -zlib.MAX_WBITS)
        if enc == "br":
            try:
                import brotli
            except ImportError:
                return None
            return brotli.decompress(body)
    except (zlib.error, OSError, ValueError):
        return None
    return None


def browse_forwarded_host(request: Request) -> str:
    """The address the browser used to reach this server, as best it can tell.

    `Host` is what the socket carried, which is this server's own address
    whenever something in front of it rewrote the header. `tailscale serve`
    leaves Host alone, but a reverse proxy in front of either it or this port
    may not, and then the browser's own address survives only in
    X-Forwarded-Host. Its first value is the one the client asked for; anything
    after it is a hop that added itself.
    """
    first = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    return first or request.headers.get("host", "").strip()


def _browse_same_port(a: str, b: str) -> bool:
    """Whether two written ports name the same one.

    Numerically where both are numbers, so `:0443` and `:443` are one port
    rather than two origins; textually otherwise, since a port that is not a
    number is not an origin this comparison can reason about anyway.
    """
    try:
        return int(a) == int(b)
    except ValueError:
        return a == b


def browse_tab_allowed(request: Request) -> bool:
    """Whether this caller may have the unsandboxed flavour.

    A tab-flavour page is served without the sandbox CSP, so it runs on this
    server's own origin. Where the shell is served from somewhere else — the
    site, over the tailnet — that origin holds nothing: no pairing token, no
    settings, nothing a page could read off it. Where this server serves the
    shell as well (the laptop-only LAN install, or a browser pointed straight
    at this port), that same origin is where the pairing token sits in
    localStorage, and an unsandboxed page on it could read the token out. So
    the flavour is refused to a shell on this server's own origin — and only
    that flavour: the pane keeps its sandbox everywhere, on every install.

    The comparison is the host first, and the port only as a way of telling
    two origins on one host apart — and only when both sides spell one out.
    Neither the scheme nor a default port can be filled in here: `tailscale
    serve` fronts this server on 443 and forwards to it in the clear, so the
    scheme this request arrived on is not the one the browser used, and a port
    guessed from it would read https://box.example.net and box.example.net as
    two origins when they are one. A host that matches with a port missing on
    either side is therefore taken as the same origin. It costs a hidden
    button on the odd install that serves the shell from another port of this
    machine; the other way round it would cost the pairing token.

    The side to compare the Origin against is the address the browser used,
    which is X-Forwarded-Host where a proxy rewrote Host into this server's own
    (browse_forwarded_host) — reading Host there would compare the shell's
    origin against an address no browser ever typed, and hand out the flavour
    exactly where the two are in fact one origin.

    A request carrying no Origin is not one a browser made — a browser sends
    one on every POST — and leaves nothing to compare, so it is refused too.
    """
    origin = request.headers.get("origin", "").strip()
    host = browse_forwarded_host(request)
    if not origin or not host:
        return False
    try:
        parts = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return False
    mine, my_port = _browse_split_authority(host)
    theirs, their_port = _browse_split_authority(parts.netloc)
    if not mine or not theirs:
        return False
    if mine.lower() != theirs.lower():
        return True
    return (bool(my_port) and bool(their_port)
            and not _browse_same_port(my_port, their_port))


@app.post("/api/browse")
async def api_browse(request: Request, body: dict = Body(...)) -> Response:
    """Mint the credential the iframe carries, and say where to point it.

    One live token per shell mount — flavour, prefix and origin together —
    handed back on every call rather than replaced: the pane persists the
    proxied URL of the page it was last on, and a fresh token per reload would
    turn every one of those into a 403. A shell on another mount (the same
    laptop reaching this server directly at localhost while the phone comes
    through `tailscale serve` under /pockettui) gets a record of its own rather
    than moving this one: the prefix is baked into the shim's configuration and
    into every URL inside the pages already served under this token, so
    rewriting it here would leave the other shell's pages pointing at a mount
    its browser cannot reach.

    `mode: "tab"` asks for the other flavour, whose pages are served without
    the sandbox CSP. It is for the one button that opens the current page as a
    top-level tab in the laptop's own browser, still fetched through this
    computer: an app written to be the top window — SAP's portal framework
    reads top.EPCM and its views reach it through parent — cannot run in the
    pane at all, because window.top is unforgeable and the sandbox gives every
    proxied document an origin of its own. A top-level tab is the one place
    where top is the page itself and its frames are its own to script.

    The prefix comes from the caller because only the shell knows it. Behind
    `tailscale serve` this server is mounted under /pockettui and never sees
    the segment — but the URLs inside a proxied page are read by the browser,
    which does.
    """
    refusal = throttled("browse", RATE_BROWSE, request)
    if refusal is not None:
        return refusal
    httpx = _httpx_module()
    if httpx is None:
        return fs_error("browse_unavailable", 503)

    raw = str(body.get("url", "")).strip()
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return fs_error("bad_url", 400)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return fs_error("bad_url", 400)
    sch = "s" if parts.scheme.lower() == "https" else "h"
    hostport = _browse_authority(parts.netloc, "443" if sch == "s" else "80")
    if not hostport:
        return fs_error("bad_url", 400)

    prefix = str(body.get("prefix", ""))
    if _BROWSE_PREFIX_RE.match(prefix) is None:
        return fs_error("bad_prefix", 400)
    origin = str(body.get("origin", ""))
    if _BROWSE_ORIGIN_RE.match(origin) is None:
        return fs_error("bad_origin", 400)

    host, _, port = hostport.rpartition(":")
    try:
        if browse_is_loop(host, int(port)):
            return fs_error("loop", 400)
    except ValueError:
        return fs_error("bad_url", 400)

    sandbox = str(body.get("mode", "")).strip().lower() != "tab"
    if not sandbox and not browse_tab_allowed(request):
        return fs_error("same_origin", 403)

    await browse_sweep()
    now = time.time()
    rec = next((r for r in BROWSE.values()
                if r.sandbox is sandbox and r.prefix == prefix
                and r.origin == origin), None)
    if rec is None:
        # A mount this process has not minted for yet. Its own record, on the
        # shared client, so the two shells are still one browsing session.
        rec = BrowseToken(token=secrets.token_urlsafe(24), prefix=prefix,
                          origin=origin, created=now, last_used=now,
                          client=browse_shared_client(httpx), sandbox=sandbox)
        BROWSE[rec.token] = rec
        log(f"browse token minted prefix={prefix or '/'} "
            f"flavour={'pane' if sandbox else 'tab'}")
    else:
        rec.last_used = now

    ctx = BrowseCtx(prefix, rec.token, sch, hostport, sandbox=sandbox)
    return no_store(JSONResponse({
        "token": rec.token,
        "prefix": prefix,
        "expires": int(browse_expiry(rec)),
        # Path-only: the shell joins it to whatever origin it reaches this
        # server on, which is the one thing it knows better than this server.
        "url": browse_map_url(raw, ctx),
    }))


# In-app browser: bookmarks
# ---------------------------------------------------------------------------
# The pane's bookmarks bar is kept on the computer, not in each browser's own
# storage: the phone and the laptop reach the same machine, and a page worth
# keeping is worth keeping from both. One small JSON file beside the rest of
# this app's state, replaced whole on every change — the list is a handful of
# entries and the shell already holds all of them, so a merge protocol would
# buy nothing a last-write-wins does not.

BOOKMARKS_PATH = Path.home() / ".pockettui" / "browser_bookmarks.json"
BOOKMARKS_MAX = 500
BOOKMARK_URL_MAX = 2048
BOOKMARK_TITLE_MAX = 200


def clean_bookmark(row: object) -> dict | None:
    """One entry as this server is willing to keep it, or None if it is not one.

    The same check answers for both directions: a PUT refuses the whole body on
    the first row that fails, and a read drops it — a file edited by hand into
    something half-valid should still give the pane the entries that survive.
    A missing `added` is filled with now, because the only client that omits it
    is one bookmarking a page this second; a present one that is not a whole
    number is a caller getting the shape wrong.
    """
    if not isinstance(row, dict):
        return None
    url = row.get("url")
    if not isinstance(url, str) or not url or len(url) > BOOKMARK_URL_MAX:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    title = row.get("title", "")
    if not isinstance(title, str):
        return None
    added = row.get("added", None)
    if added is None:
        added = int(time.time())
    # bool is an int in Python, and True is not a timestamp.
    if isinstance(added, bool) or not isinstance(added, int):
        return None
    return {"url": url, "title": title[:BOOKMARK_TITLE_MAX], "added": added}


def read_bookmarks() -> list[dict]:
    """What is on disk, or nothing at all.

    A missing file is the normal state of an install nobody has bookmarked
    anything on, and a corrupt one is not worth a 500 the pane can do nothing
    with: either way the bar starts empty and the next save writes a whole,
    valid list over whatever is there.
    """
    try:
        data = json.loads(BOOKMARKS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    rows = [clean_bookmark(row) for row in data[:BOOKMARKS_MAX]]
    return [row for row in rows if row is not None]


@app.get("/api/browse/bookmarks")
def api_browse_bookmarks() -> Response:
    """The bar's contents. Gated like every other /api/ route."""
    return no_store(JSONResponse({"bookmarks": read_bookmarks()}))


@app.put("/api/browse/bookmarks")
def api_browse_bookmarks_put(body: dict = Body(...)) -> Response:
    """Replace the list, and echo back what was stored.

    A plain `def`, so the write happens on the threadpool rather than on the
    event loop, and under FS_WRITE_LOCK with atomic_write like every other file
    this server owns: two devices saving at once must not leave half a list.
    """
    rows = body.get("bookmarks")
    if not isinstance(rows, list) or len(rows) > BOOKMARKS_MAX:
        return fs_error("bad_bookmarks", 400)
    clean = []
    for row in rows:
        one = clean_bookmark(row)
        if one is None:
            return fs_error("bad_bookmarks", 400)
        clean.append(one)
    raw = json.dumps(clean, indent=1).encode("utf-8")
    try:
        with FS_WRITE_LOCK:
            BOOKMARKS_PATH.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(BOOKMARKS_PATH, raw, None)
    except OSError:
        return fs_error("not_writable", 500)
    return no_store(JSONResponse({"bookmarks": clean}))


@app.get("/api/browser/status")
def api_browser_status() -> Response:
    """What full-browser mode is doing: the browser, and every open tab.

    Gated on the pairing token by the middleware, like every other /api/ route.
    Answers on a machine with no browser and on an install with no chromium.py
    — the page uses it to explain why the mode is not there, so a refusal would
    be the one answer it cannot use.
    """
    mod = _chromium_module()
    if mod is None:
        return no_store(JSONResponse({
            "running": False, "pid": None, "version": "", "tabs": [],
            "launch_error": "this install has no browser support",
            "memMb": None, "memApprox": False, "procs": 0, "softMb": None,
            "capMb": None, "discards": 0, "restarts": 0, "found": None}))
    fb = mod.FullBrowser.get()
    try:
        found = mod.find_chromium(fb.config)
    except Exception:  # noqa: BLE001 — a probe that throws is a browser we lack
        found = None
    body = dict(fb.snapshot())
    body["found"] = ({"path": found.path, "version": found.version}
                     if found is not None else None)
    body["capMb"] = fb.config.get("memory_mb")
    return no_store(JSONResponse(body))


@app.post("/api/browser/reset")
async def api_browser_reset() -> Response:
    """Throw the browsing session away: stop the browser, delete the profile.

    Every cookie, login and byte of site data the mode ever collected is in
    that one directory, so this is the whole of "sign me out of everything".
    Refused while a tab is open rather than closing them: the tabs are somebody
    else's screen, and a reset that pulled the page out from under them would
    be indistinguishable from a crash.

    The downloads directory is not touched. Those are the user's files.

    The proxy's remembered Basic sign-ins (BrowseToken.auth) are forgotten
    first, on every call, whatever the browser half answers: they are logins
    too, forgetting one costs a single prompt, and the Settings button asks
    again after a 409 anyway. The proxy's cookie jar is not touched here.
    """
    for rec in BROWSE.values():
        rec.auth.clear()
    mod = _chromium_module()
    if mod is None:
        return no_store(JSONResponse(
            {"error": "this install has no browser support"}, status_code=501))
    fb = mod.FullBrowser.get()
    if fb.has_tabs():
        return no_store(JSONResponse({"error": "browser tabs are open"},
                                     status_code=409))
    try:
        await fb.reset()
    except Exception as e:  # noqa: BLE001 — a profile that will not go is news
        log(f"browser reset failed: {e!r}")
        return no_store(JSONResponse({"error": str(e) or "reset failed"},
                                     status_code=500))
    return no_store(JSONResponse({"ok": True}))


# Where a file the phone picked waits for the page's file input to take it.
# Under the uploads tree the composer's "+" already uses, in a subdirectory of
# its own: these are swept by age at the next browser launch (chromium.py's
# sweep_uploads) and the composer's are kept by count, and neither rule should
# be reaching the other's files.
BROWSER_UPLOAD_DIR = Path.home() / ".pockettui" / "uploads" / "browser"


def browser_upload_name(name: str) -> str:
    """`name` as one path component, and otherwise unchanged.

    Unlike upload_name, which rewrites a name into something safe to type at a
    prompt, this one is kept as the user sees it: the page's file input shows
    it, and a form that checks the extension has to see the real one. A
    directory of its own is what makes it unique, so nothing else has to.
    """
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ch >= " " and ch != "\x7f").strip()
    if base in ("", ".", ".."):
        return "file"
    return base[:128]


def store_browser_upload(raw: bytes, name: str) -> Response:
    """Stage one file for a page's file input, off the event loop."""
    if not raw:
        return JSONResponse({"error": "empty"}, status_code=400)
    if len(raw) > MAX_UPLOAD_BYTES:
        return JSONResponse({"error": "too_large"}, status_code=413)
    safe = browser_upload_name(name)
    folder = BROWSER_UPLOAD_DIR / secrets.token_hex(16)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(BROWSER_UPLOAD_DIR, 0o700)
        atomic_write(folder / safe, raw, None)
    except OSError:
        return JSONResponse({"error": "not_writable"}, status_code=500)
    log(f"browser upload bytes={len(raw)} name={safe!r}")
    return no_store(JSONResponse({"path": str(folder / safe), "name": safe,
                                  "bytes": len(raw)}))


@app.post("/api/browser/upload")
async def api_browser_upload(request: Request) -> Response:
    """Put a file from the phone where a page's file input can be given it.

    The body is the file itself rather than a multipart form, the shape
    /api/upload and /api/fs/upload already take, and the answer is the path on
    *this* computer that the pane sends back in a `files` op. Its own directory
    rather than the composer's, because the page sees the filename and these
    are swept by age (see BROWSER_UPLOAD_DIR).
    """
    refusal = throttled("file", RATE_FILE, request)
    if refusal is not None:
        return refusal
    raw = await request.body()
    name = str(request.query_params.get("name", ""))
    return await run_in_threadpool(store_browser_upload, raw, name)


@app.api_route("/b/{tok}/{sch}/{hostport}/{rest:path}", methods=BROWSE_METHODS)
async def api_browse_proxy(request: Request, tok: str, sch: str, hostport: str,
                           rest: str = "") -> Response:
    """Fetch one URL on the pane's behalf, and answer with something it renders.

    Un-gated, for the reason at the top of the section. Every refusal is an
    HTML page rather than a JSON error, because an iframe is what displays it
    and the pane only learns what happened from the postMessage it carries.
    """
    httpx = _httpx_module()
    if httpx is None:
        return browse_error_response("upstream", "httpx is not installed", None)

    target = browse_target(tok, sch, hostport)
    if isinstance(target, str):
        rec = BROWSE.get(tok)
        if target == "expired" and rec is not None:
            await browse_drop(rec)
        live = browse_live() if target == "expired" else None
        if live is not None and sch in ("h", "s") and ":" in hostport:
            # A restart mints a new token and every address the pane is still
            # holding carries the old one. Answering those with the live token
            # is what keeps a restart from costing the pane a re-mint and a
            # retry — a retry aimed, as it turned out, at a proxied address.
            log(f"browse: stale token, {hostport} re-pointed at the live one")
            return browse_redirect(live, sch, hostport,
                                   browse_upstream_path(request, rest),
                                   request.url.query)
        return browse_error_response(
            target, hostport if target in ("loop", "bad_target") else "",
            rec.origin if rec is not None else None,
            rec.sandbox if rec is not None else True)

    rec, scheme, host, port = target
    rec.last_used = time.time()
    ctx = BrowseCtx(rec.prefix, rec.token, sch, hostport, rec.origin, rec.sandbox)
    # The path segment keeps its port; everything the target sees drops a
    # default one, the way the browser addressing it directly would.
    authority = browse_authority(sch, host, port)
    target_origin = f"{scheme}://{authority}"

    path = browse_upstream_path(request, rest)
    nested = browse_peel(path, rec.prefix)
    if nested is not None:
        # This proxy reached through itself. `tailscale serve` fronts it on
        # 443, so the loop guard — which knows only LISTEN_PORT — does not see
        # its own public name coming; the path is what gives it away. Answer
        # with the target at the bottom instead of fetching ourselves.
        log(f"browse: nested proxy path, unwrapped to {nested[1]}")
        return browse_redirect(rec, sch, hostport, path, request.url.query)
    url = target_origin + path
    if request.url.query:
        url += "?" + request.url.query
    # Two pages this proxy has no way to serve, and one answer for both: the
    # pane is asked to move this tab to the browser on the computer, which has
    # an origin, a cookie jar and an address of its own. Only for the pane's
    # own flavour, and only for a navigation — see browse_is_navigation.
    is_nav = browse_is_navigation(request)
    navigation = rec.sandbox and is_nav
    if navigation:
        reason = ("login" if browse_handoff_host(host, path)
                  else "google_sorry" if browse_google_sorry(host, path)
                  else "")
        if reason:
            return browse_handoff_response(url, reason, rec)
    # Held for the failure pages below: where the address came out of a guessed
    # scheme, the other one is the whole of the fix, and in a tab there is no
    # pane to make that retry on the user's behalf.
    alt = browse_other_scheme(rec, sch, hostport, path, request.url.query)

    identity = browse_wants_rewrite(request, path, rec.sandbox)
    headers = browse_upstream_headers(request, authority, target_origin,
                                      rec.prefix, identity)
    auth_key = (scheme, host.lower(), port)
    auth_used = browse_auth_attach(request, rec, auth_key, headers)
    content = request.stream() if browse_has_body(request) else None
    try:
        req = rec.client.build_request(request.method, url, headers=headers,
                                       content=content)
        resp = await rec.client.send(req, stream=True)
    except Exception as exc:  # noqa: BLE001 — every failure here is a page
        code, detail = browse_failure(exc, hostport)
        return browse_error_response(code, detail, rec.origin, rec.sandbox, alt)
    browse_auth_settle(rec, auth_key, auth_used, resp.status_code, hostport)

    # A login is a burst of redirects each setting one, and the jar is what
    # survives a restart of this server (browse_save_cookies).
    if resp.headers.get("set-cookie"):
        browse_cookies_touched()

    ctype = resp.headers.get("content-type", "")
    base = ctype.split(";", 1)[0].strip().lower()
    js = browse_wants_js_rewrite(request, rec, base)
    rewritable = js or base in ("text/html", "application/xhtml+xml", "text/css")
    if request.method == "HEAD" or not rewritable:
        # Everything that is not a document goes through unbuffered: a 9 MiB
        # download must not become 9 MiB of this process, and the upstream
        # cache headers ride along because asset caching is what makes the
        # tailnet leg bearable.
        pairs = browse_response_headers(resp, ctx)
        if request.method == "HEAD":
            await resp.aclose()
            return browse_response(resp.status_code, pairs)
        # A PDF the frame navigated to is a plugin's to draw, and the sandbox
        # runs none: that flavour is answered with the card and this one with
        # the bytes the viewer wants — see the PDF section above.
        raw = resp.aiter_raw()
        peek: list = []
        disposition = resp.headers.get("content-disposition", "")
        pdf = is_nav and browse_is_pdf(base, disposition)
        if is_nav and not pdf and browse_pdf_sniffable(
                base, resp.status_code,
                resp.headers.get("content-encoding", "")):
            peek, pdf = await browse_pdf_peek(raw)
        if pdf and rec.sandbox:
            await resp.aclose()
            return browse_pdf_response(url, browse_pdf_name(disposition, path),
                                       rec)
        if pdf:
            pairs = browse_pdf_inline(pairs)
        return browse_response(resp.status_code, pairs,
                               stream=browse_body(resp, peek, raw))

    raw = resp.aiter_raw()
    try:
        body, buffered = await asyncio.wait_for(
            browse_read_capped(raw, BROWSE_REWRITE_CAP), BROWSE_REWRITE_WAIT)
    except asyncio.TimeoutError:
        await resp.aclose()
        return browse_error_response("timeout", hostport, rec.origin,
                                     rec.sandbox, alt)
    except Exception as exc:  # noqa: BLE001 — a body that stopped mid-flight
        await resp.aclose()
        code, detail = browse_failure(exc, hostport)
        return browse_error_response(code, detail, rec.origin, rec.sandbox, alt)

    over_cap = body is None
    if not over_cap:
        body = browse_decompress(body, resp.headers.get("content-encoding", ""))
    if body is None:
        # Too big to hold, or compressed in a way this build cannot undo.
        pairs = browse_response_headers(resp, ctx)
        return browse_response(resp.status_code, pairs,
                               stream=browse_body(resp, buffered,
                                                  raw if over_cap else None))

    # The other half of the Google check: the scriptless fallback is a 200 on
    # the address that was asked for, so only the body says what it is.
    if (navigation and base in ("text/html", "application/xhtml+xml")
            and browse_google_sorry(host, path, body)):
        await resp.aclose()
        return browse_handoff_response(url, "google_sorry", rec)

    # What this document was answered with, for the shim to report with its
    # landing. A navigation only — a subresource is not the page the user is
    # looking at — and one scan of the head of the body, made here where the
    # body is already buffered for the rewriter.
    if navigation and base in ("text/html", "application/xhtml+xml"):
        ctx = dataclasses.replace(ctx, status=resp.status_code,
                                  wall=browse_wall(resp.status_code, body))

    if base == "text/css" or js:
        m = _BROWSE_CHARSET.search(ctype)
        try:
            text = body.decode(m.group(1) if m else "utf-8", errors="replace")
        except LookupError:
            text = body.decode("utf-8", errors="replace")

        def rewrite() -> tuple[bytes, str]:
            # Re-encoded utf-8 like the HTML path, so the declared charset has
            # to follow it or a stylesheet written in latin-1 comes out
            # mojibake.
            return ((browse_wrap_js(text) if js
                     else browse_rewrite_css(text, ctx)).encode("utf-8"),
                    f"{base}; charset=utf-8")

        # A script gets no page headers: it is not a document, and the sandbox
        # header belongs to the document that loads it.
        extra: dict = {}
    else:
        def rewrite() -> tuple[bytes, str]:
            return browse_rewrite_html(body, ctx, ctype)

        extra = browse_page_headers(rec.sandbox)
    # Off the loop thread and on a clock: the rewriters are pure functions over
    # this body, but a pathological one is the whole server's problem where it
    # runs here, and a body handed on as it came still renders.
    try:
        out, new_ctype = await asyncio.wait_for(asyncio.to_thread(rewrite),
                                                BROWSE_REWRITE_WAIT)
    except asyncio.TimeoutError:
        log(f"browse: rewrite of {base or 'body'} from {hostport} timed out, "
            "passed through unrewritten")
        out, new_ctype = body, ctype or base
    pairs = browse_response_headers(resp, ctx, drop=frozenset(
        {"content-length", "content-encoding", "content-type"}
        | {k.lower() for k in extra}))
    pairs.append(("content-type", new_ctype))
    pairs.append(("content-length", str(len(out))))
    pairs.extend((k.lower(), v) for k, v in extra.items())
    await resp.aclose()
    return browse_response(resp.status_code, pairs, out)


@app.api_route("/b/{tok}/{sch}/{hostport}", methods=BROWSE_METHODS)
async def api_browse_proxy_root(request: Request, tok: str, sch: str,
                                hostport: str) -> Response:
    """The same target with no path at all, which is what a bare origin maps to."""
    return await api_browse_proxy(request, tok, sch, hostport, "")


# Where a tab may be sent: this proxy's own path shape, minus the `/b/<token>`
# head the route already carries. Nothing else is accepted, so the only thing
# this route can do is start a tab on a page the pane could have shown it.
_BROWSE_ENTER_TO = re.compile(r"^/[hs]/(?P<hostport>[^/?#]+)(/[^?#]*)?"
                              r"(\?[^#]*)?(#.*)?$")


@app.get("/b/{tok}/enter")
async def api_browse_enter(request: Request, tok: str) -> Response:
    """Start a tab by wiping this origin's storage on the way in.

    A tab-flavour page runs without the sandbox CSP, so it runs on this
    server's real origin. The mint already refuses that flavour to a shell this
    server serves itself (browse_tab_allowed), but a laptop that once opened
    the shell straight from this address left the pairing token in this
    origin's localStorage, and it is still there after that browser moved to
    the hosted shell. So a tab never starts on a proxied page: it starts here,
    and this answers with `Clear-Site-Data: "storage"` and the 302 onward. The
    browser applies the header before it follows the redirect, so whatever the
    shell left on this origin is gone before the first unsandboxed document
    runs.

    What it costs, plainly: a browser that also uses the shell served from this
    computer has to pair that shell again after opening a tab, because the
    pairing lives in the storage this wipes. And Safari ignores Clear-Site-Data
    altogether — this is a Chromium and Firefox mitigation, and on Safari the
    storage is left exactly as it was. Those two honour it only on an origin
    they count as trustworthy, which this server is over `tailscale serve`
    (https) and on a loopback address, but not on a plain-http LAN address —
    where the shell is same-origin anyway and the mint's refusal is what
    stands.

    Both refusals are the proxy's own pages, served sandboxed whatever the
    token was for: nothing of the target is in them, and this hop is the one
    place a tab's document can still be given an origin of its own.
    """
    rec = BROWSE.get(tok)
    if rec is None or rec.sandbox or browse_expiry(rec) <= time.time():
        # The pane's own token included. The pane has no use for this route,
        # and a page reached through it is one the tab flavour was asked for.
        return browse_error_response("expired", "",
                                     rec.origin if rec is not None else None)
    to = request.query_params.get("to", "")
    m = _BROWSE_ENTER_TO.match(to)
    # Printable ASCII only, so what goes into the Location header is a URL and
    # not a header the caller wrote half of.
    if not m or any(c <= " " or c > "~" for c in to):
        return browse_error_response("bad_target", "", rec.origin)
    host, sep, port = m.group("hostport").rpartition(":")
    if not sep or not host or not port.isdigit() or not 1 <= int(port) <= 65535:
        return browse_error_response("bad_target", m.group("hostport"), rec.origin)
    return Response(status_code=302, headers={
        "location": f"{rec.prefix}/b/{rec.token}{to}",
        "clear-site-data": '"storage"',
        "cache-control": "no-store",
    })


# ---------------------------------------------------------------------------
# In-app browser: the WebSocket half
# ---------------------------------------------------------------------------
# The same /b/ path, upgraded. A Vite dev server's HMR channel and a Jupyter
# kernel are both WebSockets, so the shim rewrites `new WebSocket("ws://...")`
# onto this route and the pane keeps them working. Nothing here reads a frame:
# what the HTTP side rewrites are URLs a browser will fetch, and a socket's
# payload belongs to the application on either end of it.

# Which refusal gets which close code, alongside BROWSE_ERROR_STATUS above.
# 4401 is the code the shell's own attach socket already uses for "your
# credential is no good", so the pane can read the two the same way.
BROWSE_WS_CLOSE = {"expired": 4401, "bad_target": 4400, "loop": 4400}

_BROWSE_WS_CONNECT = None


def _ws_connect():
    """websockets' asyncio client, or None where this install predates it.

    uvicorn[standard] brings websockets in, but `websockets.asyncio` only
    landed in 13 and an install that has not re-run pip since may hold an
    older one. Lazy for the same reason httpx is: a missing piece costs the
    browser pane its sockets, not the server its boot.
    """
    global _BROWSE_WS_CONNECT
    if _BROWSE_WS_CONNECT is None:
        try:
            from websockets.asyncio.client import connect
            _BROWSE_WS_CONNECT = connect
        except Exception:  # noqa: BLE001 — a broken wheel reads as "not there"
            _BROWSE_WS_CONNECT = False
    return _BROWSE_WS_CONNECT or None


async def browse_ws_reject(ws: WebSocket, code: int, reason: str) -> None:
    """Refuse an upgrade in a way the pane can read off the close event.

    Accepted first and closed immediately, rather than closed outright: a
    close before the accept goes out as a failed handshake — uvicorn answers
    403 — and a browser is told nothing about a handshake but that it failed.
    Accepting first costs one round trip and buys the close code, which is the
    pane's whole account of what went wrong.
    """
    await ws.accept()
    await ws.close(code=code, reason=reason)


def browse_ws_cookie(rec: "BrowseToken", url: str) -> str:
    """The jar's Cookie line for one target URL, or "" when it has none.

    Asked of httpx rather than read off the jar, so that domain, path, secure
    and expiry matching are exactly what a proxied fetch of the same URL would
    get. The browser cannot hold these cookies — see BrowseToken — so a socket
    that carries a session has to be handed one from here.
    """
    httpx = _httpx_module()
    probe = httpx.Request("GET", url)
    rec.client.cookies.set_cookie_header(probe)
    return probe.headers.get("cookie", "")


def browse_ws_tls():
    """A context that accepts whatever certificate the target has.

    browse_client's verify=False in the other spelling, and for its reason:
    the intranet and LAN hosts this pane exists to reach are self-signed when
    they have a certificate at all.
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def browse_ws_pump_up(ws: WebSocket, upstream) -> None:
    """Client frames, on to the target, until the client hangs up."""
    while True:
        msg = await ws.receive()
        if msg["type"] == "websocket.disconnect":
            return
        if msg.get("text") is not None:
            await upstream.send(msg["text"])
        elif msg.get("bytes") is not None:
            await upstream.send(msg["bytes"])


async def browse_ws_pump_down(ws: WebSocket, upstream) -> None:
    """Target frames, on to the client, until the target hangs up."""
    async for msg in upstream:
        if isinstance(msg, str):
            await ws.send_text(msg)
        else:
            await ws.send_bytes(msg)


@app.websocket("/b/{tok}/{sch}/{hostport}/{rest:path}")
async def api_browse_ws(ws: WebSocket, tok: str, sch: str, hostport: str,
                        rest: str = "") -> None:
    """Carry one WebSocket through to the target, frames untouched.

    Un-gated for the reason at the top of the section, and holding the same
    three checks the HTTP route makes — which is why browse_target answers
    with a bare code: a socket cannot be handed an HTML error page.
    """
    connect = _ws_connect()
    if connect is None or _httpx_module() is None:
        await browse_ws_reject(ws, 4502, "browsing is unavailable")
        return

    target = browse_target(tok, sch, hostport)
    if isinstance(target, str):
        rec = BROWSE.get(tok)
        if target == "expired" and rec is not None:
            await browse_drop(rec)
        await browse_ws_reject(ws, BROWSE_WS_CLOSE.get(target, 4400), target)
        return

    rec, scheme, host, port = target
    rec.last_used = time.time()

    secure = scheme == "https"
    authority = browse_authority(sch, host, port)
    origin = f"{scheme}://{authority}"
    path = browse_upstream_path(ws, rest)
    if browse_peel(path, rec.prefix) is not None:
        # The proxy's own address as a socket target, the HTTP route's nesting
        # in the one shape that cannot be redirected out of. Refused rather
        # than peeled: the page that built it is already on the wrong address,
        # and it will get the right one from the document's own redirect.
        log(f"browse: nested proxy path refused on a socket to {hostport}")
        await browse_ws_reject(ws, 4400, "nested")
        return
    # The URI too: the handshake's Host line comes from it.
    uri = f"{'wss' if secure else 'ws'}://{authority}{path}"
    query = ws.scope.get("query_string", b"").decode("latin-1")
    if query:
        uri += "?" + query

    # Origin because a target that checks it — Jupyter, most dev servers with
    # a CSRF story — must see its own address rather than this proxy's.
    headers = {"Origin": origin}
    cookie = browse_ws_cookie(rec, origin + path)
    if cookie:
        headers["Cookie"] = cookie

    extra = {"ssl": browse_ws_tls()} if secure else {}
    try:
        upstream = await connect(
            uri, subprotocols=ws.scope.get("subprotocols") or None,
            additional_headers=headers,
            # websockets' own knob rather than an additional_headers entry,
            # which would put a second User-Agent on the handshake.
            user_agent_header=ws.headers.get("user-agent") or None,
            max_size=None, open_timeout=10,
            # No keepalive of this proxy's own: the two ends ping each other
            # if they want to, and a ping timeout here would drop a socket
            # both of them still consider live.
            ping_interval=None, **extra)
    except Exception as exc:  # noqa: BLE001 — every failure here is one close
        await browse_ws_reject(ws, 4502, f"{hostport}: {exc}"[:120])
        return

    await ws.accept(subprotocol=upstream.subprotocol)
    up = asyncio.create_task(browse_ws_pump_up(ws, upstream))
    down = asyncio.create_task(browse_ws_pump_down(ws, upstream))
    done, pending = await asyncio.wait({up, down},
                                       return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    # Both sides, so a pump that ended on a send into a closed socket does not
    # leave its exception unretrieved.
    await asyncio.gather(up, down, return_exceptions=True)

    code = 1000
    if down in done:
        # The target hung up first, so its reason is the one worth passing on.
        # 1005 and 1006 are never sent on the wire: they are what the local
        # end records for "no code" and "connection lost".
        upcode = upstream.close_code
        if upcode and upcode not in (1005, 1006):
            code = upcode
    try:
        await upstream.close()
    except Exception:  # noqa: BLE001 — a socket being let go regardless
        pass
    try:
        await ws.close(code=code)
    except Exception:  # noqa: BLE001 — the client may have closed it already
        pass


@app.websocket("/b/{tok}/{sch}/{hostport}")
async def api_browse_ws_root(ws: WebSocket, tok: str, sch: str,
                             hostport: str) -> None:
    """The bare-origin form, as on the HTTP side."""
    await api_browse_ws(ws, tok, sch, hostport, "")


# ---------------------------------------------------------------------------
# Pasted images
# ---------------------------------------------------------------------------
# An image on the clipboard reaches Claude Code as a path on the prompt line,
# which means the bytes have to land somewhere first. They land here, and the
# route answers with the absolute path the client types.

# A clipboard image is a screenshot, not a photo library; past this the paste
# was a mistake worth answering quickly.
MAX_IMAGE_BYTES = 15 * 1024 * 1024
# Under $HOME rather than beside this file: images churn on every paste, and
# staged inside the repo they would dirty `git status` continuously. A $HOME
# holding a space would break the space-free path the client pastes without
# bracketing — out of scope.
IMAGE_DIR = Path.home() / ".pockettui" / "images"
IMAGE_KEEP = 30


def sniff_image(raw: bytes) -> str:
    """The extension `raw` earns from its magic bytes, or "" for anything else.

    The client's Content-Type is never consulted — the same stance decode_audio
    takes with audio, where the header is a hint and the bytes are the fact.
    All four extensions are in MEDIA_TYPES above, so a staged image is already
    servable back through GET /api/file for tap-to-view.
    """
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if raw[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    return ""


def prune_staged(d: Path, pattern: str, keep: int) -> None:
    """Keep the newest `keep` files matching `pattern` in `d`; unlink the rest.

    Count rather than age: one rule, no clock math. Staging more than `keep`
    files before Claude Code has read the first would evict an unread one — a
    wide enough window to accept that. Each unlink stands alone because a file
    deleted underneath us is not a reason to fail the upload that just
    succeeded. Shared by the paste and attachment directories, which stage for
    the same reason and go stale the same way.
    """
    try:
        staged = sorted(d.glob(pattern), key=lambda p: p.stat().st_mtime,
                        reverse=True)
    except OSError:
        return
    for stale in staged[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass


def store_image(raw: bytes, session: str, dev: str) -> Response:
    """Stage a pasted image, off the event loop.

    Split from the route the way transcribe is, so the write runs in the
    threadpool and the tests can drive it without HTTP. `session` and `dev` are
    the client's context for the log line only — an image lands in the same
    place whoever pasted it.

    Unlike /api/fs/upload, a missing directory is created rather than a 404:
    the client names no path here, so there is nothing for it to have got wrong.
    """
    if not raw:
        return JSONResponse({"error": "empty"}, status_code=422)
    if len(raw) > MAX_IMAGE_BYTES:
        return JSONResponse({"error": "too_large"}, status_code=413)
    ext = sniff_image(raw)
    if not ext:
        return JSONResponse({"error": "not_image"}, status_code=422)

    # No spaces or colons anywhere in the name: the client pastes this path
    # straight at a prompt, which may not be bracketing what it receives.
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    p = IMAGE_DIR / f"paste-{stamp}-{secrets.token_hex(3)}{ext}"
    try:
        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write(p, raw, None)
    except OSError:
        return JSONResponse({"error": "not_writable"}, status_code=500)
    # After the write, so the file just staged counts as one of the survivors.
    prune_staged(IMAGE_DIR, "paste-*", IMAGE_KEEP)
    log(f"image session={session!r} dev={dev!r} bytes={len(raw)} name={p.name}")
    return no_store(JSONResponse({"path": str(p), "bytes": len(raw)}))


@app.post("/api/image")
async def api_image(request: Request) -> Response:
    """Stage an image the user pasted, and answer with its path.

    The body is the image itself rather than a multipart form, the shape
    /api/transcribe and /api/fs/upload already take. Whatever Content-Type the
    browser hung on the clipboard blob is ignored — store_image sniffs the
    bytes, so a mislabelled paste is rejected on what it actually is.
    """
    refusal = throttled("file", RATE_FILE, request)
    if refusal is not None:
        return refusal
    raw = await request.body()
    session = str(request.query_params.get("session", ""))
    dev = str(request.query_params.get("dev", ""))
    return await run_in_threadpool(
        store_image, raw, session, dev if DEV_RE.match(dev) else "")


# Attachments
# ---------------------------------------------------------------------------
# The composer's "+" button: any file the user picks on the phone, staged here
# so its path can be typed at the prompt. Images keep their own route, because
# a paste has no filename to preserve and /api/image sniffs the bytes instead.

# Under $HOME for the reason IMAGE_DIR is, and capped where /api/fs/upload is:
# both are a file picked on a phone, so one limit answers for both.
UPLOAD_DIR = Path.home() / ".pockettui" / "uploads"
UPLOAD_KEEP = 30
# An extension worth carrying through: short, alphanumeric, and recognisable to
# whatever reads the file at the other end. Anything else is dropped rather
# than repaired.
UPLOAD_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,8}$")


def upload_name(name: str) -> str:
    """`name` as a stem this server is willing to put on disk.

    The client sends the name the phone gave it, which may hold spaces, path
    separators, or a leading dot. The path goes back to be typed at a prompt
    that may not be bracketing it, so everything outside [A-Za-z0-9._-] becomes
    a dash, and a dot or dash at either end goes too: a leading dot would hide
    the file, a leading dash would read as a flag, and a trailing one only
    doubles up with the stamp. A name that survives none of that is "file",
    since the stamp the caller appends is what actually makes it unique.
    """
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")
    # Long enough for the name to still mean something, short enough that the
    # stamp and extension cannot push the whole thing past a filesystem limit.
    return stem[:64].rstrip(".-") or "file"


def store_upload(raw: bytes, name: str, session: str, dev: str) -> Response:
    """Stage an attachment, off the event loop.

    Split from the route the way store_image is, and staged the same way: the
    directory is created rather than 404'd, because the client names no
    directory to have got wrong. The bytes are never sniffed, because this
    route carries whatever the user picked; the name is the only thing the
    server has an opinion about.
    """
    if not raw:
        return JSONResponse({"error": "empty"}, status_code=400)
    if len(raw) > MAX_UPLOAD_BYTES:
        return JSONResponse({"error": "too_large"}, status_code=413)

    root, ext = os.path.splitext(name)
    ext = ext.lower() if UPLOAD_EXT_RE.match(ext) else ""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    p = UPLOAD_DIR / f"{upload_name(root)}-{stamp}-{secrets.token_hex(3)}{ext}"
    try:
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write(p, raw, None)
    except OSError:
        return JSONResponse({"error": "not_writable"}, status_code=500)
    # After the write, so the file just staged counts as one of the survivors.
    prune_staged(UPLOAD_DIR, "*", UPLOAD_KEEP)
    log(f"upload session={session!r} dev={dev!r} bytes={len(raw)} name={p.name}")
    return no_store(JSONResponse({"path": str(p), "name": p.name,
                                  "bytes": len(raw)}))


@app.post("/api/upload")
async def api_upload(request: Request) -> Response:
    """Stage a file the user attached, and answer with its path.

    The body is the file itself rather than a multipart form, the shape
    /api/image and /api/fs/upload already take. ?name= is the phone's own name
    for it, kept only as far as upload_name allows.
    """
    refusal = throttled("file", RATE_FILE, request)
    if refusal is not None:
        return refusal
    raw = await request.body()
    name = str(request.query_params.get("name", ""))
    session = str(request.query_params.get("session", ""))
    dev = str(request.query_params.get("dev", ""))
    return await run_in_threadpool(
        store_upload, raw, name, session, dev if DEV_RE.match(dev) else "")


# How much of one flush this server will take. The client batches a second of
# its debug tail per request; both caps are there so a runaway loop on the
# phone cannot fill the journal from the other end of the wire.
DBG_LINES_MAX = 50
DBG_LINE_CHARS = 300


@app.post("/api/dbg")
def api_dbg(request: Request, body: dict = Body(...)) -> Response:
    """Copy a device's on-screen debug tail into this server's journal.

    The panel those lines come from lives on the device holding the bug, which
    is exactly where they cannot be read from. Nothing is stored and nothing is
    echoed back: the lines go to the log and no further.
    """
    refusal = throttled("dbg", RATE_FILE, request)
    if refusal is not None:
        return refusal
    dev = str(body.get("dev", ""))
    dev = dev if DEV_RE.match(dev) else "?"
    lines = body.get("lines")
    if not isinstance(lines, list):
        return JSONResponse({"error": "bad_lines"}, status_code=400)
    for line in lines[:DBG_LINES_MAX]:
        log(f"dbg[{dev}] {str(line)[:DBG_LINE_CHARS]}")
    return no_store(Response(status_code=204))


# ---------------------------------------------------------------------------
# PTY <-> WebSocket bridge
# ---------------------------------------------------------------------------

def _last_nonblank_row(text: str) -> int:
    """0-based index of the last capture row with any text; -1 if all blank."""
    rows = text.split("\n")
    return max((i for i, r in enumerate(rows) if r.strip()), default=-1)


def set_winsize(fd: int, cols: int, rows: int) -> bool:
    """Put `cols`x`rows` on the PTY. False means it was already that size.

    A size tmux already has is not written at all. Every client re-sends its
    size the moment it connects, and a resize is activity — under
    `window-size latest` an activity is what hands the shared window to this
    client. The kernel would swallow a no-op TIOCSWINSZ anyway; not making the
    call is the version of that which does not depend on the kernel.
    """
    cols = max(2, min(int(cols), 500))
    rows = max(2, min(int(rows), 300))
    try:
        cur = struct.unpack(
            "HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))[:2]
    except OSError:
        cur = ()
    if cur == (rows, cols):
        return False
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    return True


def hold_scroll(view: str) -> None:
    """Have a view that is scrolled back stay where it is over the resize that
    comes next.

    In copy mode tmux 3.5 puts the cursor's line at the top of the resized pane,
    and scrolling leaves the cursor wherever it was, mostly at the bottom: a
    screenful is skipped. With the cursor on the top line nothing moves. A
    selection or a search keeps its cursor, which is part of it.
    """
    rc, out = tmux("display-message", "-p", "-t", f"={view}:",
                   "#{pane_mode} #{selection_present}#{search_present}")
    if rc == 0 and re.fullmatch(r"copy-mode 0?0?", out.rstrip("\n")):
        tmux("send-keys", "-t", f"={view}:", "-X", "top-line")


# The window a device is looking at should be sized for that device, and tmux
# under `window-size latest` gives it to whichever client was active last.
# Typing counts; a fresh attach counts; refresh-client does not, and neither
# does re-writing a size tmux already has (see set_winsize).
#
# SIGWINCH to our own child is the one thing that reads as a real terminal
# resize without being one. The child execs into a tmux *client*, whose
# SIGWINCH handler sends MSG_RESIZE to the server; the server's handler calls
# server_client_update_latest() — the same function a physically resized
# terminal goes through — before recalculating the window. So the claim is
# tmux's native path: exactly one resize, no fake intermediate size on the way,
# no option to mutate, and a clean no-op when the window already has our size
# (the server recalculates to the same numbers and nothing moves). Verified
# against tmux 3.5a.
#
# How long a claim that actually fired stops the next one. Not a debounce
# before the fact — the visible edge already suppresses duplicate trues — just
# enough to absorb iOS firing visibilitychange twice on one unlock.
CLAIM_THROTTLE_S = 1.0


def claim_size(view: str, me: "Attachment") -> bool:
    """Hand the shared window to this client's size. True if it signalled.

    Called synchronously on the hidden→visible edge: picking a device up is the
    user saying they are looking at it, and before the linger (which suppresses
    the attach that used to do this implicitly) that look happened to claim the
    window. Synchronous on purpose — the guard below is only worth anything if
    nothing can await between it and the kill, or the PID could be reaped and
    recycled underneath us.
    """
    now = time.monotonic()
    if now - me.last_claim < CLAIM_THROTTLE_S:
        return False
    # This attachment must still be the view's, still have a socket, and not be
    # on its way out: signalling a reaped PID would land on whatever the kernel
    # handed the number to next.
    if ATTACHED.get(view) is not me or not me.live or me.retired.is_set():
        return False
    try:
        os.kill(me.pid, signal.SIGWINCH)
    except OSError:
        return False
    me.last_claim = now
    log(f"claim size view={view} pid={me.pid}")
    return True


# A bare $HOME/.terminfo (holding only the user's own terminal entry) makes
# ncurses resolve TERM against that directory alone, so tmux dies with
# "missing or unsuitable terminal: xterm-256color". Naming the system databases
# explicitly restores the standard entries without touching the user's home.
# The trailing entries are macOS: Homebrew's tmux links against its own ncurses,
# whose database lives under the brew prefix (/opt/homebrew on Apple Silicon,
# /usr/local on Intel) rather than in the system one. Listing a directory that
# does not exist is harmless — ncurses just skips it.
TERMINFO_DIRS = ":".join([
    str(Path.home() / ".terminfo"),
    "/etc/terminfo",
    "/lib/terminfo",
    "/usr/share/terminfo",
    "/opt/homebrew/share/terminfo",
    "/usr/local/share/terminfo",
    "/opt/homebrew/opt/ncurses/share/terminfo",
    "/usr/local/opt/ncurses/share/terminfo",
])


def spawn_pty(argv: list[str], cols: int, rows: int) -> tuple[int, int]:
    """Fork a child on a new PTY running `argv`. Returns (pid, master_fd).

    openpty + fork rather than pty.fork() so the window size is already on the
    tty before the child execs — tmux reads it at startup.
    """
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ,
                struct.pack("HHHH", max(2, rows), max(2, cols), 0, 0))
    pid = os.fork()
    if pid == 0:
        # Child: fresh session leader owning the PTY as its controlling terminal.
        try:
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            for target in (0, 1, 2):
                os.dup2(slave, target)
            os.close(master)
            if slave > 2:
                os.close(slave)
            os.environ["TERM"] = "xterm-256color"
            os.environ["TERMINFO_DIRS"] = TERMINFO_DIRS
            os.environ.pop("TMUX", None)  # otherwise tmux refuses to nest
            os.execvp(argv[0], argv)
        except (OSError, ValueError):
            os._exit(1)
    os.close(slave)
    return pid, master


async def write_all(fd: int, data: bytes) -> None:
    """Write every byte of `data` to the non-blocking PTY master `fd`, in order.

    One os.write takes only what the PTY buffer has room for (under 10 KB on
    Linux, less on macOS), so a long paste sent as one frame would lose its
    tail. Waits for writability between partial writes, which also holds
    the caller's next frame back until this one is in. Raises OSError (EIO,
    EBADF) when the PTY is gone. Cancellation removes the writer callback, so
    a cancelled write leaves nothing armed on an fd a later connection adopts.
    """
    loop = asyncio.get_running_loop()
    view = memoryview(data)
    while view:
        try:
            view = view[os.write(fd, view):]
            continue
        except BlockingIOError:
            pass
        ready = loop.create_future()

        def on_writable() -> None:
            if not ready.done():
                ready.set_result(None)

        loop.add_writer(fd, on_writable)
        try:
            await ready
        finally:
            loop.remove_writer(fd)


async def reap(pid: int, fd: int) -> None:
    """Tear down the child so its tmux client detaches, then close the PTY."""
    try:
        os.killpg(os.getpgid(pid), signal.SIGHUP)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass
    # SIGHUP is asynchronous, so a single WNOHANG wait would leave a zombie for
    # the life of the process. Poll briefly, then escalate to SIGKILL.
    for _ in range(20):
        try:
            if os.waitpid(pid, os.WNOHANG)[0] != 0:
                return
        except OSError:
            return
        await asyncio.sleep(0.05)
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
        os.waitpid(pid, 0)
    except OSError:
        pass


# Attaching is not safe to do concurrently for one view: `tmux attach -d`
# detaches whichever client is already there, so two overlapping attaches kick
# each other, and each kicked client's PTY dies, closing its WebSocket, whose
# browser then reconnects and kicks the other one back. That ping-pong is what
# made opening a session flap several times before settling. One lock per
# view name serialises attaches, and ATTACHED tracks the one PTY a view has so
# a new connection can take it over deliberately instead of racing it.
# Keying on the view rather than the target is what lets two devices watch one
# session: they hold different views, so neither ever retires the other, while
# the same device reconnecting still lands on its own view and takes it back.
#
# An entry is in one of two states, and which one it is decides what a new
# connection does with it:
#   live  — a WebSocket handler is pumping it. A new connection retires it
#           (the retired/done handshake) and attaches its own PTY.
#   lingering — the socket is gone but the PTY is not, for LINGER_S. A new
#           connection adopts it: same PTY, same tmux client, so tmux sees
#           neither a detach nor an attach. That is the whole point — an
#           attach is activity, and `window-size latest` hands the shared
#           window to the last active client, so a phone reconnecting on its
#           backoff every few seconds would drag the laptop's window down to
#           phone size over and over. Nothing tmux can see happens now.
#           Adopting is only right for a client whose *terminal* is still the
#           one tmux initialised: the modes it set (alternate screen, mouse
#           tracking, bracketed paste, application cursor keys) live nowhere
#           but there. A connection whose terminal was reset says so with
#           ?fresh=1, and this PTY is reaped for a real attach instead.
# Entries leave the dict only under the lock, so the linger timer expiring and
# a reconnect adopting cannot both win.
ATTACH_LOCKS: dict[str, asyncio.Lock] = {}
ATTACHED: dict[str, "Attachment"] = {}

# How long a socket-less PTY waits for its device to come back. Long enough to
# cover a phone's 0.5–5 s reconnect backoff and a screen lock the user thinks
# better of; short enough that picking the phone back up later is a real
# attach, which is what claims the window size for it again.
LINGER_S = 20.0

# How much unsent PTY output one attachment may hold before it stops reading,
# and how far that has to fall for it to start again. A phone on a stalled link
# drains far slower than `yes` or a verbose build fills, so without this the out
# queue is only bounded by the machine's memory. Nothing is dropped or
# coalesced: pausing the reader is backpressure onto this attachment's *own*
# tmux client (every attachment spawns one — see spawn_pty below), so only that
# client's output stalls while tmux goes on painting the pane for everyone else,
# and the bytes are still there, in order, when reading resumes. The gap between
# the marks is what keeps a fast client from stop-starting a read at a time.
HIGH_WATER = 4 << 20
LOW_WATER = 1 << 20

# Monotonic id per WebSocket, so interleaved connections stay tellable apart in
# the log — the flapping this guards against is only legible with these.
CONN_SEQ = 0


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Attachment:
    """The one PTY this server holds for a phone session.

    `retire()` is what a newer connection calls to take over a *live* one: it
    wakes the old connection's own handler, which then tears its PTY down and
    closes its WebSocket on its own thread of control. Reaping another
    connection's fd from the outside is not enough — closing an fd out from
    under an add_reader does not reliably fire the callback, so the old handler
    would block forever on its queue and leave the browser holding a socket
    that never closes.

    `adopt()` is the other takeover, of a *lingering* one, where there is no
    handler to wake and nothing to tear down: the new connection just starts
    pumping the PTY that is already there.

    `notify()` is how anything else in this server speaks to the attached
    client: a str lands on the same out queue the PTY bytes ride and pump_out
    sends it as a *text* frame — the server→client control channel, which the
    client reads as JSON where PTY bytes stay binary.

    `queued`/`drained` are the bookkeeping that bounds the out queue: they live
    here rather than in the handler's closures because the PTY outlives the
    socket — a paused reader may have to be re-armed by a *later* connection's
    pump_out, or by linger_pty with no connection at all.

    `visible`/`last_seen` feed the push gate (visible_devs): the client
    reports its document visibility over the control channel, and every
    received frame stamps last_seen so a dead connection's stale "visible"
    stops counting. The hidden→visible edge of that same report is also what
    hands the shared window to this device (claim_size), which is why
    `visible` survives a linger while everything else about the socket does
    not.
    """

    __slots__ = ("pid", "fd", "out", "done", "retired", "session", "dev",
                 "visible", "last_seen", "last_claim", "live", "linger_task",
                 "reader", "pending", "paused", "sent", "since")

    def __init__(self, pid: int, fd: int, out: asyncio.Queue,
                 session: str = "", dev: str = "") -> None:
        self.pid = pid
        self.fd = fd
        self.out = out
        self.done = asyncio.Event()
        self.retired = asyncio.Event()
        # A WebSocket handler is pumping this PTY. False means lingering: the
        # PTY is up but nobody is reading it, and linger_task holds the timer
        # that reaps it if the device does not come back.
        self.live = True
        self.linger_task: asyncio.Task | None = None
        # The session this view is watching, so the pane watcher can find
        # every attached view of a session without decoding view names.
        self.session = session
        # This view's device name — the same identity push subscriptions are
        # stored under, which is what makes the push gate per-device.
        self.dev = dev
        # Hidden until the client explicitly says otherwise: a client that
        # never reports (an older frontend) must never suppress a push.
        self.visible = False
        self.last_seen = time.monotonic()
        # When this attachment last claimed the shared window (claim_size).
        self.last_claim = 0.0
        # The fd's read callback, and the bytes it has queued but nobody has
        # sent yet. `paused` means the callback is off the fd: the queue is at
        # the high-water mark and whoever drains it next puts the reader back
        # (queued/drained).
        self.reader = None
        self.pending = 0
        self.paused = False
        # Ids of the sent files this connection's client has been told of
        # (sent_loop).
        self.sent: set[str] = set()
        # When this connection began, which is what makes a send news to it
        # rather than something it is catching up on.
        self.since = time.time()

    def retire(self) -> None:
        # `live` goes down with the socket, not with the teardown that follows
        # it: from here on this attachment has no client to speak for. A claim
        # racing the handover would otherwise signal a PID about to be reaped,
        # and the push gate would go on counting a device whose socket is
        # already spoken for (visible_devs, notify_session_views).
        self.live = False
        self.retired.set()

    def adopt(self) -> None:
        """Hand this lingering PTY to a fresh WebSocket.

        Synchronous on purpose, and called under the view's lock: cancelling
        the timer and claiming the PTY in one step is what stops the timer from
        reaping a PTY somebody just adopted. Everything scoped to a connection
        rather than to the PTY starts over — the two handshake events.

        `visible` deliberately does not: it is a property of the device, not of
        the socket, and the reconnect's own visible=true has to read as an edge
        only when the device really went away. A phone that locked reported
        hidden before iOS killed the socket, so it comes back to a False and
        claims the window; a phone churning in the foreground never reported
        hidden, so its reconnect is True→True and claims nothing. Nothing else
        reads `visible` off a lingering attachment — the push gate takes only
        live ones (visible_devs).
        """
        if self.linger_task is not None:
            self.linger_task.cancel()
            self.linger_task = None
        self.live = True
        self.done = asyncio.Event()
        self.retired = asyncio.Event()
        self.last_seen = time.monotonic()
        self.sent = set()
        self.since = time.time()

    def notify(self, text: str) -> None:
        """Queue one JSON control message for this connection's client."""
        self.out.put_nowait(text)

    def queued(self, data: bytes) -> None:
        """Account for one chunk arriving, stopping reads at the high mark."""
        self.pending += len(data)
        if not self.paused and self.pending >= HIGH_WATER:
            self.paused = True
            asyncio.get_running_loop().remove_reader(self.fd)

    def drained(self, data: bytes) -> None:
        """Account for one chunk leaving, starting reads again at the low one.

        Called before the send it belongs to, not after: the send is the slow
        part, and a reader that only came back once the socket had swallowed
        everything would never have a queue to work ahead into.
        """
        self.pending -= len(data)
        if self.paused and self.pending <= LOW_WATER:
            self.paused = False
            try:
                asyncio.get_running_loop().add_reader(self.fd, self.reader)
            except (OSError, ValueError):
                # The PTY was reaped under us — a linger cancelled by the
                # shutdown sweep drains one last item after its fd is closed.
                # There is nothing left to read either way.
                pass


def attach_lock(name: str) -> asyncio.Lock:
    lock = ATTACH_LOCKS.get(name)
    if lock is None:
        lock = ATTACH_LOCKS[name] = asyncio.Lock()
    return lock


async def linger_pty(view: str, me: Attachment,
                     loop: asyncio.AbstractEventLoop) -> None:
    """Hold a socket-less PTY open for LINGER_S, then reap it.

    Cancelled by Attachment.adopt when the device comes back in time; the
    device that does not come back leaves through here, and its next connect is
    a real attach — which is exactly right, because picking the phone back up
    *should* claim the window size for it.

    The queue has to be drained meanwhile: tmux keeps painting the pane, and a
    PTY nobody reads fills up and blocks its writer. The bytes are dropped
    rather than buffered — a reconnect replays the pane's scrollback and then
    repaints from tmux itself (see redraw_view), so tmux's own history is the
    buffer, and a better one than a queue this process would have to cap.
    """
    deadline = time.monotonic() + LINGER_S
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                item = await asyncio.wait_for(me.out.get(), left)
            except asyncio.TimeoutError:
                break
            if item is None:
                break         # the PTY hung up — its session was killed
            if not isinstance(item, str):
                # Dropping the bytes still has to give back the backpressure
                # they took: a reader left off the fd here would be missing
                # from it for the reconnect that adopts this PTY.
                me.drained(item)
        # Leaving is a decision about the dict *and* about the tmux session,
        # so both are made under the lock: a reconnect that got there first is
        # holding it, and adopt() has already flipped `live` by the time this
        # can look. Killing the view in here rather than after is what keeps a
        # reconnect that takes the lock next from attaching to a session this
        # is about to kill — it finds the view gone and mints a fresh one.
        async with attach_lock(view):
            if me.live:
                return
            if ATTACHED.get(view) is me:
                del ATTACHED[view]
            try:
                loop.remove_reader(me.fd)
            except (OSError, ValueError):
                pass
            await reap(me.pid, me.fd)
            await asyncio.to_thread(release_view, view)
    except asyncio.CancelledError:
        # Adopted (or the server is going down and reap_lingering has it).
        raise
    me.done.set()
    log(f"linger over view={view} pid={me.pid} reason=timeout-or-pty-gone")


async def reap_socketless(view: str, att: Attachment,
                          loop: asyncio.AbstractEventLoop) -> None:
    """Tear one lingering attachment down: timer, slot, reader, PTY.

    The two callers below are the only ways a lingering PTY goes without its
    own timer ending it — the server shutting down, and a reconnect whose
    terminal no longer carries this tmux client — and they must not drift
    apart. The view is deliberately not released: shutdown has no use for it,
    and the fresh attach that calls this is about to reuse it.
    """
    if att.linger_task is not None:
        att.linger_task.cancel()
        att.linger_task = None
    if ATTACHED.get(view) is att:
        del ATTACHED[view]
    try:
        loop.remove_reader(att.fd)
    except (OSError, ValueError):
        pass
    await reap(att.pid, att.fd)


async def reap_lingering() -> None:
    """Tear down every socket-less PTY, for a server on its way down.

    A lingering PTY has no handler to notice the shutdown, so without this its
    tmux client would outlive the server that spawned it.
    """
    loop = asyncio.get_running_loop()
    for view, att in list(ATTACHED.items()):
        if att.live:
            continue
        await reap_socketless(view, att, loop)


# ---------------------------------------------------------------------------
# Full browser: the pane's socket
# ---------------------------------------------------------------------------
# One socket per pane, carrying the pixels one way and the commands the other.
# It is the attach socket's shape deliberately — first frame authenticates, and
# every later frame is one JSON message — because the pane is a second terminal
# as far as this server is concerned: something on the phone driving something
# on the computer, where the only thing that must never happen is an open port
# that drives it for free.

# How often the pane is told what the browser is doing, unprompted. Slow: it is
# for the status line, and every tab change already arrives as its own message.
BROWSER_STATUS_S = 10.0

# How many files one `files` op may hand a page's input. A multiple-file input
# takes as many as the user picked; this is only a ceiling on the message.
BROWSER_FILES_MAX = 32


def browser_failure(exc: Exception) -> tuple[str, str]:
    """One exception, as a code the pane can act on and a line it can show."""
    mod = _chromium_module()
    if mod is not None:
        if isinstance(exc, mod.TabLimit):
            return "tab_limit", str(exc)
        if isinstance(exc, mod.BrowserUnavailable):
            return "unavailable", str(exc)
        if isinstance(exc, mod.CDPClosed):
            return "closed", str(exc)
        if isinstance(exc, mod.CDPError):
            return "cdp", exc.message
    if isinstance(exc, KeyError):
        return "no_tab", "that tab is not open"
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout", "the browser did not answer"
    if isinstance(exc, (ValueError, TypeError)):
        return "bad_request", str(exc)
    return "failed", str(exc) or exc.__class__.__name__


def browser_tab_id(msg: dict) -> str:
    tab = str(msg.get("tab") or "")
    if not tab or len(tab) > 64:
        raise ValueError("a tab id is required")
    return tab


def browser_num(msg: dict, key: str, default: float, low: float,
                high: float) -> float:
    """One number out of a client message, clamped rather than refused.

    A phone mid-rotation reports a height of zero and a zooming gesture reports
    fractions; neither is worth an error message on a stream.
    """
    try:
        val = float(msg.get(key, default))
    except (TypeError, ValueError):
        return default
    if val != val:  # NaN
        return default
    return max(low, min(val, high))


def browser_geometry(msg: dict) -> dict:
    return {
        "css_w": int(browser_num(msg, "cssW", 1280, 64, 8192)),
        "css_h": int(browser_num(msg, "cssH", 800, 64, 8192)),
        "dpr": browser_num(msg, "dpr", 1.0, 0.5, 4.0),
        "zoom": browser_num(msg, "zoom", 1.0, 0.25, 5.0),
    }


def browser_need(fb, pane: str, msg: dict):
    """The PaneTab a message names, or KeyError — which becomes `no_tab`."""
    pt = fb.tab(pane, browser_tab_id(msg))
    if pt is None:
        raise KeyError("no_tab")
    return pt


async def browser_op_open(fb, pane: str, msg: dict) -> None:
    target = str(msg.get("targetId") or "") or None
    await fb.open(pane, browser_tab_id(msg), str(msg.get("url") or "about:blank"),
                  target_id=target, **browser_geometry(msg))


async def browser_op_close(fb, pane: str, msg: dict) -> None:
    await fb.close_tab(pane, browser_tab_id(msg))


async def browser_op_show(fb, pane: str, msg: dict) -> None:
    geo = browser_geometry(msg)
    await browser_need(fb, pane, msg).show(geo["css_w"], geo["css_h"],
                                           geo["dpr"], geo["zoom"])


async def browser_op_hide(fb, pane: str, msg: dict) -> None:
    await browser_need(fb, pane, msg).hide()


async def browser_op_resize(fb, pane: str, msg: dict) -> None:
    geo = browser_geometry(msg)
    await browser_need(fb, pane, msg).resize(geo["css_w"], geo["css_h"], geo["dpr"])


async def browser_op_zoom(fb, pane: str, msg: dict) -> None:
    await browser_need(fb, pane, msg).set_zoom(browser_num(msg, "z", 1.0, 0.25, 5.0))


async def browser_op_nav(fb, pane: str, msg: dict) -> None:
    url = str(msg.get("url") or "").strip()
    if not url:
        raise ValueError("a url is required")
    await browser_need(fb, pane, msg).nav(url)


async def browser_op_back(fb, pane: str, msg: dict) -> None:
    await browser_need(fb, pane, msg).back()


async def browser_op_fwd(fb, pane: str, msg: dict) -> None:
    await browser_need(fb, pane, msg).fwd()


async def browser_op_reload(fb, pane: str, msg: dict) -> None:
    await browser_need(fb, pane, msg).reload()


async def browser_op_stop(fb, pane: str, msg: dict) -> None:
    await browser_need(fb, pane, msg).stop()


# ---- input ----------------------------------------------------------------
# The half of the pane that makes a streamed page a page: a pointer that moves
# in it, a keyboard that types into it, a menu that knows what is under the
# cursor. Every one of these goes through note_input before it dispatches — the
# settled picture (PaneTab._arm_settle) is taken a moment after the last input,
# and an input the tab was never told about is one whose result never arrives as
# a frame at all.
#
# The mapping itself lives in chromium.py as pure functions, because what a
# `keyCode` of 0 should become and what Cmd means on a Linux host are facts
# about the protocol rather than about this socket, and they are worth testing
# without one.


async def browser_op_mouse(fb, pane: str, msg: dict) -> None:
    mod = _chromium_module()
    pt = browser_need(fb, pane, msg)
    params = mod.mouse_event_params(msg, pt.zoom)
    pt.note_input(params["type"])
    await pt.session.send("Input.dispatchMouseEvent", params)


async def browser_op_key(fb, pane: str, msg: dict) -> None:
    mod = _chromium_module()
    pt = browser_need(fb, pane, msg)
    params = mod.key_event_params(msg)
    pt.note_input(params["type"], params["key"])
    await pt.session.send("Input.dispatchKeyEvent", params)


async def browser_op_text(fb, pane: str, msg: dict) -> None:
    """A paste, an IME's commit, a dead key's letter: text with no key behind it.

    Input.insertText rather than a string of key events, because that is what
    the three of them actually are — the client has the finished characters and
    no key presses to describe them with, and a synthesised keyDown per
    character would fire the page's own key handlers for a paste.
    """
    mod = _chromium_module()
    pt = browser_need(fb, pane, msg)
    text = str(msg.get("text") or "")[:mod.INSERT_MAX]
    if not text:
        return
    pt.note_input("insertText")
    await pt.session.send("Input.insertText", {"text": text})


async def browser_probe(pt, js: str, x: float, y: float):
    """One of chromium.py's page probes on one point, or None.

    A probe that throws in the page — a document that has navigated out from
    under the pointer, a cross-origin frame at the point — is a question with
    no answer, not an error worth showing anybody.
    """
    mod = _chromium_module()
    res = await pt.session.send(
        "Runtime.evaluate",
        {"expression": mod.probe_call(js, x, y), "returnByValue": True,
         "awaitPromise": False}, timeout=5)
    if res.get("exceptionDetails"):
        return None
    return (res.get("result") or {}).get("value")


async def browser_op_link(fb, pane: str, msg: dict) -> None:
    """What a middle click or a Ctrl+click was on, asked before anything is sent.

    Those two clicks are the one case where nothing goes to the page at all: a
    browser opens the link in a new tab and the page it was clicked in does not
    move, and a page told about the press would follow the link itself.
    """
    mod = _chromium_module()
    pt = browser_need(fb, pane, msg)
    x, y = mod.viewport_point(msg, pt.zoom)
    href = await browser_probe(pt, mod.LINK_PROBE_JS, x, y)
    fb.to_pane(pane, {"type": "link", "tab": pt.tab, "href": str(href or "")})


async def browser_op_hit(fb, pane: str, msg: dict) -> None:
    """Everything the context menu's entries are gated on, in one round trip."""
    mod = _chromium_module()
    pt = browser_need(fb, pane, msg)
    x, y = mod.viewport_point(msg, pt.zoom)
    got = await browser_probe(pt, mod.HIT_PROBE_JS, x, y) or {}
    fb.to_pane(pane, {"type": "hit", "tab": pt.tab,
                      "href": str(got.get("href") or ""),
                      "selection": pt.selection,
                      "editable": bool(got.get("editable"))})


async def browser_op_cursor(fb, pane: str, msg: dict) -> None:
    """The pointer's shape and the tooltip under it, as the page decides them.

    Thrown rather than queued, and never waited for. Every message on this
    socket is dispatched in turn, so a probe awaited here is a round trip into
    the page standing between the user's click and `Input.dispatchMouseEvent`;
    and a probe still running when the next mousemove arrives means the pointer
    is moving faster than the page can answer, which makes the answer to the
    point it has already left worth nothing. One at a time, and the rest
    dropped.
    """
    mod = _chromium_module()
    pt = browser_need(fb, pane, msg)
    if pt.probe_busy:
        return
    pt.probe_busy = True
    x, y = mod.viewport_point(msg, pt.zoom)
    asyncio.ensure_future(browser_cursor_probe(fb, pane, pt, x, y))


async def browser_cursor_probe(fb, pane: str, pt, x: float, y: float) -> None:
    mod = _chromium_module()
    try:
        got = await browser_probe(pt, mod.HIT_CURSOR_JS, x, y) or {}
    except Exception as e:  # noqa: BLE001 — a probe is never worth a message
        log(f"browser pane {pane}: cursor probe failed: {e!r}")
        return
    finally:
        pt.probe_busy = False
    cursor = str(got.get("cursor") or "default")
    title = str(got.get("title") or "")[:mod.TITLE_MAX]
    if pt.cursor_sent == (cursor, title):
        return
    pt.cursor_sent = (cursor, title)
    fb.to_pane(pane, {"type": "cursor", "tab": pt.tab, "cursor": cursor,
                      "title": title})


# ---- what the page asked for ----------------------------------------------
# Three ops that are answers rather than commands: the page is stopped until
# one arrives, and the pane is what stands where the browser's own dialog would.


async def browser_op_dialog(fb, pane: str, msg: dict) -> None:
    """alert/confirm/prompt/beforeunload: OK or Cancel, and a prompt's text."""
    mod = _chromium_module()
    pt = browser_need(fb, pane, msg)
    text = str(msg.get("text") or "")[:mod.DIALOG_MESSAGE_MAX]
    await pt.answer_dialog(bool(msg.get("accept")), text)


async def browser_op_auth(fb, pane: str, msg: dict) -> None:
    """The credentials for a Basic or Digest challenge, or a cancel.

    The password is never stored here and never logged: it goes straight to the
    browser, which is the thing that will remember it for the realm.
    """
    pt = browser_need(fb, pane, msg)
    if msg.get("cancel"):
        await pt.cancel_auth()
        return
    await pt.answer_auth(str(msg.get("user") or ""), str(msg.get("password") or ""))


async def browser_op_files(fb, pane: str, msg: dict) -> None:
    """Paths *on this computer* for a file input the page opened.

    Whatever the pane names, which is the point: a file the phone staged
    through /api/browser/upload, and equally a file the user picked out of the
    explorer. Neither is new authority — the pane can already read this tree.
    An empty list is the cancel.
    """
    pt = browser_need(fb, pane, msg)
    paths = msg.get("paths")
    if not isinstance(paths, list):
        raise ValueError("paths must be a list")
    await pt.set_files([str(p) for p in paths[:BROWSER_FILES_MAX] if p])


async def browser_op_ack(fb, pane: str, msg: dict) -> None:
    pt = fb.tab(pane, browser_tab_id(msg))
    if pt is not None:                      # an ack for a closed tab is not news
        pt.ack(int(browser_num(msg, "seq", 0, 0, 1 << 53)), bool(msg.get("dropped")))


# Every message type the pane's socket understands, as type -> handler. The
# handlers take (FullBrowser, pane, message) and raise; browser_dispatch turns
# whatever they raise into one `error` reply and leaves the socket open.
#
# `type` names the op, so a mouse or key message spells its own flavour as
# `kind` — a second `type` in the same object would have to be the one the
# dispatcher reads.
BROWSER_OPS = {
    "open": browser_op_open,
    "close": browser_op_close,
    "show": browser_op_show,
    "hide": browser_op_hide,
    "resize": browser_op_resize,
    "zoom": browser_op_zoom,
    "nav": browser_op_nav,
    "back": browser_op_back,
    "fwd": browser_op_fwd,
    "reload": browser_op_reload,
    "stop": browser_op_stop,
    "ack": browser_op_ack,
    "mouse": browser_op_mouse,
    "key": browser_op_key,
    "text": browser_op_text,
    "link": browser_op_link,
    "hit": browser_op_hit,
    "cursor": browser_op_cursor,
    "dialog": browser_op_dialog,
    "auth": browser_op_auth,
    "files": browser_op_files,
}


async def browser_dispatch(fb, pane: str, out, msg: dict) -> None:
    """Run one message. Nothing it can do closes the socket.

    A pane that has lost its socket has lost the page on it, so a bad message,
    a tab that is already gone and a browser that just died all come back as
    `error` — which the pane can show, and recover from by opening again.
    """
    kind = str(msg.get("type") or "")
    handler = BROWSER_OPS.get(kind)
    if handler is None:
        log(f"browser pane {pane}: ignoring {kind!r}")
        return
    try:
        await handler(fb, pane, msg)
    except Exception as e:  # noqa: BLE001 — see the docstring
        code, message = browser_failure(e)
        if code == "failed":
            log(f"browser pane {pane}: {kind} failed: {e!r}")
        out.put_json({"type": "error", "tab": msg.get("tab"), "code": code,
                      "message": message})


async def browser_writer(ws: WebSocket, out) -> None:
    """The one thing that writes to this socket.

    Frames are produced by screencast events, by the settle timer and by the
    popup loop, all at once and all for the same socket; a send from each would
    interleave a binary frame's bytes with a JSON message. One writer draining
    one queue is what keeps a frame whole — and it is also where a phone that
    cannot keep up gets its backlog of stale frames thinned (see SendQueue).
    """
    try:
        while True:
            item = await out.get()
            if item is None:
                return
            if isinstance(item, bytes):
                await ws.send_bytes(item)
            else:
                await ws.send_text(json.dumps(item))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — a dead socket is the receive loop's news
        return


async def browser_status_loop(out, fb) -> None:
    while True:
        await asyncio.sleep(BROWSER_STATUS_S)
        out.put_json({"type": "status", **fb.snapshot()})


def browser_full_found(fb):
    """find_chromium off the event loop: the first call spawns `--version`."""
    mod = _chromium_module()
    try:
        return mod.find_chromium(fb.config) if mod is not None else None
    except Exception:  # noqa: BLE001 — a probe that throws is a browser we lack
        return None


async def shutdown_full_browser() -> None:
    """Stop the streaming browser, for a server on its way down.

    The service unit is KillMode=process so that tmux survives a restart, which
    means systemd stops this process and leaves every child it started running
    — including a Chromium with the user's whole browsing session in it. The
    pipe closing is the backstop; this is the orderly version, and it runs
    before the lingering PTYs because it is the one with a deadline.
    """
    mod = _chromium_module()
    if mod is None:
        return
    try:
        await mod.FullBrowser.get().shutdown()
    except Exception as e:  # noqa: BLE001 — never hold up the shutdown
        log(f"browser shutdown failed: {e!r}")


@app.websocket("/ws/browser/{pane}")
async def ws_browser(ws: WebSocket, pane: str) -> None:
    """One pane's pixel stream, and the commands that drive it.

    The first frame carries the pairing token, exactly as the attach socket's
    does and for the same reason: CORS does not apply to WebSockets, so this
    handshake is the only thing between the open port and a browser running as
    this user with this user's logins in it.

    A disconnect is not the end of the tabs. The phone reloads, the socket goes
    and the targets stay — hidden, so nothing is being streamed at nobody — and
    the shell's next `open` names the target id it remembered and gets its page
    back rather than a fresh one.
    """
    await ws.accept()
    token = ""
    dev = ""
    try:
        first = await asyncio.wait_for(ws.receive(), timeout=5)
        if first.get("type") == "websocket.disconnect":
            return
        msg = json.loads(first.get("text") or "{}")
        if isinstance(msg, dict):
            token = str(msg.get("token", ""))
            candidate = str(msg.get("dev", ""))
            dev = candidate if DEV_RE.match(candidate) else ""
    except (asyncio.TimeoutError, AttributeError, ValueError, KeyError,
            json.JSONDecodeError):
        pass

    # A page this server's own proxy served has no business here whatever
    # credential it managed to put on the call — the same gate require_token
    # applies to the HTTP routes, which a WebSocket handshake skips.
    if browse_referer_is_proxied(ws.headers.get("referer", "")):
        await ws.close(code=4403, reason="proxied page")
        return
    if AUTH_TOKEN is not None:
        ok, reason = check_auth(token, peer_ip(ws.scope.get("client")), "ws-browser")
        if not ok:
            log(f"browser pane {pane} close reason={reason}")
            await ws.close(code=4401, reason="bad token")
            return

    mod = _chromium_module()
    if mod is None:
        await ws.close(code=4503, reason="no browser support")
        return

    fb = mod.FullBrowser.get()
    out = mod.SendQueue()
    fb.attach_pane(pane, out)
    writer = asyncio.create_task(browser_writer(ws, out))
    status = asyncio.create_task(browser_status_loop(out, fb))
    log(f"browser pane {pane} open dev={dev or '-'}")

    found = await run_in_threadpool(browser_full_found, fb)
    out.put_json({"type": "ready", "version": found.version if found else "",
                  "capMb": fb.config.get("memory_mb")})
    try:
        while True:
            frame = await ws.receive()
            if frame.get("type") == "websocket.disconnect":
                break
            text = frame.get("text")
            if not text:
                continue
            try:
                data = json.loads(text)
            except ValueError:
                log(f"browser pane {pane}: unparsable message")
                continue
            if isinstance(data, dict):
                await browser_dispatch(fb, pane, out, data)
    except WebSocketDisconnect:
        pass
    finally:
        status.cancel()
        out.close()
        await fb.detach_pane(pane)
        writer.cancel()
        await asyncio.gather(status, writer, return_exceptions=True)
        log(f"browser pane {pane} closed")


@app.websocket("/ws/attach/{session_name}")
async def ws_attach(ws: WebSocket, session_name: str) -> None:
    await ws.accept()

    global CONN_SEQ
    CONN_SEQ += 1
    cid = CONN_SEQ
    log(f"conn {cid} open  session={session_name}")

    # The client sends its size as the first frame; use it for the initial
    # winsize so tmux never paints at the default 80x24 and then reflows. That
    # same frame carries the token: CORS does not apply to WebSockets, so this
    # handshake is the only thing standing between the open port and a shell.
    # Both live in one frame because a second receive() for the token would eat
    # the resize — and every check here runs before any PTY or tmux command.
    cols, rows = 80, 24
    token = ""
    dev = ""
    try:
        first = await asyncio.wait_for(ws.receive(), timeout=5)
        if first.get("type") == "websocket.disconnect":
            return
        text = first.get("text")
        if text:
            msg = json.loads(text)
            token = msg.get("token", "")
            # Names this device's view. A name that could not be a tmux session
            # reads as no name at all — the legacy single-view path still works.
            candidate = str(msg.get("dev", ""))
            dev = candidate if DEV_RE.match(candidate) else ""
            if msg.get("type") == "resize":
                cols, rows = msg.get("cols", cols), msg.get("rows", rows)
    except (asyncio.TimeoutError, ValueError, KeyError, json.JSONDecodeError):
        # A client that never sent a first frame has not authenticated either,
        # so with auth on this falls through to the 4401 below rather than
        # attaching at the default size.
        pass

    if AUTH_TOKEN is not None:
        ok, reason = check_auth(token, peer_ip(ws.scope.get("client")), "ws")
        if not ok:
            log(f"conn {cid} close session={session_name} reason={reason}")
            await ws.close(code=4401, reason="bad token")
            return

    if not session_exists(session_name):
        log(f"conn {cid} close session={session_name} reason=no-such-session")
        await ws.close(code=4404, reason=f"no tmux session {session_name!r}")
        return

    loop = asyncio.get_running_loop()

    # The client saying its terminal is a fresh one — reset on a session open,
    # or newly built by a page load — so it carries none of the modes tmux set
    # on the client we may still be holding for it. Adopting that client would
    # hand it a terminal it has already been initialised for, which is how the
    # phone ended up on the normal buffer with tmux painting the alternate one.
    fresh = ws.query_params.get("fresh", "") == "1"

    # Everything below serialises on the *view*, not the target: that is what
    # lets two devices watch one session without retiring each other.
    view = view_name(session_name, dev)
    log(f"conn {cid} view={view}")

    # The tail of the pane's scrollback, captured before the PTY exists so the
    # target is the one this device was last looking at. The *view's* pane when
    # there is one, falling back to the base session for a first open. Empty
    # (fresh session, alt screen, capture failure) means no frame at all: the
    # client then resets on the first binary frame instead, exactly as it does
    # against an old server. Whether it goes on the wire at all is decided
    # below, once we know whether this connection attached or adopted; either
    # way it is still ahead of any PTY byte, because nothing drains `out` onto
    # the socket until pump_out starts.
    target = resolve_target(session_name, dev)
    history = await asyncio.to_thread(capture_history, target) if target else ""

    # Claim the view's PTY — adopt a lingering one the client's terminal can
    # still use, or retire what is there (live or lingering) and spawn ours —
    # as one atomic step, so two connections can never be pumping one view at
    # once and nothing can reap a PTY this connection just took.
    async with attach_lock(view):
        prev = ATTACHED.get(view)
        adopted = prev is not None and not prev.live and not fresh
        if adopted:
            me = prev
            me.adopt()
            log(f"conn {cid} adopting lingering pty={me.pid}")
        else:
            if prev is not None and not prev.live:
                # A lingering PTY nobody can use: this terminal was reset, so
                # the client tmux initialised for it is worth nothing to it and
                # the fresh attach below replaces it. Not the retired/done
                # handshake — that wakes a live handler, and this one exited
                # with its socket; only linger_pty would ever set `done`.
                #
                # Cancelling that timer from under the lock is safe in every
                # state it can be in: waiting on its queue, it takes the
                # CancelledError there and re-raises without reaping or
                # releasing; already timed out and blocked on this very lock,
                # it takes the CancelledError at the acquire, with the same
                # outcome; and if it took the lock before us it has already
                # deleted the slot and released the view, so `prev` above is
                # None and this branch is not the one that runs.
                log(f"conn {cid} retiring lingering pty={prev.pid} "
                    "reason=client-terminal-fresh")
                await reap_socketless(view, prev, loop)
                # The view itself stays ours, exactly as it does when a live
                # attachment is superseded: the attach below reuses it.
            elif prev is not None:
                del ATTACHED[view]
                log(f"conn {cid} retiring previous attachment pid={prev.pid}")
                prev.retire()
                # Let the old handler finish its own teardown before this
                # attach runs, so `tmux attach -d` never has a live client to
                # kick.
                try:
                    await asyncio.wait_for(prev.done.wait(), timeout=3)
                except asyncio.TimeoutError:
                    log(f"conn {cid} previous attachment slow to exit; "
                        "continuing")
            # A group tmux still holds under this session's name would
            # swallow the view the attach child is about to make, so the view
            # is made here instead in that one case (see
            # mint_view_clear_of_stale_group) and the attach below finds it
            # waiting. Under the lock and after the history capture: the
            # target answers to a private name while it runs.
            await asyncio.to_thread(
                mint_view_clear_of_stale_group, session_name, view)
            pid, fd = spawn_pty(attach_argv(session_name, view), cols, rows)
            os.set_blocking(fd, False)
            # PTY reads land in this queue via add_reader; None marks the PTY
            # closing. str items are JSON control messages (Attachment.notify).
            out: asyncio.Queue = asyncio.Queue()
            me = Attachment(pid, fd, out, session_name, dev)
            ATTACHED[view] = me
        pid, fd, out = me.pid, me.fd, me.out

    if adopted:
        # No replay: the client must keep the terminal it already has. tmux saw
        # neither a detach nor an attach, so it will not re-initialise this
        # client — the modes it set once (mouse tracking, bracketed paste,
        # application cursor keys) live only in the client's terminal, and the
        # reset that painting a replay frame costs would take them with it,
        # leaving scroll dead until the next fresh attach. This frame says so;
        # redraw_view below puts the screen back over whatever is still there.
        await ws.send_text(json.dumps({"type": "adopted"}))
        # The reader is already on this fd from the connection that spawned it.
        # Only the size and the repaint are this connection's to do: the client
        # re-sends its size on every connect, and a size tmux already has must
        # not be written (see set_winsize) — but a real change, a rotation say,
        # is a resize the user asked for.
        changed = set_winsize(fd, cols, rows)
        log(f"conn {cid} adopt size {cols}x{rows}"
            + ("" if changed else " (unchanged)"))
        asyncio.create_task(asyncio.to_thread(redraw_view, view))
    else:
        # A real attach: tmux re-initialises the client, so the terminal is
        # about to be rewritten anyway and history goes out first for the
        # repaint to land on top of.
        if history:
            await ws.send_text(json.dumps(
                {"type": "replay", "data": history.replace("\n", "\r\n")}))
        # Off-thread: waits for the session the attach child is spawning.
        asyncio.create_task(asyncio.to_thread(prepare_view, view, session_name))

    # Set by pump_out when the PTY hangs up, which is the one ending that must
    # never linger — there would be nothing left to adopt.
    pty_gone = False

    # Whether the next visibility frame is this connection's first, which is
    # the one the client sends unprompted on open (see the claim rule below).
    first_visibility = True
    resize_seq = 0

    async def post_resize_probe(seq: int) -> None:
        # Journal tmux's grid once a resize has had time to repaint.
        try:
            await asyncio.sleep(1.5)
            if seq != resize_seq or not me.live or me.retired.is_set():
                return
            rc, grid = await asyncio.to_thread(
                tmux, "capture-pane", "-p", "-t", view)
            rc2, info = await asyncio.to_thread(
                tmux, "display", "-p", "-t", view,
                "#{pane_height} #{cursor_y} #{alternate_on}")
            if rc or rc2:
                return
            height, cy, alt = info.split()
            log(f"conn {cid} post-resize rows={height}"
                f" last_nonblank={_last_nonblank_row(grid)}"
                f" cursor_y={cy} alt={alt}")
        except Exception:
            pass

    def on_readable() -> None:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            # EIO on a PTY master means the child hung up — normal termination.
            data = b""
        if not data:
            loop.remove_reader(fd)
            out.put_nowait(None)
        else:
            out.put_nowait(data)
            me.queued(data)

    # An adopted PTY kept its reader through the linger — re-adding one would
    # only replace the identical callback. It is still stored, because a
    # reader paused under the previous connection is re-armed from here.
    me.reader = on_readable
    if not adopted:
        loop.add_reader(fd, on_readable)

    async def pump_out() -> None:
        nonlocal pty_gone
        while True:
            data = await out.get()
            if data is None:
                pty_gone = True
                break
            # Binary frames are raw PTY bytes; text frames are the JSON control
            # channel (notify). The client tells them apart by frame type.
            if isinstance(data, str):
                await ws.send_text(data)
            else:
                me.drained(data)
                await ws.send_bytes(data)

    async def write_input(data: bytes) -> bool:
        # False once the PTY is gone, which ends pump_in like a disconnect.
        try:
            await write_all(fd, data)
            return True
        except OSError as e:
            log(f"conn {cid} pty write failed: {e}")
            return False

    async def pump_in() -> None:
        nonlocal first_visibility, resize_seq
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            me.last_seen = time.monotonic()
            if (data := msg.get("bytes")) is not None:
                if not await write_input(data):
                    break
                watch_saw_input(session_name)
                continue
            text = msg.get("text")
            if text is None:
                continue
            # Text frames are either a control message (resize, visibility)
            # or raw keystrokes.
            if text.startswith("{"):
                try:
                    ctl = json.loads(text)
                except json.JSONDecodeError:
                    ctl = None
                if ctl and ctl.get("type") == "resize":
                    rcols = ctl.get("cols", 80)
                    rrows = ctl.get("rows", 24)
                    await run_in_threadpool(hold_scroll, view)
                    changed = set_winsize(fd, rcols, rrows)
                    log(f"conn {cid} resize {rcols}x{rrows}"
                        + ("" if changed else " (unchanged)"))
                    if changed:
                        resize_seq += 1
                        asyncio.create_task(post_resize_probe(resize_seq))
                    continue
                if ctl and ctl.get("type") == "ping":
                    # A liveness probe. A resumed iOS PWA can hold a socket
                    # that still reads open while nothing crosses it: sends
                    # trickle out, the repaint never comes back, and the client
                    # sits on a stale screen until the socket finally admits it
                    # is closed. Answering proves the way back is open — and it
                    # goes through the same queue as every other control frame,
                    # so pump_out stays the only writer on this socket.
                    me.notify(json.dumps({"type": "pong"}))
                    continue
                if ctl and ctl.get("type") == "visibility":
                    was = me.visible
                    me.visible = bool(ctl.get("visible"))
                    initial, first_visibility = first_visibility, False
                    # Looking at this device again is what claims the shared
                    # window for it — the edge only, so the report every
                    # connect carries leaves a foregrounded phone alone.
                    #
                    # A fresh attachment starts hidden, so its connect-time
                    # visible=true is an edge against nothing: the attach it
                    # rode in on already claimed the window, and claiming again
                    # would take it back off a laptop that had reclaimed it in
                    # between. An adopted one is the opposite — a stored False
                    # is a device that really did go away (the phone reported
                    # hidden before the lock killed its socket), and its return
                    # is exactly the pickup this exists for.
                    connect_time = initial and not adopted
                    if me.visible and not was and not connect_time:
                        # Inline, not a task: the guard inside is only sound
                        # with nothing awaiting between it and the signal.
                        claim_size(view, me)
                    continue
                if isinstance(ctl, dict) and isinstance(ctl.get("type"), str):
                    # A named control frame this build has no handler for —
                    # a newer shell talking to this server. Typing it into the
                    # shell is the one thing it must never do: that is how the
                    # liveness ping ended up pasted, token and all, at the
                    # prompt of every server older than it. Anything else that
                    # starts with "{" is text (a JSON literal pasted into a
                    # REPL) and still goes through.
                    log(f"conn {cid} ignoring control frame "
                        f"type={ctl.get('type')!r}")
                    continue
            if not await write_input(text.encode("utf-8")):
                break
            watch_saw_input(session_name)

    if SENT_KICK is not None:
        SENT_KICK.set()

    tasks = [asyncio.create_task(pump_out()), asyncio.create_task(pump_in()),
             asyncio.create_task(me.retired.wait())]
    try:
        # Whichever comes first ends this connection: the PTY exiting, the client
        # going away, or a newer connection retiring us.
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        for t in tasks:
            t.cancel()
        # Whether the PTY outlives this socket is decided here, in one
        # synchronous step: no await, so no other connection can see this
        # attachment half-way between live and lingering. A socket that simply
        # went away (the phone backgrounding) leaves the PTY up for the
        # reconnect to adopt; being superseded or losing the PTY itself ends it
        # now. No lock around any of it: a retiring connection holds that lock
        # while waiting on me.done, so taking it would deadlock. Identity is
        # enough — only we ever remove ourselves.
        lingering = (not me.retired.is_set() and not pty_gone
                     and ATTACHED.get(view) is me)
        # No socket either way, so nothing may still speak for this device: a
        # claim can no longer signal the PID (claim_size), and the push gate
        # stops counting it (visible_devs). The lingering branch needs it too —
        # it is what tells linger_pty and a reconnect that this PTY is free.
        me.live = False
        if lingering:
            # `visible` is left exactly as the device last reported it, so the
            # reconnect can tell a phone that locked from one that never left
            # the foreground (see Attachment.adopt). Nothing believes it
            # meanwhile: the push gate reads live sockets only (visible_devs).
            me.linger_task = asyncio.create_task(linger_pty(view, me, loop))
        elif ATTACHED.get(view) is me:
            del ATTACHED[view]
        if me.retired.is_set():
            reason = "superseded"
        elif lingering:
            reason = f"socket-gone; pty lingers {LINGER_S:.0f}s"
        else:
            reason = "client-or-pty-gone"
        log(f"conn {cid} close session={session_name} reason={reason}")
        if not lingering:
            try:
                loop.remove_reader(fd)
            except (OSError, ValueError):
                pass
            # A write_all cancelled above has not run its own cleanup yet.
            try:
                loop.remove_writer(fd)
            except (OSError, ValueError):
                pass
            await reap(pid, fd)
            # Unblocks the newer connection, which is waiting for our PTY to be
            # gone.
            me.done.set()
            if not me.retired.is_set():
                # Our PTY is gone for good, so the view has no reason to stay —
                # unless we were superseded, where the connection that retired
                # us is about to `attach -d` this very view and needs it there.
                # Excluding that branch is also what makes taking the lock here
                # safe: the only holder that ever waits on this handler is that
                # retiring successor. The dict check keeps the view of a
                # connection that slipped in between the synchronous removal
                # above and now.
                async with attach_lock(view):
                    if view not in ATTACHED:
                        await asyncio.to_thread(release_view, view)
        try:
            await ws.close()
        except RuntimeError:
            pass


# ---------------------------------------------------------------------------
# Pane watcher & notifications
# ---------------------------------------------------------------------------
# The phone's WebSocket dies within seconds of the app backgrounding, so
# "your agent is waiting on you" can only be detected here, server-side. One
# asyncio task polls tmux and runs a small state machine per session; when a
# watched session goes quiet after real work, the visible pane is read once
# and classified, and the verdict goes out as a Web Push / ntfy notification
# (per-session opt-in via the @notify session option, mirroring @alias) and as
# a prompt frame over the WS control channel to whoever is still attached
# (the phone no longer renders it; the badge and notification are the signal).

# Tick period. Two tmux subprocesses per tick regardless of session count —
# list-sessions (via session_rows) and one list-panes -a — so the cost is
# constant; capture-pane runs only on busy→idle transitions, never per tick.
POLL_S = 2.0

# A session is BUSY while its last output is younger than this. 6 s rides out
# a compiler pausing between files without reading it as "done".
IDLE_S = float(os.environ.get("POCKETTUI_NOTIFY_IDLE_S", "6.0"))

# Only a busy episode at least this long earns a classification when the pane
# is back at a shell: typing a quick command and reading its output is not an
# event anyone needs pushed. A program still holding the pane is read however
# short the episode was — see watch_update.
MIN_BUSY_S = 10.0

# "Done" is only worth a push when the turn ran long enough that you walked
# away from it, so an idle composer needs far more work behind it than a
# question does. This is also what keeps an agent's own startup silent:
# `claude` painting its banner is a two-second episode ending at an empty
# composer, which is a shape but not news.
READY_MIN_BUSY_S = float(
    os.environ.get("POCKETTUI_NOTIFY_READY_BUSY_S", "30.0"))

# Per-session floor between notifications, so a flapping session cannot turn
# a phone into a metronome.
NOTIFY_GAP_S = 30.0

# What counts as "nothing running": the pane has fallen back to a shell.
SHELL_COMMANDS = {"bash", "zsh", "sh", "fish", "dash", "ash", "ksh", "tcsh",
                  "csh"}


@dataclasses.dataclass
class WatchState:
    """One session's slice of the watcher's memory."""

    last_activity: int = 0        # newest #{window_activity} seen (epoch s)
    busy_started: float = 0.0     # epoch when the open episode began; 0 = none
    episode_cmd: str = ""         # last non-shell pane command seen in it
    cmd: str = ""                 # active pane's command, last tick
    bell: bool = False            # last #{window_bell_flag}, for edge detection
    fired: bool = False           # this idle episode was already read
    fired_sig: str = ""           # signature of the last idle push actually sent
    notified_at: float | None = None   # monotonic stamp of the last dispatch
    state: str = "idle"           # active|waiting|ready|idle (the badge)
    prompt: dict | None = None    # the prompt frame last published, if any
    pane: str = ""                # active pane's tmux id (%N), last tick


# Keyed by representative session name. Written by the watcher's worker
# thread, read by /api/sessions — single-field reads of a GIL-protected dict,
# so a race costs at most one tick of staleness.
WATCHER: dict[str, WatchState] = {}


def watch_saw_input(session: str) -> None:
    """Forget what this session last notified about, because the user answered.

    Called when a keystroke from a phone reaches the pane through this server.
    A prompt that has been typed at is a different situation from the one that
    was pushed, so the next idle episode is news again even when it classifies
    to the same line. Input from the physical keyboard deliberately does not
    reset anything: someone sitting at the machine does not need a push, and a
    repeat episode staying silent for them is the right trade.
    """
    w = WATCHER.get(session)
    if w is not None:
        w.fired_sig = ""


PROMPT_YN_RE = re.compile(r"\[y/n\]|\(y/n\)|\byes/no\b", re.IGNORECASE)
PROMPT_ASK_RE = re.compile(
    r"do you want|would you like|proceed\?|continue\?|are you sure",
    re.IGNORECASE)
# The border tolerance is not decoration: Claude Code draws its permission
# dialog inside a rounded box, so a real menu line arrives as `│ ❯ 1. Yes` and
# a menu regex anchored at the digit would never see one.
PROMPT_MENU_RE = re.compile(r"^\s*│?\s*(❯\s*)?(\d+)[.)]\s")
# Claude Code's composer renders ❯ followed by a NBSP (and older boxes `> `),
# and an empty one captures as the bare glyph, so both glyphs count.
PROMPT_BOX_RE = re.compile(r"^\s*│?\s*[>❯](\s|$)")
# A chooser whose options are not numbered: `❯ Yes, I trust this folder` over
# its unmarked siblings, which is how Claude Code's folder-trust dialog asks.
# The marker is also the composer's glyph, so the plain space is load-bearing —
# a composer puts a NBSP or nothing after it, never a space and a word.
PROMPT_SEL_RE = re.compile(r"^\s*│?\s*❯[ ]+(\S.*)$")
# The glyphs a TUI paints its frames with. A line made only of these is
# furniture: it carries no text, whatever its width.
BOX_CHARS = "─│╭╮╰╯└┘┌┐├┤"

SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
# A `-e` capture keeps OSC 8 hyperlinks as well — Claude Code links its docs
# that way. They carry no attribute, only bytes nobody should be reading off a
# lock screen, so they come off before anything else looks at the line.
OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def strip_sgr(line: str) -> str:
    """`line` with its colour escapes and hyperlinks taken off."""
    return SGR_RE.sub("", OSC_RE.sub("", line))


def dim_runs(line: str) -> list[tuple[str, bool]]:
    """`line` as (text, dim) chunks, its SGR codes folded into the flag.

    Only faintness (SGR 2) is tracked, and only 22 and 0 take it off again: a
    colour change does not, which is exactly what Claude Code's placeholder
    does (`❯ \x1b[2m\x1b[39mPress up to edit queued messages`). An extended
    colour swallows its own parameters, so the 2 in `38;5;2` is a palette index
    and not the attribute.
    """
    runs: list[tuple[str, bool]] = []
    dim, pos = False, 0
    line = OSC_RE.sub("", line)
    for m in SGR_RE.finditer(line):
        if m.start() > pos:
            runs.append((line[pos:m.start()], dim))
        codes = (m.group(1) or "0").split(";")
        i = 0
        while i < len(codes):
            code = codes[i]
            if code in ("38", "48", "58"):
                i += 3 if i + 1 < len(codes) and codes[i + 1] == "5" else 5
                continue
            if code in ("", "0", "22"):
                dim = False
            elif code == "2":
                dim = True
            i += 1
        pos = m.end()
    if pos < len(line):
        runs.append((line[pos:], dim))
    return runs


def strip_chrome(line: str) -> str:
    """`line` with its box borders and padding taken off.

    A boxed question captures as `│ Do you want to proceed?           │`, and
    nobody wants to read the borders on a lock screen. NBSP folds to a plain
    space first, because that is what Claude Code pads with.
    """
    return line.replace("\xa0", " ").strip().strip(BOX_CHARS).strip()


def composer_text(line: str, box_re: re.Pattern = PROMPT_BOX_RE) -> str | None:
    """What a composer line holds after its marker, or None if it is not one.

    "" means the box is empty and the program is waiting on its human; any
    other text is a half-typed message, which is a human at the keyboard —
    the one situation that must never turn into a notification. Dim text reads
    as empty: Claude Code paints its own suggestions into the composer (a
    remembered prompt, or "Press up to edit queued messages") in SGR 2, and a
    plain-text capture cannot tell that from a draft — which is why every idle
    agent used to read as someone mid-sentence.
    """
    runs = dim_runs(line)
    m = box_re.match("".join(text for text, _ in runs))
    if m is None:
        return None
    rest, pos = [], 0
    for text, dim in runs:
        pos += len(text)
        if pos > m.end():
            rest.append((text[max(0, len(text) - (pos - m.end())):], dim))
    if all(dim for text, dim in rest if text.strip()):
        return ""
    return strip_chrome("".join(text for text, _ in rest))


def last_substantive(lines: list[str]) -> str:
    """The last line of `lines` that actually says something, or "".

    Read over everything above the composer rather than a 5-line tail, because
    an agent's box and its footer fill that tail on their own and the line
    worth quoting — the last thing the agent said — sits above them. Box
    chrome, the composer itself and the TUI's own hints are skipped. What
    survives is both the notification body and the thing that makes a "ready"
    signature move when the agent has genuinely said something new.
    """
    for line in reversed(lines):
        text = strip_chrome(line)
        if not text or PROMPT_BOX_RE.match(line):
            continue
        # `? for shortcuts`, `⏵⏵ accept edits on`, `✻ Baked for 11s · done
        # 7:54 AM`: pane furniture and turn summaries that repaint by
        # themselves and would otherwise be quoted at the user as news.
        if text[:1] in ("?", "⏵", "✻"):
            continue
        return text[:120]
    return ""


def question_above(text: list[str], start: int, fallback: str) -> str:
    """The question the chooser starting at row `start` belongs to.

    It sits above the options, and on a tall pane that is outside the tail
    they were found in — Claude Code puts "Do you want to create demo.txt?"
    one row above `❯ 1. Yes`. The marked line only stands in when the chooser
    asks nothing in so many words, because "❯ 1. Yes" on its own is a useless
    thing to read on a phone.
    """
    for line in reversed(text[max(0, start - 5):start]):
        if (PROMPT_YN_RE.search(line) or PROMPT_ASK_RE.search(line)
                or strip_chrome(line).endswith("?")):
            return line
    return fallback


# ---------------------------------------------------------------------------
# Agent rules
# ---------------------------------------------------------------------------
# What a pane is doing is decided by rule files, one per agent, in
# agent_rules/ next to this file (the layout herdr uses for its detection
# manifests). JSON, because the installer supports Python 3.10 and tomllib
# arrived in 3.11. A file is
#
#   {"id", "version", "engine", "commands": [pane_current_command, ...],
#    "composer": optional regex for the composer's marker row,
#    "rules": [rule, ...]}
#
# and a rule is
#
#   {"id", "state", "verdict", "priority", "region", "quote", conditions...}
#
# `state` is the agent's state in herdr's vocabulary (working / blocked /
# done / idle); `verdict` is the kind detect_prompt has always returned and
# the watcher and the client still consume, and it has to be one the state
# allows (RULE_VERDICTS). The highest-priority rule whose conditions hold
# wins. Conditions, all of which must hold:
#
#   contains    every string occurs in the region (case-insensitive)
#   regex       every pattern searches the region's text (rows joined by \n)
#   line_regex  some row of the region matches one of the patterns
#   shape       a named shape the code recognises (RULE_SHAPES): what a
#               pattern cannot say — a run of numbered options with wrapped
#               rows, a chooser with exactly one marked row, a composer whose
#               only text is dim
#   any / all   lists of nested conditions
#   not         nested conditions none of which may hold (negative guards)
#
# Regions (RULE_REGIONS) name the rows a rule reads: `title` (the pane title,
# where Claude Code and Codex put their spinner), `screen`, `cursor_line`,
# `bottom_lines(N)`, `after_last_rule` (below the last full-width ─ or ╌
# rule: a Claude Code dialog), `prompt_box` (the rows between the two rules
# around the composer), `above_prompt_box[(N)]`, and `tail(N)`, the window
# the classifier read before rules existed. `quote` picks the line that
# becomes the notification body. Which files apply: the one whose `commands`
# names the pane's command; every agent file when the command is something
# else (an agent run under node shows up as `node`); none at a shell. The
# generic file is read last in every case.

AGENT_RULES_DIR = HERE / "agent_rules"
# Bumped when the rule language gains something an older backend would
# misread; a file asking for a newer engine is skipped, not half-applied.
RULES_ENGINE = 1
RULE_VERDICTS = {
    "working": {"working"},
    "blocked": {"prompt", "menu", "waiting"},
    "done": {"ready"},
    "idle": {"drafting", "fresh", "quiet"},
}
RULE_REGIONS = {"title", "screen", "cursor_line", "bottom_lines",
                "after_last_rule", "prompt_box", "above_prompt_box", "tail"}
RULE_SHAPES = {"menu", "chooser", "draft", "empty_composer"}
RULE_QUOTES = {"", "match", "question", "last_said", "cursor", "title"}
RULE_REGION_RE = re.compile(r"^([a-z_]+)(?:\((\d+)\))?$")
# A full-width rule: Claude Code draws its composer between two of these and
# heads its dialogs with them (solid for the frame, dashed inside a diff).
RULE_LINE_RE = re.compile(r"^[─╌━]{20,}$")


@dataclasses.dataclass
class Rule:
    id: str
    state: str
    verdict: str
    priority: int
    region: str
    region_n: int | None
    cond: dict
    quote: str


@dataclasses.dataclass
class RuleSet:
    id: str
    version: str
    commands: frozenset
    composer: re.Pattern
    rules: list[Rule]


def _compile_cond(cond: dict, where: str) -> dict:
    """`cond` with its patterns compiled and its keys checked."""
    out: dict = {}
    for key, value in cond.items():
        if key in ("id", "state", "verdict", "priority", "region", "quote",
                   "about"):
            continue
        if key == "contains":
            out[key] = [str(v).lower() for v in value]
        elif key in ("regex", "line_regex"):
            out[key] = [re.compile(v, re.MULTILINE) for v in value]
        elif key == "shape":
            if value not in RULE_SHAPES:
                raise ValueError(f"{where}: unknown shape {value!r}")
            out[key] = value
        elif key in ("any", "all", "not"):
            out[key] = [_compile_cond(c, where) for c in value]
        else:
            raise ValueError(f"{where}: unknown key {key!r}")
    return out


def parse_rule_set(data: dict, where: str = "") -> RuleSet:
    """One rule file, checked and compiled. Raises ValueError on anything off,
    so a typo in a pattern fails at load and not on a pane months later."""
    for key in ("id", "version", "engine", "rules"):
        if key not in data:
            raise ValueError(f"{where}: missing {key!r}")
    if int(data["engine"]) > RULES_ENGINE:
        raise ValueError(f"{where}: needs rule engine {data['engine']}, "
                         f"this backend has {RULES_ENGINE}")
    rules, seen = [], set()
    for raw in data["rules"]:
        rid = raw.get("id", "")
        at = f"{where}:{rid or '?'}"
        if not rid or rid in seen:
            raise ValueError(f"{at}: missing or duplicate rule id")
        seen.add(rid)
        state, verdict = raw.get("state"), raw.get("verdict")
        if verdict not in RULE_VERDICTS.get(state, ()):
            raise ValueError(f"{at}: verdict {verdict!r} is not a {state!r} "
                             "verdict")
        m = RULE_REGION_RE.match(str(raw.get("region", "")))
        if m is None or m.group(1) not in RULE_REGIONS:
            raise ValueError(f"{at}: unknown region {raw.get('region')!r}")
        quote = raw.get("quote", "")
        if quote not in RULE_QUOTES:
            raise ValueError(f"{at}: unknown quote {quote!r}")
        rules.append(Rule(
            id=rid, state=state, verdict=verdict,
            priority=int(raw["priority"]), region=m.group(1),
            region_n=int(m.group(2)) if m.group(2) else None,
            cond=_compile_cond(raw, at), quote=quote))
    rules.sort(key=lambda r: -r.priority)
    composer = data.get("composer")
    return RuleSet(id=data["id"], version=str(data["version"]),
                   commands=frozenset(data.get("commands", [])),
                   composer=re.compile(composer) if composer
                   else PROMPT_BOX_RE,
                   rules=rules)


def load_agent_rules(path: Path | None = None) -> dict[str, RuleSet]:
    """Every rule file in `path`, by id. A broken file is logged and left
    out — the rest still classify — rather than taking the watcher down."""
    path = AGENT_RULES_DIR if path is None else path
    sets: dict[str, RuleSet] = {}
    for f in sorted(path.glob("*.json")):
        try:
            rs = parse_rule_set(json.loads(f.read_text("utf-8")), f.name)
        except (OSError, ValueError, TypeError, KeyError, re.error) as e:
            log(f"agent rules: skipped {f.name}: {e}")
            continue
        sets[rs.id] = rs
    if "generic" not in sets:
        log(f"agent rules: no generic.json in {path}; panes will read quiet")
    return sets


_AGENT_RULES: dict[str, RuleSet] | None = None


def agent_rules() -> dict[str, RuleSet]:
    """The rule files, read once per process."""
    global _AGENT_RULES
    if _AGENT_RULES is None:
        _AGENT_RULES = load_agent_rules()
    return _AGENT_RULES


@dataclasses.dataclass
class PaneShot:
    """One capture of a pane: rows as captured and as plain text, the cursor's
    row, the title and the command. Regions are cut out of this."""

    raw: list[str]
    text: list[str]
    cursor_y: int | None
    cursor_raw: str
    title: str
    cmd: str

    @property
    def cursor(self) -> str:
        return strip_sgr(self.cursor_raw)

    def box(self, marker: re.Pattern) -> tuple[int, int] | None:
        """(top, bottom) rule rows of the composer box, or None.

        The pair around the cursor when there is one — Claude Code parks it in
        the box, on whichever row of a wrapped draft it is typing — else the
        lowest pair whose first row is composer-shaped.
        """
        rules = [i for i, t in enumerate(self.text)
                 if RULE_LINE_RE.match(t.strip())]
        pairs = [(a, b) for a, b in zip(rules, rules[1:])
                 if b > a + 1 and marker.match(self.text[a + 1])]
        if self.cursor_y is not None:
            for a, b in pairs:
                if a < self.cursor_y < b:
                    return a, b
        return pairs[-1] if pairs else None


@dataclasses.dataclass
class Region:
    rows: list[tuple[int, str, str]]    # (row index, raw, plain), top down
    order: list[tuple[int, str, str]]   # the same rows, in reading priority
    composer: str | None                # what the composer in play holds
    cut: int                            # where "above the composer" ends


def _box_composer(shot: PaneShot, box: tuple[int, int],
                  marker: re.Pattern) -> str | None:
    """The whole box's text, dim placeholder left out; None if its first row
    is not a composer. Every row counts: a draft that wraps puts the cursor
    on its second row, which is not the marker row."""
    top, bottom = box
    first = composer_text(shot.raw[top + 1], marker)
    if first is None:
        return None
    parts = [first]
    for row in shot.raw[top + 2:bottom]:
        parts.append(strip_chrome("".join(t for t, dim in dim_runs(row)
                                          if not dim)))
    return " ".join(p for p in parts if p)


def _region(shot: PaneShot, rule: Rule, marker: re.Pattern) -> Region | None:
    """The rows `rule` reads, or None when the pane has no such region."""
    raw, text, n = shot.raw, shot.text, rule.region_n
    every = len(text)

    def rows_of(idx):
        return [(i, raw[i], text[i]) for i in idx]

    def nonempty(idx):
        return [i for i in idx if text[i].strip()]

    cursor_composer = (composer_text(shot.cursor_raw, marker)
                       if shot.cursor.strip() else None)
    cursor_cut = (shot.cursor_y if cursor_composer == ""
                  and shot.cursor_y is not None else every)
    name = rule.region
    if name == "title":
        rows = [(-1, shot.title, shot.title)] if shot.title.strip() else []
        return Region(rows, rows, cursor_composer, every)
    if name == "cursor_line":
        if not shot.cursor.strip():
            return None
        rows = [(shot.cursor_y if shot.cursor_y is not None else -1,
                 shot.cursor_raw, shot.cursor)]
        return Region(rows, rows, cursor_composer, cursor_cut)
    if name == "tail":
        # The pre-rules window: an empty composer at the cursor splits the
        # pane, the ask is looked for in the last N non-empty rows above it,
        # the cursor's own row is read first — unless it holds a draft, which
        # is the user's sentence and not something being asked.
        rows = rows_of(nonempty(range(cursor_cut)))[-(n or 5):]
        order = [r for r in reversed(rows) if r[2] != shot.cursor]
        if shot.cursor.strip() and not cursor_composer:
            order.insert(0, (shot.cursor_y if shot.cursor_y is not None
                             else -1, shot.cursor_raw, shot.cursor))
        return Region(rows, order, cursor_composer, cursor_cut)
    if name in ("prompt_box", "above_prompt_box"):
        box = shot.box(marker)
        if box is None:
            return None
        composer = _box_composer(shot, box, marker)
        if name == "prompt_box":
            rows = rows_of(range(box[0] + 1, box[1]))
        else:
            rows = rows_of(nonempty(range(box[0])))
            rows = rows[-n:] if n else rows
        return Region(rows, list(reversed(rows)), composer, box[0])
    if name == "screen":
        idx = nonempty(range(every))
    elif name == "bottom_lines":
        idx = nonempty(range(every))[-(n or 5):]
    elif name == "after_last_rule":
        rules = [i for i, t in enumerate(text) if RULE_LINE_RE.match(t.strip())]
        if not rules:
            return None
        idx = nonempty(range(rules[-1] + 1, every))
    else:  # parse_rule_set admits nothing else
        return None
    rows = rows_of(idx)
    return Region(rows, list(reversed(rows)), cursor_composer, cursor_cut)


def _shape_menu(rows):
    """A run of at least two numbered options — a lone "1." is prose — or
    None. An option too long for the pane wraps onto rows indented past its
    own digit, and those rows must not break the run: that is how "3. No"
    went missing from a dialog whose second choice needed two lines."""
    run: list[tuple[int, str, bool, str]] = []
    indent = -1
    for i, _, line in [*rows, (-1, "", "")]:
        m = PROMPT_MENU_RE.match(line)
        if m:
            run.append((i, m.group(2), bool(m.group(1)), line))
            indent = len(line) - len(line.lstrip())
            continue
        if run and line.strip() and len(line) - len(line.lstrip()) > indent:
            continue
        if len(run) >= 2:
            marked = next((ln for _, _, sel, ln in run if sel), run[0][3])
            return {"options": [d for _, d, _, _ in run][:4],
                    "anchor": run[0][0], "line": marked}
        run = []
    return None


def _shape_chooser(rows):
    """One marked row (`❯ Yes, I trust this folder`) with an unmarked sibling
    under it, or None. Exactly one: Claude Code lists messages queued behind
    a running turn with the same glyph on every one of them."""
    marked = [pos for pos, (_, _, line) in enumerate(rows)
              if PROMPT_SEL_RE.match(line)]
    if len(marked) != 1:
        return None
    pos = marked[0]
    sibling = rows[pos + 1][2] if pos + 1 < len(rows) else ""
    if not strip_chrome(sibling):
        return None
    return {"anchor": rows[pos][0], "line": rows[pos][2]}


def _cond_holds(cond: dict, region: Region, found: dict) -> bool:
    """Whether `cond` holds over `region`; what it matched goes in `found`
    (the first line a line_regex hit, in reading order, and the shape)."""
    body = "\n".join(line for _, _, line in region.rows)
    lower = body.lower()
    if "contains" in cond and not all(s in lower for s in cond["contains"]):
        return False
    if "regex" in cond and not all(p.search(body) for p in cond["regex"]):
        return False
    if "line_regex" in cond:
        hit = next((line for _, _, line in region.order
                    if any(p.search(line) for p in cond["line_regex"])), None)
        if hit is None:
            return False
        found.setdefault("match", hit)
    if "shape" in cond:
        shape = cond["shape"]
        if shape == "menu":
            got = _shape_menu(region.rows)
        elif shape == "chooser":
            got = _shape_chooser(region.rows)
        elif shape == "draft":
            got = region.composer or None
        else:  # empty_composer
            got = "" if region.composer == "" else None
        if got is None:
            return False
        found.setdefault("shape", got)
    if "all" in cond and not all(_cond_holds(c, region, found)
                                 for c in cond["all"]):
        return False
    if "any" in cond and not any(_cond_holds(c, region, found)
                                 for c in cond["any"]):
        return False
    if "not" in cond and any(_cond_holds(c, region, {}) for c in cond["not"]):
        return False
    return True


def _verdict(rule: Rule, shot: PaneShot, region: Region,
             found: dict) -> tuple[str, list[str], str]:
    """(kind, options, line) for a rule that matched."""
    shape = found.get("shape")
    if rule.verdict == "prompt":
        options = ["y", "n"]
    elif rule.verdict == "menu" and isinstance(shape, dict):
        options = shape["options"]
    else:
        options = []
    line = ""
    if rule.quote == "match":
        line = found.get("match", "").strip()
    elif rule.quote == "question":
        if isinstance(shape, dict):
            anchor, fallback = shape["anchor"], shape["line"]
        else:
            anchor = shot.cursor_y if shot.cursor_y is not None else len(
                shot.text)
            fallback = shot.cursor
        line = strip_chrome(question_above(shot.text, anchor, fallback))
    elif rule.quote == "last_said":
        line = (last_substantive(shot.text[:region.cut])
                or "ready for your next message")
    elif rule.quote == "cursor":
        line = shot.cursor.strip()
    elif rule.quote == "title":
        line = strip_chrome(shot.title)
    return rule.verdict, options, line


def classify_shot(shot: PaneShot,
                  sets: dict[str, RuleSet] | None = None
                  ) -> tuple[str, list[str], str, str]:
    """(kind, options, line, rule) for one capture: the agent's own rules
    first, then the generic ones. `rule` is "<file>:<rule id>", or "" when
    nothing matched and the pane reads quiet."""
    sets = agent_rules() if sets is None else sets
    agents = [rs for rs in sets.values() if rs.id != "generic"]
    if shot.cmd in SHELL_COMMANDS:
        chosen = []
    else:
        chosen = ([rs for rs in agents if shot.cmd in rs.commands]
                  or agents)
    if "generic" in sets:
        chosen.append(sets["generic"])
    for rs in chosen:
        for rule in rs.rules:
            region = _region(shot, rule, rs.composer)
            if region is None or not region.rows:
                continue
            found: dict = {}
            if _cond_holds(rule.cond, region, found):
                return (*_verdict(rule, shot, region, found),
                        f"{rs.id}:{rule.id}")
    return "quiet", [], "", ""


def detect_prompt(lines: list[str], cursor_line: str = "", title: str = "",
                  cmd: str = "", cursor_y: int | None = None
                  ) -> tuple[str, list[str], str]:
    """What the pane is doing, read by the agent rules. Pure — table-tested.

    `lines` is the visible pane, newest last, and `cursor_line` the row the
    cursor sits on; both may carry the colour escapes a `-e` capture keeps,
    which only the composer shapes read (see composer_text). `cursor_y`, when
    known, says which row that is; without it the last row equal to
    `cursor_line` is taken.

    Returns (kind, options, line): kind "prompt" (a y/n question, options
    ["y","n"]), "menu" (a numbered chooser, options its digits), "waiting" (a
    question with nothing tappable), "ready" (an empty composer: the program
    has stopped talking, with `line` the last thing it said), "drafting" (a
    composer with a half-typed message in it), "fresh" (an agent that has
    not answered anything yet: its startup screen, or /clear), "working" (the
    agent says it is still at it — a spinner in its title) or "quiet" (no
    shape at all).
    `line` is the text that becomes the notification body.
    """
    if cursor_y is None and cursor_line:
        cursor_y = next((i for i in range(len(lines) - 1, -1, -1)
                         if lines[i] == cursor_line), None)
    shot = PaneShot(raw=list(lines), text=[strip_sgr(x) for x in lines],
                    cursor_y=cursor_y, cursor_raw=cursor_line,
                    title=title or "", cmd=cmd or "")
    return classify_shot(shot)[:3]


def capture_pane_state(name: str) -> dict | None:
    """The session's active pane exactly as it is on screen: rows, the
    cursor's row, the title and the command, from two tmux calls.

    Colours and all (`-e`), because Claude Code's composer placeholder is only
    distinguishable from a typed draft by its dimness. Without `-S`, so the
    capture is exactly pane_height rows and the cursor's row is simply
    lines[cursor_y]: a capture carrying scrollback is history plus screen, and
    no arithmetic recovers which row the cursor is on once it has been
    truncated to a fixed count. The title goes last because it is the one
    field that may itself hold a tab.
    """
    rc, out = tmux("list-panes", "-t", f"={name}", "-f", "#{pane_active}",
                   "-F", "#{pane_id}\t#{cursor_y}\t#{pane_current_command}"
                   "\t#{pane_title}")
    if rc != 0 or not out.strip():
        return None
    parts = out.strip("\n").splitlines()[0].split("\t", 3)
    rc, out = tmux("capture-pane", "-p", "-e", "-t", parts[0])
    if rc != 0:
        return None
    lines = out.splitlines()
    try:
        y = int(parts[1])
    except (IndexError, ValueError):
        y = None
    if y is not None and not 0 <= y < len(lines):
        y = None
    return {"lines": lines, "cursor_y": y,
            "cursor_line": lines[y] if y is not None else "",
            "cmd": parts[2] if len(parts) > 2 else "",
            "title": parts[3] if len(parts) > 3 else ""}


def capture_visible(name: str) -> tuple[list[str], str]:
    """The session's active pane as on screen, and the cursor's own row."""
    st = capture_pane_state(name)
    if st is None:
        return [], ""
    return st["lines"], st["cursor_line"]


def classify_session(name: str) -> tuple[str, list[str], str]:
    """Read the session's visible pane once and run the agent rules over it.

    Called only on a busy→idle transition (and again each quiet tick while
    the verdict is "working"), so its two tmux calls are paid per episode,
    not per tick.
    """
    st = capture_pane_state(name)
    if st is None:
        return "quiet", [], ""
    shot = PaneShot(raw=st["lines"], text=[strip_sgr(x) for x in st["lines"]],
                    cursor_y=st["cursor_y"], cursor_raw=st["cursor_line"],
                    title=st["title"], cmd=st["cmd"])
    kind, options, line, rule = classify_shot(shot)
    if kind != "working":  # re-read every quiet tick; logged once it settles
        log(f"watch classify session={name} cmd={st['cmd']} kind={kind} "
            f"rule={rule or '-'}")
    return kind, options, line


def watch_panes() -> list[dict]:
    """Every window's active pane across all sessions, parsed.

    One subprocess for the whole server. The pane_active filter is a format
    field tested here rather than `list-panes -f`, which tmux 3.0a does not
    have — same workaround capture_history uses.
    """
    rc, out = tmux(
        "list-panes", "-a", "-F",
        "#{pane_active}\t#{window_active}\t#{session_name}"
        "\t#{window_activity}\t#{window_bell_flag}\t#{alternate_on}"
        "\t#{pane_current_command}\t#{pane_id}\t#{pane_current_path}"
        "\t#{pane_pid}",
    )
    if rc != 0:
        return []
    panes = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 7 or parts[0] != "1":
            continue
        try:
            activity = int(parts[3] or 0)
        except ValueError:
            activity = 0
        panes.append({
            "session": parts[2],
            "activity": activity,
            "bell": parts[4] == "1",
            "alt": parts[5] == "1",
            "cmd": parts[6],
            "window_active": parts[1] == "1",
            "pane": parts[7] if len(parts) > 7 else "",
            # The folder session restore records (restore_rows).
            "cwd": parts[8] if len(parts) > 8 else "",
            # The shell's pid, for the restore record's resume lookup.
            "pid": parts[9] if len(parts) > 9 else "",
        })
    return panes


def _watch_notify(row: dict, w: WatchState, mono: float,
                  kind: str, body: str, sig: str = "") -> list[dict]:
    """The push event this moment has earned, or [] — the @notify opt-in, the
    per-session gap and the repeat-signature guard are enforced here, in one
    place.

    `sig` identifies what this notification would say. An idle episode that
    would say exactly what the last one said is not news — an agent's TUI
    redraws its footer every second or two, so a redraw pause reads as a whole
    busy→idle episode and the same "waiting" would otherwise go out forever.
    A skipped send is not a send: it must not consume the gap either, or the
    one notification that does have something new to say lands inside the gap
    of a repeat that was never delivered. Passing no signature (the bell) opts
    out of the guard entirely — a program ringing twice means it twice.
    """
    if row["notify"] == "off":
        return []
    if sig and sig == w.fired_sig:
        log(f"watch skip session={row['name']} kind={kind} (same as last)")
        return []
    if w.notified_at is not None and mono - w.notified_at < NOTIFY_GAP_S:
        return []
    w.notified_at = mono
    if sig:
        w.fired_sig = sig
    log(f"watch notify session={row['name']} kind={kind} body={body[:60]!r}")
    payload = {
        "title": row["alias"] or row["name"],
        "body": body,
        "tag": "ptui-" + row["name"],
        "session": row["name"],
        "kind": kind,
    }
    # Quiet mode rides in the payload: sw.js hands it to showNotification's
    # `silent`, and the ntfy transport lowers its priority.
    if row["notify"] == "quiet":
        payload["silent"] = True
    return [{"kind": "push", "session": row["name"], "payload": payload}]


def watch_update(rows: list[dict], panes: list[dict], now: float, mono: float,
                 classify=None) -> list[dict]:
    """Advance every session's state machine one tick.

    `rows` is session_rows(), `panes` watch_panes(); `now` is epoch seconds
    (the clock #{window_activity} is on) and `mono` a monotonic clock for
    notification spacing — both parameters so tests can drive the machine
    without patching time. Returns the tick's events: {"kind": "ws", ...} for
    prompt control frames and {"kind": "push", ...} for notifications.

    The rules, as decided: BUSY while output is younger than IDLE_S; a
    busy→idle transition reads the pane once and classifies it, either after
    an episode of at least MIN_BUSY_S or, whatever its length, while a program
    still holds the pane; one notification per idle episode, re-armed when
    activity advances, never closer than NOTIFY_GAP_S per session; an empty
    composer ("ready") additionally wants READY_MIN_BUSY_S of work behind it,
    and a composer being typed into never notifies at all; a bell edge fires
    immediately regardless of idle state; nothing is suppressed for being
    attached — @notify (default off) is the volume control. One refinement
    the sleep-then-done case forces: an idle
    transition below the MIN_BUSY_S gate closes the episode only when the
    pane is back at a shell. A non-shell command that is producing no output
    (`sleep 30`) keeps its episode open, so the episode spans the quiet run
    and the eventual "finished" clears the gate. Two from herdr: a "working"
    verdict (the agent's title still spins) is not an idle episode, so the
    pane is read again next tick; and a session whose active pane changed is
    first sight again, so a restored or switched-to pane repainting an old
    conversation never reads as a fresh "done".
    """
    if classify is None:
        classify = classify_session
    events: list[dict] = []

    # Group members share their windows, so the same activity shows under
    # every member's name; only the representative's rows are read. Activity
    # is the max across the session's windows; the command is the active
    # window's, since that pane is what a classification would capture.
    per: dict[str, dict] = {}
    for pane in panes:
        agg = per.setdefault(pane["session"], {"activity": 0, "bell": False,
                                               "cmd": "", "pane": ""})
        agg["activity"] = max(agg["activity"], pane["activity"])
        agg["bell"] = agg["bell"] or pane["bell"]
        if pane["window_active"]:
            agg["cmd"] = pane["cmd"]
            agg["pane"] = pane.get("pane", "")

    seen = set()
    for row in rows:
        if not row["representative"]:
            continue
        name = row["name"]
        agg = per.get(name)
        if agg is None:
            continue
        seen.add(name)
        busy = (now - agg["activity"]) < IDLE_S

        w = WATCHER.get(name)
        gap = None
        if w is not None and agg["pane"] and w.pane and agg["pane"] != w.pane:
            # Another pane now fronts the session: a restored session, a
            # respawned pane, a window switch. Its screen is new to the
            # watcher, so this is first sight again — the open episode
            # belonged to the old pane, and whatever the new one shows (an
            # agent repainting a conversation that finished long ago) is not
            # news. Only the spacing between pushes carries over.
            log(f"watch pane changed session={name} {w.pane} -> "
                f"{agg['pane']}: baseline")
            if w.prompt is not None:
                events.append({"kind": "ws", "session": name, "payload":
                               {"type": "prompt", "options": [], "line": ""}})
            gap = w.notified_at
            w = None
        if w is None:
            # First sight is baseline only: whatever happened before this
            # server was watching is not something to notify about.
            w = WATCHER[name] = WatchState(
                last_activity=agg["activity"], cmd=agg["cmd"],
                bell=agg["bell"], state="active" if busy else "idle",
                notified_at=gap, pane=agg["pane"])
            if busy:
                w.busy_started = agg["activity"]
                if agg["cmd"] and agg["cmd"] not in SHELL_COMMANDS:
                    w.episode_cmd = agg["cmd"]
            continue

        # A bell is the program explicitly asking for attention — it fires on
        # the rising edge, whatever the idle state says.
        if agg["bell"] and not w.bell:
            events.extend(_watch_notify(row, w, mono, "bell", "rang the bell"))
        w.bell = agg["bell"]

        if agg["activity"] > w.last_activity:
            # Output resumed: re-arm, open an episode if none is running, and
            # clear the prompt frame the previous prompt published.
            w.fired = False
            if not w.busy_started:
                w.busy_started = agg["activity"]
                w.episode_cmd = ""
            if w.prompt is not None:
                events.append({"kind": "ws", "session": name, "payload":
                               {"type": "prompt", "options": [], "line": ""}})
                w.prompt = None
            w.last_activity = agg["activity"]

        if w.busy_started and agg["cmd"] and agg["cmd"] not in SHELL_COMMANDS:
            w.episode_cmd = agg["cmd"]
        w.cmd = agg["cmd"]

        if busy:
            w.state = "active"
        elif w.busy_started and not w.fired:
            # The busy→idle transition — the one moment the pane is read. Once
            # per episode: a pane nobody has written to since cannot have
            # started saying something else, and the read costs two tmux calls.
            episode = w.last_activity - w.busy_started
            # A program still holding the pane is read however short the
            # episode was, because a permission dialog three seconds into a
            # tool call is exactly the thing worth pushing. A pane back at a
            # shell keeps the old cheap rule, so no `ls` costs a capture-pane.
            if episode >= MIN_BUSY_S or (agg["cmd"]
                                         and agg["cmd"] not in SHELL_COMMANDS):
                kind, options, line = classify(name)
                if kind == "working":
                    # The agent says it is still at work (a spinner in its
                    # title) though the pane went quiet — a long think, a slow
                    # tool. Not an idle episode yet: the episode stays open
                    # and the pane is read again next tick.
                    w.state = "active"
                    continue
                if kind in ("prompt", "menu", "waiting", "ready", "drafting",
                            "fresh"):
                    # Only a real question is "needs input". An agent sitting
                    # at an empty composer is done, which is worth saying but
                    # not worth answering, and a half-typed draft is a human at
                    # the keyboard — neither is a badge anyone should be
                    # chasing.
                    asks = kind in ("prompt", "menu", "waiting")
                    w.state = ("waiting" if asks
                               else "ready" if kind == "ready" else "idle")
                    # Only a real question carries answers. "ready" and
                    # "drafting" publish the empty frame instead ("no longer
                    # waiting"; the client ignores prompt frames) — but
                    # w.prompt still has to hold it, or the `w.prompt is None`
                    # branch below would drop the badge back to idle on the
                    # very next tick.
                    w.prompt = {"type": "prompt",
                                "options": options if asks else [],
                                "line": line if asks else ""}
                    events.append({"kind": "ws", "session": name,
                                   "payload": dict(w.prompt)})
                    if asks:
                        body = line or "waiting for input"
                        events.extend(_watch_notify(
                            row, w, mono, "waiting", body,
                            sig=f"{kind}\x00{line}"))
                    elif kind == "ready" and episode >= READY_MIN_BUSY_S:
                        # The composer is empty, so nothing the user types can
                        # move this signature — only the agent producing new
                        # output can, which is also what re-arms "done" for
                        # someone who answered at the physical keyboard.
                        events.extend(_watch_notify(
                            row, w, mono, "ready", line,
                            sig=f"ready\x00{line}"))
                    # "drafting" is a human mid-sentence, "fresh" an agent
                    # that has not answered anything yet (startup, /clear):
                    # badge and frame only.
                else:
                    w.state = "idle"
                    # A finished run is not a question, so these two keep the
                    # original episode floor: reading the pane earlier must not
                    # make "finished" and "went quiet" any chattier.
                    if episode >= MIN_BUSY_S:
                        if w.episode_cmd and agg["cmd"] in SHELL_COMMANDS:
                            body = f"{w.episode_cmd} finished"
                            events.extend(_watch_notify(
                                row, w, mono, "finished", body,
                                sig=f"finished\x00{body}"))
                        elif agg["cmd"] and agg["cmd"] not in SHELL_COMMANDS:
                            events.extend(_watch_notify(
                                row, w, mono, "quiet",
                                "went quiet — may need input",
                                sig="quiet\x00went quiet — may need input"))
                        # Plain shell output that merely stopped: nothing.
                w.fired = True
                # Reading the pane is not the same as closing the episode: a
                # short episode with a program still in the pane keeps its
                # start, so the `sleep 30` refinement below survives being
                # classified — the next burst of output re-arms w.fired and the
                # eventual "finished" still spans the whole run.
                if episode >= MIN_BUSY_S or agg["cmd"] in SHELL_COMMANDS:
                    w.busy_started = 0.0
                    w.episode_cmd = ""
            elif agg["cmd"] in SHELL_COMMANDS:
                # Too brief to mean anything and nothing left running.
                w.state = "idle"
                w.busy_started = 0.0
                w.episode_cmd = ""
            else:
                # Quiet, but a program still holds the pane (`sleep 30`): the
                # episode stays open — see the docstring.
                w.state = "idle"
        elif w.prompt is None:
            w.state = "idle"

    # Sessions that vanished take their state with them.
    for name in list(WATCHER):
        if name not in seen:
            del WATCHER[name]
    return events


def watch_tick_sync() -> list[dict]:
    """One whole tick, run off-loop: poll, update, dispatch the transports.

    Push and ntfy are blocking HTTP and this already runs in a worker thread,
    so they are sent here; the WS prompt frames are returned instead, because
    an Attachment's queue belongs to the event loop.
    """
    rows, panes = session_rows(), watch_panes()
    events = watch_update(rows, panes, time.time(), time.monotonic())
    ws_events = []
    for event in events:
        if event["kind"] == "push":
            dispatch_notification(event["payload"])
        else:
            ws_events.append(event)
    # After the dispatch, and on its own: a restore record that fails to
    # write must not cost the tick its notifications.
    try:
        restore_track(rows, panes)
    except Exception as e:  # noqa: BLE001
        log(f"restore error: {e!r}")
    return ws_events


def notify_session_views(session: str, text: str) -> None:
    """Queue one control frame for every view attached to `session`.

    Live views only: a lingering attachment has no socket to put a frame on,
    and its drain would throw it away anyway.
    """
    for att in list(ATTACHED.values()):
        if att.live and att.session == session:
            att.notify(text)


async def watcher_loop() -> None:
    while True:
        try:
            for event in await asyncio.to_thread(watch_tick_sync):
                notify_session_views(event["session"],
                                     json.dumps(event["payload"]))
        except Exception as e:  # noqa: BLE001 — the watcher outlives any tick
            log(f"watcher error: {e!r}")
        await asyncio.sleep(POLL_S)


# ---------------------------------------------------------------------------
# Session restore
# ---------------------------------------------------------------------------
# Sessions are tmux sessions, and a service restart keeps them (KillMode=
# process), but a reboot, a power cut or a dead tmux server takes every one.
# The watcher's tick keeps a record of what is open under which tmux server
# (live.json); when the server it was recorded under is gone, those rows become
# restore offers (pending.json), and the list offers to bring them back under
# their old names, folders, alias, notify mode and place, with the output they
# last showed replayed above the new prompt.
#
# The server's identity is what tells a deliberate end from a lost server: a
# session that vanishes while the server it lived on is still the same one was
# killed or exited on purpose and is simply forgotten. A hand kill of the last
# session ends the server too, and reads as a loss; the card's Dismiss is the
# answer to that one. A global session-closed hook could mark the deliberate
# ends, but tmux never runs it for the session whose close ends the server,
# which is the one case it would be needed for.

RESTORE_DIR = Path.home() / ".pockettui" / "restore"

# A session's scrollback is saved once its #{window_activity} stamp has moved
# since the last save and then held still for a whole tick, so a burst of
# output is captured once, after it ends; while the stamp keeps moving it is
# saved at most this often. One capture is ~20 ms and a few dozen KB, so never
# on a tick where nothing changed.
RESTORE_SAVE_EVERY_S = 60.0

# Ticks in a row that must find no server before the record counts as lost.
# One unanswered display-message is more often a slow tmux than a dead one.
RESTORE_GONE_TICKS = 2

# The shutdown save's whole budget: a service stop must not wait on a tmux
# that is itself going down.
RESTORE_SHUTDOWN_S = 3.0

# Fields a record row carries, in the order the files hold them.
RESTORE_FIELDS = ("name", "sid", "alias", "notify", "order", "cwd", "command",
                  "resume", "last_cmd")

# Shells: a pane whose foreground program is one of them has no command line
# worth typing back after a restore.
RESTORE_SHELLS = frozenset({"zsh", "bash", "fish", "sh", "dash", "ksh", "tcsh"})

# The longest command line recorded to be typed back at a restore; a longer
# one is not recorded rather than typed cut short.
RESTORE_CMD_MAX = 2000

# The start command of a restored session that had output saved: print the
# saved frame (and the separator Python appended to it) into the pane, so it
# lands in tmux's own history where scrolling and search reach it, delete the
# file, then become the login shell a plain new-session would have started.
RESTORE_PRINT_SH = 'cat -- "$1"; rm -f -- "$1"; exec "$2" -l'

RESTORE_LOCK = threading.RLock()

# The agents a restored session resumes, by process name: the name the card
# gives it, the command that resumes one conversation by its id, and the
# fallback, the latest conversation in the folder, for when no id was found.
# Two panes in one repo would both get the same latest conversation, so the
# id is what the record aims for (restore_resume_for).
RESTORE_RESUME = {
    "claude": ("Claude Code", "claude --resume {id}", "claude --continue"),
    "codex": ("Codex", "codex resume {id}", "codex resume --last"),
}

# Session ids as both agents write them; anything else in a file we read is
# never typed at a prompt.
RESTORE_ID_RE = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")

# Codex keeps its rollout file open while it runs:
# ~/.codex/sessions/YYYY/MM/DD/rollout-<timestamp>-<uuid>.jsonl.
RESTORE_CODEX_ROLLOUT_RE = re.compile(
    r"/rollout-[^/]*-(" + RESTORE_ID_RE.pattern + r")\.jsonl$")

# A Codex started on a given conversation names it on its command line: our
# own restore types `codex resume <id>`.
RESTORE_CODEX_ARG_RE = re.compile(
    r"(?:^|\s)(?:resume|--session-id)[\s=]+(" + RESTORE_ID_RE.pattern + r")(?:\s|$)")

# Codex 0.159+ keeps its rollouts open in a shared app-server daemon, not in
# the TUI, so a TUI's conversation is found by its rollout's first line: the
# session_meta whose cwd is the pane's and whose timestamp falls this soon
# after the process started (seconds; 2 s of slack before, for ps's
# whole-second start time).
RESTORE_CODEX_META_WINDOW_S = 30
RESTORE_CODEX_META_SLACK_S = 2
RESTORE_CODEX_SCAN_MAX = 300
RESTORE_CODEX_LINE_MAX = 256 * 1024

# The two files as last read or written, keyed by the directory they belong
# to so a test that moves RESTORE_DIR gets its own. "gone" counts the
# consecutive ticks that found no server; RESTORE_SCHEDULE are the save
# schedule, per session, this process: "seen" the activity stamp the last tick
# found, "covered" the newest stamp the last save is sure to hold, "tried" the
# time of the last capture attempt.
_RESTORE: dict = {"dir": None}
RESTORE_SCHEDULE = ("seen", "covered", "tried")


def restore_state() -> dict:
    """The in-memory record, loaded from RESTORE_DIR on first use."""
    if _RESTORE.get("dir") != RESTORE_DIR:
        live = _restore_read("live.json")
        pending = _restore_read("pending.json")
        _RESTORE.clear()
        _RESTORE.update({
            "dir": RESTORE_DIR,
            "live": {"server": live.get("server") or None,
                     "sessions": [r for r in live.get("sessions", [])
                                  if isinstance(r, dict) and r.get("name")]},
            "pending": [r for r in pending.get("sessions", [])
                        if isinstance(r, dict) and r.get("name")],
            "gone": 0, **{key: {} for key in RESTORE_SCHEDULE},
        })
    return _RESTORE


def _restore_read(name: str) -> dict:
    try:
        data = json.loads((RESTORE_DIR / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _restore_write(name: str, data: dict) -> None:
    """Write one record file whole, and only when its content changed."""
    p = RESTORE_DIR / name
    raw = json.dumps(data, indent=1, sort_keys=True).encode("utf-8")
    try:
        if p.read_bytes() == raw:
            return
    except OSError:
        pass
    try:
        RESTORE_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write(p, raw, None)
    except OSError as e:
        log(f"restore: could not write {name}: {e}")


def _restore_save_live(st: dict) -> None:
    _restore_write("live.json", st["live"])


def _restore_save_pending(st: dict) -> None:
    _restore_write("pending.json", {"sessions": st["pending"]})


def restore_hist(name: str, kind: str = "ansi") -> Path:
    """The scrollback file for a session name: .ansi while it is live, .lost
    while it is a restore offer, .print from a restore until the restored
    pane's start command has printed it. A hash keeps any two names apart; the
    readable prefix is only for whoever lists the folder."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:40]
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
    return RESTORE_DIR / "hist" / f"{digest}-{safe}.{kind}"


def _restore_unlink(name: str, *kinds: str) -> None:
    for kind in kinds:
        try:
            restore_hist(name, kind).unlink()
        except OSError:
            pass


def tmux_server_identity() -> str | None:
    """Which tmux server is running, as "pid:start_time", or None when none is.

    The pid alone could be reused by a later server after a reboot; the start
    time cannot. A tmux that leaves the start time empty is identified by its
    pid alone.
    """
    rc, out = tmux("display-message", "-p", "#{pid}\t#{start_time}")
    if rc != 0:
        return None
    pid, _, started = out.strip().partition("\t")
    if not pid.isdigit():
        return None
    return f"{pid}:{started.strip()}" if started.strip() else pid


def restore_process_tree() -> dict[int, list[tuple[int, str]]]:
    """Every process's children as (pid, name), from one portable ps. The
    name is comm's basename: macOS prints the full path there."""
    try:
        out = subprocess.run(["ps", "-eo", "pid=,ppid=,comm="],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    kids: dict[int, list[tuple[int, str]]] = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        kids.setdefault(int(parts[1]), []).append(
            (int(parts[0]), os.path.basename(parts[2].strip())))
    return kids


def restore_open_files(pid: int) -> list[str]:
    """The paths a process holds open: /proc on Linux, lsof elsewhere."""
    fd_dir = Path(f"/proc/{pid}/fd")
    if fd_dir.is_dir():
        paths = []
        try:
            for fd in fd_dir.iterdir():
                try:
                    paths.append(os.readlink(fd))
                except OSError:
                    pass
        except OSError:
            pass
        return paths
    try:
        out = subprocess.run(["lsof", "-p", str(pid), "-Fn"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line[1:] for line in out.splitlines() if line.startswith("n")]


def _restore_ps(pid: int, field: str) -> str:
    try:
        return subprocess.run(["ps", "-o", f"{field}=", "-p", str(pid)],
                              capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _restore_etime(text: str) -> int | None:
    """Seconds from ps etime's [[dd-]hh:]mm:ss, or None."""
    m = re.fullmatch(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)", text.strip())
    if not m:
        return None
    d, h, mi, sec = (int(g or 0) for g in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + sec


def restore_proc_info(pid: int) -> tuple[str, float | None]:
    """A process's command line and its start time (epoch seconds, to the
    second), or ("", None). /proc on Linux, ps elsewhere; etimes is Linux's,
    etime the portable spelling macOS has."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        args = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        args = _restore_ps(pid, "args")
    age = _restore_ps(pid, "etimes")
    secs = int(age) if age.isdigit() else _restore_etime(_restore_ps(pid, "etime"))
    return args, (time.time() - secs if secs is not None else None)


def _restore_iso_utc(text) -> float | None:
    """Epoch seconds from session_meta's "2026-11-07T07:10:13.612Z"."""
    m = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(\.\d+)?Z",
                     text if isinstance(text, str) else "")
    if not m:
        return None
    whole = calendar.timegm(tuple(int(g) for g in m.groups()[:6]))
    return whole + float(m.group(7) or 0)


def restore_codex_meta_id(home: Path, cwd: str, started: float) -> str:
    """The Codex conversation that began in `cwd` just after `started`: the
    rollout whose first line, its session_meta, has that cwd and the timestamp
    closest after the start within RESTORE_CODEX_META_WINDOW_S. Only the day
    folders around the start are listed, and only first lines read."""
    root = home / ".codex" / "sessions"
    days = sorted({time.strftime("%Y/%m/%d", conv(t))
                   for t in (started - 86400, started,
                             started + RESTORE_CODEX_META_WINDOW_S)
                   for conv in (time.localtime, time.gmtime)}, reverse=True)
    files = []
    for day in days:
        try:
            files += sorted((root / day).glob("rollout-*.jsonl"), reverse=True)
        except OSError:
            pass
    want = cwd.rstrip("/") or "/"
    best, best_dt = "", None
    for f in files[:RESTORE_CODEX_SCAN_MAX]:
        try:
            with open(f, "rb") as fh:
                line = fh.readline(RESTORE_CODEX_LINE_MAX)
            meta = json.loads(line)
        except (OSError, ValueError):
            continue
        payload = meta.get("payload") if isinstance(meta, dict) else None
        if meta.get("type") != "session_meta" or not isinstance(payload, dict):
            continue
        sid, at = payload.get("id"), _restore_iso_utc(payload.get("timestamp"))
        mcwd = payload.get("cwd")
        if (not isinstance(sid, str) or not RESTORE_ID_RE.fullmatch(sid)
                or at is None or not isinstance(mcwd, str)
                or (mcwd.rstrip("/") or "/") != want):
            continue
        dt = at - started
        if (-RESTORE_CODEX_META_SLACK_S <= dt <= RESTORE_CODEX_META_WINDOW_S
                and (best_dt is None or abs(dt) < abs(best_dt))):
            best, best_dt = sid, dt
    return best


def restore_session_id(agent: str, pid: int, home: Path | None = None,
                       open_files=restore_open_files, cwd: str = "",
                       parent: int | None = None, proc_info=None) -> str:
    """The conversation id the agent process `pid` is in, or "". Claude Code
    writes ~/.claude/sessions/<pid>.json with its sessionId. Codex is asked,
    in order: its command line (or its `parent` wrapper's) naming the id, the
    rollout that began in the pane's `cwd` just after it started, and the
    rollout it holds open, the id ending the file's name."""
    if agent == "claude":
        home = Path.home() if home is None else home
        try:
            data = json.loads((home / ".claude" / "sessions" / f"{pid}.json")
                              .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        sid = data.get("sessionId") if isinstance(data, dict) else None
        return sid if isinstance(sid, str) and RESTORE_ID_RE.fullmatch(sid) else ""
    if agent == "codex":
        started = None
        for i, p in enumerate([pid] + ([parent] if parent else [])):
            args, at = (proc_info or restore_proc_info)(p)
            m = RESTORE_CODEX_ARG_RE.search(args)
            if m:
                return m.group(1)
            if i == 0:
                started = at
        if cwd and started is not None:
            sid = restore_codex_meta_id(
                Path.home() if home is None else home, cwd, started)
            if sid:
                return sid
        found = [(path, m.group(1)) for path in open_files(pid)
                 for m in [RESTORE_CODEX_ROLLOUT_RE.search(path)] if m]
        if found:
            # More than one open is a process serving several threads; the
            # one written last is the conversation on show.
            def written(item):
                try:
                    return os.stat(item[0]).st_mtime
                except OSError:
                    return 0.0
            return max(found, key=written)[1]
    return ""


def restore_agent_under(pane_pid: str, tree: dict,
                        names=RESTORE_RESUME) -> tuple[str, int, int] | None:
    """The agent running under a pane's shell, as (name, pid, parent pid): the
    nearest descendant with one of `names`, or None."""
    if not pane_pid.isdigit():
        return None
    queue = [int(pane_pid)]
    seen = set(queue)
    while queue:
        pid = queue.pop(0)
        for child, name in tree.get(pid, []):
            if child in seen:
                continue
            seen.add(child)
            if name in names:
                return name, child, pid
            queue.append(child)
    return None


def restore_resume_for(pane_pid: str, tree: dict, home: Path | None = None,
                       open_files=restore_open_files, cwd: str = "",
                       proc_info=None) -> str:
    """The command that resumes the agent running under a pane's shell, by its
    conversation id, or by the folder's latest conversation when no id was
    found; "" when no agent runs there."""
    found = restore_agent_under(pane_pid, tree)
    if found is None:
        return ""
    name, pid, parent = found
    _, exact, latest = RESTORE_RESUME[name]
    sid = restore_session_id(name, pid, home, open_files, cwd, parent, proc_info)
    return exact.format(id=sid) if sid else latest


def restore_cmdline(pid: int) -> str:
    """A process's command line, quoted so the shell reads back the same
    arguments: /proc on Linux, ps's args (already one string) elsewhere."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return _restore_ps(pid, "args")
    argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0")]
    while argv and argv[-1] == "":
        argv.pop()
    return shlex.join(argv)


def restore_last_cmd(pane_pid: str, tree: dict, command: str,
                     cmdline=None) -> str:
    """The command line of the program in front of a pane's shell, to be
    typed back (never run) at a restore, or "": the shell's child named as
    tmux names the pane's program, or its only child. Nothing for a shell in
    front, for a line holding a control character (a newline would run it)
    and for one longer than RESTORE_CMD_MAX."""
    if not pane_pid.isdigit() or not command or command in RESTORE_SHELLS:
        return ""
    kids = tree.get(int(pane_pid), [])
    pick = [pid for pid, name in kids if name == command]
    if not pick and len(kids) == 1:
        pick = [kids[0][0]]
    if not pick:
        return ""
    line = (cmdline or restore_cmdline)(pick[0]).strip()
    if (not line or len(line) > RESTORE_CMD_MAX
            or any(ord(c) < 32 or ord(c) == 127 for c in line)):
        return ""
    return line


def restore_rows(rows: list[dict], panes: list[dict]) -> list[dict]:
    """The record rows for the sessions the list shows: no device views, no
    update session (it ends itself), each with its active window's folder and
    command from watch_panes."""
    front = {p["session"]: p for p in panes if p.get("window_active")}
    out = []
    for row in rows:
        if (not row["representative"] or row.get("view")
                or row["name"] == UPDATE_SESSION):
            continue
        pane = front.get(row["name"], {})
        out.append({
            "name": row["name"], "sid": row["sid"], "alias": row["alias"],
            "notify": row["notify"], "order": row["order"],
            "cwd": pane.get("cwd", ""), "command": pane.get("cmd", ""),
            # The shell's pid, for restore_resume_for, and the window's
            # activity stamp, for the save schedule; neither is recorded.
            "pid": pane.get("pid", ""),
            "activity": pane.get("activity") if pane else None,
        })
    return out


def _restore_lose(st: dict, now: float) -> None:
    """Move every live row to the offers; a newer row replaces an older offer
    of the same name, scrollback included."""
    lost = st["live"]["sessions"]
    if not lost:
        return
    names = {r["name"] for r in lost}
    st["pending"] = [r for r in st["pending"] if r["name"] not in names]
    for r in lost:
        src = restore_hist(r["name"], "ansi")
        try:
            os.replace(src, restore_hist(r["name"], "lost"))
        except OSError:
            _restore_unlink(r["name"], "lost")
        st["pending"].append({**r, "lost": int(now)})
        # A session of the same name on the new server is new to the saves.
        for key in RESTORE_SCHEDULE:
            st[key].pop(r["name"], None)
    _restore_save_pending(st)
    log(f"restore: tmux server {st['live']['server']} is gone; "
        f"{len(lost)} session(s) offered for restore: "
        + ", ".join(r["name"] for r in lost))


def restore_track(rows: list[dict], panes: list[dict],
                  now: float | None = None) -> None:
    """Bring the record up to date with one watcher tick, then save the
    scrollback of the sessions that are due.

    `rows` and `panes` are the tick's own session_rows() and watch_panes(),
    so this costs one more tmux call (the identity) plus the captures.
    """
    now = time.time() if now is None else now
    ident = tmux_server_identity()
    # A server always holds a session, so an identity with no rows, or rows
    # with no identity, is a listing that failed this tick, not news.
    if (ident is None) != (not rows):
        return
    current = restore_rows(rows, panes)
    with RESTORE_LOCK:
        st = restore_state()
        live = st["live"]
        if live["server"] and ident != live["server"]:
            if ident is None:
                st["gone"] += 1
                if st["gone"] < RESTORE_GONE_TICKS:
                    return
            _restore_lose(st, now)
            live["sessions"] = []
        st["gone"] = 0
        before = {r["name"]: r for r in live["sessions"]}
        fresh = []
        pids, cwds, cmds, stamps, changed = {}, {}, {}, {}, []
        for row in current:
            old = before.get(row["name"], {})
            pids[row["name"]] = row.pop("pid", "")
            stamps[row["name"]] = row.pop("activity", None)
            # A tick whose pane listing failed keeps the folder and command
            # it had rather than blanking them.
            if not row["cwd"] and not row["command"]:
                row["cwd"] = old.get("cwd", "")
                row["command"] = old.get("command", "")
            elif row["command"] != old.get("command"):
                changed.append(row["name"])
            row["resume"] = old.get("resume", "")
            row["last_cmd"] = old.get("last_cmd", "")
            row["saved"] = old.get("saved", 0)
            cwds[row["name"]] = row["cwd"]
            cmds[row["name"]] = row["command"]
            fresh.append(row)
        names = {r["name"] for r in fresh}
        for name in before:
            if name not in names:
                # Gone while the same server lives: ended on purpose.
                _restore_unlink(name, "ansi")
                for key in RESTORE_SCHEDULE:
                    st[key].pop(name, None)
        live["server"] = ident
        live["sessions"] = fresh
        _restore_save_live(st)
        due = []
        for row in fresh:
            name = row["name"]
            stamp = stamps.get(name)
            tried = st["tried"].get(name)
            if stamp is None:
                # No pane listed this tick: nothing is known to have moved.
                if tried is None:
                    st["tried"][name] = now
                    due.append(name)
                continue
            seen = st["seen"].get(name)
            st["seen"][name] = stamp
            moving = seen is not None and stamp != seen
            # First sight in this process; a stamp past what the last save
            # covers that held still since the last tick (a burst that has
            # ended); and a stamp still moving every RESTORE_SAVE_EVERY_S.
            if (tried is None
                    or (not moving and stamp > st["covered"].get(name, -1))
                    or (moving and now - tried >= RESTORE_SAVE_EVERY_S)):
                st["tried"][name] = now
                # The stamp is in whole seconds: output in the second the
                # capture runs may not be in it, so only stamps before that
                # second count as covered.
                st["covered"][name] = int(now) - 1
                due.append(name)
    # The resume command and the program's command line are looked up again
    # at every save point and when a session's program changes: one ps for
    # the whole tick that needs it.
    look = [n for n in dict.fromkeys(changed + due) if pids.get(n)]
    if look:
        tree = restore_process_tree()
        found = {n: (restore_resume_for(pids[n], tree, cwd=cwds.get(n, "")),
                     restore_last_cmd(pids[n], tree, cmds.get(n, "")))
                 for n in look}
        with RESTORE_LOCK:
            st = restore_state()
            for row in st["live"]["sessions"]:
                if row["name"] in found:
                    row["resume"], row["last_cmd"] = found[row["name"]]
            _restore_save_live(st)
    for name in due:
        restore_save(name, now)


def restore_save(name: str, now: float | None = None) -> bool:
    """Save one session's scrollback, screen included, to its .ansi file.

    An empty capture (a blank screen, a failed call) keeps whatever the file
    already holds. A pane on the alternate screen saves the TUI's visible
    frame, which replaces the shell output saved before it took over.
    """
    text = capture_history(name, screen=True)
    if not text.strip():
        return False
    p = restore_hist(name, "ansi")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(p, text.encode("utf-8"), None)
    except OSError as e:
        log(f"restore: could not save scrollback of {name}: {e}")
        return False
    with RESTORE_LOCK:
        st = restore_state()
        row = next((r for r in st["live"]["sessions"] if r["name"] == name),
                   None)
        if row is None:
            # Killed while the capture ran: the kill already forgot it.
            _restore_unlink(name, "ansi")
            return False
        row["saved"] = int(time.time() if now is None else now)
        _restore_save_live(st)
    return True


def restore_save_all() -> None:
    """The shutdown save: every recorded session, within RESTORE_SHUTDOWN_S,
    and nothing at all when tmux is not answering."""
    if tmux_server_identity() is None:
        return
    deadline = time.monotonic() + RESTORE_SHUTDOWN_S
    with RESTORE_LOCK:
        names = [r["name"] for r in restore_state()["live"]["sessions"]]
    for name in names:
        if time.monotonic() > deadline:
            break
        restore_save(name)


def restore_forget(name: str) -> None:
    """A session ended on purpose (the kill route): drop it at once rather
    than at the next tick, scrollback and all."""
    with RESTORE_LOCK:
        st = restore_state()
        st["live"]["sessions"] = [r for r in st["live"]["sessions"]
                                  if r["name"] != name]
        _restore_save_live(st)
        _restore_unlink(name, "ansi")


def restore_rename(old: str, new: str) -> None:
    """Carry a renamed session's record row and scrollback to its new name."""
    with RESTORE_LOCK:
        st = restore_state()
        for r in st["live"]["sessions"]:
            if r["name"] == old:
                r["name"] = new
        _restore_save_live(st)
        try:
            os.replace(restore_hist(old, "ansi"), restore_hist(new, "ansi"))
        except OSError:
            pass
        for key in RESTORE_SCHEDULE:
            if old in st[key]:
                st[key][new] = st[key].pop(old)


def restore_print_file(name: str) -> Path | None:
    """Write an offer's saved output, closed by a dim line saying when it was
    restored, to the .print file its restored pane prints at start
    (RESTORE_PRINT_SH), and return that path; None when nothing was saved."""
    try:
        text = restore_hist(name, "lost").read_text(encoding="utf-8",
                                                    errors="replace")
    except OSError:
        return None
    text = text.rstrip("\n")
    if not text.strip():
        return None
    when = time.strftime("%Y-%m-%d %H:%M")
    p = restore_hist(name, "print")
    try:
        atomic_write(p, (text + "\n\x1b[0m\x1b[2m── restored " + when
                         + ", earlier output above ──\x1b[0m\n").encode("utf-8"),
                     None)
    except OSError as e:
        log(f"restore: could not write the saved output of {name}: {e}")
        return None
    return p


def restore_default_shell() -> str:
    """The shell tmux starts in a new pane: its default-shell, else $SHELL,
    else /bin/sh."""
    rc, out = tmux("show-option", "-gv", "default-shell")
    shell = out.strip() if rc == 0 else ""
    return shell or os.environ.get("SHELL") or "/bin/sh"


def _restore_lines(name: str) -> int:
    try:
        text = restore_hist(name, "lost").read_text(encoding="utf-8",
                                                    errors="replace")
    except OSError:
        return 0
    text = text.rstrip("\n")
    return text.count("\n") + 1 if text else 0


def restore_typed(row: dict) -> str:
    """The command line a restore types at the prompt without running it:
    the program's recorded one, for a session with nothing to resume."""
    return "" if restore_resume(row)[1] else (row.get("last_cmd") or "")


def restore_resume(row: dict) -> tuple[str, str]:
    """The (program, command line) a restored session resumes, or ("", ""):
    the command recorded for it, or, where none was recorded (a row older
    than the lookup, a lookup that missed) but tmux named the pane's program
    claude or codex, the folder's latest conversation of that program."""
    line = row.get("resume") or ""
    if not line:
        entry = RESTORE_RESUME.get(os.path.basename(row.get("command", "")))
        line = entry[2] if entry else ""
    entry = RESTORE_RESUME.get(line.split(" ", 1)[0]) if line else None
    return (entry[0], line) if entry else ("", "")


def _restore_names(body: dict) -> list[str] | None:
    names = body.get("names")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return None
    return names


@app.get("/api/restore")
def api_restore_list() -> Response:
    """The restore offers, newest loss first, each with what the card says
    about it: its folder and whether that still exists, the command it was
    running, what the restore will run there to resume it (`resume`, the
    command line, and `resumes`, the program's name, both "" for none), the
    command line it will type there without running for any other program
    (`last_cmd`, "" for none), and how many lines of output were saved."""
    with RESTORE_LOCK:
        pending = [dict(r) for r in restore_state()["pending"]]
    pending.sort(key=lambda r: r.get("lost", 0), reverse=True)
    out = []
    for r in pending:
        cwd = r.get("cwd", "")
        out.append({
            "name": r["name"], "alias": r.get("alias", ""), "cwd": cwd,
            "cwd_exists": bool(cwd) and os.path.isdir(cwd),
            "command": r.get("command", ""),
            "resume": restore_resume(r)[1],
            "resumes": restore_resume(r)[0],
            "last_cmd": restore_typed(r),
            "lost": r.get("lost", 0),
            "lines": _restore_lines(r["name"]),
        })
    return no_store(JSONResponse({"sessions": out}))


@app.post("/api/restore")
def api_restore(request: Request, body: dict = Body(...)) -> Response:
    """Bring back the named offers, in order, each exactly as api_new_session
    would make it, then give it back its alias, notify mode and place, and,
    for a session that was running Claude Code or Codex, run the command
    recorded to resume its conversation at the prompt; for any other program,
    type its recorded command line without running it, since running a
    training job or a delete again is the user's call. Its saved output is
    printed into the pane before the shell starts (RESTORE_PRINT_SH), so it
    is in tmux's history, where scrolling, search and the reconnect replay
    reach it."""
    refusal = throttled("session_mutate", RATE_SESSION_MUTATE, request)
    if refusal is not None:
        return refusal
    names = _restore_names(body)
    if names is None:
        return JSONResponse({"error": "names must be a list of names"},
                            status_code=400)
    home = os.path.expanduser("~")
    restored, errors = [], []
    for name in names:
        with RESTORE_LOCK:
            st = restore_state()
            row = next((r for r in st["pending"] if r["name"] == name), None)
        if row is None:
            errors.append({"name": name, "error": "nothing to restore"})
            continue
        if session_exists(name):
            errors.append({"name": name, "error": "name in use"})
            continue
        cwd = row.get("cwd", "")
        if not cwd or not os.path.isdir(cwd):
            cwd = home
        printed = restore_print_file(name)
        start = (("--", "/bin/sh", "-c", RESTORE_PRINT_SH, "sh", str(printed),
                  restore_default_shell()) if printed else ())
        set_claude_hscroll()
        # The same ZDOTDIR pin as api_new_session, for the same reason, and
        # skipped on tmux before 3.2 the same way.
        if tmux_new_session(name, "-c", cwd, *start) != 0:
            if printed:
                _restore_unlink(name, "print")
            errors.append({"name": name, "error": "tmux could not create it"})
            continue
        # No "=" exact-match prefix: set-option rejects it, as noted in enable_mouse.
        if row.get("alias"):
            tmux("set-option", "-t", name, "@alias", str(row["alias"]))
        if row.get("notify") in ("on", "quiet"):
            tmux("set-option", "-t", name, "@notify", row["notify"])
        if isinstance(row.get("order"), int):
            tmux("set-option", "-t", name, "@ptui_order", str(row["order"]))
        install_title_hook()
        with RESTORE_LOCK:
            st = restore_state()
            _restore_unlink(name, "lost")
            st["pending"] = [r for r in st["pending"] if r["name"] != name]
            _restore_save_pending(st)
        resume = restore_resume(row)[1]
        if resume:
            tmux("send-keys", "-t", f"={name}:", "-l", "--", resume)
            tmux("send-keys", "-t", f"={name}:", "Enter")
        elif restore_typed(row):
            tmux("send-keys", "-t", f"={name}:", "-l", "--", restore_typed(row))
        restored.append({"name": name, "cwd": cwd})
    return no_store(JSONResponse({"restored": restored, "errors": errors}))


@app.post("/api/restore/dismiss")
def api_restore_dismiss(request: Request, body: dict = Body(...)) -> Response:
    """Drop restore offers, the named ones or {"all": true}, with their
    saved output."""
    refusal = throttled("session_mutate", RATE_SESSION_MUTATE, request)
    if refusal is not None:
        return refusal
    every = body.get("all") is True
    names = None if every else _restore_names(body)
    if names is None and not every:
        return JSONResponse({"error": "names must be a list of names"},
                            status_code=400)
    with RESTORE_LOCK:
        st = restore_state()
        drop = [r["name"] for r in st["pending"]
                if every or r["name"] in names]
        st["pending"] = [r for r in st["pending"] if r["name"] not in drop]
        for name in drop:
            _restore_unlink(name, "lost")
        _restore_save_pending(st)
    return no_store(JSONResponse({"dismissed": drop}))


def restore_count() -> int:
    """How many offers are waiting, from memory: /api/sessions asks on every
    poll."""
    with RESTORE_LOCK:
        return len(restore_state()["pending"])


# ---------------------------------------------------------------------------
# Files the agent sends
# ---------------------------------------------------------------------------
# Claude Code's SendUserFile tool hands the user files, and in a terminal all
# there is to see of it is a text card. Each send is also one line of the
# conversation's log, ~/.claude/projects/<slug>/<session id>.jsonl, so while a
# client is attached to a session the logs of the Claude Code processes in its
# panes are followed, and every send found goes to that client as a "sent"
# control frame. The log is only ever read forward: once from its start, which
# is what finds the cards further up the scrollback, then its appended lines.
#
# Codex and Gemini (its Antigravity CLI, agy) have no such tool. Both make
# pictures with one of their own, writing in the same kind of log where the file
# is, and both hand over any other file by naming it in their reply (sent_link).
# Either comes as sends of one file each. SENT_AGENTS, below, has for each agent
# how to tell which conversation a pane is in and what a send looks like in its
# log. All of these files are the agents' own: they are only read,
# and whatever is not as expected there counts as nothing sent.

SENT_POLL_S = 1.5

# The shortest wait between two walks of the process tree for one pane.
SENT_LOOK_S = 6.0

# Sends a client is told of, newest kept: what its bar and its card links know.
SENT_MAX = 200

SENT_CAPTION_MAX = 300

SENT_HASH_RE = re.compile(r"[0-9a-f]{64}")


@dataclasses.dataclass
class SentLog:
    """One conversation log, and how far into it we have read."""

    path: Path | None = None
    ino: int = 0
    offset: int = 0
    # How far a line still being written at `offset` has been looked through.
    seen: int = 0
    # The user's last message before `offset`, by its record's id.
    turn: str = ""
    calls: set = dataclasses.field(default_factory=set)
    sends: dict = dataclasses.field(default_factory=dict)
    # Codex: the folder it works in.
    cwd: str = ""
    # Gemini: when each message of the user's came, as (time, `turn`), whether a
    # picture was asked for last, and the logs of its subagents by id.
    turns: list = dataclasses.field(default_factory=list)
    drawing: bool = False
    parts: dict = dataclasses.field(default_factory=dict)
    # Codex and Gemini: when the conversation began, the files its replies name
    # that are still to be looked at, those being looked at, with the job, and
    # the ids of the sends that came of it.
    start: float = float("inf")
    named: list = dataclasses.field(default_factory=list)
    looking: tuple | None = None
    linked: set = dataclasses.field(default_factory=set)


@dataclasses.dataclass
class SentPane:
    """One pane: the agent process in it and the conversations it has been in
    while we watched (/clear starts another under the same process)."""

    agent: int = 0
    source: "SentAgent | None" = None
    looked: float = float("-inf")
    # Each with its agent and what it had sent when the pane was last in it.
    logs: dict = dataclasses.field(default_factory=dict)
    # The conversation it is in now, and the one it was in a poll ago.
    sid: str = ""
    was: str = ""
    # tmux's folder and title for it.
    cwd: str = ""
    title: str = ""
    # What SentAgent.conversation goes by.
    key: str = ""
    asked: float = float("-inf")
    maybe: str = ""
    since: float = 0.0
    sure: str = ""
    # The conversation whose log was looked into for that, and who runs it.
    trial: str = ""
    runner: int = 0


# Both touched only by sent_poll, which only sent_loop runs.
SENT_LOGS: dict[str, SentLog] = {}      # by conversation id
SENT_PANES: dict[str, SentPane] = {}    # by the pid of the pane's shell

# Wakes sent_loop for a client that has just attached; the running loop's own.
SENT_KICK: asyncio.Event | None = None


def sent_file(att, cwd: str) -> dict | None:
    """One attachment as the client gets it. `also` is the other ways a
    program may print the path: under ~, and from the conversation's folder."""
    path = att.get("path") if isinstance(att, dict) else None
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    size, sha = att.get("size"), att.get("content_sha256")
    also = ["~/" + path[len(root) + 1:] if tilde else path[len(root) + 1:]
            for root, tilde in ((str(Path.home()), True), (cwd.rstrip("/"), False))
            if root and path.startswith(root + "/")]
    return {"path": path, "size": size if isinstance(size, int) else None,
            # Not in logs before Claude Code 2.1.333.
            "sha": sha if isinstance(sha, str) and SENT_HASH_RE.fullmatch(sha) else "",
            "also": also}


def sent_from_user(rec: dict) -> bool:
    """Whether a record is a message a person typed.

    Everything handed to the model as the user's turn says where it came from:
    `origin.kind` is "human" for what was typed, and "task-notification" or
    "peer" for what a background task or another agent reported. Tool results,
    injected reminders, compaction summaries and slash commands have no origin.
    A message typed while Claude was working is delivered into the running turn
    as an attachment, which carries the origin instead.
    """
    att = rec.get("attachment")
    if isinstance(att, dict) and att.get("type") == "queued_command":
        rec = att
    origin = rec.get("origin")
    return isinstance(origin, dict) and origin.get("kind") == "human"


def sent_feed(log_: SentLog, line: bytes) -> None:
    """Take in one log line: a message from the user, a SendUserFile call, or
    the result of one. A send belongs to the message before it (`group`), which
    is what its client shows together.

    Other tools' results can carry an "attachments" list too, so a result
    counts only when it answers a call seen by that name. The call's id also
    names the send: a resumed conversation repeats its records, id and all.
    An id that is no string names nothing.
    """
    try:
        rec = json.loads(line)
    except ValueError:
        return
    if not isinstance(rec, dict):
        return
    if sent_from_user(rec):
        log_.turn = str(rec.get("uuid") or "")
    message = rec.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else ():
        if not isinstance(block, dict):
            continue
        if (block.get("type") == "tool_use" and block.get("name") == "SendUserFile"
                and isinstance(block.get("id"), str)):
            log_.calls.add(block["id"])
        call = block.get("tool_use_id")
        if (block.get("type") != "tool_result" or not isinstance(call, str)
                or call not in log_.calls
                or call in log_.sends):
            continue
        # None in some replayed records.
        result = rec.get("toolUseResult")
        atts = result.get("attachments") if isinstance(result, dict) else None
        cwd = rec.get("cwd")
        files = [f for a in (atts if isinstance(atts, list) else ())
                 if (f := sent_file(a, cwd if isinstance(cwd, str) else ""))]
        if files:
            caption = result.get("caption")
            log_.sends[call] = {
                "id": call, "agent": "claude", "group": log_.path.stem + log_.turn,
                "ts": _restore_iso_utc(rec.get("timestamp")) or 0,
                "caption": (caption[:SENT_CAPTION_MAX]
                            if isinstance(caption, str) else ""),
                "files": files}


# What only the lines of Claude Code's log that sent_feed wants can hold.
SENT_CLAUDE_MARKS = (b"SendUserFile", b'"attachments"', b'"human"')


def sent_read(log_: SentLog, marks=SENT_CLAUDE_MARKS, feed=None) -> None:
    """Read what the log has grown by, giving `feed` the lines that hold one of
    `marks`. A last line still being written is left for the next read, which
    looks for its end from where this one stopped, and a log cut short or
    replaced is read again from its start (`feed` drops what it already has)."""
    feed = feed or sent_feed
    try:
        with open(log_.path, "rb") as fh:
            st = os.fstat(fh.fileno())
            if st.st_ino != log_.ino or st.st_size < log_.offset:
                log_.ino, log_.offset, log_.seen, log_.turn = st.st_ino, 0, 0, ""
            if st.st_size == log_.offset:
                return
            if log_.seen > log_.offset:
                fh.seek(log_.seen)
                rest = fh.readline()
                log_.seen += len(rest)
                if not rest.endswith(b"\n"):
                    return
            fh.seek(log_.offset)
            for line in fh:
                if not line.endswith(b"\n"):
                    log_.seen = log_.offset + len(line)
                    return
                log_.offset += len(line)
                # A log is mostly other records, some of them megabytes.
                if any(m in line for m in marks):
                    feed(log_, line)
    except OSError:
        log_.path = None


def sent_log_path(sid: str, home: Path) -> Path | None:
    try:
        return max((home / ".claude" / "projects").glob(f"*/{sid}.jsonl"),
                   key=lambda p: p.stat().st_mtime, default=None)
    except OSError:
        return None


def sent_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def sent_agent_id(pid: int, home: Path) -> str:
    """The conversation a Claude Code process is in now, or "" once it is
    gone: one that was killed leaves its session file behind."""
    return restore_session_id("claude", pid, home) if sent_alive(pid) else ""


# ---- the other agents ----
# Which conversation a pane is in is never guessed at: a picture shown in
# another session is worse than one not shown. Every rule below that finds none
# or several gives "".

# The shortest wait between two questions to a Codex or Gemini process.
SENT_ASK_S = 3.0

# How long an answer that is only likely has to stay the same to be believed.
SENT_SURE_S = 3.0

SENT_MADE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})


def sent_made(path, folder: Path) -> dict | None:
    """A picture an agent's log names, as sent_file gives it, if it is a
    regular image file inside the agent's own `folder`. One that is no longer
    there has no size: a copy of it may still be."""
    if (not isinstance(path, str) or not os.path.isabs(path) or "\0" in path
            or os.path.splitext(path)[1].lower() not in SENT_MADE_EXTS
            or not Path(os.path.realpath(path)).is_relative_to(os.path.realpath(folder))):
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return sent_file({"path": path}, "")
    return (sent_file({"path": path, "size": st.st_size}, "")
            if stat.S_ISREG(st.st_mode) else None)


# What of the files named in a reply counts as handed over: what there is to look
# at, by the client's own list of kinds (FILE_KIND_EXT, 28-file-explorer.js).
# Code, text and data are named all the time, numpy's arrays included.
SENT_LINK_EXTS = frozenset(MEDIA_TYPES) | {"." + ext for ext in """
    html htm heic avif mkv m4v mp3 wav m4a ogg flac
    ply obj stl glb gltf pcd xyz pts off""".split()}

SENT_LINKS_MAX = 20         # of one reply, the first ones
SENT_LINK_WAIT_S = 0.25

# The target of a markdown link, with one pair of parentheses in it at most, or
# a path in backticks.
SENT_LINK_RE = re.compile(
    r"\]\(([^()\n]*(?:\([^()\n]*\)[^()\n]*)?)\)|`((?:file://)?/[^`\n]+)`")


def sent_links(text: str) -> list[str]:
    """The files to look at that a reply names by their full path."""
    found = {}
    for m in SENT_LINK_RE.finditer(text):
        # <target> or target "title", and then the line, as path:12 or path:12:3.
        path = m.group(2) or m.group(1).strip().partition(' "')[0].strip("<> ")
        url = path.startswith("file://")
        if url:
            path = path[len("file://"):].removeprefix("localhost").partition("#")[0]
        path = re.sub(r":\d+(?::\d+)?$", "", path)
        if url or not m.group(2):
            path = urllib.parse.unquote(path)
        if (path.startswith("/") and "\0" not in path
                and os.path.splitext(path)[1].lower() in SENT_LINK_EXTS):
            found[os.path.normpath(path)] = None
            if len(found) == SENT_LINKS_MAX:
                break
    return list(found)


def sent_link(log_: SentLog, agent: str, made: str, group: str, ts: float, text) -> None:
    """Note the files named in one reply, `made` being the reply's id."""
    for i, path in enumerate(sent_links(text) if isinstance(text, str) else ()):
        log_.named.append({"id": f"{made}-{i}", "agent": agent, "group": group,
                           "ts": ts, "caption": "", "files": [path]})


def sent_look(paths: list[str]) -> tuple[dict, dict]:
    """The store's index, and the stat of those of `paths` that are files."""
    found = {}
    for path in paths:
        try:
            st = os.stat(path)
        except (OSError, ValueError):
            continue
        if stat.S_ISREG(st.st_mode):
            found[path] = st
    return sent_index_read(), found


def sent_linked(log_: SentLog) -> None:
    """Make sends of the files named since the last time, after the log's other
    sends, which a reply may name as well.

    A reply says where a file is, not that it is new, so what counts is a file
    written since the conversation began and not sent since it was written. One
    written again after the only replies that name it is told once, as what has
    changed since. A file there is a copy of was told before, as what the copy is.
    A picture the agent drew and then put where the user wanted it is told as
    drawn: one of the very same size is taken for that.

    The files may be anywhere, a mount that is gone included: they are looked at
    on the side, one job at a time for each log, and taken in when it is done.
    """
    if log_.looking is None:
        if not log_.named:
            return
        named, log_.named = log_.named, []
        log_.looking = named, _fs_stat_pool.submit(
            sent_look, list(dict.fromkeys(s["files"][0] for s in named)))
        concurrent.futures.wait([log_.looking[1]], timeout=SENT_LINK_WAIT_S)
    named, job = log_.looking
    if not job.done():
        return
    log_.looking = None
    idx, stats = job.result()
    had: dict[str, float] = {}      # when each file was last sent
    drawn = {s["files"][0]["size"] for s in log_.sends.values() if s["id"] not in log_.linked}
    for s in log_.sends.values():
        for f in s["files"]:
            had[f["path"]] = max(s["ts"], had.get(f["path"], 0))
    # Those that a reply named as they are now.
    current = {s["files"][0] for s in named
               if (st := stats.get(s["files"][0])) and st.st_mtime <= s["ts"]}
    for s in named:
        [path], ts, kept = s["files"], s["ts"], idx["sends"].get(f'{s["id"]}/0')
        st = stats.get(path)
        if s["id"] in log_.sends:
            continue
        if kept is not None:
            digest = str(kept).partition("/")[0]
            size = idx["files"].get(digest, {}).get("size")
        elif st is None or st.st_mtime < log_.start:
            continue
        elif st.st_mtime <= ts:
            if (had.get(path, 0) >= st.st_mtime or st.st_size in drawn
                    and os.path.splitext(path)[1].lower() in SENT_MADE_EXTS):
                continue
            digest, size = "", st.st_size
        elif path in had or path in current:
            continue
        else:
            digest, size = "", None
        s["files"] = [sent_file({"path": path, "size": size, "content_sha256": digest}, "")]
        log_.sends[s["id"]] = s
        log_.linked.add(s["id"])
        had[path] = max(ts, had.get(path, 0))


def sent_ids(paths, folder: Path) -> set[str]:
    """The conversations whose lock file, <id>.lock in `folder`, is in `paths`."""
    return {m.group(1) for p in paths if os.path.dirname(p) == str(folder)
            for m in [re.fullmatch(f"({RESTORE_ID_RE.pattern})\\.lock",
                                   os.path.basename(p))] if m}


def sent_locks(pid: int, folder: Path) -> tuple[set[str], bool]:
    """The conversations whose lock in `folder` a process holds, and whether
    that is certain. /proc tells a lock held from a file only open; lsof, on
    macOS, does not. The locks are never tried: that would take one, for a
    moment, from the agent that wants it."""
    folder = Path(os.path.realpath(folder))
    proc = f"/proc/{pid}"
    if not os.path.isdir(f"{proc}/fd"):
        return sent_ids(restore_open_files(pid), folder), False
    held = []
    try:
        for fd in os.listdir(f"{proc}/fd"):
            try:
                path = os.readlink(f"{proc}/fd/{fd}")
                if (path.startswith(f"{folder}/")
                        and "FLOCK" in Path(f"{proc}/fdinfo/{fd}").read_text()):
                    held.append(path)
            except OSError:
                pass
    except OSError:
        pass
    return sent_ids(held, folder), True


def sent_locked(folder: Path, ids: list[str]) -> dict[str, int]:
    """Those of `ids` whose lock in `folder` some process holds, with its pid
    (0 where lsof answered). Dear on Linux: /proc/locks can take 20 ms."""
    folder = Path(os.path.realpath(folder))
    inos = {}
    for sid in ids:
        try:
            inos[str(os.stat(folder / f"{sid}.lock").st_ino)] = sid
        except OSError:
            pass
    if not inos:
        return {}
    try:
        text = Path("/proc/locks").read_text()
    except OSError:
        try:
            out = subprocess.run(["lsof", "-n", "-P", "-Fn", "+d", str(folder)],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return {}
        open_ = sent_ids([x[1:] for x in out.splitlines() if x.startswith("n")], folder)
        return dict.fromkeys(open_ & set(ids), 0)
    held = {}
    # "5: FLOCK  ADVISORY  WRITE 1234 08:02:395 0 EOF". The device there is not
    # always the one stat gives (btrfs), so the process's own files decide.
    for row in (x.split() for x in text.splitlines()):
        sid = inos.get(row[5].rpartition(":")[2]) if len(row) > 5 else None
        if (sid and row[1] == "FLOCK" and row[4].isdigit()
                and sid in sent_locks(int(row[4]), folder)[0]):
            held[sid] = int(row[4])
    return held


class SentAgent:
    """One agent: how to tell the conversation a pane's process is in, where
    that one's log is, and how to read it."""

    # A conversation the pane has left can go on in another pane, so what it
    # makes from then on is not this pane's.
    stays = False

    def key(self, pane: SentPane) -> str:
        """What about the pane, when it changes, makes the last answer void."""
        return ""

    def ask(self, pane: SentPane, home: Path) -> tuple[str, bool]:
        """The conversation of the process, or "", and whether that is certain
        or only the one that fits."""
        raise NotImplementedError

    def path(self, sid: str, home: Path) -> Path | None:
        raise NotImplementedError

    def read(self, log_: SentLog) -> None:
        raise NotImplementedError

    def reply(self, log_: SentLog) -> str:
        """The `group` of what is sent now."""
        return log_.path.stem + log_.turn

    def conversation(self, pane: SentPane, home: Path, now: float) -> str:
        key = f"{pane.agent} {self.key(pane)}"
        if key != pane.key:
            pane.key, pane.asked, pane.maybe, pane.sure = key, float("-inf"), "", ""
        if not sent_alive(pane.agent):
            pane.sure = ""
        elif now - pane.asked >= SENT_ASK_S:
            pane.asked, pane.sure = now, ""
            sid, certain = self.ask(pane, home)
            if sid != pane.maybe:
                pane.maybe, pane.since = sid, now
            if certain or now - pane.since >= SENT_SURE_S:
                pane.sure = sid
        return pane.sure

    def log(self, sid: str, home: Path) -> SentLog:
        """A conversation's log, read up to now."""
        log_ = SENT_LOGS.setdefault(sid, SentLog())
        if log_.path is None:
            log_.path = self.path(sid, home)
        if log_.path is not None:
            try:
                self.read(log_)
                sent_linked(log_)
            except Exception as e:  # noqa: BLE001 (one log, not all of them)
                # The line it broke on is behind it: the next poll goes on.
                log(f"sent files: {log_.path}: {e!r}")
        return log_


class SentClaude(SentAgent):
    """A file it keeps for each process names the conversation, on every poll."""

    stays = True

    def conversation(self, pane, home, now):
        return sent_agent_id(pane.agent, home)

    def path(self, sid, home):
        return sent_log_path(sid, home)

    def read(self, log_):
        sent_read(log_)


# The names Codex has given its conversations, as last read, by the index's
# path: ((mtime, size), {id: name}).
SENT_CODEX_NAMES: dict[str, tuple[tuple, dict]] = {}

SENT_CODEX_MARKS = (b"image_gen.generation", b'"image_generation_end"',
                    b'"UserMessage"', b'"user_message"', b'"session_meta"',
                    b'"turn_context"', b'"AgentMessage"', b'"agent_message"')

# What may stand before the name in the title: a microphone's dot, then a
# spinner's frame or the note that it waits for the user.
SENT_CODEX_LEAD_RE = re.compile(
    r"(?:● )?(?:\[ [!.] \] Action Required \| |[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏] )?")


def sent_plain(text: str) -> str:
    """A name as Codex puts it in the title: spaces run together, and without
    the characters that do not show."""
    return "".join(c for c in " ".join(text.split())
                   if c == " " or unicodedata.category(c) not in ("Cc", "Cf")
                   and not "\ufe00" <= c <= "\ufe0f")


def sent_codex_title(title: str) -> str:
    """The conversation's name in Codex's title, "<spinner> <name> | <folder>",
    or "" where there is none yet or the user has set another title."""
    lead = SENT_CODEX_LEAD_RE.match(title)
    return sent_plain(title[lead.end():].rpartition(" | ")[0])


def sent_codex_named(name: str, shown: str) -> bool:
    """Whether a conversation called `name` could be the one `shown` in a title,
    where a long name ends in "..."."""
    return bool(shown) and (name == shown or shown.endswith("...")
                            and name.startswith(shown[:-3].rstrip()))


def sent_codex_home(pid: int, home: Path) -> Path:
    """Codex's folder, by the process's own environment where that can be read
    (/proc) and else by ours."""
    try:
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        own = next((os.fsdecode(e[11:]) for e in env if e.startswith(b"CODEX_HOME=")), "")
    except OSError:
        own = os.environ.get("CODEX_HOME", "")
    return Path(own) if os.path.isabs(own) else home / ".codex"


def sent_codex_names(root: Path) -> dict[str, str]:
    """The name of every conversation that has one. The index is only appended
    to, the last line for an id being its name now. Codex's database has them
    too, but reading that one takes part in its locking."""
    p = root / "session_index.jsonl"
    try:
        st = p.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        had = SENT_CODEX_NAMES.get(str(p))
        if had and had[0] == stamp:
            return had[1]
        names = {}
        for line in p.read_bytes().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if (isinstance(rec, dict) and isinstance(rec.get("id"), str)
                    and isinstance(rec.get("thread_name"), str)):
                names[rec["id"]] = sent_plain(rec["thread_name"])
    except OSError:
        return {}
    SENT_CODEX_NAMES[str(p)] = (stamp, names)
    return names


def sent_codex_subagent(path: Path | None) -> bool:
    """Whether a log's first line says its conversation is another's helper."""
    try:
        with open(path, "rb") as fh:
            meta = json.loads(fh.readline(RESTORE_CODEX_LINE_MAX))["payload"]
        return isinstance(meta["source"], dict) and "subagent" in meta["source"]
    except (OSError, ValueError, KeyError, TypeError):
        return False


def sent_codex_feed(log_: SentLog, line: bytes) -> None:
    """Take in one line of a Codex log: a message from the user, a picture made,
    a reply, or the folder it works in. A resumed or forked log repeats its
    records, a picture under the same id."""
    # The picture itself is in there too, megabytes of base64.
    head, mark, rest = line.partition(b'"result":"')
    if mark and len(rest) > 1 << 16:
        line = head + mark + rest[rest.find(b'"'):]
    try:
        rec = json.loads(line)
    except ValueError:
        return
    p = rec.get("payload") if isinstance(rec, dict) else None
    if not isinstance(p, dict):
        return
    if rec.get("type") in ("session_meta", "turn_context"):
        if isinstance(p.get("cwd"), str):
            log_.cwd = p["cwd"]
        if rec["type"] == "session_meta":
            # A fork's log has its own and then that of each it came from, all
            # written at the fork: only the time inside tells when those began.
            log_.start = min(log_.start, _restore_iso_utc(p.get("timestamp"))
                             or _restore_iso_utc(rec.get("timestamp")) or log_.start)
        return
    if rec.get("type") != "event_msg":
        return
    item, at = p.get("item"), p.get("completed_at_ms")
    ts = at / 1000 if type(at) in (int, float) else _restore_iso_utc(rec.get("timestamp")) or 0
    if p.get("type") == "item_completed" and isinstance(item, dict):
        if item.get("type") == "UserMessage":
            log_.turn = str(item.get("id") or log_.offset)
        if item.get("type") == "AgentMessage" and item.get("phase") != "commentary":
            content = item.get("content")
            sent_link(log_, "codex", str(item.get("id") or f"{log_.path.stem}-{log_.offset}"),
                      log_.path.stem + log_.turn, ts,
                      "\n".join(c["text"] for c in (content if isinstance(content, list) else ())
                                if isinstance(c, dict) and isinstance(c.get("text"), str)))
        if item.get("type") != "Extension" or item.get("kind") != "image_gen.generation":
            return
        made, path = item.get("id"), item.get("savedPath")
    elif p.get("type") == "user_message":
        log_.turn = str(log_.offset)
        return
    elif p.get("type") == "agent_message":
        # The older form's reply. Before 2026-03 none said which are commentary.
        if p.get("phase") != "commentary":
            sent_link(log_, "codex", f"{log_.path.stem}-{log_.offset}",
                      log_.path.stem + log_.turn, ts, p.get("message"))
        return
    elif p.get("type") == "image_generation_end":
        # From Codex's source (0.179.0), not from a real log: what a log in its
        # older "legacy" form has in place of the item above.
        item, made, path = p, p.get("call_id"), p.get("saved_path")
    else:
        return
    if (item.get("status") != "completed" or item.get("failure")
            or not isinstance(made, str) or not made or made in log_.sends):
        return
    root = next((d.parent for d in log_.path.parents if d.name == "sessions"), None)
    f = sent_made(path, root / "generated_images") if root else None
    if f:
        log_.sends[made] = {
            "id": made, "agent": "codex", "group": log_.path.stem + log_.turn, "ts": ts,
            "caption": "", "files": [f]}


class SentCodex(SentAgent):
    """The conversations are run by a daemon that every Codex shares, and the
    process in the pane is only its screen. So the pane's title is what there is
    to go by: it has the conversation's name, and that name has to be the one of
    a single conversation of those now loaded (each locked by who runs it), at
    work in the pane's folder.

    The title has a new name about a second before the index does, in which
    another conversation of that name would be the only one: hence SENT_SURE_S.

    `codex exec`, and versions without the daemon, run the conversation
    themselves and hold its lock and its log, which settles it.
    """

    def key(self, pane):
        return sent_codex_title(pane.title)

    def ask(self, pane, home):
        args = restore_cmdline(pane.agent).split()
        if "app-server" in args or any(re.match(r"--remote(=|$)", a) for a in args):
            return "", False        # no screen, or that of another machine
        root = sent_codex_home(pane.agent, home)
        locks = root / "thread-writer-locks"
        own, certain = sent_locks(pane.agent, locks)
        if not own:
            # From before the locks. A log can also be open just to be read.
            certain = False
            own = {m.group(1) for path in restore_open_files(pane.agent)
                   for m in [RESTORE_CODEX_ROLLOUT_RE.search(path)] if m}
        if len(own) > 1:
            own = {s for s in own if not sent_codex_subagent(self.path(s, home, root))}
        if own:
            if len(own) > 1:
                return "", False
            pane.trial = own.pop()
            self.log(pane.trial, home, root)
            return pane.trial, certain
        shown = self.key(pane)
        if not shown:
            return "", False
        like = [s for s, name in sent_codex_names(root).items()
                if RESTORE_ID_RE.fullmatch(s) and sent_codex_named(name, shown)]
        if (len(like) == 1 and pane.runner
                and like[0] in sent_locks(pane.runner, locks)[0]):
            # The only one ever of that name, run by who ran the last answer.
            pane.trial = like[0]
        else:
            held = sent_locked(locks, like)
            if len(held) != 1:
                return "", False
            [(pane.trial, pane.runner)] = held.items()
        cwd = self.log(pane.trial, home, root).cwd
        same = cwd and pane.cwd and os.path.realpath(cwd) == os.path.realpath(pane.cwd)
        return (pane.trial if same else ""), False

    def path(self, sid, home, root=None):
        try:
            return max((((root or home / ".codex") / "sessions")
                        .glob(f"*/*/*/rollout-*-{sid}.jsonl")),
                       key=lambda p: p.stat().st_mtime, default=None)
        except OSError:
            return None

    def log(self, sid, home, root=None):
        log_ = SENT_LOGS.setdefault(sid, SentLog())
        if log_.path is None and root:
            log_.path = self.path(sid, home, root)
        return super().log(sid, home)

    def read(self, log_):
        sent_read(log_, SENT_CODEX_MARKS, sent_codex_feed)


SENT_GEMINI_MARKS = (b'"USER_INPUT"', b'"tool_calls"', b'"media"', b'"PLANNER_RESPONSE"',
                     b'"step_index":0,')


def sent_gemini_group(top: SentLog, at: float) -> str:
    """The `group` of what was done at a time: the user's message before it."""
    return top.path.parents[2].name + next(
        (t for start, t in reversed(top.turns) if start <= at), "")


def sent_gemini_feed(top: SentLog, log_: SentLog, line: bytes) -> None:
    """Take in one line of a Gemini log, that of the conversation (`top`) or of
    one of its subagents: a message from the user, a picture asked for, its
    result, or a reply. The agent hands drawing to a subagent, whose log then has it, while
    the file is under the conversation. A result carrying a picture also comes
    of looking at one, so it counts only after a call to draw."""
    try:
        rec = json.loads(line)
    except ValueError:
        return
    if not isinstance(rec, dict):
        return
    at = _restore_iso_utc(rec.get("created_at")) or 0
    if log_ is top:
        top.start = min(top.start, at or top.start)
    if rec.get("type") == "USER_INPUT":
        if log_ is top and rec.get("source") == "USER_EXPLICIT":
            top.turns.append((at, str(rec.get("step_index"))))
        return
    calls = rec.get("tool_calls")
    if isinstance(calls, list):
        log_.drawing = any(isinstance(c, dict) and c.get("name") == "generate_image"
                           for c in calls)
        if calls:
            return
    if rec.get("type") == "PLANNER_RESPONSE":
        # With a call in it, it is a word on the way; a subagent's is not to us.
        if log_ is top and rec.get("source") == "MODEL" and rec.get("status") == "DONE":
            # `created_at` is in whole seconds, rounded down.
            sent_link(top, "gemini", f'{top.path.parents[2].name}-{rec.get("step_index")}',
                      sent_gemini_group(top, at), at + 1 if at else 0, rec.get("content"))
        return
    media = rec.get("media")
    if (not log_.drawing or rec.get("type") != "GENERIC" or rec.get("status") != "DONE"
            or not isinstance(media, list)):
        return
    # <the conversation>/.system_generated/logs/transcript_full.jsonl
    home, sid = top.path.parents[2], log_.path.parents[2].name
    for i, m in enumerate(media):
        uri = m.get("uri") if isinstance(m, dict) else None
        if not isinstance(uri, str) or not uri.startswith("file:///"):
            continue
        path = urllib.parse.unquote(uri[7:])
        # Its copies of the pictures it has looked at are in a folder below.
        f = sent_made(path, home) if os.path.dirname(path) == str(home) else None
        made = f'{sid}-{rec.get("step_index")}-{i}'
        if not f or made in top.sends:
            continue
        # <its name for the picture>_<epoch ms>.jpg. `created_at` is when the
        # drawing began, the file's own time is when it was done.
        name = re.fullmatch(r"(.*)_(\d{13})", Path(path).stem)
        done = int(name.group(2)) / 1000 if name else at
        try:
            mtime = os.stat(path).st_mtime
            done = mtime if not name or 0 <= mtime - done < 60 else done
        except OSError:
            pass
        top.sends[made] = {
            "id": made, "agent": "gemini", "group": sent_gemini_group(top, at), "ts": done,
            "caption": (name.group(1).replace("_", " ").strip()[:SENT_CAPTION_MAX]
                        if name else ""),
            "files": [f]}


class SentGemini(SentAgent):
    """The process holds a lock named after the conversation it is in."""

    def ask(self, pane, home):
        held, certain = sent_locks(
            pane.agent, home / ".gemini" / "antigravity-cli" / "presence")
        return (held.pop() if len(held) == 1 else ""), certain

    def path(self, sid, home):
        p = (home / ".gemini" / "antigravity-cli" / "brain" / sid
             / ".system_generated" / "logs" / "transcript_full.jsonl")
        return p if p.is_file() else None

    def reply(self, log_):
        return log_.path.parents[2].name + (log_.turns[-1][1] if log_.turns else "")

    def read(self, log_):
        def feed(part, line):
            sent_gemini_feed(log_, part, line)
        brain = log_.path.parents[3]
        sent_read(log_, SENT_GEMINI_MARKS, feed)
        if log_.path is None:
            return
        try:
            names = os.listdir(log_.path.parents[1] / "subagents")
        except OSError:
            return
        for sid in (n[:-5] for n in names if n.endswith(".json")):
            if not RESTORE_ID_RE.fullmatch(sid):
                continue
            part = log_.parts.setdefault(sid, SentLog())
            part.path = brain / sid / log_.path.relative_to(log_.path.parents[2])
            sent_read(part, SENT_GEMINI_MARKS, feed)


# By the name of the agent's process.
SENT_AGENTS: dict[str, SentAgent] = {
    "claude": SentClaude(), "codex": SentCodex(), "agy": SentGemini()}


def sent_find(pane: SentPane, pid: str, tree: dict) -> None:
    """Which agent runs in a pane, tmux having been told to run it as the pane
    or, as a rule, under the pane's shell."""
    own = next((n for kids in tree.values() for p, n in kids if p == int(pid)), "")
    found = ((own, int(pid)) if own in SENT_AGENTS
             else restore_agent_under(pid, tree, SENT_AGENTS) or ("claude", int(pid)))
    pane.source, pane.agent = SENT_AGENTS[found[0]], found[1]


def sent_poll(views: dict[str, str], home: Path | None = None,
              now: float | None = None) -> dict[str, list[dict]]:
    """The sends of every session in `views` (device view -> the session it
    watches), oldest first, after reading what their logs have grown by."""
    home = Path.home() if home is None else home
    now = time.monotonic() if now is None else now
    # -u, or a server started outside a UTF-8 locale gets titles with "_" for
    # every other character. The title goes last, for it may hold a tab.
    rc, out = tmux("-u", "list-panes", "-a", "-F", "#{session_name}\t#{pane_pid}"
                   "\t#{pane_current_path}\t#{pane_title}")
    if rc != 0:
        return {}
    panes: dict[str, list[str]] = {}
    said: dict[str, tuple[str, str]] = {}
    for line in out.splitlines():
        name, pid, cwd, title = (line.split("\t", 3) + [""] * 3)[:4]
        if pid.isdigit():
            panes.setdefault(name, []).append(pid)
            said[pid] = cwd, title
    for pid in SENT_PANES.keys() - {p for pids in panes.values() for p in pids}:
        del SENT_PANES[pid]

    # The view's own panes are its session's, under a name that outlives a
    # rename; one tmux is still making is read under the session's.
    watched = {view: panes.get(view) or panes.get(session, [])
               for view, session in views.items()}
    tree = None
    for pid in {p for pids in watched.values() for p in pids}:
        pane = SENT_PANES.setdefault(pid, SentPane())
        pane.cwd, pane.title = said[pid]
        pane.was, pane.sid = pane.sid, ""
        try:
            sid = pane.source.conversation(pane, home, now) if pane.source else ""
            if not sid and now - pane.looked >= SENT_LOOK_S:
                pane.looked = now
                tree = restore_process_tree() if tree is None else tree
                sent_find(pane, pid, tree)
                sid = pane.source.conversation(pane, home, now)
        except Exception as e:  # noqa: BLE001 (one pane, not all of them)
            log(f"sent files: pane {pid}: {e!r}")
            continue
        pane.sid = sid
        if sid:
            pane.logs.setdefault(sid, (pane.source, {}))
    for sid in SENT_LOGS.keys() - {s for p in SENT_PANES.values() for s in (*p.logs, p.trial)}:
        del SENT_LOGS[sid]

    read, sends = {}, {}
    for view, pids in watched.items():
        found, opened = {}, []
        for pane in (SENT_PANES[p] for p in dict.fromkeys(pids)):
            for sid, (source, had) in pane.logs.items():
                # Of one just left, what came since the last poll is still ours.
                if source.stays or sid in (pane.sid, pane.was):
                    if sid not in read:
                        read[sid] = source.log(sid, home).sends
                    had.update(read[sid])
                found.update(had)
        for pid in dict.fromkeys(pids):
            opened += opens_sends(pid, SENT_PANES[pid], found)
        sends[view] = sorted([*found.values(), *opened], key=lambda s: s["ts"])[-SENT_MAX:]
    return sends


# ---- the copies ----
# What was sent is often a scratch file, overwritten or deleted soon after, so
# each is copied when it is first heard of. A copy is
# <SENT_DIR>/<sha256 of the content>/<the file's own name>: a path like any
# other, so the viewer, the thumbnails, the downloads and their signed links
# work on it as they are and no route reaches further than before; and a folder
# of its own, which is all that a page rendered from there can read. The same
# content under a second name is a second link to the one file.
#
# index.json says what is there: `files`, by hash, and `sends`, the copy of each
# file sent, by "<send id>/<its place>". "" is one that is not to be copied
# again, since it was dropped to make room. Only what the index names is ever
# removed.

SENT_DIR = Path.home() / ".pockettui" / "sent"
SENT_KEEP_BYTES = 1 << 30
# Past this a file is not copied; the original is opened whatever became of it.
SENT_KEEP_FILE = 100 << 20
SENT_COPY_S = 60        # the longest one copy may take
SENT_STUCK_MAX = 4      # copies past that at a time, before the rest wait
SENT_INDEX_MAX = 5000
SENT_FRESH_S = 60

SENT_INDEX_LOCK = threading.Lock()
SENT_TRIED: set[str] = set()     # files asked for once in this process
SENT_JOBS: dict[bool, queue.SimpleQueue] = {}    # by whether it is news


def sent_real(p: Path, kind) -> bool:
    """Whether `p` itself, not what a link there points at, is a `kind`."""
    try:
        return kind(os.lstat(p).st_mode)
    except OSError:
        return False


def sent_dir() -> None:
    """The store, private to the user. Raises where it cannot be that."""
    SENT_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(SENT_DIR)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError(f"{SENT_DIR} is not a folder of ours")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(SENT_DIR, 0o700)


def sent_index_read() -> dict:
    try:
        idx = json.loads((SENT_DIR / "index.json").read_text("utf-8"))
        if isinstance(idx["files"], dict) and isinstance(idx["sends"], dict):
            return idx
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"files": {}, "sends": {}}


@contextmanager
def sent_index():
    """The index, to change: read, and written back when the block is done, with
    no other thread or server of this user's at it meanwhile."""
    sent_dir()
    with SENT_INDEX_LOCK:
        fd = os.open(SENT_DIR / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            idx = sent_index_read()
            yield idx
            for key in list(idx["sends"])[:-SENT_INDEX_MAX]:
                del idx["sends"][key]
            atomic_write(SENT_DIR / "index.json", json.dumps(idx).encode("utf-8"), 0o600)
        finally:
            os.close(fd)


def sent_copy(idx: dict, key: str) -> Path | None:
    """The copy kept of a sent file, if it is there and is ours."""
    digest, _, name = str(idx["sends"].get(key) or "").partition("/")
    if not SENT_HASH_RE.fullmatch(digest) or name != os.path.basename(name) or not name:
        return None
    p = SENT_DIR / digest / name
    return p if sent_real(p.parent, stat.S_ISDIR) and sent_real(p, stat.S_ISREG) else None


def sent_drop(idx: dict, digest: str) -> None:
    """Remove one copy, under each of its names, and nothing else in there."""
    rec = idx["files"].pop(digest)
    home = SENT_DIR / digest
    if SENT_HASH_RE.fullmatch(digest) and sent_real(home, stat.S_ISDIR):
        for name in rec["names"]:
            if name == os.path.basename(name) and sent_real(home / name, stat.S_ISREG):
                os.unlink(home / name)
        try:
            os.rmdir(home)
        except OSError:
            pass
    for key, at in idx["sends"].items():
        if at.startswith(digest + "/"):
            idx["sends"][key] = ""


def sent_store(tmp: Path, digest: str, key: str, name: str, size: int, ts: float) -> None:
    """File a finished copy under its content, the oldest sends' making room."""
    home = SENT_DIR / digest
    with sent_index() as idx:
        files, sends = idx["files"], idx["sends"]
        if key in sends:
            return
        rec = files.get(digest)
        if rec is None:
            older = sorted((h for h in files if files[h]["at"] < ts),
                           key=lambda h: files[h]["at"])
            over = sum(r["size"] for r in files.values()) + size - SENT_KEEP_BYTES
            if over > sum(files[h]["size"] for h in older):
                sends[key] = ""     # it would be the first to go
                return
            for h in older:
                if over <= 0:
                    break
                over -= files[h]["size"]
                sent_drop(idx, h)
        if not sent_real(home, stat.S_ISDIR):
            os.mkdir(home, 0o700)
        had = next((n for n in rec["names"] if sent_real(home / n, stat.S_ISREG)), None) if rec else None
        if had is None:
            os.replace(tmp, home / name)
            rec = files[digest] = {"size": size, "at": ts, "names": [name]}
        elif name not in rec["names"]:
            os.link(home / had, home / name, follow_symlinks=False)
            rec["names"].append(name)
        rec["at"] = max(rec["at"], ts)
        sends[key] = f"{digest}/{name}"


def sent_unchanged(st: os.stat_result, f: dict, ts: float) -> bool:
    """Whether a file looks like what was sent at `ts`, by its size and age."""
    return (stat.S_ISREG(st.st_mode) and f["size"] in (None, st.st_size)
            and (not ts or st.st_mtime <= ts))


def sent_keep(send: dict, i: int, idle: bool = False, src=None) -> None:
    """Copy one sent file, if it still is what was sent. `src` is the file where
    it is open already, and may be gone from its folder.

    The log's hash settles that where there is one. Without it the size has to
    match and the file must not have been written since; and nothing may have
    written it while it was read.
    """
    f, ts, key = send["files"][i], send["ts"], f'{send["id"]}/{i}'
    size, sha = f["size"], f["sha"]
    p = fs_path(f["path"])
    if (p is None or size is None or size > SENT_KEEP_FILE or not (sha or ts)
            or key in sent_index_read()["sends"]):
        return
    tmp = None
    try:
        # Non-blocking, or the open of a pipe would wait for its writer.
        with src or open(os.open(p, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as src:
            st = os.fstat(src.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size != size:
                return
            if not sha and not sent_unchanged(st, f, ts):
                return
            sent_dir()
            fd, tmp = tempfile.mkstemp(dir=SENT_DIR, prefix=".copy-")
            digest, got, until = hashlib.sha256(), 0, time.monotonic() + SENT_COPY_S
            with open(fd, "wb") as out:
                while chunk := src.read(1 << 20):
                    got += len(chunk)
                    if got > size or time.monotonic() > until:
                        return
                    digest.update(chunk)
                    out.write(chunk)
                    if idle:
                        time.sleep(0.02)
            now = os.fstat(src.fileno())
        if got != size or (digest.hexdigest() != sha if sha
                           else (now.st_size, now.st_mtime_ns) != (st.st_size, st.st_mtime_ns)):
            return
        sent_store(Path(tmp), digest.hexdigest(), key, p.name, size, ts)
    except OSError as e:
        if e.errno not in (errno.ENOENT, errno.ENOTDIR):
            log(f"sent files: no copy of {p}: {e!r}")
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def sent_keep_one(send: dict, i: int, idle: bool) -> None:
    try:
        sent_keep(send, i, idle)
    except Exception as e:  # noqa: BLE001 (the next file is another matter)
        log(f"sent files: copy failed: {e!r}")


def sent_sweep() -> None:
    """Remove what a server stopped in mid-copy left behind."""
    try:
        sent_dir()
        for p in SENT_DIR.glob(".copy-*"):
            st = os.lstat(p)
            if stat.S_ISREG(st.st_mode) and time.time() - st.st_mtime > 3600:
                os.unlink(p)
    except OSError:
        pass


def sent_keeper(news: bool) -> None:
    """One copy after another, each in a thread of its own to walk away from:
    a read off a mount that is gone may never return."""
    if not news:
        sent_sweep()
    stuck: list[threading.Thread] = []
    while True:
        send, i = SENT_JOBS[news].get()
        while len(stuck := [t for t in stuck if t.is_alive()]) >= SENT_STUCK_MAX:
            time.sleep(1)
        job = threading.Thread(target=sent_keep_one, args=(send, i, not news),
                               daemon=True, name="sent-copy")
        job.start()
        job.join(SENT_COPY_S + 5)
        if job.is_alive():
            stuck.append(job)


def sent_keep_all(sends) -> None:
    """Have the files of `sends` copied, each asked for once: what was just sent
    ahead, and older ones by a thread of their own, newest first. Threads that
    do not outlive the server, so a restart never waits for a copy."""
    for s in reversed(sends):
        news = s["ts"] >= time.time() - SENT_FRESH_S
        for i in range(len(s["files"])):
            key = f'{s["id"]}/{i}'
            if key in SENT_TRIED:
                continue
            SENT_TRIED.add(key)
            if news not in SENT_JOBS:
                SENT_JOBS[news] = queue.SimpleQueue()
                threading.Thread(target=sent_keeper, args=(news,), daemon=True,
                                 name="sent-keeper").start()
            SENT_JOBS[news].put((s, i))


def sent_now(q: dict, idx: dict, sends: dict) -> dict:
    """Where to open one sent file: {"path", "state"}, the state "ok" for what
    was sent, "changed" for an original that is no longer that, or "gone"."""
    path, i = str(q.get("path") or ""), q.get("i")
    copy = sent_copy(idx, f'{q.get("id")}/{i}')
    kept = {"path": str(copy), "state": "ok"}
    # `beside`: one that refers to the files next to it, so the original is
    # better for as long as it is the same.
    if copy and not q.get("beside"):
        return kept
    try:
        st = os.stat(fs_path(path) or path)
    except (FileNotFoundError, NotADirectoryError):
        return kept if copy else {"path": path, "state": "gone"}
    except (OSError, ValueError):
        return kept if copy else {"path": path, "state": "ok"}
    send = sends.get(q.get("id"))
    if (send and isinstance(i, int) and 0 <= i < len(send["files"])
            and not sent_unchanged(st, send["files"][i], send["ts"])):
        return kept if copy else {"path": path, "state": "changed"}
    return {"path": path, "state": "ok"}


@app.post("/api/sent/files")
def api_sent_files(body: dict = Body(...)) -> Response:
    """Where to open each of the sent files asked about, one request for a
    whole list of them: {"files": [{id, i, path, beside}]}, answered in order.

    Asked side by side and within a listing's budget (fs_list_entries); a file
    nothing was heard of in time is answered as if it were unchanged.
    """
    asked = body.get("files")
    if not isinstance(asked, list) or not all(isinstance(q, dict) for q in asked):
        return fs_error("bad_request", 400)
    asked = asked[:2000]
    idx, sends = sent_index_read(), {}
    for log_ in list(SENT_LOGS.values()):
        sends.update(dict(log_.sends))
    sends.update(opens_known())
    futures = [_fs_stat_pool.submit(sent_now, q, idx, sends) for q in asked]
    concurrent.futures.wait(futures, timeout=FS_LIST_STAT_BUDGET_S)
    out = []
    for q, fut in zip(asked, futures):
        if fut.done() and not fut.exception():
            out.append(fut.result())
        else:
            fut.cancel()
            out.append({"path": str(q.get("path") or ""), "state": "ok"})
    return no_store(JSONResponse({"files": out}))


async def sent_loop() -> None:
    """Tell every attached client of the sends it has not heard of: all of
    them right after it attaches, then each as it is made (`live`). Idle while
    nobody is attached, but for a file opened then, whose group is told by what
    its pane is doing."""
    global SENT_KICK
    SENT_KICK = asyncio.Event()
    loop, kick = asyncio.get_running_loop(), SENT_KICK.set

    def opened() -> None:
        try:
            loop.call_soon_threadsafe(kick)
        except RuntimeError:
            pass            # the server has stopped

    with opens_watching(opened):
        await sent_tell()


async def sent_tell() -> None:
    while True:
        try:
            live = {view: att for view, att in ATTACHED.items() if att.live}
            views = {view: att.session for view, att in live.items()}
            views.update(("\0" + name, name) for name in opens_unplaced())
            if views:
                sends = await asyncio.to_thread(sent_poll, views)
                for view, att in live.items():
                    if att.live:
                        sent_keep_all(sends.get(view, ()))
                    fresh = [s for s in sends.get(view, ())
                             if s["id"] not in att.sent]
                    if att.live and fresh:
                        att.sent.update(s["id"] for s in fresh)
                        # Both clocks are this machine's.
                        att.notify(json.dumps({"type": "sent", "sends": [
                            {**s, "live": s["ts"] >= att.since} for s in fresh]}))
        except Exception as e:  # noqa: BLE001 (the loop outlives any tick)
            log(f"sent files error: {e!r}")
        try:
            await asyncio.wait_for(SENT_KICK.wait(), SENT_POLL_S)
        except asyncio.TimeoutError:
            pass
        SENT_KICK.clear()


# ---------------------------------------------------------------------------
# Pictures opened on the computer
# ---------------------------------------------------------------------------
# A script that opens the picture it made (xdg-open, `open`, PIL's show(), feh)
# puts it on the computer's own screen. To have it in the client as well, a
# session made here gets a folder at the front of its PATH with a stand-in for
# each such program there is: a few lines of sh that write down what is being
# opened and then become the real program. Everything is generated here, in
# OPENS_DIR:
#
#   bin/  the stand-ins, rewritten as programs come and go
#   zsh/  a .zshenv that lets the user's own rc files run and then puts bin/
#         back in front, for those that rebuild PATH (macOS's do)
#   new/  one record for each open, until opens_take has read it
#
# A stand-in never fails the program it stands for: whatever goes wrong before
# the exec is left out, and a shell whose PATH still names a folder that has
# gone just finds the real one. POCKETTUI_OPENS=0 turns it all off: for the
# server in its environment, for the sessions of a tmux server in that one's
# (`set-environment -g POCKETTUI_OPENS 0`, or its removal mark, -gr), and for
# one shell in the shell's.

OPENS_DIR = Path.home() / ".pockettui" / "opens"
# For a program in a sandbox that can write to the temporary folder only.
OPENS_TMP = Path(f"/tmp/pockettui-{os.getuid()}")
OPENS_SWITCH = "POCKETTUI_OPENS"
# In a folder of stand-ins, this one or another install's: none there is ever
# taken for the real program.
OPENS_MARK = ".pockettui-stand-ins"

# The programs that open files on a desktop, and the first argument that makes
# them do so where they do other things too.
OPENS_PROGRAMS = {
    **dict.fromkeys((["open"] if sys.platform == "darwin" else []) + """
        xdg-open gnome-open kde-open kde-open5 exo-open mimeopen see run-mailcap
        feh eog eom loupe gwenview display ristretto shotwell geeqie sxiv nsxiv imv
        gthumb nomacs xviewer gpicview qiv viewnior pqiv swayimg xv
        evince okular zathura xpdf mupdf atril xreader papers qpdfview
        mpv vlc totem ffplay mplayer celluloid
        """.split(), ""),
    "gio": "open", "gm": "display", "qlmanage": "-p"}
# Arguments with which a program shows no picture: in the Finder, as wallpaper.
OPENS_NOT = {"open": "-R|--reveal", "feh": "--bg-*"}

OPENS_FILES = 20            # of one open: the first ones of `feh *.png`
OPENS_WAITING = 200         # records left lying, past which no more are written
OPENS_RECORD_MAX = 256 << 10
# Of one pane in OPENS_BURST_S: a script that opens hundreds shows the first.
OPENS_BURST = 20
OPENS_BURST_S = 60.0
OPENS_KEEP = 500            # remembered, over all sessions
OPENS_HELD = 100            # files held open at a time
OPENS_NEAR_S = 60.0         # opens this close together are one group
OPENS_STILL_S = 0.5         # unwritten for this long, a file is finished
OPENS_SETTLE_S = 10.0       # the longest wait for that
OPENS_FRESH_S = 15.0        # opened this lately, it is of the reply in progress
OPENS_REFRESH_S = 60.0

OPENS_LOCK = threading.RLock()
# The files opened, oldest first, as opens.json has them; None until read.
OPENS: list[dict] | None = None
_OPENS_TAKING: list[dict] = []      # those still being copied
_OPENS_IDS = itertools.count()
_OPENS_REFRESHED = float("-inf")
_OPENS_LOGGED = float("-inf")

# $1 and on are the program's own arguments. All that is done about them is in
# a subshell, its own variables and errors included, and none of it starts a
# program. `chain` is the processes above this one, for whose pane it is, and
# `init` the first of all, by which the server tells a sandbox with a process
# list of its own.
OPENS_SH = r"""#!/bin/sh
# PocketTUI's stand-in for @NAME@: notes the picture about to be opened, then
# runs the real one. Written by the PocketTUI server; POCKETTUI_OPENS=0 in the
# environment turns it off.
if [ "${POCKETTUI_OPENS-}" != 0 ] && [ -n "${TMUX_PANE-}${CODEX_THREAD_ID-}" ]@ONLY@; then
  for __ptui_x do
    case $__ptui_x in
      http://*|https://*) ;;
      @EXTS@) (
@NOT@        chain= p=$PPID k=40
        while [ -r "/proc/$p/status" ] && [ "$p" -gt 1 ] && [ $((k -= 1)) -gt 0 ]; do
          chain="$chain $p" up=
          while read -r key val; do
            case $key in PPid:) up=$val; break;; esac
          done < "/proc/$p/status"
          p=${up:-0}
        done
        [ -e /proc/self ] && chain="$chain $p"
        init=
        [ -r /proc/1/comm ] && read -r init < /proc/1/comm
        crowded() { [ $# -gt @WAITING@ ]; }
        for d in @NEW@ @TMP@; do
          [ -d "$d" ] && [ ! -L "$d" ] && [ -O "$d" ] || continue
          crowded "$d"/* && continue
          { n=0
            printf '%s\0' 1 "${TMUX-}" "${TMUX_PANE-}" "${CODEX_THREAD_ID-}" "$init" "$chain" "$PWD"
            for a do
              case $a in
                @EXTS@) case $a in file://*) ;; *) [ -f "$a" ] || continue;; esac
                  [ $((n += 1)) -le @FILES@ ] || break
                  printf '%s\0' "$a";;
              esac
            done
            printf end
          } > "$d/$PPID-$$" && break
        done
      ) >/dev/null 2>&1; break;;
    esac
  done
fi
__ptui_x=$PATH:
while [ -n "$__ptui_x" ]; do
  __ptui_d=${__ptui_x%%:*} __ptui_x=${__ptui_x#*:}
  __ptui_d=${__ptui_d:-.}
  [ -f "$__ptui_d/@NAME@" ] && [ -x "$__ptui_d/@NAME@" ] && [ ! -e "$__ptui_d/@MARK@" ] &&
    exec "$__ptui_d/@NAME@" "$@"
done
echo "@NAME@: command not found" >&2
exit 127
"""

# What zsh reads first where ZDOTDIR says so (opens_new_session). The user's
# .zshenv next, and from there on their own files, under the ZDOTDIR a session
# has had all along. The rest waits for the first prompt, when all have run.
OPENS_ZSHENV = r"""# Written by the PocketTUI server.
export ZDOTDIR=@HOME@
{
  [[ ! -r $ZDOTDIR/.zshenv ]] || source $ZDOTDIR/.zshenv
} always {
  if [[ -o interactive ]]; then
    _pockettui_opens() {
      emulate -L zsh
      precmd_functions=(${precmd_functions:#_pockettui_opens})
      unfunction _pockettui_opens
      path=(${path:#@BIN@})
      [[ ${POCKETTUI_OPENS-} == 0 ]] || path=(@BIN@ $path)
    }
    typeset -ga precmd_functions
    precmd_functions+=(_pockettui_opens)
  fi
}
"""


def opens_off() -> bool:
    return os.environ.get(OPENS_SWITCH) == "0"


def opens_refused(env: str) -> bool:
    """Whether a tmux server's environment, as it prints it, says no."""
    return not {f"{OPENS_SWITCH}=0", f"-{OPENS_SWITCH}"}.isdisjoint(env.splitlines())


def opens_private(folder: Path) -> bool:
    """Make a folder only the user can reach, or say that it is not one."""
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(folder)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return False
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(folder, 0o700)
        return True
    except OSError:
        return False


def opens_script(name: str) -> str:
    exts = "|".join("*." + "".join(f"[{c}{c.upper()}]" if c.isalpha() else c
                                   for c in ext[1:]) for ext in MEDIA_TYPES)
    first = OPENS_PROGRAMS[name]
    text = OPENS_SH
    for key, value in {
            "NAME": name, "MARK": OPENS_MARK, "EXTS": exts,
            "ONLY": f' && [ "${{1-}}" = {first} ]' if first else "",
            "NOT": (f"        for a do case $a in {OPENS_NOT[name]}) exit;; esac; done\n"
                    if name in OPENS_NOT else ""),
            "WAITING": str(OPENS_WAITING), "FILES": str(OPENS_FILES),
            "NEW": shlex.quote(str(OPENS_DIR / "new")),
            "TMP": shlex.quote(str(OPENS_TMP))}.items():
        text = text.replace(f"@{key}@", value)
    return text


def opens_installed(path: str) -> list[str]:
    """Which of the programs there are, on `path` or where one always looks."""
    folders = [d for d in dict.fromkeys([*path.split(os.pathsep), "/usr/local/bin",
                                         "/opt/homebrew/bin", "/usr/bin", "/bin"])
        if os.path.isabs(d) and not os.path.exists(os.path.join(d, OPENS_MARK))]
    return [n for n in OPENS_PROGRAMS
            if any(os.path.isfile(p) and os.access(p, os.X_OK)
                   for p in (os.path.join(d, n) for d in folders))]


def opens_refresh() -> bool:
    """Bring OPENS_DIR in line with the programs there are now. False where it
    cannot be used."""
    global _OPENS_REFRESHED
    with OPENS_LOCK:
        if not all(opens_private(d) for d in (
                OPENS_DIR, OPENS_DIR / "bin", OPENS_DIR / "zsh", OPENS_DIR / "new")):
            return False
        opens_private(OPENS_TMP)
        bin_ = OPENS_DIR / "bin"
        quoted = shlex.quote(str(bin_))
        want = {bin_ / OPENS_MARK: "", OPENS_DIR / "zsh" / ".zshenv": OPENS_ZSHENV
                .replace("@HOME@", shlex.quote(os.path.expanduser("~"))).replace("@BIN@", quoted)}
        # tmux's PATH and the server's own: neither has to be the whole of it.
        path = tmux("show-environment", "-g", "PATH")[1].strip().partition("=")[2]
        for name in opens_installed(os.pathsep.join((path, os.environ.get("PATH", "")))):
            want[bin_ / name] = opens_script(name)
        try:
            for p, text in want.items():
                try:
                    if p.read_text("utf-8") == text:
                        continue
                except (OSError, ValueError):
                    pass
                atomic_write(p, text.encode("utf-8"), 0o755 if text.startswith("#!") else 0o644)
            for name in OPENS_PROGRAMS:
                if bin_ / name not in want:
                    (bin_ / name).unlink(missing_ok=True)
        except OSError as e:
            log(f"opened files: {OPENS_DIR}: {e!r}")
            return False
        _OPENS_REFRESHED = time.monotonic()
        return True


def opens_remove() -> None:
    """Take the stand-ins away, for a server that is told to have none."""
    for name in (*OPENS_PROGRAMS, OPENS_MARK):
        try:
            (OPENS_DIR / "bin" / name).unlink(missing_ok=True)
        except OSError:
            pass


def tmux_new_session(name: str, *args: str) -> int:
    """`tmux new-session -d` for a session of the user's, and its exit code.

    The first pane's PATH is that of the tmux client that asks for it, so that
    is where the stand-ins go in front; later windows take the session's, set
    once there is one, from the server's own. For zsh ZDOTDIR leads to our
    .zshenv, for the first pane only: by the time a later one starts the folder
    may have gone, and zsh would come up without the user's files.
    """
    home = os.path.expanduser("~")
    plain = ("new-session", "-d", *tmux_zdotdir_env(home), "-s", name, *args)
    if opens_off():
        return tmux(*plain)[0]
    rc, out = tmux("show-environment", "-g")
    running, env = rc == 0, dict(x.partition("=")[::2] for x in out.splitlines())
    if opens_refused(out):
        return tmux(*plain)[0]
    bin_ = str(OPENS_DIR / "bin")

    def without(path: str) -> str:
        return os.pathsep.join(d for d in path.split(os.pathsep) if d != bin_)

    mine = without(os.environ.get("PATH") or os.defpath)
    path = without(env.get("PATH") or mine)
    rc_file = OPENS_DIR / "zsh" / ".zshenv"
    fresh = time.monotonic() - _OPENS_REFRESHED < OPENS_REFRESH_S and rc_file.is_file()
    if not fresh and not opens_refresh():
        return tmux(*plain)[0]
    zsh = (os.path.basename(restore_default_shell()) == "zsh"
           and not tmux("show-option", "-gv", "default-command")[1].strip())
    rc, _ = tmux("new-session", "-d",
                 *tmux_zdotdir_env(str(rc_file.parent) if zsh else home),
                 "-s", name, *args, path=f"{bin_}{os.pathsep}{mine}")
    if rc == 0:
        # A server started just now has taken that client's PATH for its own.
        tmux(*(() if running else ("set-environment", "-g", "PATH", mine, ";")),
             *(("set-environment", "-t", name, "ZDOTDIR", home, ";")
               if zsh and tmux_version() >= (3, 2) else ()),
             "set-environment", "-t", name, "PATH", f"{bin_}{os.pathsep}{path}")
    return rc


def opens_view(view: str, session: str) -> None:
    """A window opened from a device is made in the device's view, so that gets
    the PATH its session has."""
    if opens_off():
        return
    rc, out = tmux("show-environment", "-t", f"={session}", "PATH")
    if rc == 0 and out.startswith(f"PATH={OPENS_DIR / 'bin'}{os.pathsep}"):
        tmux("set-environment", "-t", view, "PATH", out.rstrip("\n")[len("PATH="):])


# ---- the records ----

def opens_all() -> list[dict]:
    """OPENS, read from the disk the first time. Under OPENS_LOCK."""
    global OPENS
    if OPENS is None:
        try:
            rows = json.loads((OPENS_DIR / "opens.json").read_text("utf-8"))
            OPENS = [r for r in rows if isinstance(r, dict) and r.keys() >= {
                "id", "srv", "pid", "thread", "ts", "group", "path", "size", "mtime", "sha"}]
        except (OSError, ValueError, TypeError):
            OPENS = []
    return OPENS


def opens_save() -> None:
    try:
        atomic_write(OPENS_DIR / "opens.json", json.dumps(opens_all()).encode("utf-8"), 0o600)
    except OSError as e:
        log(f"opened files: {e!r}")


def opens_path(arg: str, cwd: str) -> str:
    """The file an argument names, or ""."""
    if arg.startswith("file://"):
        host, slash, rest = arg[len("file://"):].partition("/")
        if host not in ("", "localhost"):
            return ""
        arg = urllib.parse.unquote(slash + rest)
    path = os.path.normpath(os.path.join(cwd, arg))
    return (path if os.path.isabs(path) and "\0" not in path
            and os.path.splitext(path)[1].lower() in MEDIA_TYPES else "")


def opens_record(p: Path) -> tuple[dict | None, bool]:
    """One record, and whether it is still being written. Anything in there may
    have been put there by any program of the user's."""
    try:
        with open(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC),
                  "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                return None, False
            raw = fh.read(OPENS_RECORD_MAX)
    except OSError:
        return None, False
    *head, end = raw.split(b"\0")
    if end != b"end":
        return None, time.time() - st.st_mtime < 2
    text = [os.fsdecode(x) for x in head]
    if len(text) < 8 or text[0] != "1":
        return None, False
    _, tmux_, pane, thread, init, chain, cwd, *args = text
    paths = [f for a in args[:OPENS_FILES] if (f := opens_path(a, cwd))]
    return {"ts": st.st_mtime, "tmux": tmux_, "pane": pane,
            "thread": thread if RESTORE_ID_RE.fullmatch(thread) else "",
            "chain": ([int(x) for x in chain.split() if x.isdigit()]
                      if init == opens_comm(1) else []),
            "paths": list(dict.fromkeys(paths))}, False


def opens_comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def opens_orphan(pid: int) -> bool:
    """Whether a process is what those without a parent are handed to."""
    return pid <= 1 or opens_comm(pid) == "systemd"


def opens_pane(rec: dict, panes: dict[str, dict]) -> dict | None:
    """The pane a record is from, or None.

    $TMUX_PANE says so, unless it was handed down to a process that serves other
    panes too, such as the daemon that every Codex shares. So it is believed
    when the pane's shell is above the process, or when what is above it says
    nothing: its parent has ended, it is in a sandbox with a process list of its
    own, or there is no /proc. A Codex command also says which conversation it is
    from, and that then goes before the variable: the pane is found later, by
    opens_sends.
    """
    server = rec["tmux"].split(",")
    pane = panes.get(rec["pane"])
    if pane is None or len(server) < 2 or server[1] != pane["srv"].partition(":")[0]:
        return None
    if pane["pid"] in rec["chain"]:
        return pane
    if rec["thread"]:
        return None
    return pane if not rec["chain"] or opens_orphan(rec["chain"][0]) else None


def opens_panes() -> dict[str, dict] | None:
    rc, out = tmux("list-panes", "-a", "-F",
                   "#{pid}:#{start_time}\t#{pane_id}\t#{pane_pid}\t#{session_name}")
    if rc != 0:
        return None
    rows = (x.split("\t", 3) for x in out.splitlines())
    return {r[1]: {"srv": r[0], "pid": int(r[2]), "session": r[3]}
            for r in rows if len(r) == 4 and r[2].isdigit()}


def opens_names() -> tuple[list[Path], bool]:
    """The records there are, oldest first, and whether that is all of them."""
    found = []
    for folder in (OPENS_DIR / "new", OPENS_TMP):
        try:
            st = os.lstat(folder)
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
                    or stat.S_IMODE(st.st_mode) & 0o077):
                continue
            with os.scandir(folder) as rows:
                # By length first: 9 comes before 10 where the clock is the same.
                found += [(e.stat(follow_symlinks=False).st_mtime_ns, len(e.name), e.path)
                          for e in rows if not e.is_dir(follow_symlinks=False)]
        except OSError:
            pass
    return [Path(p) for *_, p in sorted(found)[:OPENS_KEEP]], len(found) <= OPENS_KEEP


def opens_take(done=lambda: None) -> bool:
    """Read the records there are and have each file copied, `done` being called
    after each one. True where a record was still being written.

    The files are held open before anything else is looked at: what made one may
    delete it as soon as the real program has returned.
    """
    names, all_ = opens_names()
    again, taken = not all_, []
    for p in names:
        if len(taken) >= OPENS_HELD:
            again = True
            break
        rec, busy = opens_record(p)
        again |= busy
        if busy:
            continue
        try:
            p.unlink()
        except OSError:
            continue        # it would be read again and again
        for path in rec["paths"] if rec else ():
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            except OSError:
                continue
            taken.append((rec, path, fd))
    if not taken:
        return again
    panes = opens_panes() or {}
    if opens_refused(tmux("show-environment", "-g")[1]):
        for *_, fd in taken:
            os.close(fd)
        return again
    dropped = 0
    for rec, path, fd in taken:
        st, pane = os.fstat(fd), opens_pane(rec, panes)
        e = {"id": f'opened-{int(rec["ts"] * 1000)}-{os.getpid()}-{next(_OPENS_IDS):06}',
             "srv": pane["srv"] if pane else "", "pid": pane["pid"] if pane else 0,
             "session": pane["session"] if pane else "",
             "thread": "" if pane else rec["thread"],
             "ts": rec["ts"], "group": "", "path": path,
             "size": st.st_size, "mtime": st.st_mtime_ns, "sha": ""}
        with OPENS_LOCK:
            same = [o for o in (*opens_all(), *_OPENS_TAKING)
                    if (o["srv"], o["pid"], o["thread"]) == (e["srv"], e["pid"], e["thread"])]
            fits = (stat.S_ISREG(st.st_mode) and (pane or e["thread"])
                    and not any((o["path"], o["size"], o["mtime"])
                                == (path, e["size"], e["mtime"]) for o in same))
            if fits and sum(abs(o["ts"] - e["ts"]) < OPENS_BURST_S for o in same) >= OPENS_BURST:
                fits, dropped = False, dropped + 1
            if fits:
                _OPENS_TAKING.append(e)
        if fits:
            threading.Thread(target=opens_keep, args=(e, fd, done), daemon=True,
                             name="opens-keep").start()
        else:
            os.close(fd)
    global _OPENS_LOGGED
    if dropped and time.monotonic() - _OPENS_LOGGED > OPENS_BURST_S:
        _OPENS_LOGGED = time.monotonic()
        log(f"opened files: more than {OPENS_BURST} in {OPENS_BURST_S:.0f} s, the rest left out")
    return again


def opens_forget() -> None:
    """Drop what was opened in panes that are gone: a later one can have the
    same process id."""
    with OPENS_LOCK:
        if not opens_all() or not (panes := opens_panes()):
            return
        alive = {(p["srv"], p["pid"]) for p in panes.values()}
        kept = [o for o in opens_all() if (o["srv"], o["pid"]) in alive
                or o["thread"] and o["ts"] > time.time() - 86400]
        if len(kept) < len(opens_all()):
            opens_all()[:] = kept
            opens_save()


def opens_settled(fd: int) -> os.stat_result | None:
    """The file once nobody writes to it any more."""
    st, until = os.fstat(fd), time.monotonic() + OPENS_SETTLE_S
    while time.time() - st.st_mtime < OPENS_STILL_S or not st.st_size:
        if time.monotonic() > until:
            return None
        time.sleep(OPENS_STILL_S / 2)
        now = os.fstat(fd)
        if st.st_size and (now.st_size, now.st_mtime_ns) == (st.st_size, st.st_mtime_ns):
            break
        st = now
    return st


def opens_keep(e: dict, fd: int, done) -> None:
    """Copy one file that was opened and put it on record, unless what is in it
    is there already: PIL, for one, writes a new file each time."""
    try:
        with open(fd, "rb") as src:
            st = opens_settled(fd)
            if st is None:
                return
            e.update(size=st.st_size, mtime=st.st_mtime_ns, ts=max(e["ts"], st.st_mtime))
            sent_keep(opens_send(e), 0, src=src)
        e["sha"] = str(sent_index_read()["sends"].get(e["id"] + "/0") or "").partition("/")[0]
        with OPENS_LOCK:
            rows = opens_all()
            if e["sha"] and any(o["sha"] == e["sha"] and (o["srv"], o["pid"], o["thread"])
                                == (e["srv"], e["pid"], e["thread"]) for o in rows):
                return
            rows.append(e)
            rows.sort(key=lambda o: (o["ts"], o["id"]))
            del rows[:-OPENS_KEEP]
            opens_save()
    except Exception as err:  # noqa: BLE001 (the next one is another matter)
        log(f"opened files: {e['path']}: {err!r}")
    finally:
        with OPENS_LOCK:
            _OPENS_TAKING.remove(e)
        done()


# ---- to the clients ----

def opens_send(e: dict) -> dict:
    return {"id": e["id"], "agent": "opened", "group": e["group"], "ts": e["ts"], "caption": "",
            "files": [sent_file({"path": e["path"], "size": e["size"],
                                 "content_sha256": e["sha"]}, "")]}


def opens_known() -> dict[str, dict]:
    with OPENS_LOCK:
        return {} if opens_off() else {e["id"]: opens_send(e) for e in opens_all()}


def opens_unplaced() -> list[str]:
    """The sessions with a file nobody has put in a group yet."""
    if opens_off():
        return []
    with OPENS_LOCK:
        return list({e["session"] for e in opens_all() if e["pid"] and not e["group"]
                     and e.get("session") and time.time() - e["ts"] < 2 * OPENS_FRESH_S})


def opens_sends(pid: str, pane: SentPane, sends: dict) -> list[dict]:
    """What was opened in a pane, as sends, less what is among its agent's.

    Each is put in a group here, once: that of the agent's reply in progress, if
    one is running and the file was opened just now, or that of what was opened
    shortly before. An agent whose conversation is not known yet is waited for.
    """
    if opens_off():
        return []
    with OPENS_LOCK:
        for e in opens_all():
            if e["thread"] and e["thread"] == pane.sid:
                e.update(pid=int(pid), thread="", srv=(next(
                    (p["srv"] for p in (opens_panes() or {}).values() if p["pid"] == int(pid)), "")))
        mine = [e for e in opens_all() if e["pid"] == int(pid)]
        for n, e in enumerate(mine):
            if e["group"]:
                continue
            fresh = time.time() - e["ts"] < OPENS_FRESH_S
            if fresh and pane.sid and pane.source and (log_ := SENT_LOGS.get(pane.sid)) and log_.path:
                e["group"] = pane.source.reply(log_)
            elif fresh and pane.source and pane.agent != int(pid) and sent_alive(pane.agent):
                continue
            else:
                near = next((o["group"] for o in reversed(mine[:n]) if o["group"].startswith("opened-")
                             and e["ts"] - o["ts"] < OPENS_NEAR_S), "")
                e["group"] = near or e["id"]
            opens_save()
        theirs = [(f, s["ts"]) for s in sends.values() for f in s["files"]]
        return [opens_send(e) for e in mine if e["group"] and not any(
            e["sha"] and f["sha"] == e["sha"]
            or f["path"] == e["path"] and f["size"] in (None, e["size"]) and e["mtime"] <= ts * 1e9
            for f, ts in theirs)]


# ---- noticing ----

def opens_waiter(stop: int):
    """A function that waits up to so many seconds for a record to be written
    or `stop` to be readable: by inotify, by kqueue, or else by the clock."""
    folders = [OPENS_DIR / "new", OPENS_TMP]
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        events = open(fd, "rb", buffering=0)    # closed along with `wait`

        def wait(timeout: float) -> None:
            # Again each time, which changes nothing for a folder that is still
            # the same one. IN_CLOSE_WRITE | IN_MOVED_TO | IN_ONLYDIR.
            for folder in folders:
                libc.inotify_add_watch(fd, os.fsencode(folder), 0x01000088)
            if events in select.select([events, stop], [], [], timeout)[0]:
                events.read(1 << 16)
        return wait
    if hasattr(select, "kqueue"):
        kq = select.kqueue()
        kq.control([select.kevent(stop, select.KQ_FILTER_READ, select.KQ_EV_ADD)], 0)
        watched: dict[Path, tuple[int, int]] = {}

        def wait(timeout: float) -> None:
            for folder in folders:
                try:
                    ino = os.stat(folder).st_ino
                    if folder in watched and watched[folder][1] == ino:
                        continue
                    if folder in watched:
                        os.close(watched.pop(folder)[0])
                    dirfd = os.open(folder, os.O_RDONLY | os.O_CLOEXEC)
                except OSError:
                    continue
                watched[folder] = dirfd, ino
                kq.control([select.kevent(dirfd, select.KQ_FILTER_VNODE,
                                          select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                                          select.KQ_NOTE_WRITE)], 0)
            kq.control(None, 8, timeout)
        return wait
    raise OSError(errno.ENOSYS, "no way to watch a folder")


def opens_watch(stop: int, done) -> None:
    """Take in records as they are written, and keep the stand-ins in line with
    the programs there are, until `stop` can be read."""
    def by_clock(timeout: float) -> None:
        select.select([stop], [], [], min(timeout, SENT_POLL_S))

    try:
        wait = opens_waiter(stop)
    except (OSError, AttributeError) as e:
        log(f"opened files: looked for every {SENT_POLL_S} s: {e!r}")
        wait = by_clock
    # The first wait is short: it is what sets the watch up.
    again = True
    while not select.select([stop], [], [], 0)[0]:
        try:
            if time.monotonic() - _OPENS_REFRESHED >= OPENS_REFRESH_S:
                opens_refresh()
                opens_forget()
            wait(0.02 if again else OPENS_REFRESH_S)
            again = opens_take(done)
        except Exception as e:  # noqa: BLE001 (the thread outlives any record)
            log(f"opened files: {e!r}")
            again, wait = False, by_clock
    os.close(stop)


@contextmanager
def opens_watching(done):
    """The watch, for as long as the block runs."""
    if opens_off():
        opens_remove()
        yield
        return
    r, w = os.pipe()
    threading.Thread(target=opens_watch, args=(r, done), daemon=True,
                     name="opens-watch").start()
    try:
        yield
    finally:
        os.close(w)


# ---------------------------------------------------------------------------
# Notification transports
# ---------------------------------------------------------------------------
# Web Push through pywebpush, which is deliberately optional: the server must
# boot and serve without it (the import is lazy, status answers push:false,
# subscribe answers 503). ntfy is the zero-dependency alternative — one env
# var, plain urllib. Neither transport may ever take a request or the watcher
# down with it: every failure is logged and swallowed.

# VAPID keypair (0600, like the token) and the push subscriptions. Both are
# state this install mints, never something to commit.
VAPID_PATH = HERE / ".vapid.json"
PUSH_SUBS_PATH = HERE / ".push_subs.json"

# One row per paired browser is plenty; 20 leaves room for re-pairs before
# the oldest is evicted.
PUSH_SUBS_MAX = 20
RATE_PUSH = 10


def _webpush_module():
    """pywebpush, or None where it is not installed. The single seam every
    push path goes through, so tests (and a bare install) degrade in one
    place."""
    try:
        import pywebpush
        return pywebpush
    except Exception:  # noqa: BLE001 — a broken wheel reads as "not installed"
        return None


def push_available() -> bool:
    return _webpush_module() is not None


# The capability map is frozen here rather than beside server_capabilities(),
# because push_available() is the one input it has that is defined this far
# down: an installed-or-not import cannot change while the process runs, so
# asking once is asking enough.
CAPABILITIES = server_capabilities()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def vapid_keys() -> dict:
    """The VAPID keypair, minted on first need and kept at VAPID_PATH.

    Raw urlsafe-base64: the public half is exactly what pushManager.subscribe
    wants as applicationServerKey, and pywebpush's Vapid.from_string accepts
    the private half as-is. Only reached behind push_available(), so the
    cryptography import (a pywebpush dependency) cannot be the thing that
    breaks a bare install.
    """
    try:
        data = json.loads(VAPID_PATH.read_text(encoding="utf-8"))
        if data.get("private_key") and data.get("public_key"):
            return data
    except (OSError, ValueError):
        pass
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    data = {
        "private_key": _b64url(
            key.private_numbers().private_value.to_bytes(32, "big")),
        "public_key": _b64url(key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint)),
    }
    # Mode set before the secret lands, same as write_token.
    fd = os.open(VAPID_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.chmod(VAPID_PATH, 0o600)
    return data


def load_push_subs() -> list[dict]:
    try:
        data = json.loads(PUSH_SUBS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_push_subs(subs: list[dict]) -> None:
    # 0600 like the token: an endpoint URL is a capability to send this
    # phone notifications.
    fd = os.open(PUSH_SUBS_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(subs, fh)


# A push is redundant while the user is looking at the app — the in-app
# badges are the signal there. Only an explicit visible=true from
# the client suppresses; the default is hidden, and the state dies with the
# socket. A socket silent longer than this bound is not believed either: a
# dead-but-undetected TCP connection must not swallow notifications forever.
# In practice suppression lifts near-instantly anyway — the client sends
# hidden on lock/app-switch, and iOS kills the socket seconds later.
VISIBLE_STALE_S = 90.0


def visible_devs() -> set[str]:
    """Device names whose attached client is on screen right now.

    Presence is a property of the socket, never of the PTY: an attachment
    lingering after its socket died (see linger_pty) is a phone in a pocket,
    and counting it would swallow exactly the notifications that phone needs.
    `live` is what enforces that — a lingering attachment keeps the visibility
    its device last reported (Attachment.adopt needs it) and is excluded here
    however that reads.

    Read from the watcher's worker thread, written on the event loop — the
    same GIL-protected-dict discipline WATCHER lives under.
    """
    mono = time.monotonic()
    return {att.dev for att in list(ATTACHED.values())
            if att.live and att.visible
            and mono - att.last_seen <= VISIBLE_STALE_S}


def send_webpush_all(payload: dict) -> None:
    """One notification to every stored subscription; 404/410 prunes."""
    mod = _webpush_module()
    if mod is None:
        return
    subs = load_push_subs()
    if not subs:
        return
    try:
        private_key = vapid_keys()["private_key"]
    except Exception as e:  # noqa: BLE001
        log(f"webpush: no vapid keys ({e!r})")
        return
    data = json.dumps(payload)
    visible = visible_devs()
    kept, pruned = [], False
    for entry in subs:
        # This device is in the app right now: hold its send, keep the sub.
        # Subscriptions carry the same dev name the attachment does, which is
        # what makes the hold per-device rather than global.
        if str(entry.get("dev", "")) in visible:
            kept.append(entry)
            log(f"webpush hold dev={entry.get('dev', '')!r} (client visible)")
            continue
        endpoint = str(entry.get("endpoint", ""))
        origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(endpoint))
        try:
            # Apple validates the VAPID claims: a mailto: on a non-public
            # domain (localhost) is a 403 BadJwtToken, and exp must be less
            # than 24 h out — pinned here rather than inherited from library
            # defaults (py_vapid's is exactly 24 h).
            mod.webpush(
                entry.get("subscription") or {}, data,
                vapid_private_key=private_key,
                vapid_claims={"sub": "https://pockettui.com",
                              "aud": origin,
                              "exp": int(time.time()) + 12 * 3600},
                ttl=3600)
            kept.append(entry)
        except Exception as e:  # noqa: BLE001 — one dead sub must not stop the rest
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in (404, 410):
                # The browser dropped this subscription for good.
                pruned = True
                log(f"webpush prune status={status} endpoint={endpoint[:60]}")
            else:
                kept.append(entry)
                log(f"webpush fail: {e!r}")
    if pruned:
        save_push_subs(kept)


def _ntfy_header(text: str) -> str:
    """A header value urllib will accept: RFC 2047 when it is not latin-1."""
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return "=?UTF-8?B?" + base64.b64encode(text.encode()).decode() + "?="


def send_ntfy(payload: dict) -> None:
    """POST the notification to the configured ntfy topic, if there is one.

    Server-side env config, no UI: POCKETTUI_NTFY_URL is the full topic URL
    (any ntfy server). POCKETTUI_APP_URL, when set, makes tapping the ntfy
    notification open the app on that session, the same landing the Web Push
    tap gets.
    """
    url = os.environ.get("POCKETTUI_NTFY_URL", "")
    if not url:
        return
    # ntfy is one topic with no device identity, so any on-screen client
    # holds it back.
    if visible_devs():
        log("ntfy hold (client visible)")
        return
    title = str(payload.get("title", "PocketTUI"))
    body = str(payload.get("body", "") or payload.get("kind", ""))
    headers = {"Title": _ntfy_header(title), "Tags": "bell"}
    if payload.get("silent"):
        headers["Priority"] = "low"
    app_url = os.environ.get("POCKETTUI_APP_URL", "")
    if app_url:
        headers["Click"] = (app_url + "#session="
                            + urllib.parse.quote(str(payload.get("session", ""))))
    req = urllib.request.Request(
        url, data=f"{title}: {body}".encode("utf-8"),
        headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception as e:  # noqa: BLE001 — a transport, never an error source
        log(f"ntfy fail: {e!r}")


def dispatch_notification(payload: dict) -> None:
    """Send one notification through every configured transport."""
    try:
        send_webpush_all(payload)
    except Exception as e:  # noqa: BLE001
        log(f"webpush dispatch error: {e!r}")
    try:
        send_ntfy(payload)
    except Exception as e:  # noqa: BLE001
        log(f"ntfy dispatch error: {e!r}")


@app.get("/api/push/status")
def api_push_status() -> Response:
    """What this install can push with — the client's whole setup question.

    `push` false (pywebpush not installed) is a normal answer, not an error:
    the bell toggle still works, the ntfy transport still fires, and the
    client simply skips the subscribe step.
    """
    ok = push_available()
    key = ""
    if ok:
        try:
            key = vapid_keys()["public_key"]
        except Exception as e:  # noqa: BLE001 — unwritable state dir reads as no push
            log(f"vapid keys unavailable: {e!r}")
            ok = False
    return no_store(JSONResponse({
        "push": ok,
        "vapid_key": key,
        "subscribed": len(load_push_subs()),
        "ntfy": bool(os.environ.get("POCKETTUI_NTFY_URL", "")),
    }))


@app.post("/api/push/subscribe")
def api_push_subscribe(request: Request, body: dict = Body(...)) -> Response:
    """Store (or refresh) one browser's push subscription.

    Keyed by endpoint, and by dev tag when one is given — a phone
    re-registering under a new endpoint must not leave its old subscription
    behind to double-fire every notification.
    """
    refusal = throttled("push", RATE_PUSH, request)
    if refusal is not None:
        return refusal
    if not push_available():
        return JSONResponse({"error": "push_unavailable"}, status_code=503)

    sub = body.get("subscription")
    if not isinstance(sub, dict):
        return JSONResponse({"error": "bad_subscription"}, status_code=400)
    endpoint = str(sub.get("endpoint", ""))
    keys = sub.get("keys")
    if (not endpoint.startswith("https://") or not isinstance(keys, dict)
            or not keys.get("p256dh") or not keys.get("auth")):
        return JSONResponse({"error": "bad_subscription"}, status_code=400)
    dev = str(body.get("dev", ""))
    dev = dev if DEV_RE.match(dev) else ""

    subs = [s for s in load_push_subs()
            if s.get("endpoint") != endpoint
            and not (dev and s.get("dev") == dev)]
    subs.append({"endpoint": endpoint, "subscription": sub, "dev": dev,
                 "added": int(time.time())})
    # Oldest out past the cap — a phone re-pairing must never be refused for
    # the subscriptions its predecessors leaked.
    save_push_subs(subs[-PUSH_SUBS_MAX:])
    return no_store(JSONResponse({"ok": True}))


@app.post("/api/push/unsubscribe")
def api_push_unsubscribe(body: dict = Body(...)) -> Response:
    """Drop one subscription. Idempotent — a gone endpoint is a success."""
    endpoint = str(body.get("endpoint", ""))
    subs = load_push_subs()
    kept = [s for s in subs if s.get("endpoint") != endpoint]
    if len(kept) != len(subs):
        save_push_subs(kept)
    return no_store(JSONResponse({"ok": True}))


@app.post("/api/notify")
def api_notify(body: dict = Body(...)) -> Response:
    """Set a session's notification mode: "off", "on" (sound), or "quiet".

    Stored as the session's own `@notify` option, exactly as @alias is: it
    lives and dies with the session, every device sees the same answer, and
    only the group's representative is a valid target. A shell cached from
    before modes still posts the old boolean body, which maps onto two of the
    three modes.
    """
    name = str(body.get("session", ""))
    row = find_row(session_rows(), name)
    if row is None or not row["representative"]:
        return JSONResponse({"error": "no such session"}, status_code=404)

    if "mode" in body:
        mode = body.get("mode")
    else:
        mode = "on" if body.get("on") else "off"
    if mode not in ("off", "on", "quiet"):
        return JSONResponse({"error": "bad mode"}, status_code=400)
    # No "=" exact-match prefix: set-option rejects it, as noted in enable_mouse.
    if mode == "off":
        rc, _ = tmux("set-option", "-u", "-t", name, "@notify")
    else:
        rc, _ = tmux("set-option", "-t", name, "@notify", mode)
    if rc != 0:
        return JSONResponse({"error": "could not set notify"}, status_code=500)
    return no_store(JSONResponse({"session": name, "notify": mode}))


LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}


def die(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)
    raise SystemExit(1)


def write_runtime(host: str, port: int) -> None:
    """Record that this process is the backend, for the installer to read.

    Never fatal: a read-only install dir costs the installer its sharper
    diagnosis, not the user their server.
    """
    try:
        atomic_write(RUNTIME_PATH, json.dumps({
            "version": installed_version(),
            "pid": os.getpid(),
            "host": host,
            "port": port,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }).encode(), 0o644)
    except OSError as exc:
        log(f"could not write {RUNTIME_PATH}: {exc}")


def clear_runtime() -> None:
    """Drop the record on the way out, so a stale file never claims a pid.

    A kill -9 leaves it behind anyway, which is why the reader checks the pid
    rather than trusting the file's existence.
    """
    try:
        RUNTIME_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def selfcheck() -> int:
    """Does this copy of PocketTUI load? The installer's gate before a restart.

    An update that unpacked a file the interpreter cannot import is only found
    out when the service fails to answer, minutes later, with the old code
    already overwritten. Running the new app.py with --selfcheck first turns
    that into something install.sh can act on while it still has the old files
    in .prev: reaching this function at all proves the module imported, and the
    two things a bare import does not cover — the built shell on disk and the
    modules the routes reach for — are checked here.

    Nothing is started, no port is bound and no tmux is touched, so it is safe
    to run against a live install.
    """
    try:
        if not HTML_PATH.exists():
            raise FileNotFoundError(f"{HTML_PATH} is missing")
        for name in ("qrcodegen", "resolver"):
            importlib.import_module(name)
    except Exception as exc:
        print(f"selfcheck failed: {exc}", file=sys.stderr, flush=True)
        return 1
    print(f"selfcheck ok {installed_version() or 'unknown'}", flush=True)
    return 0


def rotate_token() -> None:
    """Replace the token on disk and print the new one.

    Every paired phone stored the old one, so this is not a silent operation —
    it is announced as re-pairing work rather than as a routine refresh.
    """
    token = generate_token()
    write_token(token)
    print(f"New PocketTUI token: {format_token(token)}")
    print(f"Stored in {TOKEN_PATH} (mode 0600).")
    print("Every paired phone must be re-paired with this token; the old one no "
          "longer works.")


# ---------------------------------------------------------------------------
# Daily install check
# ---------------------------------------------------------------------------
# Once per UTC day the server tells pockettui.com that this install is running:
# a random install id, the version, and the platform family and CPU type.
# Nothing else is sent, and nothing about the machine goes into the id.
# Switched off by POCKETTUI_NO_PING=1 or by a .no_ping file in the install dir
# (install.sh writes the file when it runs with the variable set), so the
# choice outlives a service that starts without the variable.
INSTALL_ID_PATH = HERE / ".install_id"
NO_PING_PATH = HERE / ".no_ping"
# The last UTC day a check went through, so a restart does not send a second.
PING_DAY_PATH = HERE / ".ping_day"
PING_URL = "https://pockettui.com/api/ping"
PING_TIMEOUT_S = 5
# How often the loop wakes to see whether the UTC day has turned.
PING_EVERY_S = 3600
INSTALL_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def ping_opted_out() -> bool:
    return os.environ.get("POCKETTUI_NO_PING", "") == "1" or NO_PING_PATH.exists()


def ensure_install_id() -> str:
    """This install's id, minted on first need; "" when it cannot be stored.

    An id that cannot be written is not sent either: a fresh one every day
    would count one computer as many.
    """
    try:
        cur = INSTALL_ID_PATH.read_text(encoding="utf-8").strip()
        if INSTALL_ID_RE.match(cur):
            return cur
    except OSError:
        pass
    new = secrets.token_hex(16)
    tmp = INSTALL_ID_PATH.with_name(INSTALL_ID_PATH.name + ".tmp")
    try:
        tmp.write_text(new + "\n", encoding="utf-8")
        os.replace(tmp, INSTALL_ID_PATH)
    except OSError:
        return ""
    return new


def ping_payload(install_id: str) -> dict:
    os_name = {"linux": "linux", "darwin": "mac"}.get(sys.platform, "other")
    machine = os.uname().machine.lower()
    arch = {"x86_64": "x86_64", "amd64": "x86_64",
            "arm64": "arm64", "aarch64": "arm64"}.get(machine, "other")
    return {"id": install_id, "v": installed_version(), "os": os_name, "arch": arch}


def ping_agent(version: str) -> str:
    """The check's User-Agent. Cloudflare answers urllib's own with a 403
    (error 1010) before the Function runs, so the request has to name itself."""
    v = re.sub(r"[^0-9A-Za-z.\-]", "", version)[:20]
    return f"PocketTUI/{v}" if v else "PocketTUI"


def send_ping(payload: dict) -> bool:
    req = urllib.request.Request(
        PING_URL, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": ping_agent(payload.get("v", ""))})
    try:
        with urllib.request.urlopen(req, timeout=PING_TIMEOUT_S) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def ping_once(today: str | None = None) -> bool:
    """Send today's check unless it is off or already sent. True if sent."""
    if ping_opted_out():
        return False
    today = today or time.strftime("%Y-%m-%d", time.gmtime())
    try:
        if PING_DAY_PATH.read_text(encoding="utf-8").strip() == today:
            return False
    except OSError:
        pass
    install_id = ensure_install_id()
    if not install_id or not send_ping(ping_payload(install_id)):
        return False
    try:
        PING_DAY_PATH.write_text(today + "\n", encoding="utf-8")
    except OSError:
        pass
    return True


async def ping_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(ping_once)
        except Exception:
            pass
        await asyncio.sleep(PING_EVERY_S)


def main() -> None:
    parser = argparse.ArgumentParser(description="PocketTUI — phone-facing tmux terminal")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5560)
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--rotate-token", action="store_true",
                        help="generate a new pairing token, print it, and exit")
    parser.add_argument("--selfcheck", action="store_true",
                        help="import check: exit 0 if this file and its "
                             "dependencies load, 1 otherwise")
    parser.add_argument("--no-auth", action="store_true",
                        help="serve with no token — refused unless bound to loopback")
    args = parser.parse_args()

    if args.rotate_token:
        rotate_token()
        return

    if args.selfcheck:
        raise SystemExit(selfcheck())

    global AUTH_TOKEN
    if args.no_auth:
        # The escape hatch is for a local-only session, and the default bind is
        # 0.0.0.0 — so without this check the flag would quietly publish an
        # unauthenticated shell to the whole network.
        if args.host not in LOOPBACK_HOSTS:
            die(f"--no-auth refused: --host {args.host} is not loopback.\n"
                f"An unauthenticated PocketTUI must not be reachable off this "
                f"machine. Either re-run with --host 127.0.0.1, or drop "
                f"--no-auth and pair with a token.")
        AUTH_TOKEN = None
        log("running with --no-auth on a loopback bind: no token required")
    else:
        AUTH_TOKEN = read_token()
        if not AUTH_TOKEN:
            die(f"No pairing token found at {TOKEN_PATH}.\n"
                f"PocketTUI bridges a shell to anything that can reach it, so it "
                f"will not start without one.\n"
                f"Generate one with:  {sys.executable} {Path(__file__).resolve()} "
                f"--rotate-token\n"
                f"or re-run ./install.sh, which sets one up for you.\n"
                f"To run without a token, bind to loopback only: --host 127.0.0.1 "
                f"--no-auth")
        log(f"pairing token loaded from {TOKEN_PATH}")

    # Before the server is up, so nothing this run attaches can be swept. It
    # lives here rather than in the app's lifespan because the test suite drives
    # the app through TestClient, and a lifespan hook would run this against the
    # developer's own tmux server before any fixture could stub it out.
    swept = sweep_views()
    if swept:
        log(f"swept {len(swept)} stale view(s) from an earlier run: "
            f"{', '.join(swept)}")

    install_title_hook()
    set_claude_hscroll()

    # The browse loop guard's one input: a target on this port that resolves
    # to this machine is us, and proxying ourselves through ourselves hangs.
    global LISTEN_PORT
    LISTEN_PORT = args.port
    write_runtime(args.host, args.port)
    # uvicorn takes SIGINT and SIGTERM for its own graceful shutdown and then
    # re-raises whichever it caught, under the handlers that were in place
    # before it ran. SIGINT's default raises KeyboardInterrupt, so the finally
    # below runs; SIGTERM's default ends the process where it stands, and
    # runtime.json would survive it claiming a pid that is gone. Making SIGTERM
    # a normal exit is all it takes for the cleanup to happen either way.
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    finally:
        clear_runtime()


if __name__ == "__main__":
    main()
