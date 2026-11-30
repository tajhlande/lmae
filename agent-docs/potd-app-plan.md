# Plan: Picture-of-the-Day Panning App (NASA APOD source)

Status: planned — not yet implemented.

## Goal

A new sample app that shows a daily "picture of the day" — NASA's Astronomy
Picture of the Day (APOD) as its first source — on the LED panel, slowly
panning diagonally across it with direction-changing bounces at the image
edges, so the panel appears to be a window traveling over the picture. The
image is fetched at most once per day, cached on disk in a temporary
location, decoded once into a bounded working copy that stays in memory
until the next day's image replaces it, and the app cleans up after itself
so weeks of uptime cannot accumulate stale cache files.

The app is source-agnostic: a small protocol decouples it from where the
picture comes from, so other sources (Wikimedia Commons POTD, Bing image of
the day, ...) can be added later without touching the app. The NASA APOD
client is the first implementation of that protocol.

The app must follow `app-memory-and-rerunnability.md` in full: build once,
reuse across run/stop cycles, no per-frame allocations, no logger leaks,
resumable view state.

## Source abstraction

```python
# examples/potd.py
@dataclass(frozen=True)
class PictureOfTheDay:
    date: str                  # ISO 8601, e.g. "2026-11-29"
    title: str
    image_url: str | None
    media_type: str            # "image", "video", ...
    credit: str | None = None  # present in APOD responses; some sources
                               # (Wikimedia) require displaying it

class PictureOfTheDaySource(Protocol):
    name: str                  # used to namespace the on-disk cache
    def fetch_metadata(self) -> PictureOfTheDay: ...
    def fetch_image(self, record: PictureOfTheDay, dest_path: str) -> None: ...
```

- `PictureOfTheDay` is the normalized record used everywhere: API response
  in memory, cache sidecar on disk, and working state. One shape, zero
  translation layers — the sidecar we designed for the cache *is* the
  interface.
- `fetch_image` lives on the source (not a shared downloader) so
  User-Agent/auth policy stays per-source (e.g. Wikimedia mandates a
  descriptive UA even for image fetches).
- The record deliberately carries **no image path**. Everything in the
  record is source-reported data (what the picture is); the disk path is
  app-managed placement (where the app put it). `PotdApp` derives
  `dest_path` deterministically from
  `(cache_root, source.name, record.date, extension-from-url)` and passes
  it *into* `fetch_image`. Keeping them apart means the record round-trips
  through the sidecar validly even when `TMPDIR`, the cache root, or the
  machine changes — a path stored in the record would be a stale second
  source of truth.
- The app receives the source via dependency injection
  (`PotdApp.__init__(source, ...)`), with the default constructed from
  primitive kwargs at the `create`/app.toml boundary (same pattern as the
  weather app's factory reading `api_key`).
- Deliberately out of scope for now: TOML source selector, plugin registry
  or config-driven source loading, per-source overlay styles, multi-source
  cache management. The protocol is the cheap, high-value seam; registries
  and renaming are the speculative part.

## New files

- `examples/potd.py` — the `PictureOfTheDay` dataclass and
  `PictureOfTheDaySource` protocol above.
- `examples/nasa/apod_client.py` — `NasaApodSource`, the first
  implementation of the protocol, mirroring
  `examples/openweather/openweather_client.py` conventions (`requests` +
  `certifi` verification, explicit timeouts, custom User-Agent).
- `examples/potd_app.py` — `class PotdApp(DisplayManagedApp)` (same base
  class as `examples/weather_app.py` and `examples/satori.py`).
- `tests/test_potd_app.py` — unit, gating, coverage, cache, overlay, and
  soak tests; the source is mocked at the protocol boundary; no network in
  tests.
- `app.toml` — register the app with the full parameter surface:

  ```toml
  [apps.potd]
  main_file = "examples/potd_app.py"
  display_name = "Picture of the Day"
  entry_class = "PotdApp"
  description = "Daily picture of the day, panning across the panel"
  parameters = [
    { name = "api_key", display_name = "API Key", type = "string", default = "DEMO_KEY" },
    { name = "pan_speed", display_name = "Pan Speed (px/sec)", type = "integer", default = "6" },
    { name = "max_dimension", display_name = "Max Image Dimension (px)", type = "integer", default = "512" },
    { name = "jitter_min_deg", display_name = "Jitter Min (deg)", type = "integer", default = "10" },
    { name = "jitter_max_deg", display_name = "Jitter Max (deg)", type = "integer", default = "15" },
    { name = "min_bounce_angle", display_name = "Min Bounce Angle (deg)", type = "integer", default = "20" },
    { name = "start_position", display_name = "Start Position", type = "string", default = "center" },
    { name = "start_angle", display_name = "Start Angle (deg)", type = "integer", default = "30" },
  ]
  ```

  Parameter semantics (all have defaults; the factory validates ranges):

  | Parameter | Python form | Default | Meaning |
  |---|---|---|---|
  | `api_key` | `str` | `DEMO_KEY` | NASA API key (DEMO_KEY limits: 30/hr, 50/day — our cadence fits) |
  | `pan_speed` | `int`, whole px/sec | 6 | Normalized movement speed: velocity = `pan_speed · (cos θ, sin θ)` for the current direction θ; positions accumulate the fractional components as floats |
  | `max_dimension` | `int` px | 512 | Long-side cap of the in-memory working copy |
  | `jitter_min_deg`, `jitter_max_deg` | two `int`s → `tuple[float, float]` | 10, 15 | Bounds of the per-bounce rotation in degrees; actual jitter = `rng.uniform(min, max)` with random sign (TOML has no tuple type, hence two params) |
  | `min_bounce_angle` | `int` degrees | 20 | Direction band is `[min_bounce_angle, 90 − min_bounce_angle]` from horizontal; validate `0 < min_bounce_angle < 45` |
  | `start_position` | `str` enum | `center` | One of nine: `upper_left`, `upper_center`, `upper_right`, `middle_left`, `center`, `middle_right`, `lower_left`, `lower_center`, `lower_right` — resolved as (0, ½, 1) fractions of the travel range per axis once the working copy is known |
  | `start_angle` | `int` degrees | 30 | Initial direction from horizontal (30° avoids the most harmonic exact diagonals) |

  Constructor shape: `PotdApp(source, pan_speed=6, max_dimension=512,
  jitter_range=(10.0, 15.0), min_bounce_angle=20, start_position="center",
  start_angle=30, cache_root=None, **app_kwargs)`. The `create` factory
  reads the TOML params, builds `NasaApodSource(api_key=...)` as the default
  source, maps the two jitter ints to the tuple, and validates the ranges.

## Fetch & cache policy (avoid aggressive polling)

- Disk cache directory: `tempfile.gettempdir()/lmae_potd/<source.name>/`
  (source-namespaced so multiple sources can never collide) containing
  the image file plus a JSON sidecar holding the serialized
  `PictureOfTheDay` record. Resolve the temp root **once, in `__init__`**
  (`gettempdir()` caches per-process so it is stable for the life of the
  process, but a single resolution point keeps the path derivation
  testable — tests inject `cache_root=`), and pass that string around
  rather than re-calling `gettempdir()` at call sites. Cross-reboot
  environment changes may point a new process at a different temp dir than
  an old cache; that is acceptable — the cache is a pure optimization and
  the app never hunts for caches in alternate locations.
- A new image is fetched only when `cached_date < today` (local date). The
  record's `date` field tells us which day's image we hold, satisfying
  "know what we currently have cached".
- On startup, if today's image is already cached, load from disk — zero API
  calls.
- Single-flight fetch on a daemon thread started once from `prepare()`
  (guarded by a flag; `requests` is sync, and blocking `update_view` during a
  multi-MB download would freeze the panel — unlike the small weather JSON
  call).
- Two distinct retry policies, both bounded:
  - *New picture not posted yet* (source returns a `date` equal to the
    cached one): polite backoff — at most 3 tries, 2 hours apart. A handful
    of calls/day is well inside NASA DEMO_KEY limits (30/hr, 50/day).
  - *Load failure* (network/API/decode error): at most 3 attempts per run
    (`MAX_FETCH_ATTEMPTS = 3`), 60 s apart (`FETCH_RETRY_DELAY_S = 60`).
    After the cap the fetch thread stops retrying — recovery waits until
    the app is next run (cycle.py re-run or a manual restart resets the
    attempt counter in `prepare()`).
- `media_type != "image"` (e.g. APOD videos): no download; keep panning
  the current image; log it; retry next day.
- Self-cleanup for long uptime: on startup, delete everything in the
  source's cache directory that is not the current expected image + sidecar
  pair — stale files from prior days, orphaned partial downloads, files
  left over from a different `max_dimension` config. Steady state is bounded
  at one image plus one sidecar per source regardless of uptime.
- Downloads write to a temporary name and are renamed into place
  atomically, so a crash mid-download can never poison the cached image.

## Load-once memory discipline

- Pipeline: download to disk → decode from disk with `Image.open` +
  EXIF transpose + `convert("RGBA")` → downscale once to a working copy
  capped at `max_dimension` on the long side (a 4000px APOD would otherwise
  pin ~48 MB of RAM on the Pi) → drop the full-size decode → retain only the
  working copy. Only the working copy persists in memory.
- If the source image is smaller than the panel in either dimension, scale
  it up so both pan axes exist; otherwise that axis is pinned (see
  degenerate cases).
- New day's image swap-in: assign the new working-copy reference, recompute
  pan bounds, reset pan position; the old image is simply dereferenced.

## Pan-and-bounce mechanics (with anti-harmonic jitter)

Motivation: with axis-aligned bounce and constant integer velocity, the pan
position lives on a finite state space, so the path is always periodic.
Unfolded reflections show the trajectory visits diagonal lines `x ± y = c`
where `c` advances in steps of `2·gcd(W′, H′)` (`W′ = img_w − panel_w`,
`H′ = img_h − panel_h`). Harmonic ratios between image and panel (2:1,
square, and round downscaled dimensions) produce short closed orbits that
leave large fractions of the image unseen — e.g. a 512×288 working copy
against a 64×32 panel leaves ~25% of pixels never visited; a square travel
range traces only the two diagonals (~70% unseen). Bounce only flips
velocity signs, so the ratio `vx:vy` never changes and the path cannot
self-correct.

- Pan state kept on the instance (resumable per Rule 7): float sub-pixel
  `x, y` crop origin; velocity `vx, vy` with constant speed magnitude.
  Float positions keep the path off the integer lattice where periodicity is
  exact and tight.
- Per frame in `update_view()`: advance `x/y`, clamp to
  `[0, W − panel_w]` / `[0, H − panel_h]`; on clamp, reflect that axis.
- Angle jitter on every bounce: after reflecting, rotate the velocity
  direction by a random amount drawn uniformly from
  `[jitter_min_deg, jitter_max_deg]` with a random sign (default bounds
  10–15°), then re-normalize to `pan_speed`. Bounces are rare events
  (seconds apart at the edges), so the image stays calm, but the angle
  performs a random walk — no velocity ratio survives long enough to form
  a short closed orbit, so coverage becomes dense over time rather than a
  measure-zero diagonal.
- Direction clamped into `[min_bounce_angle, 90° − min_bounce_angle]` from
  horizontal (default 20° → band [20°, 70°]) so jitter never degenerates
  into pure horizontal/vertical scrolling (and the diagonal character is
  preserved).
- Start state: pan begins at the configured `start_position` (one of the
  nine named positions, default `center` of image) moving at
  `start_angle` (default 30° from horizontal; exact diagonals are the most
  harmonic case against 2:1 and square images).
- Degenerate cases: `W′ == 0` or `H′ == 0` pins that axis (zero its
  velocity, pure bounce on the other); both zero → static display.
- Seeded `random.Random` instance created once in `__init__` (not the
  module-global RNG — keeps tests deterministic and other apps unaffected,
  and no allocation per bounce).
- Zero per-frame allocation: the crop window pastes into a single reused
  panel-sized `Image` view backing a single `StillImage` actor created once
  with a fixed `name=`; frames set `changes_since_last_render` only when
  pixels moved.
### Resume semantics (position and direction)

The contract: the app resumes from the position and direction it had when
it was stopped — unless a new image is being loaded, in which case it
starts at the configured `start_position` and `start_angle`.

- Within a process (the cycle.py stop → run pattern): pan state
  (`x, y, vx, vy`) lives on the instance; `stop()` leaves it untouched and
  the next `run()` resumes from exactly the same position and direction.
- Across process restarts: pan state is persisted in the cache sidecar
  JSON (written on `stop()` and on image swap-in — a tiny write on a rare
  event). On startup with a current cached image, the state is restored
  and clamped into the travel bounds; if absent or corrupt, fall back to
  `start_position` + `start_angle`.
- Loading a new image (first-ever load, or a new day's record) resets the
  pan to `start_position` + `start_angle`. Resume applies only while the
  same working copy is on screen — if a swap happened while the app was
  stopped elsewhere in the cycle, the reset already occurred at swap time.

## Display states (loading placeholder, error text, image)

The stage shows exactly one of three states; the fetch thread and
`update_view()` coordinate through plain flags (no locks needed — state
transitions are single attribute assignments):

- `LOADING` — an "image loading..." `Text` actor (fixed name, created once
  alongside the other actors), centered on the panel. Shown whenever there
  is no working copy yet (cold start, expired cache) so the panel is never
  simply blank while a download is in progress.
- `ERROR` — an "image error" `Text` actor, white with a **red stroke**,
  shown when loading failed and no image is available. The app must never
  crash or exit on fetch failure: the fetch thread catches and logs every
  exception, and the error state simply persists.
- `IMAGE` — the panning working copy with the title overlay (next
  section).

Transitions:

- No image + load succeeds → `IMAGE`; pan resets to start position/angle
  (new image) and the title overlay plays.
- Image on screen + refetch fails → stay in `IMAGE`, keep panning the old
  picture, log the error.
- No image + load fails → `ERROR`; retried per the fetch policy (≤3
  attempts this run); after the cap, remain in `ERROR` until the app is
  next run.

Placeholders are plain actors toggled via the stage actor list
(clear-and-re-add with fixed names, Rule 6) — no per-frame work, no extra
animations.

## Title overlay (Satori pattern, resume-showing, Weather-style scroll)

- A `Text` actor created once in `prepare()` (like Satori's
  `_palette_label`, `examples/satori.py:628`), rendered with a black stroke
  for readability over photos, using an existing font from `examples/fonts`.
- `_show_title_overlay(title)` copied from Satori's
  `_show_palette_overlay` shape (`examples/satori.py:763`):
  `stage.clear_animations_for(label)` → one-shot `Sequence` of `Show` →
  `Parallel(HueFade)` fade-in (text + stroke alpha) → hold phase →
  fade-out → `Hide`. Every animation gets a fixed `Potd-overlay-*` name
  (Rule 3 — Satori's original logger leak was exactly here).
- Hold phase behavior depends on title width:
  - Narrower than the panel: center and hold.
  - Wider than the panel: pan left and right like the Weather app's
    condition titles (`examples/weather_app.py:429-462` ping-pong pattern —
    `Still(pause)` → `StraightMove` left → `Still(pause)` →
    `StraightMove` right, scroll duration `6.0 * scroll_distance /
    stage_width` seconds, 5s pauses). In the weather app this loop repeats
    forever; here the ping-pong repeats only for the duration of the
    overlay's hold, then the fade-out plays and the title disappears.
- Triggered on every resume — fired from `prepare()`/first frame of each
  new run — not only when a new image arrives (picture-of-the-day sources
  change at most daily, far slower than Satori's palette timeline). Also
  fired when a new day's image swaps in mid-run. If the first fetch hasn't
  completed when the app starts, the overlay shows as soon as the image
  lands.

## Tests & verification

- Bounce math: each edge inverts only its axis; clamp bounds hold; jitter
  keeps speed magnitude constant and angle within [20°, 70°]; determinism
  under fixed seed.
- Coverage test (the harmonic-ratio concern): simulate the pan state
  machine (no rendering) for the pathological cases — square travel range,
  2:1, 7:4 against a 64×32 panel — over the equivalent of a few hours of
  virtual time, and assert ≥ 95% of image pixels fall inside at least one
  visited crop window.
- Gating: mocked source + faked dates — no fetch while
  `cached_date == today`; exactly one fetch per day rollover; video
  `media_type` doesn't fetch.
- Cache: round-trip through tmp dir; second start loads from disk with zero
  network calls; startup cleanup removes stale files; atomic rename leaves
  no corrupt image on a simulated mid-download crash.
- Overlay: shown on every `prepare()` after `stop()`; ping-pong scroll
  engages for over-wide titles; fixed-name logger soak per
  `app-memory-and-rerunnability.md` (500 cycles, logger-count assertion);
  `tracemalloc` steady-state allocation check on repeated `update_view()`.
- Display states: cold start shows "image loading..."; success transitions
  to the image; a raising source with no image shows "image error" with red
  stroke and the app keeps running (no crash); a failure with an image on
  screen keeps panning the old image.
- Retry: a failing source is attempted exactly `MAX_FETCH_ATTEMPTS` times
  per run (60 s apart, virtual clock); the attempt counter resets on the
  next `prepare()`.
- Resume: stop()/run() preserves `(x, y, vx, vy)` exactly; re-instantiating
  the app against the same cache restores sidecar pan state, clamped into
  bounds; a new day's image resets to `start_position` + `start_angle`.
- Parameters: factory maps TOML params correctly (two jitter ints →
  tuple); validation rejects `jitter_min_deg > jitter_max_deg`,
  `min_bounce_angle` outside (0, 45), and unknown `start_position` names.
- Run `uv run pytest`, ruff, and mypy.

## Decisions log

- Source abstraction: yes, but minimal — a two-method protocol with the
  normalized `PictureOfTheDay` record (which doubles as the cache sidecar
  shape) and per-source fetch policy. No registries, TOML source selector,
  or plugin loading yet. Chosen because the varying parts (metadata fetch,
  date semantics, media quirks, auth/UA policy) are small and well-defined,
  while the pan/cache/memory machinery is the bulk of the app and is fully
  source-independent.
- Naming: generic `PotdApp` (`examples/potd_app.py`, protocol in
  `examples/potd.py`) over `ApodApp`, per user decision — the design is
  honest about being source-agnostic even if no second source arrives.
- Working-copy cap is a configurable app input (`max_dimension`, default
  512px) rather than a constant.
- Cache location: system temp dir
  (`tempfile.gettempdir()/lmae_potd/<source.name>/`), accepted tradeoff of
  one extra refetch after reboot, with app-managed startup cleanup so
  uptime cannot accumulate files.
- Title overlay: Satori-style fade in/out sequence, but shown on every
  resume rather than only on image change; over-wide titles use the Weather
  app's left/right ping-pong scroll during the hold phase instead of
  Satori's one-way scroll.
- Angle jitter added to every bounce to defeat harmonic-ratio closed
  orbits; direction bounded to [20°, 70°] from horizontal.
- Parameter surface finalized (all with defaults): `pan_speed` 6 px/s,
  `max_dimension` 512 px, jitter range (10°, 15°), `min_bounce_angle` 20°
  (band [20°, 70°]), `start_position` center-of-image — chosen default,
  one of nine named positions — and `start_angle` 30°; `api_key` defaults
  to `DEMO_KEY`. TOML expresses the jitter tuple as two integer params.
- Resume contract: exact position + direction across stop/run within a
  process; sidecar-persisted across process restarts (clamped on
  restore); reset to start position/angle only when a new image loads.
- Never-blank, never-crash panel: "image loading..." placeholder when no
  image exists yet; "image error" (white text, red stroke) on load
  failure; fetch failures are caught and logged, never fatal; ≤3 failed
  attempts per run, then recovery waits for the next app run (cycle.py
  re-run or restart).
