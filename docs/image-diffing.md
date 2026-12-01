# Image diffing

> **Note:** The "Files involved" and "High-level flow" sections below describe the legacy Rails implementation for historical reference. The current Django implementation lives in `backend/core/services/screenshot_comparison.py`.

Two ImageMagick binaries are involved (`identify`, `convert`, `compare`). In the legacy Rails implementation these were invoked via `Open3` shell-out; the Django rebuild uses `subprocess.run`.

## Files involved

| File                                       | Role                                                              |
| ------------------------------------------ | ----------------------------------------------------------------- |
| `app/models/screenshot_comparison.rb`      | Orchestrator. Called from `TestsController#create`.               |
| `app/models/canvas.rb`                     | Computes the comparison canvas size from two `ImageGeometry`s.    |
| `lib/image_geometry.rb`                    | Wraps `identify -verbose <file>`; parses `Geometry: WxH+X+Y`.     |
| `lib/image_processor.rb`                   | Wraps `convert <src> -crop <area> <dest>` for pre-comparison crop. |
| `app/models/thumbnail.rb`                  | Wraps Dragonfly's `.thumb('300x').encode('jpg', '-quality 90')`.  |

## High-level flow (per test)

1. **Crop** (optional, in `TestsController`).
   ```
   convert <uploaded_file> -crop <crop_area> <uploaded_file>     # in-place
   ```
   `crop_area` is an ImageMagick crop spec: `WxH+X+Y` where `+X+Y` is the top-left corner. Example: `640x480+50+100`. **The original file is overwritten** before `Test.create!` runs.

2. **Persist test record** (`Test.create!(test_params)`), which assigns the (cropped) image to `screenshot` via Dragonfly.

3. **Determine the baseline** (`ScreenshotComparison#determine_baseline_image`):
   - Compute the test's `key`.
   - `Baseline.find_by_key(test.key)` →
     - If a Baseline row exists, set `test.screenshot_baseline = baseline.screenshot`. If Dragonfly raises `Dragonfly::Job::Fetch::NotFound` (orphaned UID), fall back to the new screenshot.
     - If no Baseline row exists, set `test.screenshot_baseline = screenshot` (compare against itself → guaranteed pass → first-ever submission becomes the baseline).
   - `test.save!`.

4. **Pad both images** to a shared canvas (`ScreenshotComparison#compare_images` → `Canvas.new`).
   ```
   width  = max(baseline.width, screenshot.width)
   height = max(baseline.height, screenshot.height)
   ```
   Both images are resized via `convert -extent <W>x<H> -background white` so the smaller image gets white padding on the right and bottom. (No anchor, so ImageMagick aligns top-left.)

5. **Compare** with ImageMagick:
   ```
   compare \
     -alpha Off \
     -dissimilarity-threshold 1 \
     -fuzz <fuzz_level> \
     -metric AE \
     -highlight-color '#<highlight_colour>' \
     <padded_baseline> <padded_test> <diff_output>
   ```
   - `-fuzz <pct>` — colour distance tolerance. A pixel within fuzz% of its baseline counterpart counts as identical.
   - `-metric AE` (Absolute Error) — `compare` prints the **count of differing pixels** to stderr.
   - `-dissimilarity-threshold 1` — accept any level of overall dissimilarity (don't error out on "too different").
   - `-alpha Off` — drop alpha channel before compare.
   - `-highlight-color '#XXXXXX'` — colour for differing pixels in the diff image.
   - `<diff_output>` — written to disk; this is the file the UI shows as "Diff".

   The three commands (resize baseline, resize test, compare) are run in serial as a single `popen3` invocation joined by `&&`. The stderr from the last command (the pixel count) is captured and parsed.

6. **Compute pass/fail**:
   ```
   diff_pixels = compare_result.to_f                # parsed from stderr
   img_size    = ImageSize.path(diff_image).size.inject(:*)   # W*H of the diff image
   diff_pct    = (diff_pixels / img_size) * 100
   test.diff   = diff_pct.round(2)
   test.pass   = diff_pct < 0.1
   ```
   The `0.1%` threshold is **hardcoded** (`# TODO: pull out 0.1 (diff threshold to config variable)`). 0.1% of pixels can differ before a test fails.

7. **Persist screenshots** via Dragonfly (`screenshot`, `screenshot_baseline`, `screenshot_diff` accessors). `test.save` triggers the `after_save :update_baseline` hook, which (if `pass` is true) upserts the Baseline.

8. **Generate thumbnails** (`test.create_thumbnails`) — touches `.url` on each thumbnail wrapper to render and cache the 300px JPG.

9. **Clean up** — the three temp PNGs in `tmp/` are deleted.

## Default values

| Parameter         | Default     | Where set                                |
| ----------------- | ----------- | ---------------------------------------- |
| `fuzz_level`      | `30%`       | `Test#default_values` (`after_initialize`) |
| `highlight_colour`| `ff0000`    | `Test#default_values`                     |
| Pass threshold    | `< 0.1`     | Hardcoded in `ScreenshotComparison#determine_pass` |
| Canvas background | `white`     | Hardcoded in `convert -background white -extent ...` |
| Thumbnail width   | `300px`     | Hardcoded in `Thumbnail#create_thumbnail` |
| Thumbnail format  | `jpg q=90`  | Hardcoded in `Thumbnail#create_thumbnail` |

## Failure modes

### Today (legacy bugs)

- ImageMagick not installed → `convert` / `compare` exits non-zero, but the Ruby code does **not check exit codes**. `popen3` reads stderr and discards it on the resize commands. Failures surface only as bad diff numbers or missing files, then `determine_pass` hits a `rescue` block that swallows the exception (`# should probably raise an error here`).
- Crop spec invalid → `ImageProcessor.crop` returns `false`; the controller doesn't react and the test proceeds with whatever state the file is in.
- Baseline screenshot missing in storage (orphan UID) → caught and falls back to self-baseline.
- Identify-verbose output not parseable → `ImageGeometry` returns an instance with `nil` width/height, propagating to `Canvas` which crashes.
- Concurrent posts for the same test key → two requests can both find "no baseline", both set themselves as baseline, last write wins.
- Shell-injection: `fuzz_level`, `highlight_colour`, `crop_area` are interpolated unvalidated into the shell command.

### Rebuild fix

For each of the failure modes above ([decisions.md](decisions.md), "Bugs / risks fixed by the rebuild"):

- Check `subprocess.run().returncode`; treat `compare`'s exit code 1 (images differ) as success but anything ≥ 2 as a hard failure → log structured stderr and return 500.
- Validate `fuzz_level` against `^\d+(\.\d+)?%$`, `highlight_colour` against `^[0-9a-fA-F]{6}$`, and `crop_area` against `^\d+x\d+\+\d+\+\d+$` at the API boundary; reject with 400 before the value reaches a shell.
- Shell-quote every user-derived path with `shlex.quote`, even after validation.
- Wrap the baseline upsert in `transaction.atomic()` + `select_for_update()` (see [data-model.md](data-model.md)) so concurrent posts serialise.
- Treat orphan-UID fallback as a real warning: log it; don't silently treat it as the happy path.

## "Set as baseline" path

When a human clicks the button on a failing test in the UI:

1. Form posts `PATCH /tests/<id>` with `test[baseline]=true`.
2. `TestsController#update` sets `pass = true` and saves.
3. `Test#after_save :update_baseline` upserts the Baseline row, replacing the previous baseline screenshot for that key.
4. Subsequent runs compare against this new baseline.

There is **no audit log** of who/when accepted a baseline. (Auth doesn't exist either, so it would be unattributed anyway.)

## Cropping

Done **before** the test record is created and before any comparison. The crop is destructive on the upload (in-place overwrite). The `Test.crop_area` field is persisted for reference but is not re-applied later.

A common use case: take a full-page screenshot, then submit it with `crop_area` so Spectre only diffs a specific component (e.g. just the header). All baselines are stored in cropped form — there is no "store full, compare cropped" mode.

## Python rebuild — full implementation

Keep the algorithm identical. The diff pipeline lives in three small modules in `core/services/`:

- `image_geometry.py` — wraps `identify` to read width/height.
- `canvas.py` — computes the shared canvas size for two geometries.
- `screenshot_comparison.py` — orchestrates crop → baseline lookup → pad → compare → persist.

### Settings used by this pipeline

- `IMAGEMAGICK_TIMEOUT_SECONDS` (default `60`) — passed as `timeout=` to every `subprocess.run()` call in `_crop_in_place` and `_compare`; a `subprocess.TimeoutExpired` is converted to an `ImageDiffError`. Set via `backend/inspectre/settings.py:144`.
- `PROCESS_TEST_MAX_ATTEMPTS` (default `3`) — the cap `process_test` (`backend/core/tasks.py`) checks `test.process_attempts` against before running the pipeline; exceeding it marks the test `STATUS_FAILED` without reprocessing. Set via `backend/inspectre/settings.py:129`.

**Note:** `DEFAULT_FUZZ_LEVEL` and `DEFAULT_HIGHLIGHT_COLOUR` also exist as settings (`backend/inspectre/settings.py:125-126`, defaulting to `"30%"` / `"ff0000"`) but nothing in the codebase currently reads them — they are dead configuration. The actual defaults used at runtime come from two separate, unrelated places: the `Test.fuzz_level`/`Test.highlight_colour` model field defaults (`backend/core/models.py:118-119`) and the fallback literals inside `validate_test_params` (`backend/core/services/validation.py:38-39`). Don't assume changing the settings has any effect.

### `core/services/image_geometry.py`

```python
import re
import shlex
import subprocess
from dataclasses import dataclass


_GEOMETRY_RE = re.compile(r'(\d+)x(\d+)')


@dataclass(frozen=True)
class ImageGeometry:
    width: int
    height: int

    @classmethod
    def from_file(cls, path: str) -> "ImageGeometry":
        result = subprocess.run(
            f"identify -format '%wx%h' {shlex.quote(path)}",
            shell=True, capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            raise ImageDiffError(f"identify failed for {path}: {result.stderr.strip()}")
        match = _GEOMETRY_RE.search(result.stdout)
        if not match:
            raise ImageDiffError(f"could not parse identify output: {result.stdout!r}")
        return cls(width=int(match.group(1)), height=int(match.group(2)))


class ImageDiffError(Exception):
    """Raised when ImageMagick fails or produces unparseable output."""
```

### `core/services/canvas.py`

```python
from dataclasses import dataclass
from .image_geometry import ImageGeometry


@dataclass(frozen=True)
class Canvas:
    width: int
    height: int
    dimensions_differ: bool

    @classmethod
    def from_geometries(cls, baseline: ImageGeometry, screenshot: ImageGeometry) -> "Canvas":
        return cls(
            width=max(baseline.width, screenshot.width),
            height=max(baseline.height, screenshot.height),
            dimensions_differ=(baseline.width != screenshot.width
                               or baseline.height != screenshot.height),
        )
```

### `core/services/validation.py`

```python
import re

from rest_framework.exceptions import ValidationError

# Anchored — `.fullmatch()`, not `.match()` — so payloads like "30%; rm -rf /"
# cannot slip past a prefix check.
_FUZZ_RE = re.compile(r"\d+(\.\d+)?%")
_COLOUR_RE = re.compile(r"[0-9a-fA-F]{6}")
_CROP_RE = re.compile(r"\d+x\d+\+\d+\+\d+")


def validate_test_params(data):
    """Return a sanitized dict; raise DRF ValidationError → 400 on bad input."""
    errors: dict[str, str] = {}

    run_id = data.get("run_id")
    name = data.get("name")
    browser = data.get("browser")
    size = data.get("size")

    if not run_id:
        errors["run_id"] = "is required"
    if not name:
        errors["name"] = "is required"
    if not browser:
        errors["browser"] = "is required"
    if not size:
        errors["size"] = "is required"

    fuzz = data.get("fuzz_level") or "30%"
    colour = data.get("highlight_colour") or "ff0000"
    crop = data.get("crop_area") or ""

    if not isinstance(fuzz, str):
        errors["fuzz_level"] = "must be a string"
    elif not _FUZZ_RE.fullmatch(fuzz):
        errors["fuzz_level"] = r"must match /^\d+(\.\d+)?%$/"
    elif float(fuzz[:-1]) > 100:
        errors["fuzz_level"] = "must be between 0 and 100%"

    if not isinstance(colour, str):
        errors["highlight_colour"] = "must be a string"
    elif not _COLOUR_RE.fullmatch(colour):
        errors["highlight_colour"] = "must be a 6-char hex string, no leading #"

    if not isinstance(crop, str):
        errors["crop_area"] = "must be a string"
    elif crop and not _CROP_RE.fullmatch(crop):
        errors["crop_area"] = r"must match /^\d+x\d+\+\d+\+\d+$/"

    if errors:
        raise ValidationError(errors)

    return {
        "run_id": run_id,
        "name": name,
        "browser": browser,
        "size": size,
        "source_url": data.get("source_url") or "",
        "fuzz_level": fuzz,
        "highlight_colour": colour,
        "crop_area": crop,
    }
```

Fields default `fuzz_level`/`highlight_colour` to hardcoded literals (`30%` / `ff0000`) when absent, and `crop_area` to `""` (not `None`) so the shell-quoting/regex code downstream never has to special-case a missing crop. `run_id`, `name`, `browser`, and `size` are required and rejected with a 400 if missing; `fuzz_level` is additionally capped at 100% after the regex match succeeds; and `fuzz_level`/`highlight_colour`/`crop_area` are all type-checked as strings before being matched against their regexes (a non-string would otherwise raise a `TypeError` instead of a clean 400).

### `core/services/screenshot_comparison.py`

The orchestrator. Reads from the saved `Test`, downloads the previous baseline (if any) from S3, runs the diff, uploads the three result files plus thumbnails, and upserts the `Baseline` row when a comparison actually passes.

```python
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.files import File

from core.models import Baseline

from .baseline_upsert import upsert_baseline_from_test
from .canvas import Canvas
from .flake_detection import is_flaky
from .image_geometry import ImageDiffError, ImageGeometry
from .thumbnails import attach_test_thumbnails, render_thumbnail

logger = logging.getLogger(__name__)


class ScreenshotComparison:
    """Run the diff pipeline and persist everything for one Test.

    Returns is_new_baseline=True from run() when there is nothing to compare
    this submission against (no Baseline row for the key, or its file is
    missing from storage). In that case the test is stored with no comparison
    images and is NOT marked passed — a human must explicitly approve it via
    the existing "Set as baseline" action before it counts as passing or
    becomes the Baseline for future submissions.
    """

    def __init__(self, test, uploaded_file):
        self.test = test
        self.uploaded_file = uploaded_file

    def run(self) -> bool:
        with tempfile.TemporaryDirectory(prefix="inspectre-") as temp_dir_path:
            tmp = Path(temp_dir_path)
            screenshot_in = self._stage_upload(tmp)
            if self.test.crop_area:
                self._crop_in_place(screenshot_in)
            self.test.image_hash = self._hash_pixels(screenshot_in)

            baseline_in = self._stage_baseline(tmp)
            if baseline_in is None:
                self._record_first_upload(screenshot_in, tmp)
                return True

            paths = {
                "screenshot": tmp / "screenshot.png",
                "baseline": tmp / "baseline.png",
                "diff": tmp / "diff.png",
            }
            canvas = Canvas.from_geometries(
                ImageGeometry.from_file(baseline_in),
                ImageGeometry.from_file(screenshot_in),
            )
            diff_pixels = self._compare(canvas, screenshot_in, baseline_in, paths)
            self._record_result(canvas, diff_pixels)
            self.test.is_flaky = is_flaky(self.test)
            self._persist_files(paths)
            attach_test_thumbnails(
                self.test,
                screenshot_path=paths["screenshot"],
                baseline_path=paths["baseline"],
                diff_path=paths["diff"],
                tmp=tmp,
            )

            if self.test.passed:
                upsert_baseline_from_test(self.test)
            return False

    # ---- pipeline steps ----------------------------------------------------

    def _stage_upload(self, tmp: Path) -> Path:
        """Copy Django's UploadedFile chunks into a real path so ImageMagick can read it."""
        dest = tmp / "upload.png"
        with dest.open("wb") as fh:
            for chunk in self.uploaded_file.chunks():
                fh.write(chunk)
        return dest

    def _crop_in_place(self, src: Path) -> None:
        """Apply ImageMagick `-crop` per Test.crop_area, overwriting `src`.

        crop_area is already validated by validate_test_params() at the API
        boundary; this is shell-safe.
        """
        try:
            result = subprocess.run(
                ["convert", str(src), "-crop", self.test.crop_area, "+repage", str(src)],
                capture_output=True,
                text=True,
                check=False,
                timeout=settings.IMAGEMAGICK_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise ImageDiffError("ImageMagick timed out") from exc
        if result.returncode != 0:
            logger.error(
                "crop failed",
                extra={
                    "test_id": self.test.id,
                    "stderr": result.stderr.strip(),
                },
            )
            raise ImageDiffError(f"crop failed: {result.stderr.strip()}")

    @staticmethod
    def _hash_pixels(src: Path) -> str:
        """SHA-256 of the decoded pixel data of the first frame (ImageMagick `%#`;
        `[0]` keeps multi-frame GIF/TIFF uploads to one 64-char signature), so two uploads
        that render identically match even when their PNG metadata differs.
        Feeds flake detection (see flake_detection.py).
        """
        try:
            result = subprocess.run(
                ["identify", "-format", "%#", f"{src}[0]"],
                capture_output=True,
                text=True,
                check=False,
                timeout=settings.IMAGEMAGICK_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise ImageDiffError("ImageMagick timed out") from exc
        if result.returncode != 0:
            raise ImageDiffError(f"pixel hash failed: {result.stderr.strip()}")
        return result.stdout.strip()

    def _stage_baseline(self, tmp: Path) -> Path | None:
        """Download the current Baseline for this test's key, if one exists in storage.

        Returns None when there's no Baseline row yet for this key, or its file
        is missing from storage (orphan) — both cases mean this submission has
        nothing to compare against and is treated as a first-time upload.
        """
        baseline = Baseline.objects.filter(key=self.test.key).first()
        if not baseline or not baseline.screenshot:
            return None

        baseline_in = tmp / "baseline-in.png"
        try:
            with baseline.screenshot.open("rb") as src, baseline_in.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            return baseline_in
        except FileNotFoundError:
            logger.warning(
                "baseline file missing in storage; treating as first upload",
                extra={"test_id": self.test.id, "key": self.test.key},
            )
            return None
        except Exception as exc:
            raise ImageDiffError(f"failed to read baseline from storage: {exc}") from exc

    def _record_first_upload(self, screenshot_in: Path, tmp: Path) -> None:
        """No valid comparison target exists for this key — either a true
        first-ever upload, or an orphaned Baseline whose file is missing from
        storage. Stored with no comparison images and NOT marked passed: a
        human must explicitly approve it (via the existing "Set as baseline"
        action) before it counts as passing or becomes the Baseline for this
        key. See docs/superpowers/specs/2026-08-13-manual-baseline-approval-design.md.

        Renders the thumbnail (the only step that can fail) before writing
        anything to storage, so a render failure never leaves an orphaned
        storage object behind.
        """
        thumb_path = tmp / "thumb-screenshot.jpg"
        render_thumbnail(screenshot_in, thumb_path)

        self.test.diff = 0
        self.test.passed = False
        self.test.original_passed = False
        self.test.is_flaky = False
        uploaded_fields = []
        try:
            with screenshot_in.open("rb") as fh:
                self.test.screenshot.save("original.png", File(fh), save=False)
            uploaded_fields.append(self.test.screenshot)
            with thumb_path.open("rb") as fh:
                self.test.screenshot_thumb.save("thumb-300.jpg", File(fh), save=False)
            uploaded_fields.append(self.test.screenshot_thumb)
            self.test.save(
                update_fields=[
                    "diff",
                    "passed",
                    "original_passed",
                    "is_flaky",
                    "image_hash",
                    "screenshot",
                    "screenshot_thumb",
                ]
            )
        except Exception:
            for field in uploaded_fields:
                try:
                    field.delete(save=False)
                except Exception:
                    logger.warning("failed to clean up orphaned first-upload file: %s", field.name)
            raise

    def _compare(
        self,
        canvas: Canvas,
        screenshot_in: Path,
        baseline_in: Path,
        paths: dict[str, Path],
    ) -> int:
        """Pad both inputs to canvas size, run ImageMagick `compare`,
        return the differing-pixel count parsed from stderr.
        """
        extent = f"{canvas.width}x{canvas.height}"
        pad_cmds = [
            ["convert", str(baseline_in), "-background", "white", "-extent", extent, str(paths["baseline"])],
            ["convert", str(screenshot_in), "-background", "white", "-extent", extent, str(paths["screenshot"])],
        ]
        compare_cmd = [
            "compare",
            "-alpha",
            "Off",
            "-dissimilarity-threshold",
            "1",
            "-fuzz",
            self.test.fuzz_level,
            "-metric",
            "AE",
            "-highlight-color",
            f"#{self.test.highlight_colour}",
            str(paths["baseline"]),
            str(paths["screenshot"]),
            str(paths["diff"]),
        ]
        try:
            for cmd in pad_cmds:
                r = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=settings.IMAGEMAGICK_TIMEOUT_SECONDS,
                )
                if r.returncode != 0:
                    raise ImageDiffError(f"convert pad failed: {r.stderr.strip()}")
            result = subprocess.run(
                compare_cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=settings.IMAGEMAGICK_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise ImageDiffError("ImageMagick timed out") from exc
        # `compare` exits 0 when identical, 1 when images differ — both fine.
        # >= 2 is a real failure (corrupt input, missing tool, etc.).
        if result.returncode not in (0, 1):
            logger.error(
                "ImageMagick compare failed",
                extra={
                    "test_id": self.test.id,
                    "returncode": result.returncode,
                    "stderr": result.stderr.strip(),
                },
            )
            raise ImageDiffError(f"compare failed (rc={result.returncode}): {result.stderr.strip()}")

        try:
            return int(float(result.stderr.strip().split()[0]))
        except (ValueError, IndexError, OverflowError) as exc:
            raise ImageDiffError(f"could not parse compare output: {result.stderr!r}") from exc

    def _record_result(self, canvas: Canvas, diff_pixels: int) -> None:
        total_pixels = canvas.width * canvas.height
        diff_percentage = (diff_pixels / total_pixels) * 100 if total_pixels else 0
        self.test.diff = round(diff_percentage, 2)
        self.test.passed = diff_percentage < settings.IMAGE_DIFF_THRESHOLD
        self.test.original_passed = self.test.passed

    def _persist_files(self, paths: dict[str, Path]) -> None:
        """Attach the three padded result files to the Test's FileFields and save."""
        with paths["screenshot"].open("rb") as fh:
            self.test.screenshot.save("original.png", File(fh), save=False)
        with paths["baseline"].open("rb") as fh:
            self.test.screenshot_baseline.save("baseline.png", File(fh), save=False)
        with paths["diff"].open("rb") as fh:
            self.test.screenshot_diff.save("diff.png", File(fh), save=False)
        self.test.save(
            update_fields=[
                "diff",
                "passed",
                "original_passed",
                "image_hash",
                "is_flaky",
                "screenshot",
                "screenshot_baseline",
                "screenshot_diff",
            ]
        )
```

#### Pixel hash and flake detection

Right after the optional crop (so both the first-upload and compare paths get it), `_hash_pixels` runs `identify -format %#` on the cropped upload and stores the SHA-256 pixel signature in `Test.image_hash`; metadata-only PNG differences don't change it. On the compare path only, once `_record_result` has set `original_passed`, `core/services/flake_detection.py::is_flaky(test)` sets `Test.is_flaky`, persisted by `_persist_files`. The first-upload path always resets `is_flaky` to `False` and persists it, so a retried or stale `Test` row that ends up on the no-baseline path can't keep an old flag. A test is flaky when all hold:

1. `original_passed is False` and `image_hash` is non-empty (first uploads never reach this step).
2. An earlier run (lower `run.sequential_id`, same key and suite, `status=done`) failed (`original_passed=False`, `is_new_baseline=False`) with the same `image_hash`.
3. Some run of that key passed (`original_passed=True`) after the earliest such failure.

A persistent fail→fail with the same image and no pass in between stays a plain Fail. Detection is one-shot at diff time: no backfill of older rows, and the lookback is limited to the runs still retained (`RUN_RETENTION_PER_SUITE`, default 5). `is_flaky` does not affect `passed`, `compute_run_verdict` or the legacy endpoints — flaky tests still fail CI. Detection runs once, when a test is processed; earlier runs still pending/processing at that moment are not considered (only `status=done` rows count), so overlapping runs can cause a missed flag but never a wrong one. Likewise, an ImageMagick upgrade that changes `%#` signatures silently resets matching for retained history (missed flags only). Only the first frame of multi-frame uploads is hashed.

`_record_first_upload` wraps its two S3 saves in a `try`/`except`: if the `Test.save()` call itself raises (e.g. a DB error after the files are already uploaded), the `except` block deletes whichever of the just-uploaded `screenshot`/`screenshot_thumb` files did get written, so a failed save never leaves an orphaned object behind in S3 — then re-raises.

### Wiring it up — the `POST /tests` view and the Celery task

`POST /tests` is asynchronous. The view creates the Test row, stages the upload to S3, enqueues a Celery task, and returns immediately with `status=pending`:

```python
test = Test.objects.create(...)   # row exists so the upload-path callable can use instance.id
staging_key = _stage_upload_to_s3(test.id, screenshot)
process_test.delay(test.id, staging_key, test.processing_claim)
body = LegacyTestSerializer(test).data
body['is_new_baseline'] = None   # not known yet; worker sets it when done
return Response(body)
```

`process_test` (`backend/core/tasks.py`) is not just "download, run the pipeline, save status" — it's built to survive worker crashes, duplicate broker delivery, and racing admin restarts without corrupting a Test row. Its signature is `process_test(self, test_id, staging_key, claimed_processing, lock_wait_attempts=0)`.

- **Postgres advisory lock.** On entry it takes a session-level `pg_try_advisory_lock(namespace, test_id)`. This stops two concurrent invocations for the *same* `test_id` (e.g. a worker-crash redelivery racing a manual admin restart) from racing each other over the shared staging key and Test row.
  The lock is released in the task's `finally`. If that unlock raises or reports no lock held, the task closes the DB connection (swallowing any error from `close()`), because with connection reuse (`CONN_MAX_AGE` / `CELERY_DB_REUSE_MAX`) a leaked session lock would otherwise outlive the task; closing the connection makes Postgres release it. A successful unlock leaves the connection open.
- **Lock-contention requeue.** If the lock is already held, the task doesn't just drop the message — it requeues itself via `apply_async` with `lock_wait_attempts` incremented and a 15-second countdown, so a losing invocation gets another chance. This is capped at 20 attempts (`_MAX_LOCK_WAIT_REQUEUES`); past that it logs an error and gives up.
- **`processing_claim` fencing token.** After acquiring the lock, the task compares `claimed_processing` (the token that was current when this delivery was enqueued) against the Test row's *current* `processing_claim`. A mismatch means a newer claim has since superseded this delivery (e.g. a double-clicked admin restart), so the task exits without touching `status`, `process_attempts`, or the staged file. The same check runs again **after** the diff pipeline finishes (and after `refresh_from_db()`), gating both the terminal-status write and the staged-file deletion — this catches a running invocation getting superseded mid-flight.
- **Terminal-status short-circuit.** If the row has already reached `STATUS_DONE`/`STATUS_FAILED` under this exact claim, the task exits immediately. This guards against the same broker message being redelivered (a known Celery+Redis footgun under `CELERY_TASK_ACKS_LATE=True`) after the original delivery already completed — without it, a duplicate would re-run the pipeline against an already-deleted staged file and could overwrite a good `STATUS_DONE` result with `STATUS_FAILED`.
- **`process_attempts` retry cap.** Each attempt increments `test.process_attempts`, and what is saved depends on the cap (`settings.PROCESS_TEST_MAX_ATTEMPTS`). *Within* the cap, the task persists the count along with `status=STATUS_PROCESSING` and a refreshed `updated_at` (which `requeue_stuck_tests` reads as "when a worker last picked this row up") *before* the risky pipeline work (ImageMagick, S3 I/O) runs — so a worker crash mid-pipeline still leaves the incremented count committed for the next attempt to see. *Over* the cap, the task persists only the incremented count and `STATUS_FAILED` (it never sets `STATUS_PROCESSING` and does not refresh `updated_at`), then deletes the staged file without reprocessing.

The worker calls `ScreenshotComparison(test, uploaded_file).run()` and, once the fencing checks above confirm the claim still holds, updates `test.status` to `"done"` (or `"failed"`) and deletes the staged upload. Clients poll `GET /tests/:id/status` until the status resolves.

### Things this implementation deliberately does not do

- **No PIL / Wand dependency.** All image work goes through ImageMagick CLI. Adds one less Python dep, makes the failure surface identical to the legacy app, and means an ImageMagick upgrade affects everything in one place.
- **No retry on `compare` failure.** A non-zero exit from `compare` (≥ 2) is always a hard fail — corrupt input or an environment problem — never a transient one. Surface it loudly via `logger.exception` and return 500.
- **No cleanup branch.** `tempfile.TemporaryDirectory()` cleans up automatically on success and on exception, so there's no `finally` block.

### Test surface

This module is the highest-leverage place to test in the rebuild ([tests-and-fixtures.md](tests-and-fixtures.md)). Minimum coverage:

- Identical inputs against an existing baseline → `passed=True`, `diff=0`, no diff highlights, `is_new_baseline=False`.
- No existing Baseline for the key → `passed=False`, `diff=0`, no comparison images, `is_new_baseline=True` — stays unbaselined until a human approves it via "Set as baseline".
- Same dimensions, different content → `passed=False`, diff image has highlight pixels.
- Different dimensions → padded canvas works, `passed=False`.
- `crop_area` valid → cropped image is what gets compared (assert by re-running `identify` on the staged file).
- Shell-injection probe in `fuzz_level` (e.g. `"30%; touch /tmp/pwn"`) → 400 from the view, file does not exist after the call.
- Flake detection: pixel hash set on both paths; `is_flaky` only when a prior same-hash failure is followed by a pass (`test_flake_detection.py`, plus slow end-to-end cases in `test_screenshot_comparison.py`); persistent fail→fail and first uploads are not flaky.
- Orphan baseline UID → logs a warning, treats it as a first upload (no comparison images, not passed), `is_new_baseline=True`.
- Concurrent `run()` calls for the same key with no existing Baseline → both are recorded as unbaselined first uploads (`passed=False`), since neither branch upserts a Baseline; no Baseline row is created until a human approves one of them via "Set as baseline".
