"""
Picture of the Day app: a daily picture panned diagonally across the panel.

Loads the daily picture once, keeps a downscaled working copy in memory, and
pans it on a jittered diagonal so coverage of the image is dense over time
(plain axis-aligned bouncing with integer velocities is always periodic on the
pixel lattice — see agent-docs/potd-app-plan.md for the analysis).

Memory rules (app-memory-and-rerunnability.md): every long-lived object is
built once in __init__ with a fixed name; fetches run on a single-flight
daemon thread; stop() only sets a flag; pan state survives stop()/run() and
process restarts (via the cache sidecar).

This module also contains the source abstraction shared with the NASA APOD
client (examples/nasa/apod_client.py):

- `PictureOfTheDay` is a pure, portable record of one day's picture: every
  field in it is *source-reported* data (what the picture is). It deliberately
  carries no image path — where the file lives on disk is app-managed
  placement, and storing it here would make cached records round-trip
  invalidly across machines or temp-dir changes.

- `PictureOfTheDaySource` knows how to fetch that record and download its
  image. The app derives the destination path itself and passes it *into*
  `fetch_image`, so sources stay free of cache-layout policy (and of
  User-Agent decisions made on their behalf).
"""

from __future__ import annotations

import contextlib
import html
import json
import logging
import math
import os
import random
import re
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageFont

if __package__ in (None, ""):
    # Script-mode launch (python examples/potd.py): script mode puts this
    # file's directory on sys.path, not the project root, so the package
    # imports below would fail. Insert the project root once, up front.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from lmae import app_runner
from lmae.actor import StillImage, Text
from lmae.animation import (
    Animation,
    Easing,
    Hide,
    HueFade,
    Parallel,
    Sequence,
    Show,
    Still,
    StraightMove,
)
from lmae.app import DisplayManagedApp
from lmae.core import Stage

logger = logging.getLogger("POTD")


# ---------------------------------------------------------------------- #
# Source abstraction (shared with examples/nasa/apod_client.py)           #
# ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class PictureOfTheDay:
    """
    One day's picture, as reported by a source.

    Everything here is source-reported metadata; the on-disk location of the
    image is derived by the app, never stored in the record, so the record
    round-trips through JSON caches validly across processes and machines.
    """

    date: str
    title: str
    image_url: str
    media_type: str
    credit: str


@runtime_checkable
class PictureOfTheDaySource(Protocol):
    """
    A provider of daily pictures.

    Implementations own their network policy (auth, User-Agent, response
    parsing) and nothing else: the app owns cache layout, retry timing, and
    display.
    """

    @property
    def name(self) -> str:
        """Short, filesystem-safe source name used to namespace cache dirs."""
        ...

    def fetch_metadata(self) -> PictureOfTheDay:
        """
        Fetch the current day's picture metadata.

        :raises Exception: on any network/API/parse failure — the app catches
            and handles all fetch errors itself.
        """
        ...

    def fetch_image(self, record: PictureOfTheDay, dest_path: Path) -> None:
        """
        Download the record's image to `dest_path` (the app passes the path in).

        Implementations should write `dest_path` only as a complete image
        (e.g. download to a temporary sibling name, then rename into place),
        since the app may read the file at any time.

        :raises Exception: on any download failure — the app handles it.
        """
        ...


def image_extension_for(record: PictureOfTheDay) -> str:
    """
    Guess a file extension for the record's image from its URL.

    Defaults to `.jpg` — daily-picture images are virtually always JPEGs even
    when the URL carries no recognizable extension.
    """
    suffix = Path(urlparse(record.image_url).path).suffix.lower()
    return suffix if suffix in {".jpg", ".jpeg", ".png", ".gif"} else ".jpg"


# Pan/physics defaults (overridable as constructor parameters, exposed
# through app.toml — see the parameters table in agent-docs/potd-app-plan.md).
DEFAULT_PAN_SPEED = 18  # whole pixels per second
DEFAULT_MAX_DIMENSION = 512  # long-side cap on the in-memory working copy
DEFAULT_JITTER_RANGE = (10.0, 15.0)  # per-bounce rotation bounds, degrees
DEFAULT_MIN_BOUNCE_ANGLE = 20  # direction band [min, 90 - min] from horizontal
DEFAULT_START_POSITION = "center"
DEFAULT_START_ANGLE = 30.0  # degrees from horizontal

# Upper bound on a single frame's integration delta, in seconds. A delta this
# large only occurs when the process was suspended (debugger, laptop lid);
# clamping prevents a huge positional jump on the first frame after resume.
_MAX_FRAME_DELTA_S = 1.0
# Shrink each planned leg slightly so the framework's per-frame rounded
# positions never visibly overshoot a wall before the bounce re-plans.
_LEG_EPSILON_S = 0.02

# Fetch policy: bounded attempts, polite spacing.
MAX_FETCH_ATTEMPTS = 3
FETCH_RETRY_DELAY_S = 60.0
STALE_IMAGE_BACKOFF_S = 2 * 60 * 60.0  # new picture not posted yet: retry in 2h
STALE_IMAGE_MAX_POLLS = 3

# Overlay timing
_OVERLAY_FADE_IN: float = 1.0
_OVERLAY_FADE_OUT: float = 1.0
DEFAULT_TITLE_HOLD: float = 30.0  # how long the title lingers (seconds)
# Text overlay layout: 1px left pad so glyphs clear the panel's viewing
# edge; 8px line step in the 5px TeenyTinyPixls font (7px glyph cell +
# stroke bleed, measured 1px gap between lines).
_OVERLAY_LEFT_PAD: int = 1
_LINE_HEIGHT: int = 8
# Vertical loop scroll: 4 seconds per panel-height of travel (the Weather
# app's horizontal scroll convention is 6s per panel-width; the overlay
# runs 1.5x faster so more full sweeps fit within `title_hold`).
_SCROLL_SECONDS_PER_PANEL_HEIGHT: float = 4.0
# Near-instant snap-back between scroll cycles (the framework's minimum
# animation tick — see the snap-back comment in _show_title_overlay).
_SNAP_BACK_DURATION: float = 0.001

# Matches an HTML/XML tag, e.g. <a href="..."> or </a>. The APOD feed
# marks credits up as HTML anchor tags; the overlay keeps only their text.
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _plain_text(text: str | None) -> str:
    """Strip HTML tags from *text*, keeping tag content, and decode entities.

    The APOD API returns credits like '<a href="...">Zubuyer Kaolin</a>';
    the panel font has no markup support, so only the visible text remains.
    """
    if not text:
        return ""
    return html.unescape(_HTML_TAG_RE.sub("", text))

# The nine start positions as (x_fraction, y_fraction) of the pan travel
# range — resolved once the working copy size is known.
START_POSITIONS: dict[str, tuple[float, float]] = {
    "upper_left": (0.0, 0.0),
    "upper_center": (0.5, 0.0),
    "upper_right": (1.0, 0.0),
    "middle_left": (0.0, 0.5),
    "center": (0.5, 0.5),
    "middle_right": (1.0, 0.5),
    "lower_left": (0.0, 1.0),
    "lower_center": (0.5, 1.0),
    "lower_right": (1.0, 1.0),
}

_FONT_PATH = os.path.join(
    os.path.dirname(__file__),
    "fonts",
    "teeny-tiny-pixls-font",
    "TeenyTinyPixls-o2zo.ttf",
)


class OverlayText(Text):
    """Multi-line Text with fixed line spacing for the picture-info overlay.

    The framework Text draws "\\n" using PIL's newline handling, whose line
    step (ascent+descent ≈ 11px for this font) both merges adjacent glyph
    cells and wastes panel height. This subclass prerenders each line at a
    fixed `_LINE_HEIGHT` step into the same single RGBA image Text renders,
    so the framework's Text.render path (one alpha_composite of one image,
    moved by position) works unchanged — including StraightMove scrolling
    and HueFade on color.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._lines: list[str] = []

    def set_lines(self, lines: list[str]) -> None:
        """Set the overlay content as a list of lines ("" = blank spacer)."""
        if lines != self._lines:
            self._lines = list(lines)
            # The base class's render() only composites when self.text is
            # truthy (lmae/actor.py Text.render gates on `self.text and
            # self.rendered_text`). Our prerender ignores self.text, so it
            # serves purely as the render gate: keep it in sync with the
            # line content.
            self.text = "\n".join(self._lines) or None
            self._pre_render_text()
            self.changes_since_last_render = True

    def set_text(self, text: str) -> None:
        # Keep the Text API (callers pass a title) but reinterpret it: the
        # overlay content is set via set_lines; plain set_text switches back
        # to the single-line behavior of the base class, so drop the
        # multi-line state (otherwise _pre_render_text would keep drawing the
        # stale lines while self.text claims a single line).
        self._lines = []
        super().set_text(text)

    def _pre_render_text(self) -> None:
        if not self._lines:
            super()._pre_render_text()  # single-line fallback (e.g. set_text)
            return
        stroke = self.stroke_width
        line_sizes = []
        for line in self._lines:
            if line:
                line_sizes.append(self._line_size(line))
            else:
                line_sizes.append((0, _LINE_HEIGHT))
        width = max((w for w, _ in line_sizes), default=1) + 2 * stroke
        height = sum(h for _, h in line_sizes) + 2 * stroke
        self.size = (width, height)
        # Reuse the base class's rendered-image buffer policy (grow-only,
        # cleared per draw) with our computed size.
        if (
            not self.rendered_text
            or self.size[0] > self.rendered_text.width
            or self.size[1] > self.rendered_text.height
        ):
            self.rendered_text = Image.new("RGBA", self.size, (0, 0, 0, 0))
        else:
            draw = ImageDraw.Draw(self.rendered_text)
            draw.rectangle(
                (0, 0, self.rendered_text.width, self.rendered_text.height),
                fill=(0, 0, 0, 0),
            )
        draw = ImageDraw.Draw(self.rendered_text)
        y = stroke
        for line, (_, line_height) in zip(self._lines, line_sizes, strict=False):
            if line:
                draw.text(
                    (stroke, y),
                    line,
                    fill=self.color,
                    font=self.font,
                    stroke_width=stroke,
                    stroke_fill=self.stroke_color,
                )
            y += line_height

    def _line_size(self, line: str) -> tuple[int, int]:
        """Measure one line: (width, _LINE_HEIGHT) in prerender pixels."""
        measure = ImageDraw.Draw(
            self.prerender_size_image
            if self.prerender_size_image is not None
            else Image.new("RGBA", (1, 1))
        )
        bbox = measure.textbbox((0, 0), line, font=self.font, stroke_width=self.stroke_width)
        return (int(bbox[2] - bbox[0]), _LINE_HEIGHT)


class PotdApp(DisplayManagedApp):
    """
    Daily picture, panning diagonally with jittered bounces.

    Display states — exactly one visible at a time:
      LOADING: "image loading..." placeholder (no working copy yet)
      ERROR:   "image error", white with red stroke (load failed, no image)
      IMAGE:   the panning working copy (plus title overlay on every run start)
    """

    def __init__(
        self,
        source: PictureOfTheDaySource | None = None,
        pan_speed: int = DEFAULT_PAN_SPEED,
        max_dimension: int = DEFAULT_MAX_DIMENSION,
        jitter_range: tuple[float, float] = DEFAULT_JITTER_RANGE,
        min_bounce_angle: int = DEFAULT_MIN_BOUNCE_ANGLE,
        start_position: str = DEFAULT_START_POSITION,
        start_angle: float = DEFAULT_START_ANGLE,
        title_hold: float = DEFAULT_TITLE_HOLD,
        cache_root: str | None = None,
        clock: Callable[[], float] = time.perf_counter,
        **kwargs: Any,
    ):
        super().__init__(**kwargs)
        self.source = source
        # Injectable wall clock (tests substitute a fake): used only for the
        # per-frame pan delta; never exposed in persisted state.
        self._clock = clock
        self.pan_speed = float(pan_speed)
        self.max_dimension = max_dimension
        if jitter_range[0] > jitter_range[1]:
            raise ValueError("jitter_range lower bound must be <= upper bound")
        self.jitter_range = jitter_range
        if not 0 < min_bounce_angle < 45:
            raise ValueError("min_bounce_angle must be in (0, 45) degrees")
        self.min_bounce_angle = float(min_bounce_angle)
        if start_position not in START_POSITIONS:
            raise ValueError(
                f"Unknown start_position {start_position!r}; "
                f"must be one of {sorted(START_POSITIONS)}"
            )
        self.start_position_fractions = START_POSITIONS[start_position]
        self.start_angle = float(start_angle)
        # How long the title overlay lingers on show/resume (seconds).
        self.title_hold = max(1.0, float(title_hold))
        # Resolve the temp root once (gettempdir() caches per-process, but a
        # single resolution point keeps the derivation testable via cache_root=).
        self.cache_root = cache_root or os.path.join(tempfile.gettempdir(), "lmae_potd")
        self.cache_dir = Path(self.cache_root) / (source.name if source else "none")
        # Seeded RNG: reproducible pan sequences in tests.
        self._rng = random.Random(0x5EED)
        # Pan state (floats, sub-pixel). Survives stop()/run(); persisted in
        # the sidecar across process restarts.
        self._pan_x = 0.0
        self._pan_y = 0.0
        self._pan_vx = 0.0
        self._pan_vy = 0.0
        self._pan_active = False  # True while a working copy is on screen
        # The single reused StraightMove for pan legs (allocated lazily on
        # the first leg, then mutated + reset per bounce — never re-made).
        self._pan_move: StraightMove | None = None
        # Fetch bookkeeping (single-flight thread + plain flags; transitions
        # are single attribute assignments, so no locks are needed).
        self._fetch_thread: threading.Thread | None = None
        self._fetch_wake = threading.Event()
        self._image_ready = threading.Event()
        self._fetch_error: str | None = None
        self._fetch_enabled = False  # set by prepare(), cleared by stop()
        self._skip_fetch_if_current = False  # computed once per prepare()
        self._stale_polls = 0
        # Cached state
        self._record: PictureOfTheDay | None = None
        self._image_path: Path | None = None
        # Actors and font — built once, fixed names (Rules 1 and 3).
        # cast: framework Text wants the base ImageFont annotation; truetype
        # returns the FreeTypeFont subclass (same pattern as weather_app).
        self._font = cast(ImageFont.ImageFont, ImageFont.truetype(_FONT_PATH, 5))
        self._stage: Stage | None = None
        self._image_actor = StillImage(name="Potd-image")
        self._loading_label = Text(
            font=self._font,
            name="Potd-loading-label",
            text="image loading...",
            color=(160, 160, 160, 255),
        )
        self._error_label = Text(
            font=self._font,
            name="Potd-error-label",
            text="image error",
            color=(255, 255, 255, 255),
            stroke_color=(255, 0, 0, 255),
            stroke_width=1,
        )
        self._title_label = OverlayText(
            font=self._font,
            name="Potd-title-overlay",
            text="",
            color=(224, 224, 224, 0),
            stroke_color=(0, 0, 0, 0),
            stroke_width=1,
        )
        self._title_label.set_visible(False)
        self._actors = (
            self._image_actor,
            self._loading_label,
            self._error_label,
            self._title_label,
        )

    # ------------------------------------------------------------------ #
    # Cache layout                                                        #
    # ------------------------------------------------------------------ #

    def _derive_image_path(self, record: PictureOfTheDay) -> Path:
        """Deterministic image path: (cache_root, source.name, date, ext).

        The record never stores its path: it must round-trip through sidecar
        JSON validly across machines and temp-dir changes.
        """
        extension = image_extension_for(record)
        return self.cache_dir / f"{record.date}{extension}"

    @staticmethod
    def _sidecar_path(image_path: Path) -> Path:
        return image_path.with_name(image_path.name + ".json")

    # ------------------------------------------------------------------ #
    # App lifecycle                                                       #
    # ------------------------------------------------------------------ #

    def prepare(self) -> None:
        super().prepare()
        stage = self.stage
        if stage is None:  # pragma: no cover — framework guarantees a stage
            return
        self._stage = stage
        # Pan clock base: the first update_view() of this run must not
        # integrate a delta measured from some arbitrary past instant.
        self._last_frame_time: float | None = None
        # Idempotent roster (Rule 2): the fixed-name instance actors are the
        # whole stage.
        stage.actors = list(self._actors)
        for actor in stage.actors:
            actor.changes_since_last_render = True
        # Adopt whatever a previous run/process left in the cache.
        cached = self._load_cached_state()
        if cached is not None:
            record, image_path, sidecar = cached
            self._record = record
            self._image_path = image_path
            self._restore_working_copy()
            if sidecar is not None:
                self._restore_pan_state(sidecar)
            else:
                self._reset_pan()
        # Initial display state (LOADING, ERROR, or IMAGE per cache adoption).
        self._apply_display_state()
        # The title overlay runs on EVERY start of a run, including resumes
        # that adopted the cached working copy (user-visible reminder of
        # which picture this is), not just on fresh image swaps.
        if self._record is not None:
            self._show_title_overlay(self._record.title)
        # Politeness: skip the API check entirely when the cache already
        # holds today's picture — the metadata endpoint should not be hit
        # again until the day rolls over.
        self._skip_fetch_if_current = self._cache_is_current()
        # Kick the single-flight fetch (stand-down fast-path when current).
        self._fetch_enabled = True
        self._start_fetch_thread()

    def stop(self) -> None:
        # Rule 5: tear nothing down. Persist pan state so the next run or the
        # next process resumes exactly where it left off, flag off, and park
        # the current pan leg so a later prepare() re-plans it fresh.
        self._fetch_enabled = False
        self._persist_sidecar_state()
        self._fetch_wake.set()  # wake the fetch thread so it sees the flag
        if self._stage is not None and self._pan_move is not None:
            self._stage.clear_animations_for(self._image_actor)
        self._pan_move = None
        super().stop()

    # ------------------------------------------------------------------ #
    # Pan physics                                                         #
    # ------------------------------------------------------------------ #

    def _travel_range(self) -> tuple[float, float]:
        """How far the pan origin may travel per axis (>= 0)."""
        stage_size = self._stage.size if self._stage else (64, 32)
        image_size = self._image_actor.size
        return (
            float(max(0, image_size[0] - stage_size[0])),
            float(max(0, image_size[1] - stage_size[1])),
        )

    def _apply_pan_position(self) -> None:
        """Map pan-space coordinates onto the actor's canvas position.

        Pan space treats (pan_x, pan_y) as the offset of the visible window
        into the image: (0, 0) shows the image's top-left corner. The actor
        position, however, is where the image's top-left corner lands ON the
        canvas (PIL alpha_composite clips anything pasted at a dest offset
        beyond the canvas — positions like (448, 369) on a 64x32 canvas draw
        nothing at all). So the actor position is the NEGATED pan offset:
        panning right (pan_x growing) moves the image left on the canvas.
        """
        self._image_actor.set_position((-round(self._pan_x), -round(self._pan_y)))

    def _reset_pan(self) -> None:
        """Place the pan at start_position, moving at start_angle."""
        travel_x, travel_y = self._travel_range()
        fraction_x, fraction_y = self.start_position_fractions
        self._pan_x = travel_x * fraction_x
        self._pan_y = travel_y * fraction_y
        self._set_direction(self.start_angle)
        self._pan_active = True
        self._apply_pan_position()
        self._plan_next_leg()

    def _set_direction(self, angle_deg: float) -> None:
        """Aim velocity at `angle_deg` from horizontal, at pan_speed."""
        radians = math.radians(angle_deg)
        self._pan_vx = self.pan_speed * math.cos(radians)
        self._pan_vy = self.pan_speed * math.sin(radians)

    def _plan_next_leg(self) -> None:
        """Compute the straight leg to the next wall contact and stage it.

        The pan path reflects off the [0, travel] box walls, so between wall
        contacts the motion is a single straight line: time to each wall is
        (wall - pos) / v, the first one hit ends the leg, and the StraightMove
        covers exactly that distance over that duration. The leg runs as a
        framework animation (stage-driven); update_view() polls is_finished()
        and re-plans (applying bounce jitter) when the leg completes.
        """
        stage = self._stage
        if stage is None or not self._pan_active:
            return
        travel_x, travel_y = self._travel_range()
        # Zero-travel axes (image not larger than the panel there): pin to 0
        # by zeroing that velocity component so the leg is one-dimensional.
        vx = 0.0 if travel_x <= 0.0 else self._pan_vx
        vy = 0.0 if travel_y <= 0.0 else self._pan_vy
        if vx == 0.0 and vy == 0.0:
            self._pan_move = None
            return
        # Wall-contact times per axis (huge when that axis is pinned).
        tx = (
            (travel_x - self._pan_x) / vx
            if vx > 0.0
            else ((0.0 - self._pan_x) / vx if vx < 0.0 else float("inf"))
        )
        ty = (
            (travel_y - self._pan_y) / vy
            if vy > 0.0
            else ((0.0 - self._pan_y) / vy if vy < 0.0 else float("inf"))
        )
        leg_time = min(tx, ty)
        if not math.isfinite(leg_time) or leg_time <= 0.0:
            # Degenerate (e.g. restored position outside the box): re-plan
            # from the start position instead of dividing by nonsense.
            self._reset_pan()
            return
        # Shrink the leg by a hair so the framework's rounded positions never
        # step past the wall before the bounce logic runs.
        leg_time = max(leg_time - _LEG_EPSILON_S, 0.01)
        # The actor position is the negated pan offset (see
        # _apply_pan_position), so a positive pan velocity moves the actor
        # NEGATIVELY: the StraightMove distance is the negated displacement.
        distance = (-round(vx * leg_time), -round(vy * leg_time))
        if self._pan_move is None:
            self._pan_move = StraightMove(
                actor=self._image_actor,
                distance=distance,
                name="Potd-pan-move",
                duration=leg_time,
                easing=Easing.LINEAR,
            )
        else:
            # Reuse the instance (Rules 1/4): mutate + reset, never re-allocate.
            self._pan_move.distance = distance
            self._pan_move.duration = leg_time
            self._pan_move.reset()
        stage.add_animation(self._pan_move)
        logger.debug(
            "Pan leg: bounds=(%dx%d) pan=(%.1f, %.1f) v=(%.2f, %.2f) "
            "leg=%.2fs distance=%s",
            travel_x,
            travel_y,
            self._pan_x,
            self._pan_y,
            vx,
            vy,
            leg_time,
            distance,
        )

    def _advance_pan(self, delta: float) -> None:
        """Re-plan the pan leg when the current one has reached its wall.

        Called every frame with the wall-clock frame delta. The movement
        itself is the staged StraightMove (framework-driven, zero per-frame
        work here); this only detects completion and starts the next leg
        with a fresh jittered direction.
        """
        move = self._pan_move
        if move is None:
            self._plan_next_leg()
            return
        if not move.is_finished():
            return
        # Leg done: the wall contact happened. The actor sits at the leg's
        # endpoint — sync our pan floats to it (StraightMove rounds to int;
        # actor position is the NEGATED pan offset, see _apply_pan_position),
        # then reflect the velocity, apply the anti-harmonic jitter, and
        # plan the next leg from here. Note the reflection sign sense: a
        # NEGATIVE distance component moved the actor toward -inf, i.e. the
        # pan offset toward its TRAVEL wall (pan = -position).
        self._pan_x = -float(self._image_actor.position[0])
        self._pan_y = -float(self._image_actor.position[1])
        travel_x, travel_y = self._travel_range()
        self._pan_x = min(max(self._pan_x, 0.0), travel_x)
        self._pan_y = min(max(self._pan_y, 0.0), travel_y)
        if move.distance[0] < 0 and self._pan_x >= travel_x - 0.5:
            self._pan_vx = -abs(self._pan_vx)
        elif move.distance[0] > 0 and self._pan_x <= 0.5:
            self._pan_vx = abs(self._pan_vx)
        if move.distance[1] < 0 and self._pan_y >= travel_y - 0.5:
            self._pan_vy = -abs(self._pan_vy)
        elif move.distance[1] > 0 and self._pan_y <= 0.5:
            self._pan_vy = abs(self._pan_vy)
        self._apply_bounce_jitter()
        # Drop the finished animation; post_render() would prune it anyway,
        # but clearing up front keeps stage.animations honest about what runs.
        if self._stage is not None:
            self._stage.clear_animations_for(self._image_actor)
        self._plan_next_leg()

    def _apply_bounce_jitter(self) -> None:
        """Rotate the direction by a random amount in the jitter range.

        Random sign each bounce; then clamp the unsigned slope angle into
        [min_bounce_angle, 90 - min_bounce_angle], preserving the travel
        half-planes (horizontal sign from vx, vertical sign from vy) so the
        reflection semantics survive the rotation.
        """
        jitter_low, jitter_high = self.jitter_range
        jitter = self._rng.uniform(jitter_low, jitter_high) * self._rng.choice((-1.0, 1.0))
        angle = math.degrees(math.atan2(self._pan_vy, self._pan_vx)) + jitter
        vx_sign = 1.0 if math.cos(math.radians(angle)) >= 0.0 else -1.0
        vy_sign = 1.0 if math.sin(math.radians(angle)) >= 0.0 else -1.0
        # Unsigned slope angle in [0, 90), then clamp into the band.
        slope = angle % 90.0
        band_low = self.min_bounce_angle
        band_high = 90.0 - self.min_bounce_angle
        slope = min(max(slope, band_low), band_high)
        self._set_direction_signed(slope, vx_sign, vy_sign)
        logger.debug(
            "Bounce: pan=(%.1f, %.1f) new angle=%.1f° v=(%.2f, %.2f)",
            self._pan_x,
            self._pan_y,
            slope,
            self._pan_vx,
            self._pan_vy,
        )

    def _set_direction_signed(self, angle_deg: float, vx_sign: float, vy_sign: float) -> None:
        radians = math.radians(angle_deg)
        self._pan_vx = abs(self.pan_speed * math.cos(radians)) * vx_sign
        self._pan_vy = abs(self.pan_speed * math.sin(radians)) * vy_sign

    # ------------------------------------------------------------------ #
    # Frame hook                                                          #
    # ------------------------------------------------------------------ #

    def update_view(self, elapsed_time: float) -> None:
        # 1. Harvest thread→app handoffs (flags only, no locks).
        if self._image_ready.is_set():
            self._image_ready.clear()
            self._swap_in_new_image()
        elif self._fetch_error is not None and self._image_actor.image is None:
            self._apply_display_state()  # (re)assert ERROR state
        # 2. Pan leg polling. The movement itself is the staged StraightMove
        # (framework-driven); here we only detect leg completion and re-plan.
        # We keep our own clock so a suspended process (debugger, laptop lid)
        # can't produce a huge phantom jump: the framework's elapsed_time is
        # cumulative since the refresh cycle began (see DisplayManagedApp.run),
        # so it cannot drive wall-clock decisions. Satori works around this
        # the same way (see its update_view comment).
        now = self._clock()
        delta = (
            0.0
            if self._last_frame_time is None
            else min(now - self._last_frame_time, _MAX_FRAME_DELTA_S)
        )
        self._last_frame_time = now
        if self._pan_active and delta > 0.0:
            self._advance_pan(delta)
        return

    # ------------------------------------------------------------------ #
    # Display states                                                      #
    # ------------------------------------------------------------------ #

    def _apply_display_state(self) -> None:
        """Show exactly one of LOADING / ERROR / IMAGE."""
        stage = self._stage
        if stage is None:
            return
        has_image = self._image_actor.image is not None
        show_error = self._fetch_error is not None and not has_image
        show_loading = not has_image and not show_error
        self._image_actor.set_visible(has_image)
        self._error_label.set_visible(show_error)
        self._loading_label.set_visible(show_loading)
        if show_error or show_loading:
            for label in (self._loading_label, self._error_label):
                label.set_position(
                    (
                        (stage.size[0] - label.size[0]) // 2,
                        (stage.size[1] - label.size[1]) // 2,
                    )
                )

    def _restore_working_copy(self) -> None:
        """Decode the cached file once into the (single) working copy."""
        if self._image_path is None:
            return
        try:
            self._image_actor.set_from_file(str(self._image_path))
        except Exception as e:
            logger.warning(f"Cached image unreadable, discarding: {e}")
            self._discard_cache()
            return
        self._downscale_working_copy()
        self._cache_working_copy()
        self._pan_active = True
        image = self._image_actor.image
        if image is not None:
            logger.info(
                "Picture loaded: %s (%dx%d working copy)",
                self._image_path.name,
                image.width,
                image.height,
            )

    def _downscale_working_copy(self) -> None:
        """Cap the working copy's long side at max_dimension, in place.

        The full-size decode is transient (allowed — Rule 4 permits transient
        allocations at load time); only the downscaled copy is retained.
        """
        image = self._image_actor.image
        if image is None:
            return
        long_side = max(image.size)
        if long_side <= self.max_dimension:
            return
        scale = self.max_dimension / long_side
        new_size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        resized = image.resize(new_size, Image.Resampling.LANCZOS)
        self._image_actor.set_from_image(resized)
        logger.info(
            "Working copy downscaled: %sx%s -> %dx%d (max_dimension=%d)",
            image.width,
            image.height,
            resized.width,
            resized.height,
            self.max_dimension,
        )

    def _cache_working_copy(self) -> None:
        """Persist the post-processed working copy over the cached original.

        The cache stores what the app will actually display, so a restart
        decodes the small copy directly and skips the full-size decode +
        LANCZOS resize entirely. Idempotent: once the cached file is the
        working copy, subsequent saves are no-ops (same dimensions). The
        write is atomic (temporary sibling, then rename) so a crash mid-write
        cannot corrupt the cache — a torn file fails decode on next load and
        the app falls back to fetching fresh.
        """
        image = self._image_actor.image
        if image is None or self._image_path is None:
            return
        try:
            existing = Image.open(self._image_path)
            already_working = existing.size == image.size
        except OSError:
            already_working = False
        if already_working:
            return
        temp_path = self._image_path.with_name(self._image_path.name + ".tmp")
        try:
            # JPEG has no alpha; the actor's copy is RGBA (converted at
            # set_from_image). Save the RGB view to keep the cache small.
            image.convert("RGB").save(temp_path, format="JPEG", quality=90)
            temp_path.replace(self._image_path)
            logger.info(
                "Cached working copy: %s (%dx%d)",
                self._image_path.name,
                image.width,
                image.height,
            )
        except OSError as e:
            logger.warning(f"Could not cache working copy {self._image_path}: {e}")
            with contextlib.suppress(OSError):
                temp_path.unlink(missing_ok=True)

    def _swap_in_new_image(self) -> None:
        """Show a freshly fetched image: decode once, reset pan, overlay title."""
        self._fetch_error = None
        if self._record is None or self._image_path is None:
            return
        self._restore_working_copy()
        if self._image_actor.image is None:
            self._fetch_error = "new image failed to decode"
            self._apply_display_state()
            return
        # New image → pan resets to start position/angle. Resume semantics
        # apply only to the same working copy.
        self._reset_pan()
        self._apply_display_state()
        self._show_title_overlay(self._record.title)

    # ------------------------------------------------------------------ #
    # Text overlay (wrapped multi-line info; vertical loop scroll)        #
    # ------------------------------------------------------------------ #

    def _overlay_lines(self, record: PictureOfTheDay) -> list[str]:
        """Build the wrapped line list for the text overlay.

        Content is title then credit (copyright/attribution). HTML tags in
        source strings (the APOD feed marks credits up as <a href=...>) are
        stripped, keeping only their text content, and entities are
        decoded. Each field is wrapped word-by-word to the usable width
        (panel width minus the 1px left pad that keeps glyphs clear of the
        panel's viewing edge). Empty fields are skipped; if everything is
        empty there are no lines.
        """
        stage = self._stage
        if stage is None:
            return []
        usable_width = max(1, stage.size[0] - _OVERLAY_LEFT_PAD)
        lines: list[str] = []
        for text in (record.title, record.credit):
            for paragraph in _plain_text(text).splitlines() or [""]:
                words = paragraph.split()
                if not words:
                    if paragraph == "" and lines:
                        lines.append("")  # preserve explicit blank separators
                    continue
                current = ""
                for word in words:
                    candidate = f"{current} {word}" if current else word
                    if self._text_width(candidate) <= usable_width or not current:
                        current = candidate
                    else:
                        lines.append(current)
                        current = word
                if current:
                    lines.append(current)
        return lines

    def _text_width(self, text: str) -> int:
        """Measure a string's rendered width in the overlay font (pixels)."""
        return int(self._font.getlength(text)) + 2 * self._title_label.stroke_width

    def _show_title_overlay(self, title: str | None = None) -> None:
        """Present the picture's text info over the image (Satori pattern).

        Shown on every image swap-in AND on every run start — fresh or
        resumed — so the current picture is always identified when the app
        (re)appears. Content is the wrapped title + credit lines
        (_overlay_lines). Lines wider than the panel cannot happen
        (wrapping guarantees fit); lines taller than the panel scroll
        upward in a credit-style loop: up, pause at the end, snap back,
        repeat until `title_hold` elapses, then fade out. The label is one
        prerendered multi-line image; scrolling moves its position only,
        so the loop reuses a single StraightMove plan built at overlay
        time (no per-frame allocation).
        """
        stage = self._stage
        label = self._title_label
        if stage is None:
            return
        stage.clear_animations_for(label)
        record = self._record
        if record is None:
            return
        # Rebuild the label content as wrapped multi-line text: title lines
        # then credit lines (blank line between blocks), prerendered once.
        lines = self._overlay_lines(record)
        label.set_lines(lines)
        label.set_color((224, 224, 224, 0))
        label.set_stroke_color((0, 0, 0, 0))
        _, text_height = label.size
        # Left pad keeps glyphs off the panel's physical viewing edge. The
        # scroll STARTS with the block's top edge below the panel bottom
        # (one line-height of clearance), sweeps everything up and off the
        # top, then snaps back here for the next cycle.
        label.set_position((_OVERLAY_LEFT_PAD, stage.size[1]))
        text_alpha = math.floor(255 * 0.8)
        stroke_alpha = math.floor(255 * 0.8 * 0.8)
        fade_in = Parallel(
            actor=label,
            name="Potd-overlay-fade-in",
            animations=[
                HueFade(
                    actor=label,
                    name="Potd-overlay-fade-in-text",
                    callback=label.set_color,
                    initial_color=(224, 224, 224, 0),
                    final_color=(224, 224, 224, text_alpha),
                    duration=_OVERLAY_FADE_IN,
                ),
                HueFade(
                    actor=label,
                    name="Potd-overlay-fade-in-stroke",
                    callback=label.set_stroke_color,
                    initial_color=(0, 0, 0, 0),
                    final_color=(0, 0, 0, stroke_alpha),
                    duration=_OVERLAY_FADE_IN,
                ),
            ],
        )
        fade_out = Parallel(
            actor=label,
            name="Potd-overlay-fade-out",
            animations=[
                HueFade(
                    actor=label,
                    name="Potd-overlay-fade-out-text",
                    callback=label.set_color,
                    initial_color=(224, 224, 224, text_alpha),
                    final_color=(224, 224, 224, 0),
                    duration=_OVERLAY_FADE_OUT,
                ),
                HueFade(
                    actor=label,
                    name="Potd-overlay-fade-out-stroke",
                    callback=label.set_stroke_color,
                    initial_color=(0, 0, 0, stroke_alpha),
                    final_color=(0, 0, 0, 0),
                    duration=_OVERLAY_FADE_OUT,
                ),
            ],
        )
        # Sequence = show, fade-in, scroll plan…, fade-out, hide. The scroll
        # plan is a flat list of non-repeating legs (a repeat=True child
        # would never finish and block the fade-out — see the ping-pong
        # lesson in the history): vertical loop cycles while they fit in
        # the hold budget, then a padding Still.
        sequence_children: list[Animation] = [
            Show(actor=label, name="Potd-overlay-show"),
            fade_in,
        ]
        # How far the text travels per loop: from its start (block top edge
        # one line-height BELOW the panel bottom) all the way off the top
        # — the block's bottom edge ends one line-height ABOVE the panel
        # top, so every line fully crosses the screen with clearance at
        # both ends. (start y is stage_h; end y is -text_height -
        # _LINE_HEIGHT.) Only scroll when the block is taller than the
        # panel; a fitting block holds static.
        travel = stage.size[1] + _LINE_HEIGHT + text_height if text_height > stage.size[1] else 0
        if travel > 0:
            # Vertical loop at the Weather scroll convention: 6 seconds per
            # panel-height of travel, INDEPENDENT of title_hold. Each cycle
            # is scroll-up then snap back; cycles repeat while they fit in
            # the hold budget, then the remainder is padded with a hold.
            scroll_time = max(
                0.1, _SCROLL_SECONDS_PER_PANEL_HEIGHT * travel / stage.size[1]
            )
            cycle_time = scroll_time + _SNAP_BACK_DURATION
            hold_budget = self.title_hold - _OVERLAY_FADE_OUT
            cycle_number = 0
            while hold_budget >= cycle_time:
                hold_budget -= cycle_time
                cycle_number += 1
                sequence_children.extend(
                    [
                        StraightMove(
                            actor=label,
                            name=f"Potd-overlay-scroll-up-{cycle_number}",
                            distance=(0, -travel),
                            duration=scroll_time,
                            easing=Easing.LINEAR,
                        ),
                        # Snap back to the start: near-instant jump matching
                        # credit-roll behavior. (A zero-duration StraightMove
                        # moves nothing — duration_fraction is forced to 0.0
                        # when duration == 0 — so use the framework's minimum
                        # 1ms tick instead.)
                        StraightMove(
                            actor=label,
                            name=f"Potd-overlay-snap-back-{cycle_number}",
                            distance=(0, travel),
                            duration=_SNAP_BACK_DURATION,
                            easing=Easing.LINEAR,
                        ),
                    ]
                )
            if hold_budget > 0.0:
                sequence_children.append(
                    Still(actor=label, name="Potd-overlay-hold", duration=hold_budget)
                )
        else:
            # Everything fits: static hold for the full window.
            sequence_children.append(
                Still(actor=label, name="Potd-overlay-hold", duration=self.title_hold)
            )
        sequence_children.extend([fade_out, Hide(actor=label, name="Potd-overlay-hide")])
        sequence = Sequence(
            actor=label,
            name="Potd-overlay-sequence",
            animations=sequence_children,
        )
        stage.add_animation(sequence)

    # ------------------------------------------------------------------ #
    # Cache persistence (sidecar = record + pan state)                    #
    # ------------------------------------------------------------------ #

    def _load_cached_state(self) -> tuple[PictureOfTheDay, Path, Path | None] | None:
        """Find the newest usable (record, image, sidecar) state in the cache.

        Preference order:
        1. A valid sidecar whose image exists — full record + pan state.
        2. An image file with a nameable date but no sidecar (e.g. a crash
           between image rename and sidecar write) — a minimal record is
           synthesized from the filename; pan state falls back to start.
        Otherwise corrupt sidecars and unreadable images are removed
        (self-cleanup). The sidecar may be None in case 2; callers must
        tolerate that.
        """
        if not self.cache_dir.is_dir():
            return None
        # 1. Newest valid sidecar with its image present.
        for sidecar in sorted(self.cache_dir.glob("*.json"), reverse=True):
            if sidecar.name.endswith(".part.json") or sidecar.name.endswith(".tmp.json"):
                sidecar.unlink(missing_ok=True)  # interrupted sidecar write
                continue
            try:
                with open(sidecar) as sidecar_file:
                    payload = json.load(sidecar_file)
                record = PictureOfTheDay(**payload["record"])
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning(f"Discarding corrupt sidecar {sidecar}")
                sidecar.unlink(missing_ok=True)
                continue
            # sidecar "X.jpg.json" → image "X.jpg": strip the ".json" suffix,
            # not with_suffix("") which would also eat ".jpg" from the stem.
            image_path = Path(str(sidecar)[: -len(".json")])
            if image_path.is_file():
                return record, image_path, sidecar
            logger.warning(f"Sidecar {sidecar} has no image; discarding")
            sidecar.unlink(missing_ok=True)
        # 2. Orphaned image: synthesize a record from its filename. Better to
        # show yesterday's picture while today's fetch is in flight than to
        # show a blank panel.
        for entry in sorted(self.cache_dir.iterdir(), reverse=True):
            if entry.suffix not in {".jpg", ".jpeg", ".png", ".gif"} or entry.stem.startswith("."):
                continue
            try:
                orphan_record = PictureOfTheDay(
                    date=entry.stem, title="", image_url="", media_type="image", credit=""
                )
                # Only adopt filenames that look like dates (not stray files).
                time.strptime(entry.stem, "%Y-%m-%d")
            except ValueError:
                continue
            return orphan_record, entry, None
        # Nothing usable: remove non-image strays.
        for entry in self.cache_dir.iterdir():
            if entry.suffix not in {".jpg", ".jpeg", ".png", ".gif"}:
                entry.unlink(missing_ok=True)
        return None

    def _restore_pan_state(self, sidecar: Path) -> None:
        """Restore pan position/direction from the sidecar, clamped in bounds.

        Absent or corrupt state falls back to start position/angle (the
        resume contract's stated fallback).
        """
        pan: dict[str, Any] | None = None
        try:
            with open(sidecar) as sidecar_file:
                pan = json.load(sidecar_file).get("pan")
        except (OSError, ValueError):
            pan = None
        if not isinstance(pan, dict):
            self._reset_pan()
            return
        try:
            self._pan_x = float(pan["pan_x"])
            self._pan_y = float(pan["pan_y"])
            self._pan_vx = float(pan["pan_vx"])
            self._pan_vy = float(pan["pan_vy"])
            if not pan.get("pan_active", False) or (self._pan_vx == 0.0 and self._pan_vy == 0.0):
                raise ValueError("pan not active")
        except (KeyError, TypeError, ValueError):
            self._reset_pan()
            return
        # Clamp into bounds (panel size may have changed between runs).
        travel_x, travel_y = self._travel_range()
        self._pan_x = min(max(self._pan_x, 0.0), travel_x)
        self._pan_y = min(max(self._pan_y, 0.0), travel_y)
        speed = math.hypot(self._pan_vx, self._pan_vy)
        if speed > 0.0:
            scale = self.pan_speed / speed
            self._pan_vx *= scale
            self._pan_vy *= scale
        self._pan_active = True
        self._apply_pan_position()
        self._plan_next_leg()

    def _persist_sidecar_state(self) -> None:
        """Write record + pan state for the current image (atomic rename)."""
        if self._record is None or self._image_path is None:
            return
        sidecar = self._sidecar_path(self._image_path)
        payload = {
            "record": self._record.__dict__,
            "pan": {
                "pan_x": self._pan_x,
                "pan_y": self._pan_y,
                "pan_vx": self._pan_vx,
                "pan_vy": self._pan_vy,
                "pan_active": self._pan_active,
            },
        }
        temp_path = sidecar.with_name(sidecar.name + ".tmp")
        try:
            temp_path.write_text(json.dumps(payload))
            temp_path.replace(sidecar)
        except OSError as e:
            logger.warning(f"Could not persist sidecar {sidecar}: {e}")

    def _discard_cache(self) -> None:
        """Drop all cached files (called when the image file is unreadable)."""
        if not self.cache_dir.is_dir():
            return
        for entry in self.cache_dir.iterdir():
            with contextlib.suppress(OSError):
                entry.unlink(missing_ok=True)
        self._record = None
        self._image_path = None

    # ------------------------------------------------------------------ #
    # Fetch orchestration (single-flight daemon thread)                   #
    # ------------------------------------------------------------------ #

    def _cache_is_current(self) -> bool:
        """True when the adopted cache already holds today's picture.

        Uses the record's own date (source-reported), not the wall clock, so
        a source that publishes on a different calendar (or a test with a
        fixed date) still behaves correctly: the check is "the API would
        return what we already have", approximated by date equality with
        today's UTC date. A mismatch simply runs the normal fetch path.
        """
        if self._record is None:
            return False
        return self._record.date == time.strftime("%Y-%m-%d", time.gmtime())

    def _start_fetch_thread(self) -> None:
        if self.source is None:
            return
        if self._fetch_thread is not None and self._fetch_thread.is_alive():
            self._fetch_wake.set()  # nudge an existing loop
            return
        self._fetch_wake.clear()
        self._fetch_thread = threading.Thread(
            target=self._fetch_loop, name="Potd-fetch", daemon=True
        )
        self._fetch_thread.start()

    def _fetch_loop(self) -> None:
        """Fetch loop: bounded attempts per run, never raises."""
        if self._skip_fetch_if_current:
            logger.info("Cached picture is for today: skipping the fetch check")
            return
        attempts = 0
        stale_polls = 0
        while self._fetch_enabled:
            try:
                outcome = self._try_fetch_once()
            except Exception as e:
                self._fetch_error = str(e)
                logger.warning(f"Potd fetch failed: {e}")
                attempts += 1
                if attempts >= MAX_FETCH_ATTEMPTS:
                    logger.warning("Potd fetch giving up until the next app run")
                    return
                if self._fetch_wake.wait(FETCH_RETRY_DELAY_S):
                    self._fetch_wake.clear()
                continue
            attempts = 0
            if outcome == "current":
                return  # cache is up to date; done until the next prepare()
            if outcome == "not_image":
                stale_polls += 1
                if stale_polls >= STALE_IMAGE_MAX_POLLS:
                    return
                if self._fetch_wake.wait(STALE_IMAGE_BACKOFF_S):
                    self._fetch_wake.clear()
                    continue
                continue
            # outcome == "fetched": image downloaded, flag set for the frame
            # loop; the thread's work is done for this run.
            return

    def _try_fetch_once(self) -> str:
        """One fetch attempt: "fetched", "current", or "not_image".

        :raises Exception: propagates source failures to the loop's handler.
        """
        assert self.source is not None
        logger.info(
            "Checking for a new picture of the day (cached date: %s)",
            self._record.date if self._record else "none",
        )
        record = self.source.fetch_metadata()
        if self._record is not None and record.date <= self._record.date:
            # We already show this day's picture (or a newer one): stand down.
            self._fetch_error = None
            return "current"
        if record.media_type != "image":
            logger.info(f"Picture for {record.date} is {record.media_type!r}, not an image")
            return "not_image"
        image_path = self._derive_image_path(record)
        image_path.parent.mkdir(parents=True, exist_ok=True)
        logger.info("New picture for %s: downloading %s", record.date, record.image_url)
        self.source.fetch_image(record, image_path)
        self._record = record
        self._image_path = image_path
        self._persist_sidecar_state()
        self._cleanup_old_cache_files()
        self._fetch_error = None
        self._image_ready.set()
        return "fetched"

    def _cleanup_old_cache_files(self) -> None:
        """After a swap-in, remove everything but the current pair."""
        if not self.cache_dir.is_dir():
            return
        keep = set()
        if self._image_path is not None:
            keep.add(self._image_path.name)
            keep.add(self._sidecar_path(self._image_path).name)
        for entry in self.cache_dir.iterdir():
            if entry.name not in keep:
                with contextlib.suppress(OSError):
                    entry.unlink(missing_ok=True)


    @classmethod
    def get_app_instance(cls, **kwargs: Any) -> PotdApp:
        """
        Build the app from runner parameters / environment, per the app.toml
        parameter surface. Keyword arguments are forwarded by the web panel
        runner; anything not passed falls back to environment-variable /
        env.ini lookup with our defaults.
        """
        def param(name: str, env_key: str, ini_header: str, ini_key: str, default: Any) -> Any:
            value = app_runner.get_env_parameter(env_key, ini_header, ini_key, default=default)
            return kwargs.get(name, value)

        # The APOD Basic API needs no key. The parameter is kept for backward
        # compatibility (NASA_API_KEY in the environment or env.ini) but must
        # default to empty: get_env_parameter() sys.exits when given a default
        # of None/"" and nothing is set, which would kill every startup that
        # doesn't configure a key. We only consult it when explicitly present.
        api_key = os.environ.get("NASA_API_KEY") or app_runner.get_env_parameter(
            None, "nasa", "api_key", default="NOT_CONFIGURED"
        )
        api_key = "" if api_key == "NOT_CONFIGURED" else api_key
        pan_speed = int(
            param("pan_speed", "POTD_PAN_SPEED", "potd", "pan_speed", DEFAULT_PAN_SPEED)
        )
        max_dimension = int(
            param(
                "max_dimension",
                "POTD_MAX_DIMENSION",
                "potd",
                "max_dimension",
                DEFAULT_MAX_DIMENSION,
            )
        )
        jitter_min = float(
            param(
                "jitter_min_deg",
                "POTD_JITTER_MIN",
                "potd",
                "jitter_min_deg",
                DEFAULT_JITTER_RANGE[0],
            )
        )
        jitter_max = float(
            param(
                "jitter_max_deg",
                "POTD_JITTER_MAX",
                "potd",
                "jitter_max_deg",
                DEFAULT_JITTER_RANGE[1],
            )
        )
        min_bounce_angle = int(
            param(
                "min_bounce_angle",
                "POTD_MIN_BOUNCE_ANGLE",
                "potd",
                "min_bounce_angle",
                DEFAULT_MIN_BOUNCE_ANGLE,
            )
        )
        start_position = str(
            param(
                "start_position",
                "POTD_START_POSITION",
                "potd",
                "start_position",
                DEFAULT_START_POSITION,
            )
        )
        start_angle = float(
            param("start_angle", "POTD_START_ANGLE", "potd", "start_angle", DEFAULT_START_ANGLE)
        )
        title_hold = float(
            param("title_hold", "POTD_TITLE_HOLD", "potd", "title_hold", DEFAULT_TITLE_HOLD)
        )
        # Local import: apod_client imports PictureOfTheDay from this module,
        # so importing it at module top level would be circular.
        from examples.nasa.apod_client import NasaApodSource

        return PotdApp(
            source=NasaApodSource(api_key=api_key),
            pan_speed=pan_speed,
            max_dimension=max_dimension,
            jitter_range=(jitter_min, jitter_max),
            min_bounce_angle=min_bounce_angle,
            start_position=start_position,
            start_angle=start_angle,
            title_hold=title_hold,
        )


if __name__ == "__main__":  # pragma: no cover
    app_runner.start_app(PotdApp.get_app_instance())
