"""Pure classifiers for TV-loop and reconnect decisions.

These functions are the heart of the TV mode's edge-case handling. They
encode the lessons we've learned the hard way (ISA misfires, double-tap
stop, takeover detection, natural playlist end). All pure - inputs are
ints, floats, sets, strings; outputs are bool.

Every classifier here has a corresponding bug story in the TV-mode
history; treat them as load-bearing.
"""
from __future__ import annotations


def is_natural_playlist_end(pos: int, size: int) -> bool:
    """True when the player just finished the last item of a non-empty
    playlist (or has gone one past, which Kodi can report after a final
    advance).

    Rationale: when the user presses Next at the last item, Kodi has
    nothing to advance to and stops the player. ``onPlayBackStopped``
    fires with ``idle == 0`` and the model still live, identical to a
    real Stop press. The position-vs-size signal is what differentiates
    them: at-end means rebuild the playlist; mid-playlist means real
    user stop.
    """
    if size <= 0 or pos < 0:
        return False
    return pos >= size - 1


def classify_stop(
    at_end: bool,
    last_natural_end_time: float,
    now: float,
    threshold: float = 5.0,
) -> bool:
    """Classify an ``onPlayBackStopped`` event when at end-of-playlist.

    Returns True if the stop should be treated as a natural end (fall
    through to rebuild). Returns False if it should be treated as a
    real user stop (the standard idle/live check applies).

    Mid-playlist stops are always real user stops (False).
    Any at-end stop is a natural end - rebuild forever (True). The
    v0.7.5-0.7.12 era had a "second at-end within 5s = exit" double-
    tap escape, removed in v0.7.13 per user directive: no double-press
    gestures, sticky-playback wins. Users exit via Stop+dialog or the
    "Stop TV mode" menu item.

    ``last_natural_end_time`` and ``threshold`` are preserved in the
    signature for backward-compat with existing callers; they're
    ignored as of v0.7.13.
    """
    if not at_end:
        return False
    return True


def is_internal_advance(pl_item_path: str | None, queued_paths: set[str]) -> bool:
    """True if the playing item is one of the playlist items we queued.

    The naive ``size > 0 and 0 <= pos < size`` check fails when the user
    plays a different item directly: Kodi REPLACES the playlist with a
    one-item one which still satisfies the check, but is no longer ours.
    By tracking the exact set of plugin URLs we put in, we get a
    reliable "is this our queue or theirs?" answer.
    """
    if not pl_item_path:
        return False
    return pl_item_path in queued_paths


def decide_after_stop(
    user_stopped: bool,
    model_live: bool,
    idle_at_stop: int = 0,
) -> bool:
    """Decide whether to keep going after playback terminated.

    Returns True to continue (reconnect / fall through to next target),
    False to exit (real user stop confirmed).

    Logic:

    - If no user-stop event fired (Ended / Error path): always continue.
    - If a stop event fired AND idle was very recent (< 3s) AND the
      model is still live: real user stop -> exit.
    - Otherwise (high idle or model offline): treat as ISA misfire or
      Kodi-internal stop -> continue.

    The idle-time check distinguishes "user just hit Stop" (idle ~ 0)
    from "Kodi self-terminated a still-running stream" (idle is whatever
    it was when the user last touched controls, often double digits).
    """
    if not user_stopped:
        return True
    if idle_at_stop < 3 and model_live:
        return False
    return True


def is_media_stalled(
    *,
    media_progress_at: float | None,
    stale_chunklist_since: float | None,
    play_start_at: float,
    grace_from: float,
    now: float,
    is_paused: bool,
    segment_stall_seconds: float = 30.0,
    stale_chunklist_seconds: float = 30.0,
) -> tuple[bool, str]:
    """Detect a stream whose MEDIA stopped arriving, whatever getTime() says (0.7.66).

    2026-12-03 17:17-17:27: CDN edge segment 502s plus the proxy's
    "chunklist FAIL -> serving cached body" froze the picture for ~10 min
    while Kodi reported playing and getTime() kept ADVANCING, so
    ``is_progress_stalled`` never fired. hls_proxy (another process) now
    stamps two Window(10000) props, read by tv_loop and judged here:

    - ``media_progress_at``: wall-clock of the last NEW segment really served
      (tier 1/2; tier 3 re-serves an old segment and never counts).
    - ``stale_chunklist_since``: since when ISA has been fed a CACHED
      chunklist (None = fresh). The cache is a reconnect bridge; past
      ``stale_chunklist_seconds`` it is a frozen picture.

    Rules (conservative, the v0.7.42 lesson):

    - **Paused**: never stalled (the caller moves ``grace_from`` to now
      while paused, so resume gets a fresh window).
    - **Not armed** until a NEW segment arrived during THIS play
      (``media_progress_at >= play_start_at``). Window props persist across
      iters (the v0.7.53 lesson), and the never-started case stays with the
      proxy's reconnect-and-give-up path, as for ``is_progress_stalled``.
    - **Cached chunklist** for ``stale_chunklist_seconds`` of unpaused time
      THIS play -> stalled.
    - **No new segment** for ``segment_stall_seconds`` of unpaused time ->
      stalled.

    Returns ``(stalled, why)``; ``why`` is "" when not stalled.
    """
    if is_paused:
        return False, ""
    if media_progress_at is None or media_progress_at < play_start_at:
        return False, ""
    if stale_chunklist_since is not None and stale_chunklist_since >= play_start_at:
        stale_for = now - max(stale_chunklist_since, grace_from)
        if stale_for >= stale_chunklist_seconds:
            return True, f"serving a cached chunklist for {stale_for:.0f}s (upstream playlist failing)"
    quiet_for = now - max(media_progress_at, grace_from)
    if quiet_for >= segment_stall_seconds:
        return True, f"no new segment for {quiet_for:.0f}s"
    return False, ""


def is_progress_stalled(
    *,
    cur_position: float,
    last_position: float | None,
    last_advance_at: float,
    is_paused: bool,
    now: float,
    elapsed_in_inner_loop: float,
    grace_seconds: float = 10.0,
    stall_seconds: float = 20.0,
) -> tuple[bool, float | None, float]:
    """Detect a player whose ``getTime()`` position has stopped advancing.

    v0.7.41: caught the ISA-side decoder freeze that was invisible to the
    inner monitor loop. ``isPlaying()`` returns True while the player
    thread is alive even if ISA can't decode any segment (e.g.,
    ``ProcessMoof: Cannot get TRAF atom`` on a corrupt CMAF fragment from
    upstream). Without watching ``getTime()``, the loop spins forever
    on a frozen frame.

    v0.7.42 false-positive fix: live HLS streams in Kodi+ISA frequently
    keep ``getTime()`` pinned at 0.0 for the entire playback session
    (the stream has no defined seek window or ISA reports the LL-HLS
    position as 0). Pre-fix, the v0.7.41 watchdog couldn't tell those
    healthy live streams from a wedged decoder and false-positived
    every model_a-style live session, killing playback the user was
    actively watching. The fix: only fire stall after we've seen the
    position advance past zero. The "never advanced" case is left to
    the proxy's reconnect-and-give-up path (5 attempts, ~10s) which
    handles the "no segments ever served" branch separately.

    Caller threads ``last_position`` and ``last_advance_at`` across calls.
    Returns ``(stalled, new_last_position, new_last_advance_at)``.

    Decision rules:

    - **Paused**: defer the timer (no penalty for paused time). Position
      stays put, but ``last_advance_at`` is bumped to ``now`` so on
      resume the player gets a fresh grace window.
    - **First sample** (``last_position is None``): seed both, no stall.
    - **Position advanced** (>0.1s tolerance, accounts for fp jitter):
      refresh both, no stall.
    - **Position never advanced past zero** (``last_position <= 0.1``):
      we can't distinguish a frozen decoder from a live HLS whose
      seek-window getTime() is intrinsically 0. Don't fire; defer to
      the proxy's segment-fetch reconnect logic.
    - **Position unchanged AND past grace AND no advance for
      stall_seconds**: flag stalled.

    The grace period covers initial buffering where ``getTime()`` may
    stay at 0 for several seconds before the demuxer produces a sample.
    """
    if is_paused:
        return (False, last_position, now)
    if last_position is None:
        return (False, cur_position, now)
    if cur_position > last_position + 0.1:
        return (False, cur_position, now)
    # Position hasn't advanced.
    if last_position <= 0.1:
        # Never seen progress -- live-HLS-with-zero-getTime case, indistinguishable
        # from frozen decoder. Don't false-positive; the proxy handles
        # the never-served-a-segment path.
        return (False, last_position, last_advance_at)
    if elapsed_in_inner_loop < grace_seconds:
        return (False, last_position, last_advance_at)
    stalled = (now - last_advance_at) >= stall_seconds
    return (stalled, last_position, last_advance_at)


def is_error_dialog_stuck(
    *,
    dialog_id: int,
    has_first_advance: bool,
    elapsed_in_inner_loop: float,
    grace_seconds: float = 15.0,
    error_dialog_ids: tuple[int, ...] = (12002,),
) -> bool:
    """True when an error dialog sits over a stream that never decoded.

    2026-06-07 husk incident: a prefetch-failed proxy served ISA a
    25-byte master; Kodi popped "no audio/video stream can be played"
    (WINDOW_DIALOG_OK = 12002) while ``isPlaying()`` stayed True. The
    stall watchdog (``is_progress_stalled``) never armed because it
    requires first-advance, so the inner loop heartbeated under the
    error dialog for minutes.

    The signature is precise: an error dialog id, NO first getTime()
    advance ever (the stream never decoded), and enough elapsed time
    that this is not a transient open/close flicker. ``has_first_advance``
    keeps healthy streams with unrelated OK dialogs safe (the v0.7.53
    false-positive lesson: never kill a stream that is provably playing).
    """
    if has_first_advance:
        return False
    if dialog_id not in error_dialog_ids:
        return False
    return elapsed_in_inner_loop >= grace_seconds


def is_progress_wedged(
    *,
    progress_at: float | None,
    now: float,
    active: bool,
    threshold_s: float = 150.0,
) -> bool:
    """True when TV mode is active but has made NO progress for too long.

    The out-of-loop watchdog (v0.7.58) keys recovery off this. The tv_play
    loop stamps a "progress" timestamp on every sign of life (iter start,
    onAVStarted, every inner-loop heartbeat ~60s). A healthy stream therefore
    keeps the age under ~65s; only a genuine multi-minute hang (the
    silent-stub/post-stop wedge, where the loop blocks before its next
    heartbeat) lets the age cross ``threshold_s``.

    This is deliberately a POSITIVE-progress signal, NOT the v0.7.52
    force-stop-timestamp approach: that one adopted stale cross-iter stamps
    and false-positived on healthy streams (killed 6 in 22 min -> v0.7.53).
    A healthy loop here can never look wedged because it refreshes the stamp
    itself. Returns False before the first stamp (None) so a just-started
    loop is never killed.
    """
    if not active or progress_at is None:
        return False
    return (now - progress_at) > threshold_s


def watchdog_should_recover(
    *,
    progress_at: float | None,
    now: float,
    active: bool,
    last_recover_at: float | None,
    threshold_s: float = 150.0,
    backoff_s: float = 90.0,
) -> bool:
    """Decide whether the watchdog thread should fire recovery this tick.

    Fires when :func:`is_progress_wedged` AND we have not already fired within
    ``backoff_s`` (so a still-hung loop gets retried, but we don't spam
    ``Dialog.Close`` / ``PlayerControl(Stop)`` every poll interval).
    """
    if not is_progress_wedged(
        progress_at=progress_at, now=now, active=active, threshold_s=threshold_s,
    ):
        return False
    if last_recover_at is None:
        return True
    return (now - last_recover_at) >= backoff_s
