"""Background queue for trickplay generation while idle."""

from __future__ import annotations

import threading
import time
from collections import deque
from enum import Enum

import xbmc

from generation_state import begin_or_update, load_completed, load_remaining, mark_completed
from generator_settings import (
    GeneratorSettings,
    is_within_schedule_window,
    read_generator_settings,
    resolve_library_roots,
)
from generator_status import GeneratorQueueSnapshot, write_queue_snapshot
from library_recent import apply_recent_idle_filter
from trickplay_generator import (
    collect_generation_candidates,
    generate_trickplay_for_media,
)

_log_prefix = "[service.trickplay.generator]"


class GeneratorState(str, Enum):
    IDLE = "idle"
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    FAILED = "failed"
    COMPLETE = "complete"


def _log(message: str, level=xbmc.LOGINFO) -> None:
    xbmc.log(f"{_log_prefix} {message}", level)


class GeneratorWorker:
    def __init__(self) -> None:
        self._queue: deque[str] = deque()
        self._queued: set[str] = set()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stop = False
        self._paused = False
        self._current_path = ""
        self._last_idle_scan_at = 0.0
        self._idle_scan_cursor = 0
        self._idle_candidates: list[str] = []
        self._state = GeneratorState.IDLE
        self._last_error = ""
        self._last_published_snapshot: GeneratorQueueSnapshot | None = None
        self._bif_queue: deque[str] = deque()
        self._bif_queued: set[str] = set()
        self._bif_thread: threading.Thread | None = None
        self._last_bif_idle_scan_at = 0.0
        self._bif_idle_candidates: list[str] = []
        self._bif_idle_cursor = 0

    @property
    def busy(self) -> bool:
        with self._lock:
            if self._current_path:
                return True
            return self._thread is not None and self._thread.is_alive()

    @property
    def queue_size(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def state(self) -> GeneratorState:
        with self._lock:
            return self._state

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    @property
    def current_path(self) -> str:
        with self._lock:
            return self._current_path

    def snapshot(self) -> GeneratorQueueSnapshot:
        with self._lock:
            remaining = max(0, len(self._idle_candidates) - self._idle_scan_cursor)
            return GeneratorQueueSnapshot(
                state=self._state.value,
                current_path=self._current_path,
                queued=list(self._queue),
                idle_remaining=remaining,
                last_error=self._last_error,
                paused=self._paused,
            )

    def _publish_status(self) -> None:
        snap = self.snapshot()
        if snap == self._last_published_snapshot:
            return
        try:
            write_queue_snapshot(snap)
            self._last_published_snapshot = snap
        except (OSError, TypeError, ValueError) as exc:
            _log(f"Could not write generator queue snapshot: {exc}", xbmc.LOGWARNING)

    def pause_for_playback(self) -> None:
        with self._lock:
            self._paused = True
            if self._current_path:
                self._state = GeneratorState.PAUSED
        self._publish_status()

    def resume_after_playback(self) -> None:
        with self._lock:
            self._paused = False
            if self._current_path:
                self._state = GeneratorState.RUNNING
            has_queue = bool(self._queue)
            has_bif_queue = bool(self._bif_queue)
        self._publish_status()
        if has_queue:
            self._ensure_worker()
        if has_bif_queue:
            self._ensure_bif_worker()

    def cancel(self) -> None:
        with self._lock:
            self._stop = True
            self._state = GeneratorState.CANCELLING
            self._queue.clear()
            self._queued.clear()
            self._idle_candidates.clear()
            self._idle_scan_cursor = 0
            self._bif_queue.clear()
            self._bif_queued.clear()
            self._bif_idle_candidates.clear()
            self._bif_idle_cursor = 0
        self._publish_status()

    def enqueue_paths(self, paths: list[str]) -> int:
        added = 0
        with self._lock:
            for path in paths:
                if not path or path in self._queued:
                    continue
                self._queue.append(path)
                self._queued.add(path)
                added += 1
            self._stop = False
            self._state = GeneratorState.QUEUED
        if added:
            _log(f"Queued {added} file(s) for trickplay generation")
            self._publish_status()
            self._ensure_worker()
        return added

    def maybe_idle_tick(self, playback_idle: bool) -> None:
        settings = read_generator_settings()
        if not settings.enabled or not settings.while_idle or not playback_idle:
            return
        if not is_within_schedule_window(settings):
            return
        if self.busy or self.queue_size > 0:
            return

        now = time.monotonic()
        if now - self._last_idle_scan_at < 30.0 and self._idle_candidates:
            pass
        else:
            self._refresh_idle_candidates(settings)
            self._last_idle_scan_at = now

        if not self._idle_candidates:
            return

        if self._idle_scan_cursor >= len(self._idle_candidates):
            self._idle_scan_cursor = 0

        path = self._idle_candidates[self._idle_scan_cursor]
        self._idle_scan_cursor += 1
        self.enqueue_paths([path])

    def enqueue_bif_conversions(self, paths: list[str]) -> int:
        """Queue paths for lightweight .trickplay -> .bif auto-conversion (no ffmpeg)."""
        added = 0
        with self._lock:
            for path in paths:
                if not path or path in self._bif_queued:
                    continue
                self._bif_queue.append(path)
                self._bif_queued.add(path)
                added += 1
            self._stop = False
        if added:
            self._ensure_bif_worker()
        return added

    def maybe_auto_convert_bif_idle(self, playback_idle: bool) -> None:
        """Periodically convert existing .trickplay sidecars to .bif while idle."""
        settings = read_generator_settings()
        if not getattr(settings, "auto_convert_bif", False) or not playback_idle:
            return
        if not is_within_schedule_window(settings):
            return
        roots = resolve_library_roots(settings)
        if not roots:
            return
        with self._lock:
            bif_busy = (
                self._bif_thread is not None and self._bif_thread.is_alive()
            ) or bool(self._bif_queue)
        if self.busy or bif_busy:
            return

        now = time.monotonic()
        if not self._bif_idle_candidates or self._bif_idle_cursor >= len(
            self._bif_idle_candidates
        ):
            if now - self._last_bif_idle_scan_at < 300.0:
                return
            self._last_bif_idle_scan_at = now
            try:
                from bif_format import find_bif_for_media
                from trickplay_generator import iter_library_videos
                from trickplay_resolver import trickplay_root_for_media
                from vfs_paths import path_variants, vfs_is_dir

                pending: list[str] = []
                for root in roots:
                    videos = iter_library_videos(root, should_cancel=self._should_cancel)
                    for media in videos:
                        if find_bif_for_media(media, settings.tile_width):
                            continue
                        if any(
                            vfs_is_dir(trickplay_root_for_media(v))
                            for v in path_variants(media)
                        ):
                            pending.append(media)
                self._bif_idle_candidates = pending
                self._bif_idle_cursor = 0
            except Exception as exc:
                _log(f"Auto .bif idle scan failed: {exc}", xbmc.LOGWARNING)
                return

        if not self._bif_idle_candidates:
            return
        path = self._bif_idle_candidates[self._bif_idle_cursor]
        self._bif_idle_cursor += 1
        self.enqueue_bif_conversions([path])

    def _ensure_bif_worker(self) -> None:
        with self._lock:
            if self._bif_thread is not None and self._bif_thread.is_alive():
                return
            self._stop = False
            self._bif_thread = threading.Thread(
                target=self._run_bif_conversions,
                daemon=True,
                name="trickplay-bif-convert",
            )
            self._bif_thread.start()

    def _run_bif_conversions(self) -> None:
        from bif_format import convert_media_trickplay_to_bif
        from generator_settings import read_runtime_settings

        while True:
            with self._lock:
                if self._stop or self._paused or not self._bif_queue:
                    return
                path = self._bif_queue.popleft()
                self._bif_queued.discard(path)

            runtime = read_runtime_settings()
            try:
                ok, count = convert_media_trickplay_to_bif(
                    path,
                    preferred_width=runtime.preferred_width,
                    interval_ms=runtime.interval_ms,
                    interval_preference=runtime.interval_preference,
                    auto_tile_grid=runtime.auto_tile_grid,
                    manual_tile_grid=runtime.manual_tile_grid,
                    should_cancel=self._should_cancel,
                )
                if ok:
                    _log(f"Auto-converted .trickplay -> .bif ({count} frame(s)): {path}")
            except Exception as exc:
                _log(f"Auto .bif convert error for {path}: {exc}", xbmc.LOGWARNING)

    def _refresh_idle_candidates(self, settings: GeneratorSettings) -> None:
        roots = resolve_library_roots(settings)
        if not roots:
            self._idle_candidates = []
            self._publish_status()
            return

        primary_root = roots[0]
        state_key = "|".join(roots)
        remaining = load_remaining(state_key, settings, check_exists=True)
        scanned = False
        if remaining:
            candidates = remaining
            completed = load_completed(state_key, settings)
            _log(
                f"Idle resume: {len(candidates)} remaining file(s) "
                f"(skipped library scan) under {primary_root}"
            )
        else:
            scanned = True
            candidates = []
            seen_candidates: set[str] = set()
            for root in roots:
                for path in collect_generation_candidates(root, settings).candidates:
                    if path not in seen_candidates:
                        seen_candidates.add(path)
                        candidates.append(path)
            completed = load_completed(state_key, settings)
            if completed:
                before = len(candidates)
                candidates = [path for path in candidates if path not in completed]
                skipped = before - len(candidates)
                if skipped:
                    _log(
                        f"Idle resume: skipping {skipped} completed file(s) under {primary_root}"
                    )
            if getattr(settings, "idle_recent_only", False):
                days = max(int(getattr(settings, "idle_recent_days", 14) or 14), 1)
                before_recent = len(candidates)
                candidates = apply_recent_idle_filter(candidates, days)
                dropped = before_recent - len(candidates)
                if dropped:
                    _log(
                        f"Idle recent-only: dropped {dropped} older file(s); "
                        f"{len(candidates)} remain from the last {days} day(s)"
                    )

        begin_or_update(state_key, settings, completed, remaining=candidates)
        self._idle_candidates = candidates
        self._idle_scan_cursor = 0
        if settings.debug and self._idle_candidates:
            source = "queue" if not scanned else "scan"
            _log(
                f"Idle {source} found {len(self._idle_candidates)} candidate(s) "
                f"across {len(roots)} root(s)"
            )
        self._publish_status()

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(
                target=self._run,
                daemon=True,
                name="trickplay-generator",
            )
            self._thread.start()

    def _next_job(self) -> str | None:
        with self._lock:
            if self._stop or self._paused or not self._queue:
                return None
            path = self._queue.popleft()
            self._queued.discard(path)
            self._current_path = path
            self._state = GeneratorState.RUNNING
            current = path
        self._publish_status()
        return current

    def _finish_job(self) -> None:
        with self._lock:
            self._current_path = ""
            if self._stop:
                self._state = GeneratorState.IDLE
        self._publish_status()

    def _should_cancel(self) -> bool:
        with self._lock:
            return self._stop

    def _run(self) -> None:
        while True:
            path = self._next_job()
            if path is None:
                with self._lock:
                    if not self._stop:
                        self._state = GeneratorState.IDLE
                self._publish_status()
                return

            settings = read_generator_settings()
            if not settings.enabled:
                _log("Generator disabled; stopping worker")
                with self._lock:
                    self._queue.clear()
                    self._queued.clear()
                self._finish_job()
                return

            try:
                result = generate_trickplay_for_media(
                    path,
                    settings,
                    should_cancel=self._should_cancel,
                )
                if result:
                    roots = resolve_library_roots(settings)
                    state_key = "|".join(roots) if roots else settings.library_path
                    mark_completed(state_key, settings, path)
            except Exception as exc:  # pragma: no cover
                with self._lock:
                    self._last_error = str(exc)
                    self._state = GeneratorState.FAILED
                _log(f"Unexpected generator error for {path}: {exc}", xbmc.LOGERROR)

            self._finish_job()
            with self._lock:
                if not self._stop and self._state != GeneratorState.FAILED:
                    self._state = GeneratorState.COMPLETE
            self._publish_status()

            with self._lock:
                stopping = self._stop or not self._queue
                if stopping and not self._stop:
                    self._state = GeneratorState.IDLE
            if stopping:
                self._publish_status()
                return
