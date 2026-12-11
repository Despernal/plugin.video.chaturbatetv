"""Localhost rewriting proxy for Chaturbate HLS streams (Phase 4c).

The Phase 4a MVP only proxied the master playlist. ISA then went direct
to chaturbate edges for chunklists and segments, which 403'd because we
weren't able to inject the iPad UA + Referer on those follow-on
requests, and any single-use JWT in the chunklist URL was burned the
first time ISA fetched it (a refetch would 403 even with the right
headers).

This Phase 4c version proxies every layer (master -> chunklist ->
segment) and applies all eleven  PR #1818 lessons:

    47ccca1 - chunklist proxying + reconnect path skeleton
    1883c5a - retry reconnect on stream switch
    28ab198 - debug logging via gated _log
    00bdb74 - reconnect crash safety + STOP reinforcement
    5a01bef - watchdog after successful reconnect
    85b848d - serve cached playlists during reconnect
    ea3d1e7 - delay shutdown so ISA doesn't see ECONNREFUSED
    ba44c62 - segment proxying with three-tier fallback
    11721a3 - orphan cleanup + segment-fail wakes reconnect
    23c2cbb - lock the reconnect guard, split shutdown/close
    53acf18 - cache invalidation on refresh
    eb7785c - decompress gzipped manifests from mmcdn edges
    652f89d - terminal flag fast-path so ISA drains cleanly

Plus 7df873b's prefetch-master pattern is what start_proxy() does in
the entry path: master is fetched once with our headers so the JWT in
the URL gets used now, not on a later ISA hit.

State model (one ``_State`` instance per proxy invocation, protected
by the same lock as the ``ProxyHandle``):

    stream_url        - current upstream master URL (rotated on refresh)
    headers           - iPad UA + Referer
    url_map           - chunklist short-name -> absolute CDN URL
    chunklist_cache   - chunklist short-name -> last-known-good body
    seg_cdn_urls      - segment basename -> absolute CDN URL
    latest_seg        - chunklist short-name -> last-seen segment URL
    last_request      - timestamp of last ISA request
    last_refresh      - timestamp of last successful refresh_session
    reconnecting      - reentrancy guard
    stopping          - shutdown flag; threads exit cooperatively
    terminal          - giving up; handlers serve ENDLIST/410 fast path

Every meaningful state change calls ``logger._log`` so the user can
``tail -f chaturbatetv_feature.log`` and see the lifecycle of each
proxy instance. Logging is gated on the ``enh_debug`` setting; when
off, ``_log`` returns immediately with no I/O cost.
"""
from __future__ import annotations

import contextlib
import gzip
import http.client
import re
import ssl
import threading
import time
import zlib
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlparse

from resources.lib import browser_ua


# UA from browser_ua: fresh iPad Safari, randomized per run. This used to be a
# 2014 iOS 8.1 string -- a stale fingerprint. session_ua() is the SAME UA the
# resolve path uses this run; Chaturbate blocks default/bot UAs so keep it iPad.
_IPAD_UA = browser_ua.session_ua()


_FETCH_TIMEOUT = 10.0

# Chaturbate's chunklist URLs follow ``chunklist_<bandwidth>_<track>``;
# we extract a stable "short name" key so we can map the same logical
# chunklist across session rotations. The middle token can be ``w12345``
# style on real chaturbate edges and ``\d+`` style on test stubs, so we
# just match a word-class run.
# We also accept ``audio_*`` short names (EXT-X-MEDIA AUDIO entries are
# their own chunklists and must be proxied too).
_CHUNKLIST_NAME_RE = re.compile(r"((?:chunklist|audio)_\w+)")

# The big regex that finds an absolute chunklist URL anywhere in a
# master body so we can rewrite it to /chunklist?name=X.
_ABS_CHUNKLIST_RE = re.compile(
    r"^(https?://[^\s]+\.m3u8[^\s]*)$",
    re.MULTILINE,
)
_ABS_CHUNKLIST_URI_RE = re.compile(
    r'URI="(https?://[^"]+\.m3u8[^"]*)"',
    re.IGNORECASE,
)

# Segment URLs in chunklists - we rewrite these too so ISA never goes
# direct to the CDN.
_ABS_SEG_RE = re.compile(
    r"^(https?://[^\s]+\.m4s[^\s]*)$",
    re.MULTILINE,
)
_ABS_SEG_URI_RE = re.compile(
    r'URI="(https?://[^"]+\.m4s[^"]*)"',
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# Logging helper - gated, redacted
# --------------------------------------------------------------------------- #


def _redact_url(url: str) -> str:
    """Strip the query string + fragment before a URL hits a log line.

    v0.7.39 (audit pass #5 HIGH, agent 2): pre-fix, this redacted a
    fixed allowlist of 5 keys ({token, sig, session, auth, key}).
    The audit found Akamai/CloudFront/Chaturbate URLs use many more
    secret-bearing params: ``hdnts, hdnea, Expires, Signature,
    Policy, KeyPair-Id, nonce, psch, pkey, csrf, bearer,
    access_token, refresh_token``. Maintaining a growing keyset is
    whack-a-mole. Inverted rule: log only ``scheme://host/path`` and
    drop the query + fragment entirely. Loses some debuggability but
    makes the logger never-leaks-a-secret by construction.

    Path segments aren't redacted (e.g. Akamai's
    ``.../hdnts=exp~hmac=.../seg.m4s`` would still log the path),
    but the typical CB/mmcdn/highwebmedia URLs keep secrets in the
    query string only.
    """
    parsed = urlparse(url)
    if not parsed.query and not parsed.fragment:
        return url
    return parsed._replace(query="", fragment="").geturl()


def _log(msg: str) -> None:
    """Defer to resources.lib.logger for the gated write. Never raises."""
    try:
        from resources.lib import logger
        logger._log(f"hls_proxy: {msg}")
    except Exception:
        return


# --------------------------------------------------------------------------- #
# Public types
# --------------------------------------------------------------------------- #


@dataclass
class _State:
    """All per-proxy state. Lives behind ``_State.lock``."""

    stream_url: str
    headers: dict[str, str]
    url_map: dict[str, str] = field(default_factory=dict)
    chunklist_cache: dict[str, bytes] = field(default_factory=dict)
    seg_cdn_urls: dict[str, str] = field(default_factory=dict)
    latest_seg: dict[str, str] = field(default_factory=dict)
    # Master body (absolutized + rewritten to /chunklist?name=...) that
    # ISA fetches via /master.m3u8. Rebuilt on every successful refresh.
    master_body: bytes = b""
    last_request: float = 0.0
    last_refresh: float = 0.0
    reconnecting: bool = False
    stopping: bool = False
    terminal: bool = False
    # Tracks how many reconnect threads are alive at once. Used by the
    # test suite to assert the lock-protected guard works; production
    # never reads it.
    active_reconnect_threads: int = 0
    peak_reconnect_threads: int = 0
    # Timestamp of the last ``PlayerControl(Stop)`` we fired during the
    # terminal-flag fast path. ISA ignores HTTP 410 on chunklists and
    # an empty EXT-X-ENDLIST body on chunklists too, hammering retry at
    # ~30 req/sec. The escape: fire ``PlayerControl(Stop)`` from inside
    # the handler so Kodi forcibly stops the player. Rate-limited via
    # this timestamp so we don't flood Kodi's event queue.
    last_force_stop: float = 0.0
    # v0.7.37 (race audit pass 1, agent 2 HIGH #2 + #3): monotonic
    # counter incremented under state.lock by _refresh_session every
    # time the JWT / url_map / cache set is rotated. Handler threads
    # that fetch a chunklist or segment outside the lock can capture
    # this value before the fetch and compare it after; a mismatch
    # means a refresh swapped state mid-fetch and the harvested data
    # references the OLD CDN -- skip persisting it. Without this, a
    # stale fetch would poison the freshly-cleared seg_cdn_urls /
    # latest_seg with old-CDN URLs, cascading 502s on subsequent
    # segment requests.
    refresh_gen: int = 0
    # v0.7.44 cross-process zombie guard: the port this proxy bound,
    # used by ``_force_player_stop`` to compare against
    # ``xbmc.Player().getPlayingFile()``. The v0.7.43 in-process guard
    # via ``_active_proxy`` was insufficient because each ``playvid``
    # invocation runs in its own Kodi-spawned Python process, so a
    # zombie proxy in process B would still see ITSELF as the active
    # one (its own _active_proxy). Comparing port against the player's
    # actual currently-playing URL is process-agnostic.
    port: int = 0
    # 0.7.65: HTTP status of the last failed master refresh (None after a
    # success or a non-HTTP error). 403/404/410 mean the edge REVOKED this
    # stream URL - refreshing the same URL again cannot work, a fresh
    # resolve can (see _run_reconnect).
    last_refresh_code: int | None = None
    # 0.7.65: optional callback returning a FRESH hls_source for the same
    # room, or None when the room is offline. Wired by playvid_resolver in
    # production; None keeps the pre-0.7.65 give-up behaviour.
    re_resolve: Callable[[], str | None] | None = None
    # 0.7.66 media-progress signal (the 2026-12-03 freeze): names of the
    # segments REALLY served (tier 1/2) recently, the wall-clock of the
    # last NEW one, and since when ISA has been fed a CACHED chunklist.
    # Mirrored into Window(10000) props for tv_loop (another process).
    served_seg_names: deque[str] = field(default_factory=deque)
    served_seg_set: set[str] = field(default_factory=set)
    last_new_seg_at: float = 0.0
    last_progress_stamp: float = 0.0
    stale_chunklist_since: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


# --------------------------------------------------------------------------- #
# 0.7.66 media-progress signal
# --------------------------------------------------------------------------- #
# 2026-12-03 17:17-17:27: CDN edge segment 502s + "chunklist FAIL -> serving
# cached body" froze the picture ~10 min while Kodi said playing and getTime()
# kept advancing, so tv_loop's getTime() watchdog never fired. Only the proxy
# knows whether NEW media is reaching ISA, so it says so through two
# Window(10000) props (tv_loop runs in a different Kodi process):
#   _MEDIA_PROGRESS_AT_KEY     - wall-clock of the last NEW segment really
#                                served (tier 1/2). Tier 3 re-serves the LAST
#                                KNOWN segment under a new name: bytes flow,
#                                the picture does not move, so it never counts.
#   _STALE_CHUNKLIST_SINCE_KEY - since when ISA has been fed a CACHED
#                                chunklist ("" = fresh again). The cache is a
#                                reconnect BRIDGE (85b848d), not a way of life.
# tv_classify.is_media_stalled() judges both.

_MEDIA_PROGRESS_AT_KEY = "chaturbatetv_media_progress_at"
_STALE_CHUNKLIST_SINCE_KEY = "chaturbatetv_stale_chunklist_since"
_SERVED_SEG_MEMORY = 64          # names remembered to tell NEW from repeated
_PROGRESS_STAMP_EVERY = 1.0      # seconds; one setProperty per second at most


def _set_window_prop(key: str, value: str) -> None:
    """Best-effort Window(10000) property write. Never raises (no xbmcgui in tests)."""
    try:
        import xbmcgui
        xbmcgui.Window(10000).setProperty(key, value)
    except Exception:  # noqa: S110 - best-effort signal
        pass


def _note_segment_progress(state: _State, seg_name: str, now: float) -> bool:
    """Record a segment REALLY served (tier 1/2). True when ``seg_name`` is new,
    i.e. real media progress; a repeat is not. Stamps the Window prop at most
    once per ``_PROGRESS_STAMP_EVERY`` seconds."""
    with state.lock:
        if seg_name in state.served_seg_set:
            return False
        if len(state.served_seg_names) >= _SERVED_SEG_MEMORY:
            state.served_seg_set.discard(state.served_seg_names.popleft())
        state.served_seg_names.append(seg_name)
        state.served_seg_set.add(seg_name)
        state.last_new_seg_at = now
        stamp = now - state.last_progress_stamp >= _PROGRESS_STAMP_EVERY
        if stamp:
            state.last_progress_stamp = now
    if stamp:
        _set_window_prop(_MEDIA_PROGRESS_AT_KEY, str(now))
    return True


def _note_chunklist_source(state: _State, *, fresh: bool, now: float) -> None:
    """Track whether ISA is being fed a FRESH or a CACHED chunklist. The Window
    prop changes only on a transition, and a stale run keeps its ORIGINAL start."""
    with state.lock:
        if fresh:
            if state.stale_chunklist_since is None:
                return
            state.stale_chunklist_since = None
            value = ""
        else:
            if state.stale_chunklist_since is not None:
                return
            state.stale_chunklist_since = now
            value = str(now)
    if not fresh:
        _log(f"media-progress: serving a CACHED chunklist since {now:.0f} (upstream failing)")
    _set_window_prop(_STALE_CHUNKLIST_SINCE_KEY, value)


@dataclass
class ProxyHandle:
    """Return value of ``start_proxy``.

    The handle exposes a small, deliberate API:

    - ``master_url``: the URL to hand to ISA
    - ``stop()``: tear down the listener (idempotent)
    - ``refresh_session()``: re-fetch the master with fresh JWT
    - ``trigger_reconnect(reason)``: spawn the reconnect thread (or
      return immediately if one's already running). Lock-protected.
    - ``set_terminal()``: flip the terminal flag; subsequent /chunklist
      and /segment requests serve the fast-path bodies.
    - Test introspection: ``chunklist_cache_size()``,
      ``peak_reconnect_thread_count()``.
    """

    host: str
    port: int
    master_url: str
    _server: ThreadingHTTPServer
    _thread: threading.Thread
    _state: _State
    _stopped: bool = False
    # v0.7.57: False when the master prefetch failed at start_proxy time.
    # A husk proxy serves ISA the empty EXTM3U envelope -> Kodi pops
    # "no audio/video stream can be played" (2026-06-07 incident). The
    # resolver checks this and re-resolves for a fresh edge session
    # instead of handing the husk to setResolvedUrl.
    prefetch_ok: bool = True

    def stop(self) -> None:
        """Shut the proxy down. Safe to call more than once."""
        if self._stopped:
            return
        self._stopped = True
        _log(f"stop: shutting down port={self.port}")
        # Mark stopping BEFORE shutdown so any in-flight reconnect or
        # watchdog thread bails on its next tick instead of churning.
        self._state.stopping = True
        # shutdown() and server_close() in SEPARATE try blocks (
        # 23c2cbb): if shutdown() ever throws on a race, server_close()
        # still releases the listening socket. Single try block leaks the
        # port until process exit.
        with contextlib.suppress(Exception):
            self._server.shutdown()
        with contextlib.suppress(Exception):
            self._server.server_close()
        self._thread.join(timeout=2.0)
        _log(f"stop: shutdown complete port={self.port}")

    # ------------------------------------------------------------------ #
    # Reconnect / refresh interface
    # ------------------------------------------------------------------ #

    def refresh_session(self) -> bool:
        """Re-fetch the master URL and rebuild the url_map under the lock.

        Returns True when the new master parsed cleanly, False on any
        upstream / parse failure. On success: also clears chunklist_cache,
        seg_cdn_urls, and latest_seg so the next ISA request forces a
        fresh CDN fetch with the new JWT (commit 53acf18 - "stale cache
        served dead segments after a session rotation"). The rewritten
        master body is also rebuilt so ISA's next /master.m3u8 hit sees
        the latest CDN URLs.
        """
        return _refresh_session(self._state, host=self.host, port=self.port)

    def trigger_reconnect(self, reason: str) -> None:
        """Spawn a background reconnect thread. Lock-guarded so concurrent
        chunklist / segment failures never spawn duplicate threads.
        """
        with self._state.lock:
            if self._state.reconnecting or self._state.stopping or self._state.terminal:
                return
            self._state.reconnecting = True
        _log(f"trigger_reconnect: reason={reason!r}")
        t = threading.Thread(
            target=_run_reconnect,
            args=(self._state,),
            name=f"chaturbatetv-reconnect-{self.port}",
            daemon=True,
        )
        t.start()

    def set_terminal(self) -> None:
        """Flip the terminal flag. Subsequent requests get the fast-path
        bodies.  commit 652f89d: this used to also call
        srv.shutdown() inline, which made ISA storm with ECONNREFUSED.
        Now we let the caller (or the player monitor) close the proxy
        when it's actually idle.
        """
        with self._state.lock:
            if self._state.terminal:
                return
            self._state.terminal = True
        _log("set_terminal: terminal flag raised, future requests serve fast-path")

    # ------------------------------------------------------------------ #
    # Test introspection
    # ------------------------------------------------------------------ #

    def chunklist_cache_size(self) -> int:
        with self._state.lock:
            return len(self._state.chunklist_cache)

    def peak_reconnect_thread_count(self) -> int:
        with self._state.lock:
            return self._state.peak_reconnect_threads


# --------------------------------------------------------------------------- #
# Master playlist rewriting (pure)
# --------------------------------------------------------------------------- #


_NON_COMMENT_LINE = re.compile(r"^(?!https?://)(?!#)(.+)$", re.MULTILINE)
_URI_ATTR_RELATIVE = re.compile(r'URI="(?!https?://)(.*?)"', re.IGNORECASE)


def rewrite_master(body: str, base_url: str) -> str:
    """Make every relative URL in a master.m3u8 absolute against ``base_url``.

    Pure function: no I/O, just regex. The chunklist-rewrite-to-proxy
    step is NOT done here; that's done in ``_build_master_for_isa``
    after we know the proxy port. This function is kept exposed so
    tests can hit just the absolutize step.
    """
    body = _NON_COMMENT_LINE.sub(
        lambda m: urljoin(base_url, m.group(1)),
        body,
    )
    body = _URI_ATTR_RELATIVE.sub(
        lambda m: f'URI="{urljoin(base_url, m.group(1))}"',
        body,
    )
    return body


def _harvest_chunklist_map(absolutized: str) -> dict[str, str]:
    """Pull ``chunklist_*`` short names out of an absolutized master so
    we can resolve ``/chunklist?name=X`` requests later.
    """
    out: dict[str, str] = {}
    # Plain lines.
    for line in absolutized.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "chunklist_" not in line:
            continue
        m = _CHUNKLIST_NAME_RE.search(line)
        if m:
            out[m.group(1)] = line
    # URI="..." attributes.
    for mi in _ABS_CHUNKLIST_URI_RE.finditer(absolutized):
        m = _CHUNKLIST_NAME_RE.search(mi.group(1))
        if m:
            out[m.group(1)] = mi.group(1)
    return out


def _rewrite_master_for_isa(absolutized: str, host: str, port: int) -> str:
    """Replace every absolute chunklist URL with a /chunklist?name=X hop
    through our localhost proxy. Leaves segment / non-chunklist lines
    alone (segment routing is handled inside the chunklist body).
    """
    def _repl(m: re.Match[str]) -> str:
        url = m.group(1)
        nm = _CHUNKLIST_NAME_RE.search(url)
        if not nm:
            return url
        return f"http://{host}:{port}/chunklist?name={nm.group(1)}"

    rewritten = _ABS_CHUNKLIST_RE.sub(_repl, absolutized)

    def _uri_repl(m: re.Match[str]) -> str:
        url = m.group(1)
        nm = _CHUNKLIST_NAME_RE.search(url)
        if not nm:
            return f'URI="{url}"'
        return f'URI="http://{host}:{port}/chunklist?name={nm.group(1)}"'

    rewritten = _ABS_CHUNKLIST_URI_RE.sub(_uri_repl, rewritten)
    return rewritten


def _rewrite_chunklist_for_isa(absolutized: str, host: str, port: int) -> str:
    """Replace every absolute segment URL in a chunklist body with a
    /segment?url=Y hop. Same shape as the master rewrite but for .m4s
    URIs.

    Also rewrites ``EXT-X-RENDITION-REPORT:URI="..."`` references to
    sibling chunklists (LL-HLS quality-switch hint) so ISA's fast-switch
    fetch goes through the proxy and keeps our UA+Referer. Without this,
    ISA sees the absolutized upstream URL, fetches it directly, and gets
    403'd by the chaturbate edge.
    """
    def _repl(m: re.Match[str]) -> str:
        seg = m.group(1)
        return f"http://{host}:{port}/segment?url={quote(seg, safe='')}"

    out = _ABS_SEG_RE.sub(_repl, absolutized)

    def _uri_repl(m: re.Match[str]) -> str:
        seg = m.group(1)
        return f'URI="http://{host}:{port}/segment?url={quote(seg, safe="")}"'

    out = _ABS_SEG_URI_RE.sub(_uri_repl, out)

    # RENDITION-REPORT URI rewrite: keep ISA quality-switch fetches
    # going through the proxy.
    def _chunk_uri_repl(m: re.Match[str]) -> str:
        url = m.group(1)
        nm = _CHUNKLIST_NAME_RE.search(url)
        if not nm:
            return f'URI="{url}"'
        return f'URI="http://{host}:{port}/chunklist?name={nm.group(1)}"'

    out = _ABS_CHUNKLIST_URI_RE.sub(_chunk_uri_repl, out)
    return out


def _harvest_segment_maps(absolutized_chunklist: str, type_key: str | None,
                          state: _State,
                          gen_before: int | None = None) -> None:
    """Walk the absolutized chunklist body, recording each segment's
    canonical CDN URL into ``seg_cdn_urls`` (keyed by basename) and the
    last segment per chunklist into ``latest_seg``. Used by the segment
    handler's three-tier fallback.

    v0.7.38 (audit pass #4 HIGH #6): when ``gen_before`` is provided,
    each per-line write also re-checks ``state.refresh_gen`` under the
    same lock acquire. v0.7.37 added the gen-check at the chunklist
    handler's outer cache write, but a refresh that landed BETWEEN
    the outer check and a harvest line would still poison the
    just-cleared seg_cdn_urls / latest_seg with old-CDN URLs.
    Now: if gen advanced mid-harvest, drop the rest on the floor.

    v0.7.38 (audit pass #4 MEDIUM): also batches the per-line lock
    cycles into a single bulk-update under one acquire. Pre-fix, a
    100-segment chunklist took 100 lock acquire/release cycles and
    blocked _refresh_session's lock-held writes for the duration.
    """
    pending: dict[str, str] = {}
    last_seen: str = ""
    for line in absolutized_chunklist.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ".m4s" not in line:
            continue
        basename = line.rsplit("/", 1)[-1].split("?", 1)[0]
        pending[basename] = line
        last_seen = line
    # Single bulk-update under one lock acquire. If gen_before is
    # set and the gen has since advanced, a refresh swapped url_map
    # mid-fetch -- the harvest data is stale, so drop it.
    if not pending and not last_seen:
        return
    with state.lock:
        if gen_before is not None and state.refresh_gen != gen_before:
            _log(
                f"_harvest_segment_maps: refresh-during-harvest detected "
                f"gen={gen_before}->{state.refresh_gen}; dropping "
                f"{len(pending)} entries"
            )
            return
        state.seg_cdn_urls.update(pending)
        if last_seen and type_key:
            state.latest_seg[type_key] = last_seen


# --------------------------------------------------------------------------- #
# HTTP fetcher with gzip/deflate handling
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Keep-alive connection pool (v0.7.61)
# --------------------------------------------------------------------------- #
# Root cause of the low-latency-HLS stutter (measured 2026-07-04): plain
# ``urlopen`` opened a fresh TCP+TLS connection for EVERY chunklist refresh and
# EVERY segment (~180ms handshake vs ~39ms on a reused connection over the
# VPN). llhls runs a tiny buffer at the live edge, so that per-fetch tax drains
# the buffer -> the renderer starves -> "OutputPicture - timeout waiting for
# buffer". We keep ONE warm keep-alive connection per edge host and reuse it,
# which is VPN-country-independent (every exit still pays the handshake).

_POOL_LOCK = threading.Lock()
# (scheme, host, port) -> list of idle keep-alive connections.
_POOL: dict[tuple[str, str, int], list[http.client.HTTPConnection]] = {}
_POOL_MAX_IDLE = 4  # cap idle conns/host so rotated edges don't pile up


def _make_ssl_ctx() -> ssl.SSLContext:
    """The TLS context for pooled edge connections.

    v0.7.67: offer ALPN ``http/1.1``. ``http.client`` adds that extension only
    when it builds its OWN context; passing ``create_default_context()`` (as
    v0.7.61's pool does) sends a ClientHello with NO ALPN, and since
    2026-12-11 the CDN answers every such handshake ``403 w3: Forbidden``.
    http/1.1 ALONE: http.client cannot speak h2, so never offer it.
    """
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


_SSL_CTX = _make_ssl_ctx()


def _close_quiet(conn: http.client.HTTPConnection) -> None:
    with contextlib.suppress(OSError):
        conn.close()


def _pool_clear() -> None:
    """Close + drop every pooled connection (teardown / test isolation)."""
    with _POOL_LOCK:
        for bucket in _POOL.values():
            for conn in bucket:
                _close_quiet(conn)
        _POOL.clear()


def _pool_get(scheme: str, host: str, port: int,
              timeout: float) -> http.client.HTTPConnection:
    """Check out an idle connection for the host, or make a fresh one."""
    with _POOL_LOCK:
        bucket = _POOL.get((scheme, host, port))
        if bucket:
            return bucket.pop()
    if scheme == "https":
        return http.client.HTTPSConnection(
            host, port, timeout=timeout, context=_SSL_CTX)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _pool_put(scheme: str, host: str, port: int,
              conn: http.client.HTTPConnection) -> None:
    """Return a reusable connection to the pool (or close it if this host's
    pool is already at the idle cap)."""
    with _POOL_LOCK:
        bucket = _POOL.setdefault((scheme, host, port), [])
        if len(bucket) < _POOL_MAX_IDLE:
            bucket.append(conn)
            return
    _close_quiet(conn)


def _fetch_pooled(
    url: str, headers: dict[str, str], timeout: float,
) -> tuple[bytes, str, str, int, str, str | None]:
    """One pooled keep-alive GET.

    Returns ``(body, content_type, content_encoding, status, reason,
    location)`` WITHOUT raising on 4xx/5xx (the caller decides). Retries
    ONCE on a stale/half-closed pooled socket before surfacing the error --
    a keep-alive peer may have dropped the idle connection between fetches.
    """
    parts = urlparse(url)
    scheme = parts.scheme
    host = parts.hostname or ""
    port = parts.port or (443 if scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    last_exc: Exception | None = None
    for _attempt in (0, 1):
        conn = _pool_get(scheme, host, port, timeout)
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()  # drain fully so the socket can be reused
            reusable = (
                resp.version >= 11
                and (resp.getheader("Connection") or "").lower() != "close"
            )
            if reusable:
                _pool_put(scheme, host, port, conn)
            else:
                _close_quiet(conn)
            return (
                body,
                resp.getheader("Content-Type") or "",
                (resp.getheader("Content-Encoding") or "").lower(),
                resp.status,
                resp.reason or f"HTTP {resp.status}",
                resp.getheader("Location"),
            )
        except (http.client.HTTPException, OSError) as exc:
            _close_quiet(conn)
            last_exc = exc
    raise last_exc if last_exc is not None else OSError("fetch failed")


def _fetch(url: str, headers: dict[str, str],
           timeout: float = _FETCH_TIMEOUT) -> tuple[bytes, str]:
    """Fetch ``url`` over a POOLED keep-alive connection, decompressing
    gzip/deflate bodies. Returns ``(body_bytes, content_type)``.

    Some mmcdn edges send gzip without ``Content-Encoding`` set, so we also
    detect by magic bytes (eb7785c). A >=400 status raises ``HTTPError`` with
    the real ``.code`` so the callers' 403-refresh / reconnect logic is
    unchanged; up to 3 redirects are followed (re-checking SSRF each hop).

    v0.7.39 (audit pass #5 HIGH, agent 2): URL is host-allowlisted against
    ``cb_endpoints.is_trusted_url`` BEFORE the request -- the SSRF defense
    that blocks /segment?url=file:///etc/shadow, blocks LAN pivots via
    /segment?url=http://192.168.1.1/admin, and blocks file:// schemes.
    Untrusted URLs raise ValueError so the caller (handler / refresh /
    harvest) treats it like any other fetch failure.

    v0.7.61: switched from a fresh ``urlopen`` per fetch to the pooled
    keep-alive above -- fixes the llhls handshake-per-segment stutter.
    """
    from email.message import Message
    from urllib.error import HTTPError

    from resources.lib.cb_endpoints import is_trusted_url
    cur = url
    for _hop in range(4):
        if not is_trusted_url(cur):
            # _redact_url so a crafted query-string secret can't leak.
            _log(f"_fetch: REJECTED untrusted URL safe={_redact_url(cur)!r}")
            raise ValueError(
                f"untrusted URL host: {urlparse(cur).hostname!r}")
        raw, ct, ce, status, reason, location = _fetch_pooled(
            cur, headers, timeout)
        if status in (301, 302, 303, 307, 308) and location:
            cur = urljoin(cur, location)
            continue
        if status >= 400:
            raise HTTPError(cur, status, reason, Message(), None)
        if ce == "gzip" or raw[:2] == b"\x1f\x8b":
            try:
                raw = gzip.decompress(raw)
            except (OSError, gzip.BadGzipFile):
                pass
        elif ce == "deflate":
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                try:
                    raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                except zlib.error:
                    pass
        return raw, ct
    raise HTTPError(url, 508, "too many redirects", Message(), None)


# --------------------------------------------------------------------------- #
# Refresh + reconnect
# --------------------------------------------------------------------------- #


def _refresh_session(state: _State, host: str = "", port: int = 0) -> bool:
    """Re-fetch the master URL and rebuild the url_map under the lock.

    Caches are invalidated on success (53acf18). Same-URL refreshes
    within 2 seconds are deduped to avoid hot-spinning when ISA fires
    multiple chunklist failures in rapid succession.

    ``host`` / ``port`` are used to also rebuild ``state.master_body``
    so a /master.m3u8 fetch after a refresh sees the new structure.
    Default empty/0 means "leave master_body alone" - useful from
    tests that don't care about it.
    """
    now = time.time()
    with state.lock:
        if now - state.last_refresh < 2:
            _log("refresh_session: dedup skip (within 2s of last refresh)")
            return False
        state.last_refresh = now
        state.last_refresh_code = None
    redacted = _redact_url(state.stream_url)
    try:
        raw, _ct = _fetch(state.stream_url, state.headers)
    except Exception as exc:
        code = getattr(exc, "code", None)
        with state.lock:
            state.last_refresh_code = code if isinstance(code, int) else None
        _log(f"refresh_session: FAIL upstream={redacted!r} err={exc!r}")
        return False
    try:
        body = raw.decode("utf-8", "replace")
    except Exception as exc:
        _log(f"refresh_session: FAIL decode err={exc!r}")
        return False
    base = state.stream_url.rsplit("/", 1)[0] + "/"
    absolutized = rewrite_master(body, base)
    new_map = _harvest_chunklist_map(absolutized)
    new_master_body = b""
    if host and port:
        new_master_body = _rewrite_master_for_isa(absolutized, host, port).encode("utf-8")
    with state.lock:
        state.url_map.update(new_map)
        if new_master_body:
            state.master_body = new_master_body
        # 53acf18: clear caches so the next ISA hit forces a fresh fetch
        # with the new JWT.
        state.chunklist_cache.clear()
        state.seg_cdn_urls.clear()
        state.latest_seg.clear()
        # v0.7.37: bump the generation counter so any handler thread
        # that captured a snapshot before this refresh can detect the
        # rotation and skip persisting stale harvest data.
        state.refresh_gen += 1
    _log(f"refresh_session: OK new_keys={list(new_map.keys())} caches_cleared "
         f"refresh_gen={state.refresh_gen}")
    return True


def _run_reconnect(state: _State) -> None:
    """Background reconnect loop. Tries up to 5 refreshes (652f89d
    reduced from 15 -> 5 since each refresh already handles one
    rotation; 5 is enough to survive a brief CDN blip).

    Always runs inside try/except/finally so a crash logs a message
    rather than silently dying ( 00bdb74). Releases the
    reconnecting flag and (only on a clean give-up) flips the terminal
    flag so handlers go fast-path.
    """
    with state.lock:
        state.active_reconnect_threads += 1
        state.peak_reconnect_threads = max(
            state.peak_reconnect_threads, state.active_reconnect_threads,
        )
    needs_terminal = True
    re_resolved = False
    try:
        for attempt in range(1, 6):
            if state.stopping or state.terminal:
                _log(f"reconnect: aborted (stopping/terminal) at attempt={attempt}")
                needs_terminal = False
                return
            _log(f"reconnect: attempt={attempt}/5")
            ok = _refresh_session(state)
            # 0.7.65: a 403/404/410 on the master means the edge revoked
            # this stream URL (observed ~6-11 min into every stream). Five
            # refreshes of the same URL all fail and the player gets
            # stopped; one fresh resolve recovers in place. At most ONCE
            # per cycle, so a real IP block cannot hammer the API.
            if (not ok and not re_resolved
                    and state.re_resolve is not None
                    and state.last_refresh_code in _REVOKED_CODES):
                re_resolved = True
                if _re_resolve_session(state):
                    ok = _refresh_session(state)
            if ok:
                _log(f"reconnect: OK at attempt={attempt}")
                with state.lock:
                    state.reconnecting = False
                # Watchdog: 8s sleep, then check ISA still talking.
                # Two-stage check (53acf18 /  tuned values)
                # avoids false positives on slow CDN recoveries.
                _log("reconnect: watchdog waiting 8s for ISA")
                _sleep_or_stop(state, 8.0)
                if state.stopping or state.terminal:
                    needs_terminal = False
                    return
                gap = time.time() - state.last_request
                _log(f"reconnect: watchdog gap={gap:.1f}s")
                if gap > 6:
                    _log("reconnect: gap over threshold, rechecking in 3s")
                    _sleep_or_stop(state, 3.0)
                    if state.stopping or state.terminal:
                        needs_terminal = False
                        return
                    gap2 = time.time() - state.last_request
                    _log(f"reconnect: watchdog recheck gap={gap2:.1f}s")
                    if gap2 > 6:
                        _log(
                            "reconnect: ISA silent after recheck, "
                            "going terminal + PlayerControl(Stop)"
                        )
                        needs_terminal = True
                        return
                    _log("reconnect: watchdog OK on recheck")
                else:
                    _log("reconnect: watchdog OK first check")
                needs_terminal = False
                return
            # Refresh failed; back off for 2s and try again.
            _sleep_or_stop(state, 2.0)
        _log("reconnect: GIVING UP after 5 attempts")
    except Exception as exc:
        _log(f"reconnect: THREAD CRASHED: {exc!r}")
    finally:
        # v0.7.38 (audit pass #4 HIGH #7): the entire reconnecting-
        # release + terminal-flip decision now runs in one critical
        # section. Pre-fix, the if-needs_terminal-and-not-state.stopping
        # check ran lockless between two locked blocks; a concurrent
        # stop() that flipped state.stopping=True between the check
        # and the inner state.terminal=True write could fire
        # PlayerControl(Stop) at a moment Kodi was already moving to
        # the next playlist item -- "wrong room got Stopped" symptom.
        # Single critical section keeps stopping / terminal observed
        # coherently with the decision they gate.
        should_force_stop = False
        with state.lock:
            state.active_reconnect_threads = max(
                0, state.active_reconnect_threads - 1,
            )
            state.reconnecting = False
            if needs_terminal and not state.stopping and not state.terminal:
                state.terminal = True
                state.refresh_gen += 1  # cache caches see fresh state
                should_force_stop = True
        if should_force_stop:
            _log("reconnect: flipped terminal=True + PlayerControl(Stop)")
            # Fire the hammer from the bg thread too. Without this, if
            # ISA stops requesting after we go terminal (e.g. it gave
            # up on its own), the chunklist handler's PlayerControl(Stop)
            # never fires and Kodi's player stays stuck on the last frame
            # showing a buffer wheel forever. Fire the hammer here too
            # so the bg-thread covers the case where ISA went silent.
            _force_player_stop(state)


_REVOKED_CODES = frozenset({403, 404, 410})


def _re_resolve_session(state: _State) -> bool:
    """Ask ``state.re_resolve`` for a fresh stream URL and swap it in.

    Returns True when a new URL was installed. Never raises: an offline
    room (None / empty) or a resolver error falls back to the normal
    give-up path. Resets ``last_refresh`` so the immediate refresh of the
    NEW URL is not swallowed by the 2s same-URL dedup.
    """
    fn = state.re_resolve
    if fn is None:
        return False
    try:
        new_url = fn()
    except Exception as exc:
        _log(f"reconnect: re_resolve FAIL err={exc!r}")
        return False
    if not new_url:
        _log("reconnect: re_resolve got no stream (room offline?)")
        return False
    with state.lock:
        state.stream_url = new_url
        state.last_refresh = 0.0
    _log(f"reconnect: re_resolve OK stream_url={_redact_url(new_url)!r}")
    return True


def _sleep_or_stop(state: _State, seconds: float) -> None:
    """Sleep up to ``seconds`` total, in 0.5s increments so a stop or
    terminal flag wakes us promptly.
    """
    deadline = time.time() + seconds
    while time.time() < deadline:
        if state.stopping or state.terminal:
            return
        remaining = deadline - time.time()
        time.sleep(min(0.5, max(0.0, remaining)))


# --------------------------------------------------------------------------- #
# Request handler
# --------------------------------------------------------------------------- #


# Empty endlist (one fake VOD segment + ENDLIST). ISA accepts this as
# a finished VOD playlist with no more content, and tears down without
# the retry-loop behavior an empty playlist or HTTP 410 triggers (both
# of which we tried in 0.7.3 and 0.7.4 - ISA retried 30+/sec on each).
# The fake segment URL would 404 if ISA actually fetched it, but with
# ENDLIST and PLAYLIST-TYPE:VOD set, ISA stops fetching.
_ENDLIST_BODY = (
    b"#EXTM3U\n"
    b"#EXT-X-VERSION:3\n"
    b"#EXT-X-PLAYLIST-TYPE:VOD\n"
    b"#EXT-X-TARGETDURATION:1\n"
    b"#EXT-X-MEDIA-SEQUENCE:0\n"
    b"#EXTINF:0.001,\n"
    b"about:blank\n"
    b"#EXT-X-ENDLIST\n"
)

# Minimum gap between PlayerControl(Stop) commands fired from the
# terminal-flag handler OR the background reconnect thread. Rate-limited
# to avoid flooding Kodi's event queue when ISA is hammering us at 30+
# req/sec or when both handler and bg thread fire near-simultaneously.
_FORCE_STOP_THROTTLE_S = 1.0


@dataclass(frozen=True)
class _StateSnapshot:
    """Atomic view of the proxy state's flags + refresh generation.

    Captured under state.lock in a single critical section so handler
    threads can branch on a coherent view rather than racing against
    a refresh that may flip terminal / clear caches / rotate url_map
    halfway through a request.
    """

    terminal: bool
    stopping: bool
    reconnecting: bool
    refresh_gen: int


def _snapshot(state: _State) -> _StateSnapshot:
    """One-acquire snapshot of the volatile state flags. v0.7.37
    (race audit pass 1, agent 2 HIGH #1) collapses the lockless
    ``if state.terminal`` / ``if state.stopping or state.terminal``
    compound checks into a single coherent read. Without this, a
    concurrent _run_reconnect.finally block flipping terminal mid-
    handler-check could split the request between the false branch
    and the true branch (cosmetic at worst, but also rare extra-tick
    delay before terminal-flag fast path engages)."""
    with state.lock:
        return _StateSnapshot(
            terminal=state.terminal,
            stopping=state.stopping,
            reconnecting=state.reconnecting,
            refresh_gen=state.refresh_gen,
        )


def _force_player_stop(state: _State) -> None:
    """Fire ``xbmc.executebuiltin('PlayerControl(Stop)')`` to tear down
    the player. Module-level so both the handler thread (when ISA
    hammers us with terminal-state requests) AND the background
    reconnect thread (when retries exhaust or the watchdog detects ISA
    silence) can call it. Rate-limited via ``state.last_force_stop`` -
    only fires if at least ``_FORCE_STOP_THROTTLE_S`` has elapsed since
    the previous call.

    v0.7.43 zombie-proxy guard (in-process): bail if this proxy's state
    is no longer the active one in module-local ``_active_proxy``.

    v0.7.44 zombie-proxy guard (cross-process): the v0.7.43 in-process
    guard caught the case where a single process held two proxy
    handles, but each Kodi-spawned ``playvid`` runs in its OWN python
    process so module-level globals are process-local. Process B's
    zombie still saw ITSELF as the in-process active. Real-world repro
    persisted into v0.7.43: rapid model-switching across playvid
    invocations (model_a -> model_b -> model_c) had each
    playvid's old proxy fire ``PlayerControl(Stop)`` on its
    reconnect-give-up, killing whichever sibling-process proxy the
    player was actually serving. The cross-process check below queries
    ``xbmc.Player().getPlayingFile()`` -- a Kodi global, visible across
    addon processes -- and bails when the player isn't on this proxy's
    bound port.

    Drawback (Lesson 30): ``xbmc.executebuiltin`` from a non-Kodi thread
    isn't documented as thread-safe. Works on every Kodi we've tested
    but isn't guaranteed - if a future Kodi tightens that, this becomes
    flaky.
    """
    # v0.7.44 cross-process check first: it catches the playvid-sibling
    # case the v0.7.43 in-process guard couldn't see.
    if state.port:
        try:
            import xbmc
            playing = xbmc.Player().getPlayingFile() or ""
        except Exception:
            playing = ""
        port_token = f":{state.port}/"
        if playing and port_token not in playing:
            _log(
                f"force_player_stop: skipped, player is on a different "
                f"proxy (playing port doesn't match my port={state.port}); "
                f"this is a zombie sibling-process proxy"
            )
            return
    # v0.7.43 in-process check: complementary -- catches the case of
    # two proxies in the same process (e.g., test harness scenarios).
    with _active_proxy_lock:
        active = _active_proxy
    if active is not None and active._state is not state:
        _log(
            "force_player_stop: skipped, this proxy has been supplanted "
            "(zombie reconnect-give-up trying to stop the new player)"
        )
        return
    nowt = time.time()
    with state.lock:
        if nowt - state.last_force_stop < _FORCE_STOP_THROTTLE_S:
            return
        state.last_force_stop = nowt
    _log("force_player_stop: PlayerControl(Stop) fired")
    try:
        import xbmc
        xbmc.executebuiltin("PlayerControl(Stop)")
    except Exception as exc:
        _log(f"force_player_stop: failed err={exc!r}")
    # v0.7.52 post-Stop wedge signal: stamp the Kodi-global Window so
    # tv_loop (in a different addon process) can detect when the
    # player wedges and never honors this Stop. tv_loop trips its
    # POST-STOP-WEDGE watchdog if isPlaying() is still True
    # grace-seconds past this timestamp. Best-effort - we already
    # fired the Stop; the signal is a backstop.
    try:
        import xbmcgui
        xbmcgui.Window(10000).setProperty(
            "chaturbatetv_force_stop_at", str(nowt)
        )
    except Exception:  # noqa: S110 - best-effort, signal is backstop
        pass


def _make_handler(host: str, port: int, state: _State,
                  refresh_fn: Any, trigger_fn: Any) -> type[BaseHTTPRequestHandler]:
    """Build a BaseHTTPRequestHandler bound to this proxy instance.

    Three routes:

    - ``/master.m3u8`` -> serve the rewritten master (cached at start).
    - ``/chunklist?name=X`` -> fetch the chunklist for X from the
      current CDN URL, absolutize, rewrite segment URLs, cache, return.
      On upstream failure: trigger reconnect, serve cached body if
      present, else ENDLIST.
    - ``/segment?url=Y`` -> fetch Y with iPad headers, three-tier
      fallback on failure. Pass through Content-Type.
    """

    def _force_player_stop_throttled() -> None:
        """Closure that defers to the module-level helper. Kept as a
        zero-arg name so existing handler call sites don't need to
        thread state through.
        """
        _force_player_stop(state)

    class _H(BaseHTTPRequestHandler):
        # Silence stdlib stderr access log; we have our own _log.
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:
            with state.lock:
                state.last_request = time.time()
            try:
                if self.path.startswith("/master.m3u8"):
                    self._serve_master()
                    return
                if self.path.startswith("/chunklist"):
                    self._serve_chunklist()
                    return
                if self.path.startswith("/segment"):
                    self._serve_segment()
                    return
                self.send_error(404)
            except Exception as exc:
                _log(f"handler: unhandled error path={self.path!r} err={exc!r}")
                with contextlib.suppress(Exception):
                    self.send_error(500)

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.end_headers()

        # ---------------- handlers -----------------

        def _serve_master(self) -> None:
            # Master is cached in state.url_map's source body; we
            # rebuild from url_map each time so a refresh is reflected.
            body = _build_master_for_isa(host, port, state)
            _log(f"handler: master.m3u8 -> {len(body)} bytes")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve_chunklist(self) -> None:
            # Terminal fast-path: serve a finished-VOD playlist body AND
            # fire PlayerControl(Stop) to forcibly tear down the player
            # at the Kodi side. Two earlier attempts loop-trapped:
            # - 0.7.3 served empty ENDLIST -> ISA "No segments" -> retry
            # - 0.7.4 served HTTP 410 -> ISA "Download failed" -> retry
            # Working escape: fire PlayerControl(Stop) from inside the
            # handler. Rate-limited so we don't flood Kodi's event queue
            # when ISA is hammering us at 30+ req/sec.
            if state.terminal:
                _log("handler: chunklist terminal-flag -> ENDLIST + PlayerControl(Stop)")
                self._send_body(_ENDLIST_BODY, "application/vnd.apple.mpegurl")
                _force_player_stop_throttled()
                return
            qs = parse_qs(urlparse(self.path).query)
            name = (qs.get("name") or [""])[0]
            if not name:
                self.send_error(400)
                return
            # v0.7.37: capture the refresh generation alongside the
            # url_map read so we can detect a refresh-during-fetch
            # below. Single-acquire keeps the read and gen-check
            # coherent.
            with state.lock:
                cdn_url = state.url_map.get(name, "")
                gen_before = state.refresh_gen
            if not cdn_url:
                _log(f"handler: chunklist name={name!r} not in url_map")
                # No mapping known. Serve cache if available; else
                # finished-VOD ENDLIST + force player stop. Without the
                # PlayerControl hammer, ISA loops on either an empty
                # ENDLIST or a 410.
                with state.lock:
                    cached = state.chunklist_cache.get(name)
                if cached:
                    _note_chunklist_source(state, fresh=False, now=time.time())
                    self._send_body(cached, "application/vnd.apple.mpegurl")
                    return
                self._send_body(_ENDLIST_BODY, "application/vnd.apple.mpegurl")
                _force_player_stop_throttled()
                return
            try:
                raw, _ct = _fetch(cdn_url, state.headers)
            except Exception as exc:
                _log(
                    f"handler: chunklist FAIL name={name!r} "
                    f"url={_redact_url(cdn_url)!r} err={exc!r}"
                )
                # STOP REINFORCED: if upstream fails AND we're already
                # stopping/terminal, don't waste
                # time on cache fallback - serve ENDLIST + hammer
                # PlayerControl(Stop). This catches the race where
                # reconnect just exhausted but ISA is still firing
                # chunklist requests faster than the bg-thread's force
                # stop reaches Kodi.
                if state.stopping or state.terminal:
                    _log(
                        f"handler: chunklist FAIL + stopping/terminal -> "
                        f"STOP REINFORCED name={name!r}"
                    )
                    self._send_body(_ENDLIST_BODY, "application/vnd.apple.mpegurl")
                    _force_player_stop_throttled()
                    return
                # Otherwise: trigger reconnect (lock-guarded), serve
                # cached body if we have one, fall back to ENDLIST.
                trigger_fn(f"chunklist fail name={name}")
                with state.lock:
                    cached = state.chunklist_cache.get(name)
                if cached:
                    _log(f"handler: chunklist serving cached body name={name!r}")
                    _note_chunklist_source(state, fresh=False, now=time.time())
                    self._send_body(cached, "application/vnd.apple.mpegurl")
                    return
                # No cache + upstream failed = nothing real to serve.
                # Send finished-VOD ENDLIST + fire PlayerControl(Stop).
                self._send_body(_ENDLIST_BODY, "application/vnd.apple.mpegurl")
                _force_player_stop_throttled()
                return
            body = raw.decode("utf-8", "replace")
            cbase = cdn_url.rsplit("/", 1)[0] + "/"
            absolutized = rewrite_master(body, cbase)
            rewritten = _rewrite_chunklist_for_isa(absolutized, host, port)
            payload = rewritten.encode("utf-8")
            # v0.7.37: re-check refresh_gen under the lock alongside
            # the cache write. If a refresh swapped the url_map and
            # cleared seg_cdn_urls / latest_seg between our read and
            # now, the segment URLs in this chunklist body reference
            # the OLD CDN -- harvesting them would re-poison the
            # freshly-cleared maps. Skip the harvest AND skip the
            # cache write so ISA refetches with the new JWT.
            with state.lock:
                if state.refresh_gen != gen_before:
                    _log(
                        f"handler: chunklist refresh-during-fetch "
                        f"detected name={name!r} "
                        f"gen={gen_before}->{state.refresh_gen}; "
                        f"skipping harvest + cache write"
                    )
                    refreshed_mid_fetch = True
                else:
                    refreshed_mid_fetch = False
                    state.chunklist_cache[name] = payload
            if refreshed_mid_fetch:           # skip harvest + cache write; the body itself is fresh
                _note_chunklist_source(state, fresh=True, now=time.time())
                self._send_body(payload, "application/vnd.apple.mpegurl")
                return
            _harvest_segment_maps(absolutized, name, state,
                                  gen_before=gen_before)
            _note_chunklist_source(state, fresh=True, now=time.time())
            # Per-chunklist OK is too chatty during steady-state playback
            # (1-2 lines/sec from disk I/O). Errors / reconnects still log.
            self._send_body(payload, "application/vnd.apple.mpegurl")

        def _serve_segment(self) -> None:
            # v0.7.37: snapshot under one lock acquire so terminal /
            # stopping read coherently with the upcoming tier lookups.
            snap = _snapshot(state)
            if snap.terminal:
                _log("handler: segment terminal-flag fast path -> 410")
                self.send_error(410)
                return
            qs = parse_qs(urlparse(self.path).query)
            seg_url = (qs.get("url") or [""])[0]
            if not seg_url:
                self.send_error(400)
                return
            seg_name = seg_url.rsplit("/", 1)[-1].split("?", 1)[0]
            # Tier 1: try the URL ISA asked for.
            try:
                raw, ct = _fetch(seg_url, state.headers)
                # Per-segment OK on tier 1 is the steady-state hot path
                # (1+ line/sec). Skip the log; tier-2/3 fallbacks DO log
                # since they signal something interesting.
                _note_segment_progress(state, seg_name, time.time())
                self._send_body(raw, ct or "video/mp4")
                return
            except Exception as exc:
                _log(
                    f"handler: segment FAIL tier1 name={seg_name!r} "
                    f"url={_redact_url(seg_url)!r} err={exc!r}"
                )
                trigger_fn(f"segment fail name={seg_name}")
            # v0.7.37: race audit pass 1, agent 2 HIGH #3 -- the
            # tier-2/3 lookups race _refresh_session's
            # latest_seg.clear() / seg_cdn_urls.clear(). If a refresh
            # ran between snap and now, the maps were just cleared
            # and tier-2/3 will both miss. ISA's auto-retry will hit
            # the new url_map -- return 502 with a clear log so we
            # know the 502 is from the refresh race, not a real
            # tier-2/3 exhaustion.
            cur_snap = _snapshot(state)
            if cur_snap.refresh_gen != snap.refresh_gen:
                _log(
                    f"handler: segment refresh-during-fallback "
                    f"name={seg_name!r} "
                    f"gen={snap.refresh_gen}->{cur_snap.refresh_gen}; "
                    f"502 -> let ISA retry against fresh url_map"
                )
                self.send_error(502)
                return
            # Tier 2: try the current CDN URL for the same segment name.
            with state.lock:
                fallback = state.seg_cdn_urls.get(seg_name)
            if fallback and fallback != seg_url:
                try:
                    raw, ct = _fetch(fallback, state.headers)
                    _log(f"handler: segment OK tier2 name={seg_name!r}")
                    _note_segment_progress(state, seg_name, time.time())
                    self._send_body(raw, ct or "video/mp4")
                    return
                except Exception as exc:
                    _log(f"handler: segment FAIL tier2 err={exc!r}")
            # Tier 3: serve the latest known segment for the matching
            # track. Best-effort; might be the wrong frame but keeps
            # the buffer warm during a CDN rotation.
            tier3_url = ""
            tm = re.search(r"(video|audio)_(\d+)", seg_name)
            if tm:
                kind, idx = tm.group(1), tm.group(2)
                with state.lock:
                    for k, v in state.latest_seg.items():
                        if kind in k and idx in k:
                            tier3_url = v
                            break
            if tier3_url:
                try:
                    raw, ct = _fetch(tier3_url, state.headers)
                    # 0.7.66: NOT media progress -- this is the LAST KNOWN
                    # segment under a new name (the 12-03 frozen picture).
                    _log(f"handler: segment OK tier3 name={seg_name!r} (stale, not progress)")
                    self._send_body(raw, ct or "video/mp4")
                    return
                except Exception as exc:
                    _log(f"handler: segment FAIL tier3 err={exc!r}")
            self.send_error(502)

        # ---------------- helpers ------------------

        def _send_body(self, body: bytes, ct: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve_endlist(self) -> None:
            self._send_body(_ENDLIST_BODY, "application/vnd.apple.mpegurl")

    return _H


def _build_master_for_isa(host: str, port: int, state: _State) -> bytes:
    """Return the master playlist body ISA will see.

    The body was built once at start_proxy / refresh_session time
    (preserving the upstream's EXT-X-MEDIA / EXT-X-STREAM-INF structure)
    and stored in ``state.master_body``. This function just hands it
    back. If the prefetch failed, fall back to a tiny EXTM3U envelope
    so ISA gets something legal until a chunklist hit drives a recovery.
    """
    with state.lock:
        body = state.master_body
    if body:
        return body
    return b"#EXTM3U\n#EXT-X-VERSION:3\n"


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #


_active_proxy: ProxyHandle | None = None
_active_proxy_lock = threading.Lock()


def _stop_active_proxy() -> None:
    """Stop the currently-tracked proxy, if any. Async + best-effort.

    Lesson 31: when refactoring globals into "caller passes the handle
    around" semantics, the cleanup MUST be reproduced at the new
    abstraction boundary - else daemon threads pile up.

    Lesson 34 (added v0.7.13): the cleanup MUST be async. The previous
    in-line ``prev.stop()`` blocked for up to 5+ seconds because
    ``server.shutdown()`` waits for in-flight handler threads to drain.
    On a stream-takeover with an unhealthy old proxy (mid-reconnect,
    ISA hammering chunklists), the new playvid's ``setResolvedUrl()``
    never ran in time - Kodi's 5s CPythonInvoker timeout killed the
    script and the playlist item was marked unplayable.

    Spawning the shutdown on a daemon thread frees the new playvid to
    complete in milliseconds. The old proxy gets torn down at its own
    pace; if it's slow, only the cleanup thread waits, not the user
    experience.
    """
    global _active_proxy
    with _active_proxy_lock:
        prev = _active_proxy
        _active_proxy = None
    if prev is None:
        return
    # v0.7.43: flip stopping=True SYNCHRONOUSLY so any in-flight
    # reconnect thread bails on its next ``not state.stopping`` check
    # without waiting for the daemon-cleanup thread to call .stop()
    # (which can lag several seconds when server.shutdown() drains
    # in-flight handlers). The reconnect-give-up race -- model_a's
    # zombie proxy firing PlayerControl(Stop) on model_b's player --
    # opened during exactly this gap.
    prev._state.stopping = True
    _log(
        f"start_proxy: spawning ASYNC cleanup of previous proxy "
        f"port={prev.port} (stopping=True set synchronously)"
    )

    def _bg_cleanup() -> None:
        try:
            prev.stop()
            _log(f"start_proxy: bg cleanup OK port={prev.port}")
        except Exception as exc:
            _log(
                f"start_proxy: bg cleanup FAILED port={prev.port} err={exc!r}"
            )

    threading.Thread(
        target=_bg_cleanup,
        name=f"chaturbatetv-proxy-cleanup-{prev.port}",
        daemon=True,
    ).start()


def stop_all() -> None:
    """Public hook to forcibly stop the most-recently-started proxy.
    Used by addon teardown paths (e.g. when TV mode exits and the very
    last proxy would otherwise leak until process exit).
    """
    _stop_active_proxy()


def start_proxy(stream_url: str, room_url: str,
                port: int = 0,
                re_resolve: Callable[[], str | None] | None = None) -> ProxyHandle:
    """Bind a localhost HTTP server and start serving the rewritten master.

    Args:
        stream_url: The Chaturbate ``hls_source`` we got from the
            dossier. Carries a single-use JWT in the path; expires in
            ~60-90s.
        room_url: ``https://chaturbate.com/<slug>/`` - used as the
            ``Referer`` upstream. Chaturbate edges 403 without it.
        port: Localhost port to bind. ``0`` (default) lets the kernel
            assign one. Settings.xml exposes ``isa_proxy_port`` for
            users on locked-down LAN firewalls who need a fixed port.
        re_resolve: Optional ``() -> str | None`` returning a fresh
            ``hls_source`` for the same room (None = offline). Used once
            per reconnect cycle when the edge revokes the stream URL
            (403/404/410) so playback recovers without a player stop.

    Returns:
        A ``ProxyHandle`` whose ``master_url`` is the URL to hand to
        ISA. The caller must keep a reference until playback ends and
        then call ``handle.stop()``.
    """
    #  cleanup pattern: stop any previous proxy from THIS
    # module before standing up a new one. Without this, daemon threads
    # from the prior proxy keep running until process exit and pile up
    # on every replay.
    _stop_active_proxy()

    headers = {
        "User-Agent": _IPAD_UA,
        "Referer": room_url,
    }
    redacted = _redact_url(stream_url)
    _log(f"start_proxy: stream_url={redacted!r} room_url={room_url!r}")

    state = _State(stream_url=stream_url, headers=headers, re_resolve=re_resolve)
    _set_window_prop(_STALE_CHUNKLIST_SINCE_KEY, "")   # 0.7.66: a new proxy starts fresh
    # Stash the absolutized master so we can rewrite to /chunklist?name=...
    # once we know the bound port.
    prefetch_absolutized = ""
    # Prefetch the master so the JWT in the URL gets used now (7df873b).
    # Best-effort: failure here doesn't kill the proxy, the chunklist
    # handler will trigger reconnect and recover when ISA hits us.
    try:
        raw, _ct = _fetch(stream_url, headers)
        body = raw.decode("utf-8", "replace")
        base = stream_url.rsplit("/", 1)[0] + "/"
        prefetch_absolutized = rewrite_master(body, base)
        with state.lock:
            state.url_map = _harvest_chunklist_map(prefetch_absolutized)
        _log(f"start_proxy: prefetch OK url_map_keys={list(state.url_map.keys())}")
    except Exception as exc:
        _log(f"start_proxy: prefetch FAIL err={exc!r}")
        # Empty url_map; chunklist handler will trigger reconnect on first
        # ISA hit, which will populate the map.

    # Bind to port 0 -> kernel assigns; allow_reuse_address guards
    # against TIME_WAIT noise on rapid restart.
    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    # The handler needs callbacks that ultimately call methods on the
    # ProxyHandle (refresh_session, trigger_reconnect). The handle
    # itself can't be built until the server is bound (it carries the
    # _server attr). Resolve the cycle with a one-element holder list
    # that is populated BEFORE thread.start() so the closures are
    # always non-None by the time any request lands.
    handle_box: list[Any] = [None]

    def _refresh() -> bool:
        h = handle_box[0]
        return bool(h.refresh_session()) if h is not None else False

    def _trigger(reason: str) -> None:
        h = handle_box[0]
        if h is not None:
            h.trigger_reconnect(reason)

    # Step 1: bind the server (with a placeholder handler factory just
    # to allocate a port - port=0 lets the kernel pick one).
    handler_cls = _make_handler("127.0.0.1", 0, state, _refresh, _trigger)
    server = _Server(("127.0.0.1", port), handler_cls)
    raw_host = server.server_address[0]
    host = raw_host if isinstance(raw_host, str) else raw_host.decode("ascii")
    port = int(server.server_address[1])
    # v0.7.44: stash the bound port on _State so the cross-process
    # zombie guard in _force_player_stop can compare against
    # xbmc.Player().getPlayingFile().
    state.port = port

    # Step 2: with the port now known, rewrite the prefetched master so
    # ISA gets /chunklist?name=X URLs instead of upstream CDN URLs.
    if prefetch_absolutized:
        master_body = _rewrite_master_for_isa(
            prefetch_absolutized, host, port,
        ).encode("utf-8")
        with state.lock:
            state.master_body = master_body

    # Step 3: re-build the handler with the actual port baked in
    # (the URL rewriting needs the bound port).
    server.RequestHandlerClass = _make_handler(
        host, port, state, _refresh, _trigger,
    )

    # Step 4: build the thread (NOT started yet) and the handle.
    thread = threading.Thread(
        target=server.serve_forever,
        name=f"chaturbatetv-hls-proxy-{port}",
        daemon=True,
    )
    handle = ProxyHandle(
        host=host,
        port=port,
        master_url=f"http://{host}:{port}/master.m3u8",
        _server=server,
        _thread=thread,
        _state=state,
        prefetch_ok=bool(prefetch_absolutized),
    )

    # Step 5: populate the closure box BEFORE serving, so any incoming
    # request (including an immediate ISA fetch) sees a valid callback.
    handle_box[0] = handle
    thread.start()

    # Register this handle so the next start_proxy() call cleans it up.
    global _active_proxy
    with _active_proxy_lock:
        _active_proxy = handle

    _log(f"start_proxy: bound host={host} port={port}")
    return handle
