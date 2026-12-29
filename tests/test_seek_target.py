"""The preview must stay at the new place after a skip has been carried out.

A small stand-in for Kodi 22's player drives the real poll loop and the real
OnSeek handler. It follows the order of events in Kodi:

* a step is pending for the skip delay: ``Player.Seeking`` is true,
  ``Player.SeekStepSize`` is set and ``Player.SeekTime`` is playing time + step;
* the skip is carried out: the pending step is dropped at once, so
  ``Player.SeekTime`` falls back to the playing time, which is still the OLD one
  until the first new frame. ``Player.Seeking`` can still be true;
* OnSeek reaches Python only when the add-on waits, which can be after a poll
  that already saw the step gone;
* a step carried out before the picture is in sync after the last skip is
  dropped by the player, while OnSeek still reports playing time + step;
* jumps to a fixed time (typed time, time line, chapters, other add-ons) never
  set ``Player.Seeking``, and a chapter skip sends no OnSeek.
"""

from __future__ import annotations

import contextlib
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from kodi_test_stubs import install_kodi_stubs  # noqa: E402

install_kodi_stubs()

import preview_hold  # noqa: E402
import preview_overlay  # noqa: E402
import skippy_suppress  # noqa: E402


def _load_service():
    """An own copy of service.py whose player class is a real class.

    Other test files stub ``xbmc.Player`` in different ways, and the first one
    to import ``service`` decides; with a mock as base class the OnSeek handlers
    would be mocks too.
    """
    xbmc_stub = MagicMock()
    xbmc_stub.Player = type("Player", (), {})
    xbmc_stub.Monitor = type("Monitor", (), {})
    spec = importlib.util.spec_from_file_location(
        "service_seek_target", ROOT / "service.py"
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"xbmc": xbmc_stub}):
        spec.loader.exec_module(module)
    return module


service = _load_service()
KodiPlayer = service.KodiPlayer

TICK = 0.01
SKIP_DELAY = 0.75


def _label(seconds: float) -> str:
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    if hours:
        return f"{hours}:{rest // 60:02d}:{rest % 60:02d}"
    return f"{rest // 60:02d}:{rest % 60:02d}"


class FakeKodi:
    """The parts of Kodi's player and seek handler that the add-on looks at."""

    def __init__(
        self,
        *,
        start: float = 40.0,
        land_after: float = 1.0,
        seeking_for: float = 1.0,
        bar_after: float = 0.0,
        bar_for: float = 6.0,
    ) -> None:
        self.now = 1000.0
        self.base = start
        self.base_at = self.now
        self.paused = False
        self.land_after = land_after
        self.seeking_for = seeking_for
        self.bar_after = bar_after
        self.bar_for = bar_for
        self.step = 0
        self.step_at = 0.0
        self.seeking_until = 0.0
        self.landings: list[tuple[float, float, bool]] = []
        self.callbacks: list[tuple[str, int, int]] = []
        self.drops_early_steps = True
        self.in_sync_after = 0.0
        self.landed_at = 0.0
        self.typing = ""
        self.skippy = False
        self.osd = False
        self.bar_from = 0.0
        self.bar_until = 0.0

    # Player state -----------------------------------------------------------
    def position(self) -> float:
        if self.paused:
            return self.base
        return self.base + (self.now - self.base_at)

    def _set_position(self, seconds: float) -> None:
        self.base = seconds
        self.base_at = self.now

    def pause(self) -> None:
        self._set_position(self.position())
        self.paused = True

    def show_bar(self) -> None:
        if self.now >= self.bar_until:
            self.bar_from = self.now + self.bar_after
        self.bar_until = self.now + self.bar_for

    # What the user does -----------------------------------------------------
    def press_step(self, total: int) -> None:
        """Left/Right: ``total`` is the summed step after this press."""
        self.step = max(total, -int(self.position()))
        self.step_at = self.now
        self.show_bar()

    def jump(self, target: float) -> None:
        """Typed time, time line, big step or another add-on."""
        offset = target - self.position()
        self.landings.append((self.now + self.land_after, target, False))
        self.callbacks.append(("seek", int(target * 1000), int(offset * 1000)))
        self.show_bar()

    def chapter(self, target: float) -> None:
        self.landings.append((self.now + self.land_after, target, True))
        self.show_bar()

    # Time -------------------------------------------------------------------
    def tick(self) -> None:
        self.now += TICK
        if self.step and self.now - self.step_at >= SKIP_DELAY - 1e-6:
            size, self.step = self.step, 0
            # OnSeek counts from the reported time, the player from its clock.
            self.callbacks.append(
                ("seek", int((self.position() + size) * 1000), size * 1000)
            )
            early = self.landings or self.now < self.landed_at + self.in_sync_after
            if early and self.drops_early_steps:
                self.seeking_until = self.now
            else:
                start = self.landings[-1][1] if self.landings else self.position()
                self.landings.append(
                    (self.now + self.land_after, start + size, False)
                )
                self.seeking_until = self.now + self.seeking_for
            self.show_bar()
        for landing in [
            item for item in self.landings if item[0] <= self.now + 1e-6
        ]:
            self.landings.remove(landing)
            self._set_position(landing[1])
            self.landed_at = self.now
            if landing[2]:
                self.callbacks.append(("chapter", 2, 0))

    # The xbmc module --------------------------------------------------------
    def seeking(self) -> bool:
        return bool(self.step) or self.now < self.seeking_until

    def bar_visible(self) -> bool:
        return self.osd or self.bar_from <= self.now < self.bar_until

    def getInfoLabel(self, label: str) -> str:
        if label == "Player.SeekTime":
            return _label(self.position() + self.step)
        if label == "Player.SeekStepSize":
            if not self.step:
                return ""
            return ("-" if self.step < 0 else "+") + _label(abs(self.step))
        if label == "Player.SeekNumeric":
            return self.typing
        if label == "Player.Time":
            return _label(self.position())
        if label == "Player.Duration":
            return _label(3000)
        return ""

    def getCondVisibility(self, condition: str) -> bool:
        known = {
            "Player.Seeking": self.seeking(),
            "Player.Paused": self.paused,
            "!String.IsEmpty(Player.SeekNumeric)": bool(self.typing),
            "!String.IsEmpty(Player.SeekStepSize)": bool(self.step),
            skippy_suppress.SKIPPY_SKIPPING_COND: self.skippy,
        }
        return any(known.get(part.strip(), False) for part in condition.split("|"))

    def module(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            getInfoLabel=self.getInfoLabel,
            getCondVisibility=self.getCondVisibility,
            log=lambda *args: None,
            LOGINFO=1,
            LOGWARNING=2,
            LOGERROR=3,
        )


class Session:
    """The add-on's service running against a FakeKodi."""

    def __init__(self, kodi: FakeKodi, svc) -> None:
        self.kodi = kodi
        self.svc = svc
        self.next_poll = kodi.now
        self.busy_until = 0.0
        self.samples: list[tuple[float, bool, int]] = []

    def _sample(self) -> None:
        self.samples.append(
            (self.kodi.now, self.svc.preview_visible, self.svc.last_preview_second)
        )

    def _deliver(self) -> None:
        pending, self.kodi.callbacks = self.kodi.callbacks, []
        for kind, value, offset in pending:
            player = types.SimpleNamespace(service=self.svc)
            if kind == "seek":
                KodiPlayer.onPlayBackSeek(player, value, offset)
            elif hasattr(KodiPlayer, "onPlayBackSeekChapter"):
                KodiPlayer.onPlayBackSeekChapter(player, value)
        if pending:
            self._sample()

    def run(self, seconds: float) -> None:
        for _ in range(round(seconds / TICK)):
            self.kodi.tick()
            if self.kodi.now < self.busy_until:
                continue
            if self.kodi.now >= self.next_poll - 1e-6:
                # Kodi hands over callbacks while the add-on waits, never
                # in the middle of a poll.
                self.svc._poll_seek_state()
                self._sample()
                self.next_poll = self.kodi.now + self.svc._next_poll_ms / 1000.0
            self._deliver()

    def shown(self, since: float = 0.0) -> list[int]:
        return [
            second for at, visible, second in self.samples if visible and at >= since
        ]

    def still_visible(self) -> bool:
        return self.svc.preview_visible


@contextlib.contextmanager
def session(kodi: FakeKodi, *, hold: int = 4):
    runtime = types.SimpleNamespace(preview_hold_seconds=hold, debug_logging=False)
    prefetch = types.SimpleNamespace(
        enabled=False, during_playback=False, idle_tile=False
    )
    profile = MagicMock()
    profile.fullscreen_seek_ui_visible.return_value = False
    profile.clears_preview_on_osd_handoff.return_value = False
    profile.osd_play_controls_focused.return_value = False

    def lookup(_resolution, second, interval_ms):
        index = second * 1000 // interval_ms
        return types.SimpleNamespace(
            tile_path="0.jpg",
            col=index % 10,
            row=index // 10,
            thumb_index=index,
            thumb_width=320,
            thumb_height=180,
        )

    clock = types.SimpleNamespace(monotonic=lambda: kodi.now)
    noop = MagicMock()
    with contextlib.ExitStack() as stack:
        # The mixins look the module up again on every call.
        stack.enter_context(patch.dict(sys.modules, {"service": service}))
        for target, name, value in (
            (service, "xbmc", kodi.module()),
            (service, "time", clock),
            (preview_hold, "time", clock),
            (skippy_suppress, "time", clock),
            (service, "ADDON", MagicMock()),
            (service, "HOME_WINDOW", MagicMock()),
            (service, "KodiPlayer", MagicMock()),
            (service, "GeneratorWorker", MagicMock()),
            (service, "LibraryUpdateBatch", MagicMock()),
            (service, "PreviewDialogController", MagicMock()),
            (service, "TrickplayMonitor", MagicMock()),
            (service, "ThumbPrefetch", MagicMock()),
            (service, "_setting_int", lambda _name, default: default),
            (service, "active_profile", lambda **_kwargs: profile),
            (service, "lookup_thumbnail", lookup),
            (service, "read_runtime_settings", lambda: runtime),
            (preview_hold, "read_runtime_settings", lambda: runtime),
            (service, "read_prefetch_settings", lambda: prefetch),
            (service, "sync_trickplay_property", noop),
            (service, "clear_trickplay_property", noop),
            (service, "sync_display_settings", noop),
            (service, "resync_preview_to_seekbar", noop),
            (preview_overlay, "should_use_builtin_overlay", lambda: False),
        ):
            stack.enter_context(patch.object(target, name, value))
        svc = service.TrickplayService()
        svc.player = types.SimpleNamespace(
            getTime=kodi.position,
            getTotalTime=lambda: 3000.0,
            isPlayingVideo=lambda: True,
            getPlayingFile=lambda: "test.mkv",
        )
        svc.resolution = types.SimpleNamespace(
            is_usable=True,
            thumbnail_count=300,
            tile_paths=["0.jpg"],
            thumb_width=320,
            thumb_height=180,
        )
        svc.playing_file = "test.mkv"
        svc.playback_started_at = kodi.now - 60.0
        svc._interval_ms = lambda: 10000
        svc._skin_snippet_prompt_done = True
        for name in (
            "_log_skin_profile",
            "_ensure_playback_loaded",
            "_refresh_resolution_if_needed",
            "_maybe_idle_heavy_work",
            "_maybe_prompt_preview_tools_install",
            "_prepare_seek_ui_preview",
        ):
            setattr(svc, name, lambda *args, **kwargs: None)
        svc._dialog_seekbar_visible = lambda: kodi.bar_visible()
        svc._video_osd_visible = lambda: kodi.osd
        svc._seekbar_focused = lambda: False
        yield Session(kodi, svc)


class StepTests(unittest.TestCase):
    """Left/Right steps, which have a skip delay and set Player.Seeking."""

    def test_forward_step_never_goes_back(self) -> None:
        # Every phase between the skip and the poll, so also the poll that runs
        # after the skip but before OnSeek has arrived.
        for phase in range(10):
            with self.subTest(phase=phase), session(FakeKodi()) as run:
                run.run(0.5 + phase * TICK)
                run.kodi.press_step(10)
                run.run(6.0)
                shown = run.shown()
                self.assertTrue(shown)
                self.assertGreaterEqual(min(shown), 50, shown)

    def test_preview_stands_still_until_it_fades(self) -> None:
        with session(FakeKodi()) as run:
            run.run(0.5)
            run.kodi.press_step(10)
            run.run(0.9)
            carried_out = run.kodi.now
            target = run.svc.last_preview_second
            run.run(4.0)
            self.assertEqual(set(run.shown(since=carried_out)), {target})
            self.assertTrue(run.still_visible())
            run.run(4.0)
            self.assertFalse(run.still_visible())

    def test_backward_step_never_goes_forward_again(self) -> None:
        for phase in range(10):
            with self.subTest(phase=phase), session(FakeKodi(start=300.0)) as run:
                run.run(0.5 + phase * TICK)
                run.kodi.press_step(-30)
                run.run(6.0)
                shown = run.shown()
                self.assertTrue(shown)
                self.assertLessEqual(max(shown), 272, shown)

    def test_step_back_to_the_very_start(self) -> None:
        with session(FakeKodi(start=6.0)) as run:
            run.run(0.5)
            run.kodi.press_step(-10)
            run.run(5.0)
            shown = run.shown()
            self.assertTrue(shown)
            self.assertLessEqual(max(shown), 1, shown)

    def test_quick_presses_follow_the_growing_step(self) -> None:
        with session(FakeKodi()) as run:
            run.run(0.5)
            for total in (10, 30, 60):
                run.kodi.press_step(total)
                run.run(0.3)
                self.assertAlmostEqual(
                    run.svc.last_preview_second, 40 + total, delta=2
                )
            run.run(5.0)
            shown = run.shown()
            self.assertEqual(shown, sorted(shown), "went back on the way")
            self.assertAlmostEqual(shown[-1], 100, delta=2)

    def test_new_step_after_a_skip_is_followed_at_once(self) -> None:
        # The pending step wins over the target of the skip before it, also
        # when that one is a few seconds old.
        for pause in (1.2, 1.9, 2.1, 3.5):
            with self.subTest(pause=pause), session(FakeKodi()) as run:
                run.run(0.5)
                run.kodi.press_step(10)
                run.run(SKIP_DELAY + pause)
                run.kodi.press_step(60)
                run.run(0.3)
                self.assertAlmostEqual(
                    run.svc.last_preview_second,
                    run.kodi.position() + 60,
                    delta=2,
                )
                pressed = run.kodi.now
                run.run(5.0)
                self.assertGreaterEqual(min(run.shown(since=pressed)), 100)

    def test_step_while_the_last_skip_is_still_landing(self) -> None:
        # Seen on CoreELEC: +10 from 2:14, then -10 before the first new frame.
        # Player.SeekTime says 2:04, but the film goes to 2:24 and back to 2:14.
        with session(FakeKodi(start=134.0)) as run:
            run.run(0.5)
            run.kodi.press_step(10)
            run.run(SKIP_DELAY + 0.3)
            run.kodi.press_step(-10)
            pressed = run.kodi.now
            run.run(5.0)
            shown = run.shown(since=pressed + 0.12)
            self.assertGreaterEqual(min(shown), 134, shown)
            self.assertLessEqual(max(shown), 137, shown)

    def test_step_that_kodi_drops_ends_where_the_film_is(self) -> None:
        # Seen on CoreELEC: +10 from 2:02, then -10 a third of a second after it
        # was carried out. OnSeek says 1:52, the film stays at 2:12.
        # At 1.05 the first skip lands between the second step and its OnSeek.
        for hold, land_after in ((4, 1.3), (0, 1.3), (4, 1.05), (0, 1.05)):
            for phase in range(10):
                kodi = FakeKodi(start=122.0, land_after=land_after)
                with self.subTest(
                    hold=hold, land_after=land_after, phase=phase
                ), session(kodi, hold=hold) as run:
                    run.run(0.5 + phase * TICK)
                    kodi.press_step(10)
                    run.run(SKIP_DELAY + 0.3)
                    kodi.press_step(-10)
                    pressed = kodi.now
                    run.run(1.3)
                    self.assertAlmostEqual(
                        run.svc.last_preview_second, kodi.position(), delta=2
                    )
                    landed = kodi.now
                    run.run(2.5)
                    self.assertGreaterEqual(min(run.shown(since=pressed + 0.12)), 121)
                    self.assertGreaterEqual(min(run.shown(since=landed)), 131)

    def test_early_step_that_kodi_does_carry_out(self) -> None:
        kodi = FakeKodi(start=122.0, land_after=1.3, seeking_for=1.3)
        kodi.drops_early_steps = False
        with session(kodi) as run:
            run.run(0.5)
            kodi.press_step(10)
            run.run(SKIP_DELAY + 0.3)
            kodi.press_step(30)
            pressed = kodi.now
            run.run(5.0)
            shown = run.shown(since=pressed + 0.12)
            self.assertGreaterEqual(min(shown), 160, shown)
            self.assertAlmostEqual(kodi.position(), shown[-1] + 3, delta=2)

    def test_step_that_kodi_drops_just_after_the_landing(self) -> None:
        # Seen on CoreELEC: the film shows 2:12 already, but is not in sync yet.
        for step in (-10, 30):
            for hold in (4, 0):
                for phase in range(10):
                    kodi = FakeKodi(start=122.0, land_after=1.0)
                    kodi.in_sync_after = 0.3
                    with self.subTest(
                        step=step, hold=hold, phase=phase
                    ), session(kodi, hold=hold) as run:
                        run.run(0.5 + phase * TICK)
                        kodi.press_step(10)
                        run.run(SKIP_DELAY + 0.35)
                        kodi.press_step(step)
                        run.run(SKIP_DELAY + 0.8)
                        self.assertAlmostEqual(
                            run.svc.last_preview_second, kodi.position(), delta=2
                        )
                        noticed = kodi.now
                        run.run(2.0)
                        shown = run.shown(since=noticed)
                        self.assertGreaterEqual(min(shown), 131, shown)
                        self.assertLessEqual(max(shown), 137, shown)

    def test_early_step_while_the_addon_is_busy(self) -> None:
        # Seen on CoreELEC: one poll took over a second, so both OnSeek came in
        # together and no poll ever saw the second step waiting.
        for drops in (True, False):
            for busy in (1.7, 1.85, 2.0, 2.3):
                kodi = FakeKodi(start=122.0, land_after=1.3, seeking_for=1.0)
                kodi.drops_early_steps = drops
                with self.subTest(drops=drops, busy=busy), session(kodi) as run:
                    run.run(0.5)
                    kodi.press_step(10)
                    pressed = kodi.now
                    run.run(0.4)
                    run.busy_until = pressed + busy
                    run.run(SKIP_DELAY + 0.3 - 0.4)
                    kodi.press_step(-10)
                    run.run(2.6)
                    self.assertAlmostEqual(
                        run.svc.last_preview_second, kodi.position(), delta=2
                    )
                    run.run(1.0)
                    self.assertTrue(run.still_visible())

    def test_early_step_back_with_the_first_target_in_between(self) -> None:
        # Seen on CoreELEC: the film shows 2:12 for a moment, then goes on to
        # 2:02. That is where the skip started, but not an old playing time.
        for hold in (4, 0):
            for seeking_for in (1.0, 0.1):
                for phase in range(10):
                    kodi = FakeKodi(
                        start=122.0, land_after=1.3, seeking_for=seeking_for
                    )
                    kodi.drops_early_steps = False
                    with self.subTest(
                        hold=hold, seeking_for=seeking_for, phase=phase
                    ), session(kodi, hold=hold) as run:
                        run.run(0.5 + phase * TICK)
                        kodi.press_step(10)
                        run.run(SKIP_DELAY + 0.3)
                        kodi.press_step(-10)
                        pressed = kodi.now
                        run.run(2.5)
                        self.assertAlmostEqual(
                            run.svc.last_preview_second, kodi.position(), delta=2
                        )
                        if seeking_for == 1.0:
                            # Kodi was seen working on it: no detour either.
                            shown = run.shown(since=pressed + 0.12)
                            self.assertLessEqual(max(shown), 125, shown)

    def test_step_carried_out_before_the_seek_bar_opens(self) -> None:
        # "Skip delay: none": the skip is done before the bar is there.
        with session(FakeKodi(bar_after=0.3)) as run:
            run.run(0.5)
            run.kodi.press_step(10)
            run.kodi.step_at -= SKIP_DELAY
            run.run(5.0)
            shown = run.shown()
            self.assertTrue(shown)
            self.assertGreaterEqual(min(shown), 50, shown)

    def test_slow_skip_with_the_preview_following_the_film(self) -> None:
        # Hold time 0: the preview runs along with the film, but only from the
        # new place on.
        kodi = FakeKodi(land_after=3.5, seeking_for=0.4, bar_for=20.0)
        with session(kodi, hold=0) as run:
            run.run(0.5)
            run.kodi.press_step(60)
            run.run(8.0)
            shown = run.shown()
            self.assertTrue(shown)
            self.assertGreaterEqual(min(shown), 100, shown)
            self.assertAlmostEqual(shown[-1], run.kodi.position(), delta=1)


class PausedTests(unittest.TestCase):
    def test_paused_steps_stay_at_the_new_place(self) -> None:
        for phase in range(10):
            with self.subTest(phase=phase), session(FakeKodi()) as run:
                run.run(0.5)
                run.kodi.pause()
                run.run(0.5 + phase * TICK)
                run.kodi.press_step(60)
                run.run(3.0)
                self.assertGreaterEqual(min(run.shown()), 100)
                # The film now stands somewhere else than where it was paused.
                second = run.kodi.now
                run.kodi.press_step(-30)
                run.run(5.0)
                self.assertEqual(set(run.shown(since=second + 0.2)), {70})

    def test_paused_jumps_stay_at_the_new_place(self) -> None:
        for land_after in (0.5, 1.0, 3.0):
            with self.subTest(land_after=land_after), session(
                FakeKodi(land_after=land_after)
            ) as run:
                run.run(0.5)
                run.kodi.pause()
                run.kodi.osd = True
                run.run(0.5)
                run.kodi.jump(600)
                run.run(4.0)
                jumped = run.kodi.now
                run.kodi.jump(1200)
                run.run(5.0)
                self.assertEqual(set(run.shown(since=jumped + 0.02)), {1200})


class JumpTests(unittest.TestCase):
    """Jumps to a fixed time: OnSeek, but no Player.Seeking."""

    def test_jump_with_the_osd_open(self) -> None:
        for hold in (4, 0):
            with self.subTest(hold=hold), session(FakeKodi(), hold=hold) as run:
                run.kodi.osd = True
                run.run(0.5)
                run.kodi.jump(1200)
                run.run(3.5)
                shown = run.shown()
                self.assertTrue(shown)
                self.assertGreaterEqual(min(shown), 1200, shown)

    def test_drags_in_a_row_on_the_time_line(self) -> None:
        with session(FakeKodi()) as run:
            run.kodi.osd = True
            run.run(0.5)
            for target in (900, 300, 1500):
                run.kodi.jump(target)
                run.run(0.4)
                self.assertEqual(run.svc.last_preview_second, target)
            last = run.kodi.now
            run.run(3.0)
            self.assertEqual(set(run.shown(since=last)), {1500})

    def test_jump_right_after_a_step(self) -> None:
        with session(FakeKodi()) as run:
            run.run(0.5)
            run.kodi.press_step(10)
            run.run(SKIP_DELAY + 0.3)
            run.kodi.jump(1200)
            jumped = run.kodi.now
            run.run(4.0)
            self.assertEqual(set(run.shown(since=jumped + 0.02)), {1200})

    def test_typed_time(self) -> None:
        with session(FakeKodi()) as run:
            run.run(0.5)
            run.kodi.show_bar()
            run.kodi.typing = "00:20"
            run.run(0.5)
            run.kodi.typing = "20:00"
            run.run(0.5)
            run.kodi.typing = ""
            run.kodi.jump(1200)
            confirmed = run.kodi.now
            run.run(4.0)
            self.assertEqual(set(run.shown(since=confirmed + 0.02)), {1200})
            run.run(4.0)
            self.assertFalse(run.still_visible())

    def test_chapter_skip_is_not_hidden_by_an_earlier_step(self) -> None:
        # A chapter skip has no OnSeek with a time, so the target of the step
        # before it must not be kept on the bar.
        with session(FakeKodi(), hold=0) as run:
            run.kodi.osd = True
            run.run(0.5)
            run.kodi.press_step(10)
            run.run(SKIP_DELAY + 1.1)
            run.kodi.land_after = 0.2
            run.kodi.chapter(56)
            run.run(0.45)
            self.assertAlmostEqual(
                run.svc.last_preview_second, run.kodi.position(), delta=1
            )

    def test_plain_playback_shows_nothing(self) -> None:
        with session(FakeKodi()) as run:
            run.run(5.0)
            self.assertEqual(run.shown(), [])


class SkippyTests(unittest.TestCase):
    def test_segment_skip_stays_hidden(self) -> None:
        with session(FakeKodi()) as run:
            run.run(0.5)
            run.kodi.skippy = True
            run.kodi.jump(120)
            run.run(4.0)
            self.assertEqual(run.shown(), [])

    def test_step_before_a_segment_skip_does_not_come_back(self) -> None:
        with session(FakeKodi()) as run:
            run.run(0.5)
            run.kodi.press_step(10)
            run.run(SKIP_DELAY + 0.3)
            run.kodi.skippy = True
            run.kodi.jump(600)
            skipped = run.kodi.now
            run.run(0.5)
            run.kodi.skippy = False
            run.run(4.0)
            self.assertEqual(run.shown(since=skipped + 0.02), [])


if __name__ == "__main__":
    unittest.main()
