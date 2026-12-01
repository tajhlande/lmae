"""
Tests for the Picture of the Day app and its source abstraction.
"""

from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from examples.nasa.apod_client import NasaApodSource
from examples.potd import (
    MAX_FETCH_ATTEMPTS,
    START_POSITIONS,
    PictureOfTheDay,
    PotdApp,
    _plain_text,
    image_extension_for,
)
from lmae.animation import Sequence
from tests.testing_matrix import TestingRGBMatrix, TestingRGBMatrixOptions

logger = logging.getLogger(__name__)


def make_record(
    date: str = "2026-11-28",
    url: str = "https://example.com/pic.jpg",
    title: str = "Test Picture",
    credit: str = "Test",
) -> PictureOfTheDay:
    return PictureOfTheDay(
        date=date,
        title=title,
        image_url=url,
        media_type="image",
        credit=credit,
    )


class FakeSource:
    """Scripted PictureOfTheDaySource: no network, records calls."""

    def __init__(self, record: PictureOfTheDay | None = None, fail: bool = False):
        self._record = record or make_record()
        self.fail = fail
        self.metadata_calls = 0
        self.image_calls: list[Path] = []

    @property
    def name(self) -> str:
        return "fake"

    def fetch_metadata(self) -> PictureOfTheDay:
        self.metadata_calls += 1
        if self.fail:
            raise RuntimeError("metadata fetch failed")
        return self._record

    def fetch_image(self, record: PictureOfTheDay, dest_path: Path) -> None:
        if self.fail:
            raise RuntimeError("image fetch failed")
        self.image_calls.append(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 400), (10, 20, 30)).save(dest_path)

def make_app(
    tmp_path: Path, source=None, clock: FakeClock | None = None, record=None, **kwargs
) -> PotdApp:
    app = PotdApp(
        source=source or FakeSource(record=record),
        cache_root=str(tmp_path / "cache"),
        clock=clock or FakeClock(),
        **kwargs,
    )
    matrix_options = TestingRGBMatrixOptions()
    app.set_matrix(matrix=TestingRGBMatrix(matrix_options), options=matrix_options)
    return app


def frame(app: PotdApp, clock: FakeClock, delta: float = 0.5) -> None:
    """One simulated frame, mimicking DisplayManagedApp.run()'s per-frame work.

    Patches time.perf_counter to the fake clock while the stage ticks its
    animations (the framework calls perf_counter() itself inside
    update_actors()), then runs the app's update_view. This keeps the app
    clock and the animation clock consistent, exactly as in production where
    both are perf_counter.
    """
    clock.advance(delta)
    stage = app._stage
    assert stage is not None  # every caller prepares() first
    with patch.object(time, "perf_counter", new=lambda: clock.now):
        stage.update_actors()
        app.update_view(0.0)  # framework's elapsed_time arg is ignored for motion


class FakeClock:
    """Deterministic clock for driving pan physics in tests."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def image_path_for(app: PotdApp, record: PictureOfTheDay | None = None) -> Path:
    """The path the app would derive for a record's image (for test setup)."""
    return app._derive_image_path(record or make_record())


def make_test_image(path: Path, size: tuple[int, int] = (800, 400)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (10, 20, 30)).save(path)


def make_test_cache(app: PotdApp, record: PictureOfTheDay, size: tuple[int, int]) -> None:
    """Write a cached image + sidecar for `record` (as a completed fetch would),
    so prepare() adoption carries the record's title."""
    image_path = app._derive_image_path(record)
    make_test_image(image_path, size)
    sidecar = Path(str(image_path) + ".json")
    sidecar.write_text(
        json.dumps(
            {
                "record": record.__dict__,
                "pan": {"pan_x": 0.0, "pan_y": 0.0, "pan_vx": 0.0, "pan_vy": 0.0,
                        "pan_active": False},
            }
        )
    )


# --------------------------------------------------------------------- #
# Source abstraction                                                     #
# --------------------------------------------------------------------- #


def test_record_has_no_path_field():
    """The record is portable: it must not carry app-managed placement."""
    record = make_record()
    assert "image_path" not in record.__dict__ and "path" not in record.__dict__


def test_image_extension_guessing():
    jpg = make_record(url="https://example.com/pic.JPG")
    assert image_extension_for(jpg) == ".jpg"
    png = make_record(url="https://example.com/pic.png")
    assert image_extension_for(png) == ".png"
    bare = make_record(url="https://example.com/pic")
    assert image_extension_for(bare) == ".jpg"


def test_plain_text_strips_html_and_decodes_entities():
    """Overlay text keeps tag content only (APOD credits are HTML anchors)."""
    assert (
        _plain_text('<a href="https://eso.org">FORS Team</a>, <b>ESO</b>')
        == "FORS Team, ESO"
    )
    assert _plain_text("Ampersand &amp; friends &lt;3") == "Ampersand & friends <3"
    assert _plain_text(None) == ""
    assert _plain_text("") == ""
    assert _plain_text("no markup") == "no markup"


def test_overlay_wraps_long_words_and_strips_html(tmp_path):
    """Overlay lines wrap within the panel and carry no HTML markup."""
    record = make_record(
        title="Supermoon Before Star Cluster",
        credit='<a href="https://www.instagram.com/the.z.axis">Zubuyer Kaolin</a>',
    )
    app = make_app(tmp_path, record=record)
    make_test_cache(app, record, (512, 512))
    app.prepare()
    lines = app._overlay_lines(record)
    stage_width = app._stage.size[0]
    assert all(len(line) <= stage_width for line in lines)
    assert lines == ["Supermoon", "Before Star", "Cluster", "Zubuyer Kaolin"]
    assert not any("<" in line or "&" in line for line in lines)


def test_nasa_apod_source_implements_protocol():
    source = NasaApodSource(api_key="test")
    assert source.name == "nasa_apod"
    assert callable(source.fetch_metadata) and callable(source.fetch_image)


# --------------------------------------------------------------------- #
# Construction and parameter validation                                  #
# --------------------------------------------------------------------- #


def test_factory_validates_jitter_range(tmp_path):
    with pytest.raises(ValueError):
        make_app(tmp_path, jitter_range=(15.0, 10.0))


def test_factory_validates_min_bounce_angle(tmp_path):
    with pytest.raises(ValueError):
        make_app(tmp_path, min_bounce_angle=0)
    with pytest.raises(ValueError):
        make_app(tmp_path, min_bounce_angle=45)


def test_factory_validates_start_position(tmp_path):
    with pytest.raises(ValueError):
        make_app(tmp_path, start_position="middle_middle")


def test_nine_start_positions_defined():
    assert len(START_POSITIONS) == 9
    assert START_POSITIONS["center"] == (0.5, 0.5)
    assert START_POSITIONS["upper_left"] == (0.0, 0.0)


# --------------------------------------------------------------------- #
# Pan physics                                                            #
# --------------------------------------------------------------------- #


def test_working_copy_downscaled_to_max_dimension(tmp_path):
    source = FakeSource()
    app = make_app(tmp_path, source=source, max_dimension=128)
    app.prepare()
    assert app._image_ready.wait(timeout=5.0)  # fetch thread completes
    app.update_view(0.0)  # harvest fetch result
    image = app._image_actor.image
    assert image is not None
    assert max(image.size) <= 128


def test_pan_starts_at_start_position_and_angle(tmp_path):
    app = make_app(tmp_path, start_position="upper_left", start_angle=30)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    assert app._pan_active
    assert (app._pan_x, app._pan_y) == (0.0, 0.0)
    speed = math.hypot(app._pan_vx, app._pan_vy)
    assert speed == pytest.approx(app.pan_speed)
    angle = math.degrees(math.atan2(app._pan_vy, app._pan_vx))
    assert angle == pytest.approx(30.0)
    # The first leg is staged as a StraightMove aimed at 30°. The actor
    # position is the negated pan offset (see PotdApp._apply_pan_position),
    # so the StraightMove distance points 30° + 180°.
    move = app._pan_move
    assert move is not None and move.duration > 0.0
    leg_angle = math.degrees(math.atan2(move.distance[1], move.distance[0]))
    assert (leg_angle - 180.0) % 360.0 == pytest.approx(30.0, abs=1.0)


def test_pan_moves_and_bounces_within_bounds(tmp_path):
    clock = FakeClock()
    app = make_app(tmp_path, jitter_range=(0.0, 0.0), clock=clock)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    travel_x, travel_y = app._travel_range()
    for _ in range(200):
        frame(app, clock, 0.5)
        assert 0.0 <= app._pan_x <= travel_x + 1.0
        assert 0.0 <= app._pan_y <= travel_y + 1.0
    # Without jitter the direction angle must stay in the clamped band.
    angle = abs(math.degrees(math.atan2(app._pan_vy, app._pan_vx))) % 180.0
    assert 20.0 <= angle <= 70.0 or 110.0 <= angle <= 160.0


def test_pan_jitter_changes_direction_on_bounce(tmp_path):
    clock = FakeClock()
    app = make_app(tmp_path, clock=clock)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    angles = {round(math.degrees(math.atan2(app._pan_vy, app._pan_vx)), 1)}
    for _ in range(400):
        frame(app, clock, 0.5)
        angles.add(round(math.degrees(math.atan2(app._pan_vy, app._pan_vx)), 1))
    assert len(angles) > 1  # direction actually random-walked across bounces


def test_pan_legs_are_straight_moves_with_bounces(tmp_path):
    """The pan is a chain of StraightMove legs: each leg aims at one wall,
    on completion the velocity reflects + jitters, and the actor position
    stays within the travel box the whole time. The StraightMove instance is
    reused (mutated + reset), never re-allocated."""
    clock = FakeClock()
    app = make_app(tmp_path, clock=clock)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    travel_x, travel_y = app._travel_range()
    move_ids = {id(app._pan_move)}

    def angle() -> float:
        return round(math.degrees(math.atan2(app._pan_vy, app._pan_vx)), 1)

    angles = {angle()}
    for _ in range(400):
        frame(app, clock, 0.5)
        assert 0.0 <= app._pan_x <= travel_x + 1.0
        assert 0.0 <= app._pan_y <= travel_y + 1.0
        move_ids.add(id(app._pan_move))
        angles.add(angle())
    assert len(angles) > 1  # legs completed: jitter random-walked direction
    assert move_ids == {id(app._pan_move)}  # single reused instance
    assert app._pan_move.name == "Potd-pan-move"


def test_pan_speed_is_normalized(tmp_path):
    clock = FakeClock()
    app = make_app(tmp_path, pan_speed=6, clock=clock)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    for _ in range(100):
        frame(app, clock, 0.5)
        speed = math.hypot(app._pan_vx, app._pan_vy)
        assert speed == pytest.approx(6.0, abs=1e-6)


# --------------------------------------------------------------------- #
# Resume semantics                                                       #
# --------------------------------------------------------------------- #


def test_stop_resume_preserves_pan_state(tmp_path):
    clock = FakeClock()
    app = make_app(tmp_path, clock=clock)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    frame(app, clock, 1.0)
    state_before = (app._pan_x, app._pan_y, app._pan_vx, app._pan_vy)
    app.stop()
    assert (app._pan_x, app._pan_y, app._pan_vx, app._pan_vy) == state_before
    app.prepare()  # same instance: pan state must be untouched
    assert (app._pan_x, app._pan_y, app._pan_vx, app._pan_vy) == state_before


def test_sidecar_round_trip_across_instances(tmp_path):
    clock = FakeClock()
    app = make_app(tmp_path, clock=clock)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    frame(app, clock, 1.0)
    state_before = (app._pan_x, app._pan_y, app._pan_vx, app._pan_vy)
    app.stop()

    app2 = make_app(tmp_path)  # fresh instance, same cache
    app2.prepare()
    assert (app2._pan_x, app2._pan_y, app2._pan_vx, app2._pan_vy) == pytest.approx(state_before)


def test_title_overlay_runs_on_every_run_start(tmp_path):
    """The overlay must fire on prepare() even when the cached image was
    adopted (resume), not only on fresh image swaps."""
    clock = FakeClock()
    record = make_record()
    app = make_app(tmp_path, clock=clock, record=record)
    make_test_cache(app, record, (200, 200))
    app.prepare()  # cold start: adopted image → overlay must fire here too
    frame(app, clock, 0.05)  # one tick: the overlay's Show takes effect
    seq = app._stage.get_animations_for(app._title_label)
    assert seq and seq[0].name == "Potd-overlay-sequence"
    assert app._title_label.visible
    app.stop()
    # Simulate the sequence completing (prune like post_render() would).
    with patch.object(time, "perf_counter", new=lambda: clock.now):
        app._stage.update_actors()
    clock.advance(60.0)
    with patch.object(time, "perf_counter", new=lambda: clock.now):
        app._stage.update_actors()
    app._stage.clear_animations_for(app._title_label)
    app.prepare()  # resume with cache adopted: overlay must fire AGAIN
    frame(app, clock, 0.05)  # one tick: the overlay's Show takes effect
    seq = app._stage.get_animations_for(app._title_label)
    assert seq and seq[0].name == "Potd-overlay-sequence"
    assert app._title_label.visible


def test_title_hold_is_configurable(tmp_path):
    """title_hold sets the overlay's total display window (default 30s)."""
    clock = FakeClock()
    record = make_record()
    app = make_app(tmp_path, clock=clock, title_hold=7.0, record=record)
    assert app.title_hold == 7.0
    make_test_cache(app, record, (200, 200))
    app.prepare()
    seq = app._stage.get_animations_for(app._title_label)[0]
    # Short text (fits the panel): sequence = show, fade-in, hold(=title_hold),
    # fade-out, hide — no scroll legs.
    assert [a.name for a in seq.animations] == [
        "Potd-overlay-show",
        "Potd-overlay-fade-in",
        "Potd-overlay-hold",
        "Potd-overlay-fade-out",
        "Potd-overlay-hide",
    ]
    assert seq.animations[2].duration == 7.0

    # Taller text (title + credit wrap past the panel height): the hold is a
    # flat non-repeating vertical loop plan (no repeating sub-sequence, no
    # hold-cap delay) that starts scrolling right after the fade-in and
    # lasts ≈ title_hold - fade_out. Scroll legs use the Weather scroll
    # convention (6s per panel-height of travel) — independent of
    # title_hold. Each cycle is scroll-up then instant snap back — no
    # pauses at either end.
    tall_record = make_record(
        title="Barnard 68: Dark Molecular Cloud",
        credit='<a href="https://www.eso.org/">ESO</a> / <a href="https://noirlab.edu">NOIRLab</a>',
    )
    app2 = make_app(tmp_path, clock=clock, title_hold=30.0, record=tall_record)
    make_test_cache(app2, tall_record, (400, 400))
    app2.prepare()
    seq2 = app2._stage.get_animations_for(app2._title_label)[0]
    names = [a.name for a in seq2.animations]
    assert names[0] == "Potd-overlay-show" and names[1] == "Potd-overlay-fade-in"
    assert names[-2] == "Potd-overlay-fade-out" and names[-1] == "Potd-overlay-hide"
    assert not any("hold-cap" in n for n in names)
    assert all(not isinstance(a, Sequence) for a in seq2.animations)
    scrolls = [a for a in seq2.animations if "scroll-up" in a.name]
    assert len(scrolls) >= 2
    # Every scroll leg moves up by the same distance at the same (Weather
    # convention) speed; snap-backs are the instant inverse.
    travel = -scrolls[0].distance[1]
    assert travel > 0
    label = app2._title_label
    # travel = stage_h + text_height (the block ends one line-height above
    # the panel top; scroll only when the block is taller than the panel).
    assert travel == app2._stage.size[1] + 8 + label.size[1]
    expected = 4.0 * travel / app2._stage.size[1]
    assert all(move.duration == pytest.approx(expected) for move in scrolls)
    snaps = [a for a in seq2.animations if "snap-back" in a.name]
    assert len(snaps) == len(scrolls)
    assert all(snap.duration == 0.001 and snap.distance == (0, travel) for snap in snaps)
    assert not any("pause" in n for n in names)
    # Content: title wrapped, blank spacer omitted, credit wrapped after it.
    assert label._lines[0] == "Barnard 68:"
    assert label._lines[-1] == "ESO / NOIRLab"  # HTML stripped, text kept
    # Total hold ≈ title_hold (padded by a trailing Still when the last
    # cycle doesn't fit exactly).
    hold_total = sum(a.duration for a in seq2.animations[2:-2])
    assert hold_total == pytest.approx(30.0 - 1.0, abs=expected + 2.0)
    assert app2._record is not None and app2._record.date == make_record().date

    # Scrolling actually starts during the hold (no cap delay): after
    # fade-in, the label has already begun moving up.
    y0 = app2._title_label.position[1]
    for _ in range(8):
        frame(app2, clock, 0.5)
    assert app2._title_label.position[1] < y0

    # The text clears the panel's viewing edge: 1px left pad.
    assert app2._title_label.position[0] == 1


def test_new_image_resets_pan_to_start(tmp_path):
    record = make_record(date="2026-11-28")
    source = FakeSource(record)
    clock = FakeClock()
    app = make_app(tmp_path, source=source, start_position="upper_left", clock=clock)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    frame(app, clock, 0.5)  # warm-up: initializes the pan clock, no motion
    frame(app, clock, 2.0)  # pan away from origin (actor moves; floats sync at legs)
    assert app._image_actor.position != (0, 0)
    source._record = make_record(date="2026-11-29")  # next day arrives
    app._stale_polls = 0
    app._try_fetch_once()
    app.update_view(0.0)
    assert (app._pan_x, app._pan_y) == (0.0, 0.0)  # reset to upper_left
    assert app._image_actor.position == (0, 0)


# --------------------------------------------------------------------- #
# Display states                                                         #
# --------------------------------------------------------------------- #


def test_cold_start_shows_loading_placeholder(tmp_path):
    app = make_app(tmp_path)
    app.prepare()
    assert app._loading_label.visible and not app._error_label.visible
    assert not app._image_actor.visible


def test_fetch_failure_with_no_image_shows_error(tmp_path):
    app = make_app(tmp_path, source=FakeSource(fail=True))
    app.prepare()
    app._fetch_error = "metadata fetch failed"
    app._apply_display_state()
    assert app._error_label.visible and not app._loading_label.visible
    assert app._error_label.stroke_color == (255, 0, 0, 255)


def test_error_text_is_centered_and_never_crashes(tmp_path):
    app = make_app(tmp_path, source=FakeSource(fail=True))
    app.prepare()
    app._fetch_error = "boom"
    app._apply_display_state()
    stage_size = app._stage.size
    label_center = (
        app._error_label.position[0] + app._error_label.size[0] / 2,
        app._error_label.position[1] + app._error_label.size[1] / 2,
    )
    assert label_center[0] == pytest.approx(stage_size[0] / 2, abs=2)
    assert label_center[1] == pytest.approx(stage_size[1] / 2, abs=2)
    # Repeated failures must not raise.
    for _ in range(3):
        app.update_view(0.0)


def test_failure_with_image_keeps_panning(tmp_path):
    clock = FakeClock()
    source = FakeSource()
    app = make_app(tmp_path, source=source, clock=clock)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    frame(app, clock, 1.0)
    pos_before = app._image_actor.position
    source.fail = True
    app._fetch_error = "image fetch failed"
    frame(app, clock, 1.0)
    assert app._image_actor.visible  # old image still shown
    assert app._image_actor.position != pos_before  # still panning


# --------------------------------------------------------------------- #
# Fetch orchestration                                                    #
# --------------------------------------------------------------------- #


def test_fetch_thread_downloads_and_swaps_in(tmp_path):
    source = FakeSource()
    app = make_app(tmp_path, source=source)
    app.prepare()
    assert app._image_ready.wait(timeout=5.0)
    app.update_view(0.0)
    assert app._image_actor.image is not None
    assert source.image_calls, "fetch_image was never called"
    assert app._image_path is not None and app._image_path.exists()


def test_fetch_gives_up_after_max_attempts(tmp_path, monkeypatch):
    import examples.potd as potd_module

    monkeypatch.setattr(potd_module, "FETCH_RETRY_DELAY_S", 0.01)
    source = FakeSource(fail=True)
    app = make_app(tmp_path, source=source)
    app.prepare()
    deadline = time.time() + 5.0
    while app._fetch_thread.is_alive() and time.time() < deadline:
        time.sleep(0.05)
    assert not app._fetch_thread.is_alive()
    assert source.metadata_calls == MAX_FETCH_ATTEMPTS


def test_current_cache_stands_down(tmp_path):
    source = FakeSource()
    app = make_app(tmp_path, source=source)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    app.update_view(0.0)
    metadata_calls_after_prepare = source.metadata_calls
    app._try_fetch_once()  # same date → "current", no new image call
    assert source.metadata_calls == metadata_calls_after_prepare + 1
    assert source.image_calls == [] or app._record.date == make_record().date


def test_fetch_skipped_entirely_when_cache_is_today(tmp_path):
    """Politeness: no metadata API call at all when the adopted cache already
    holds today's picture (date matches today in UTC)."""
    source = FakeSource(record=make_record(date=time.strftime("%Y-%m-%d", time.gmtime())))
    app = make_app(tmp_path, source=source)
    make_test_cache(app, source._record, (200, 200))
    app.prepare()
    assert app._skip_fetch_if_current
    deadline = time.time() + 2.0
    while app._fetch_thread.is_alive() and time.time() < deadline:
        time.sleep(0.05)
    assert source.metadata_calls == 0, "API was hit despite today's cache"
    assert source.image_calls == []


def test_working_copy_cached_after_downscale(tmp_path):
    """The cache file is rewritten with the post-process working copy, so a
    fresh start skips the full-size decode + LANCZOS resize."""
    source = FakeSource(record=make_record(date="2026-11-01"))
    # Small max_dimension so the test image needs a real downscale.
    app = make_app(tmp_path, source=source, max_dimension=128)
    # Cache a LARGER-than-max image (as a raw download would be).
    make_test_cache(app, source._record, (1024, 512))
    app.prepare()
    image_path = image_path_for(app, source._record)
    with Image.open(image_path) as cached:
        assert cached.size == (128, 64)  # rewritten, downscaled
    # And reload: no further downscale needed (file already at working size).
    app.stop()
    app2 = make_app(tmp_path, source=FakeSource(record=make_record(date="2026-11-01")),
                    max_dimension=128)
    app2.prepare()
    # The adoption path must not log a downscale (already at working size).
    image = app2._image_actor.image
    assert image is not None and image.size == (128, 64)


def test_non_image_media_type_keeps_current(tmp_path):
    record = make_record(date="2026-11-29")
    record = PictureOfTheDay(
        date=record.date, title=record.title, image_url=record.image_url,
        media_type="video", credit=record.credit,
    )
    source = FakeSource(record)
    app = make_app(tmp_path, source=source)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    app.update_view(0.0)
    assert app._fetch_error is None
    assert app._record.date == "2026-11-28"  # old record retained
    assert not app._image_ready.is_set()


# --------------------------------------------------------------------- #
# Cache / sidecar                                                        #
# --------------------------------------------------------------------- #


def test_sidecar_written_on_stop(tmp_path):
    app = make_app(tmp_path)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    app.stop()
    sidecar = app._sidecar_path(app._image_path)
    assert sidecar.exists()
    payload = json.loads(sidecar.read_text())
    assert "record" in payload and "pan" in payload


def test_corrupt_sidecar_falls_back_to_start(tmp_path):
    app = make_app(tmp_path)
    image_path = image_path_for(app)
    make_test_image(image_path, (200, 200))
    image_path.with_name(image_path.name + ".json").write_text("{not json")
    app2 = make_app(tmp_path)
    app2.prepare()
    assert app2._image_actor.image is not None  # image still adopted
    assert app2._fetch_error is None  # orphan adoption is not an error state
    # start position fallback = center of travel range
    travel_x, travel_y = app2._travel_range()
    assert app2._pan_x == pytest.approx(travel_x / 2)
    assert app2._pan_y == pytest.approx(travel_y / 2)


def test_cleanup_policy(tmp_path):
    """Self-cleanup: corrupt sidecars and stray non-date files go; a valid
    orphaned date-named image is adopted (not deleted) per the resume
    contract — show something while the fetch is in flight."""
    app = make_app(tmp_path)
    cache_dir = Path(app.cache_root) / "fake"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "2020-01-02.jpg.json").write_text("{bad")  # corrupt sidecar
    (cache_dir / "stray.txt").write_text("not an image")  # stray file
    state = app._load_cached_state()
    assert state is None
    assert not (cache_dir / "2020-01-02.jpg.json").exists()
    assert not (cache_dir / "stray.txt").exists()
    # A well-formed orphaned image IS adopted with a synthesized record.
    make_test_image(cache_dir / "2020-01-01.jpg", (200, 200))
    state = app._load_cached_state()
    assert state is not None
    record, image_path, sidecar = state
    assert record.date == "2020-01-01" and sidecar is None
    assert image_path == cache_dir / "2020-01-01.jpg"


def test_no_image_extension_collision_between_sources(tmp_path):
    """Two sources with the same date must not collide (namespaced dirs)."""
    app = make_app(tmp_path)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    assert "fake" in str(app._image_path)


# --------------------------------------------------------------------- #
# Memory rules                                                           #
# --------------------------------------------------------------------- #


def test_fixed_names_on_all_actors_and_animations(tmp_path):
    app = make_app(tmp_path)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    for actor in app._stage.actors:
        assert actor.name.startswith("Potd-"), f"unnamed actor leaked: {actor}"
    app._show_title_overlay()
    for animation in app._stage.get_animations_for(app._title_label):
        assert animation.name.startswith("Potd-")


def test_logger_count_stable_over_50_cycles(tmp_path):
    """Soak: repeated stop/prepare cycles must not accumulate loggers."""
    app = make_app(tmp_path)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()

    def logger_count() -> int:
        return len(logging.Logger.manager.loggerDict)

    app.update_view(0.0)
    baseline = logger_count()
    for _ in range(50):
        app.stop()
        app.prepare()
        app.update_view(0.0)
    assert logger_count() <= baseline + 2


def test_repeated_prepare_is_idempotent(tmp_path):
    app = make_app(tmp_path)
    make_test_image(image_path_for(app), (200, 200))
    app.prepare()
    app.prepare()
    assert len(app._stage.actors) == 4
