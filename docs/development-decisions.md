# Development decisions

Read the relevant section before changing a feature. These are current constraints;
release history belongs in [the archived plan](archive/plan-through-v0.41.5.md).
Shared architecture, checks, and privacy rules live in [CLAUDE.md](../CLAUDE.md).

## Image analyzer and file I/O

- `imaging.py` owns format-independent math; `fits_io`, `xisf_io`,
  `pxiproject_io`, `standard_io`, and `archive_io` own input formats. Keep the
  XISF reader clean-room; do not copy the GPL reference library.
- AutoSTF uses **avgDev, not MAD**: shadow clip `median − 1.25 × avgDev`, target
  median 0.25, self-inverse MTF for midtones. Stretch runs server-side:
  `stretch=auto` computes stats/linearity/STF together; slider edits use `stf`.
  Automatic colour STF uses separate channel parameters. Show Unlinked for
  that render and None for linear passthrough. Midtone is a balance in the
  rescaled range and can be below Shadow. Moving one slider changes only it.
- The analyzer starts star detection (`/api/images/quality`) only after the
  displayed image has loaded. On a 95 MP master, detection takes about 6 s.
  Started alongside the full-size render, it slowed the picture from about
  1.3 s to about 7 s (v0.50.0). The Image Info panel's last row, File size,
  comes from `/api/images/metadata` (`file_size_bytes`). The size is taken
  before the header read, because FITS header reads close a passed buffer.
- GPU stretch/statistics are safe only on their serialized path. Thumbnail
  renderers use numpy, decimate before stretching, and never call the GPU-backed
  stretch helpers from `asyncio.to_thread`. Concurrent mlx calls can segfault.
  The Image Analyzer's own requests run on several threads too: `compute.GPU_LOCK`
  is held for each whole GPU computation, and `native_array` converts FITS byte
  order, which mlx refuses.
- Use per-key locks for image/stat caches. Statistics reuse the key captured
  before loading pixels so a concurrent header save cannot relabel old data.
  Archive identity includes archive
  path, mtime, and entry; histogram sampling is about 2M pixels; PNG compression
  level 1 favors local rendering speed.
- Only ordinary FITS files support header editing. Protect `SIMPLE`, `BITPIX`,
  `NAXIS*`, `EXTEND`, `BZERO`, `BSCALE`, `COMMENT`, `HISTORY`, `END` and the
  keywords that say how to read table data (`TFORMn`, `PCOUNT` and similar).
  Normalize the keyword before checking it: Astropy reads `HIERARCH TFORM1`
  as `TFORM1`.
- **Save a FITS header atomically.** Astropy flushes on close even when an edit
  fails. Resolve the target behind a symlink and edit a copy in a hidden
  temporary directory beside it. This keeps Astropy's resize files out of
  scans and the file browser and lets cleanup remove them together. Flush and
  reopen the copy, check the edited cards and compare every HDU's raw data
  blocks, including compressed tiles. Edit the underlying binary table header
  for a compressed image to avoid recompressing quantized pixels. Preserve the
  file mode and replace the target only if its identity, size and modification
  time still match. Refuse a write-protected file first, because replacing one
  needs only folder access. On Windows, retry a refused replacement for about
  two seconds, checking the target again each time: virus scanners and
  indexers can hold a new file open briefly. Windows also refuses to replace
  a file that is still memory-mapped, so read pixels with `memmap=False`
  unless the mapping is released before returning; Astropy maps by default.
- **A FITS card holds 80 characters.** A long comment is cut and the last
  digits of a decimal are rounded; accept only those two losses and refuse any
  other. Restore a missing final padding on the copy (spaces for a text table,
  zero bytes otherwise), but leave stray bytes after the last block alone.
- **Description-only edits preserve the FITS value and type.** Omit the value
  or send the unchanged display text. For Boolean updates accept `True`, `T`,
  `1`, `Yes`, `False`, `F`, `0` and `No` without regard to case. Reject other
  spellings so a typo cannot silently set the value to false.
- **Unsaved header edits belong to one file and HDU** (v0.54.1).
  `FitsHeaderTable` is keyed by `path:hdu`, so switching to another file or
  HDU, even one whose header is cached, starts clean and discards pending
  edits. Before, file A's pending edits showed on file B, and Save wrote
  them into B.
- Saving a FITS header refreshes extension colour information and the edited
  HDU’s image, statistics, pixel readings, header WCS and annotations.
  Clear and invalidate the edited HDU's aberration results and sample grid
  so old measurements disappear even if the refresh fails.
  An independent plate solve retains its own solution. The next catalog scan
  sees the changed file hash and applies the replacement rules below.
- The header map's canonical values can arrive as text. The sensor
  temperature `"-5.30000019073486"` is parsed and shown to one decimal, as
  `−5.3 °C`; parse numbers before formatting.
- Virtual paths use `archive.zip::entry` or `project.pxiproject::index`. An
  integer suffix identifies a project image; merely finding `::` does not.
  Python `path_resolver` and TypeScript `parsePath` must agree.
- I/O accepts `Path | BinaryIO`. zip/tar entries extract in memory; 7z uses a
  cleaned-up temporary directory. Header reads can close a passed buffer:
  read bytes once and give each consumer a fresh `BytesIO`, not a re-seek.
- The XISF reader follows the published *XISF Version 1.0 Specification*,
  revision 2 (1.02, October 2026). It covers the §7.2 baseline decoder plus the
  stored solution's first layer. Data blocks are read through
  `xisf_blocks.read_block` (`verify_block` checks one without decompressing):
  - locate it (inline base64/hex, embedded `Data`, or attachment);
  - verify its checksum over the stored bytes;
  - decompress its subblocks from the `subblocks` attribute. `c == u` pieces
    are stored as-is; output is bounded, and input must be fully consumed;
  - unshuffle the whole block, leaving a trailing partial item as is.
  There are no in-data subblock size headers.
  - **Errors:** `XISFError` is a `ValueError`, so routers return its plain
    message as a 422. A checksum failure in an image's pixel block
    (`XISFChecksumError`) means damaged: that image is refused everywhere. A
    damaged or unsupported property block makes only that property
    unavailable; the header and the solution still read.
    `XISFUnavailableError` means an unsupported feature, and the rest of the
    file stays readable.
  - **Header reads** (`read_header`, ingest, the Header tab) never read attached
    blocks; they show summaries. Canonical metadata comes only from decoded
    values.
  - **String properties** are element text, never base64-decoded unless their
    `location` says so.
- XISF stored solutions are looked up in this order:
  1. `AstrometricSolution:*`, written by PixInsight 1.9.5 and later;
  2. the legacy `PCL:AstrometricSolution:*`;
  3. the FITS keyword WCS.

  Only layer 1 is used: **CD = matrix as-is, CRVAL = reference sky coordinates,
  CRPIX = reference image coordinates + 0.5.** XISF pixel (i, j) covers
  [i, i+1) × [j, j+1), while FITS pixel centres are whole numbers from 1. There
  is no transpose or y-flip.
  - **Evidence for +0.5** (v0.50.0, 36 files: 4 with the new names, 32 legacy):
    against native solves, the median offset was 0.00 px; with +1 it was
    −0.5 px.
  - **Rules for the new namespace:** `Version` major 1; gnomonic only; default
    native coordinates only; finite values and a non-singular matrix.
  - **An unusable new-style solution** returns a reason and never falls back to
    the legacy names or FITS keywords.
  - **FITS keyword WCS:** convert CDELT/CROTA to CD, then flip to displayed
    top-down rows (`CRPIX2 = H + 1 - CRPIX2`; negate the second CD column).
  - The XISF `geometry` dimensions are authoritative over stale FITS `NAXIS`
    cards. Nonlinear spline distortion is not modeled for annotations.
- `astropy.wcs.WCS.world_to_pixel` returns 0-based coordinates that match numpy
  indexing and the displayed image (row 0 at the top). Use them directly for
  annotations; a y-flip misaligns every overlay.
- `.pxiproject` referenced images load from the path the project stores. A
  missing file raises "Referenced file not found", usually because a drive is
  not mounted. Do not add a fallback to paths relative to the project: projects
  legitimately reference subs, masters, and outputs on different drives, and a
  same-named file elsewhere could load silently. Improve the message instead.
- Every reader of a referenced path goes through
  `pxiproject_io.referenced_image_path` (v0.51.0). The readers are pixel
  loading, the preview's file identity, the image-info file size, and the
  check when adding a project image. It refuses, with a `PxiProjectError`:
  - a Windows path on a Mac or Linux (a drive letter, a leading `\\`, or a
    forward-slash UNC path, which POSIX would also treat as absolute and
    resolve to an unrelated local file);
  - any other relative path, which would resolve against the server's
    working directory.

  `PxiProjectError` is a `ValueError`, so the image API's existing
  `ValueError` → 422 handlers carry its message, as they do for
  `XISFError`.
- Annotation counts must match drawn objects: keep any object whose extent
  intersects the frame, clip the overlay, and clamp labels into the image.
- **An object's ellipse** comes from the solution's local geometry at the
  object (`services/image_annotations.py`): map 1′ east and north offsets to
  pixels, then take the SVD of that Jacobian times the object's axes. That
  gives the semi-axes and angle in displayed (y-down) pixels, so rotation,
  mirroring and unequal scales come out right. Before v0.49.0 the position
  angle minus the picture's rotation was used, as if every ellipse started
  north–south, and most rings were drawn at the wrong tilt.
- `pixel_loader` is the shared path-to-normalized-array entry point for new
  code. `api/images.py:_load_image_data` and `api/aberration.py:_load_mono_data`
  still dispatch pre-resolved sources separately; a new format affects all three.
- Aberration detection uses `sep` and `sep.flux_radius` for HFR. Cache by
  `(file_path, hdu, settings_json)` and require matching size and nanosecond
  mtime of the file, archive or project image source. For PixInsight, the
  preview, viewer and saved analysis also use the image index and resolved
  paths, sizes and nanosecond mtimes of both project.xosm and the backing file.
  Rows without the required identity remain usable offline until the source
  can be read. Debounce edits 500 ms.
- **One file browser** (`components/fits/FileBrowser.tsx`) serves every file
  and folder chooser, workspace locations included (`plainFolders`,
  `allowNewFolder`, `startPath`; v0.54.0). Workspace screens once had their
  own copy without the volumes list; Fred had to climb from home to
  `/Volumes` to pick a drive. Paths arrive in the system's own form; split
  and join them with `lib/paths.ts`, which handles `C:\` and
  `\\server\share` paths.
- File browser: a single click opens a folder or selects a file; a double click
  opens the file. Stretch sliders change local state and render only on
  **Apply**; the Auto/None and Linked/Unlinked toggles and Reset apply at once.
  Show the Extension selector (not "HDU") only when a file has more than one
  image extension. When there is exactly one image, open its HDU even if the
  primary HDU is empty. The analyzer sidebar never scrolls horizontally: inner
  containers use `minWidth: 0` and `overflowX: hidden`.

## Colour subs and camera raw files

v0.55.0. The spec is
`docs/superpowers/specs/2026-11-17-v0.55.0-colour-subs-and-camera-raw-design.md`.

- **One loader, four forms.**
  - `services/pixel_loader.load_image` returns a `LoadedImage` (mono,
    colour or mosaic) with the **recorded** samples, their `units`
    (`adu`/`float`), and a mosaic's `PatternInfo`.
  - Callers decode once and ask for a form:
    - `display_of`: interpolated colour, for display only;
    - `samples_of`: each colour's real sites, for statistics;
    - `grey_of`: merged blocks, for star measurements;
    - `superpixels_of`: for thumbnails.
  - Never measure interpolated pixels. Never recover recorded values by
    multiplying normalised data: the normalisation also shifts signed
    integers, rescales floats and applies XISF bounds.
  - **Measurement uses the unclipped map.** `LoadedImage.normalise()` is
    affine with no clipping, so `denormalise()` inverts it exactly.
    `display_normalise()` clips to [0, 1] for display: the display form,
    thumbnails, the stretch and the histogram.
    - Measuring clipped data turned a calibrated float sub's negative sky
      level into 0 (Codex's review, 2026-11-17).
    - Mono 16-bit data never clips, so its results are unchanged.
- **The pixel inspector** shows the file's recorded value first ("3,244 ADU,
  under a green filter", from `GET /api/images/pixel`), then the position,
  then "On screen": the displayed R, G, B, K, hex and named colour that
  v0.54.1 showed. v0.55.0 first dropped those rows; Fred noticed and they
  were restored (2026-11-18). While the next value loads, the last one
  stays (`placeholderData`, via `pixelPlaceholderData`). If it belongs to
  a different pixel, show its coordinates beside the reading. The "Move over
  the image" prompt shows only when no pixel is hovered, and a value never
  carries over to another file.
- **Where the pattern comes from** (`services/cfa.py`): raw files from
  LibRaw (`raw_colors_visible`); FITS `BAYERPAT`, else `COLORTYP`; XISF
  `ColorFilterArray`. Nothing is guessed from the equipment data: a
  sensor's `bayer_pattern` has no defined row order. The analyzer offers a
  view-only "Colour pattern" choice instead, which is never stored and never
  measured. Only mono extensions accept a view override. Refreshing the
  extension after a header save clears the choice when a pattern is recorded.
- **The FITS rule**, in stored-row (numpy) order:
  - `TOP-DOWN`, or no `ROWORDER` (recorded as an assumption): `BAYERPAT`
    applies directly, shifted by `XBAYROFF`/`YBAYROFF`;
  - `BOTTOM-UP`: flipped, allowing for odd heights, exactly as Siril's
    `adjust_Bayer_pattern_orientation` does. Siril's default for a missing
    `ROWORDER` is `ROW_ORDER_HEADER_TOPDOWN`;
  - SharpCap's historical offsets are ignored (its author: they were
    relative to RGGB beside an already-correct `BAYERPAT`);
  - **evidence (2026-11-17):** on star-free NGC 7822 nebula through a
    Seestar duo-band filter, the red site is the brightest, as the rule
    predicts. Producer header fixtures are in
    `tests/test_cfa_producers.py`. All 18 CC0 raw samples convert with
    correct colours against their cameras' embedded previews. Sky
    background and the brightest 1 % (stars) mislead about red versus
    blue; only star-free nebula signal is evidence.
- **Merged grey is the mean of each block's per-colour means** (2×2 Bayer,
  3×3 X-Trans). X-Trans blocks vary by phase (3R/5G/1B, 1R/5G/3B), so a
  plain mean would stripe a uniform red scene.
- **Measurements:**
  - star sizes and positions are in sensor pixels; detection thresholds
    are converted to working units before detection;
  - the native solver and ASTAP's temporary images return a
    full-resolution WCS;
  - levels (median, background, the SNR's levels) come from all recorded
    samples; stars come from merged grey.
- **Colour rendering stretches each channel separately.** Raw data keeps
  its per-channel black-level pedestal (Sony 512, for example); a linked
  stretch tints dark areas magenta. The pedestal is never subtracted from
  statistics: they report what the file recorded.
- **Raw libraries.**
  - `rawpy` (LibRaw, LGPL option; the official wheels exclude the GPL
    demosaic packs, and a test asserts both flags are `False`).
  - `exiv2` (python-exiv2) for metadata. `pyexiv2` was rejected: its Mac
    wheel loads a Homebrew library from a fixed path.
  - **The Linux installed app omits both libraries** (Fred, 2026-11-22),
    because Exiv2's Linux wheel bundles OpenSSL 1.1.1k under a licence that
    conflicts with the GPL. Linux source runs keep raw files.
  - Only `raw_io` and `raw_support` touch them; `raw_support.problem()`
    gives the plain reason "Raw files can't be read on this computer".
  - Orientation is listed, never applied. Raw metadata is read-only.
  - **The metadata view hides undecoded binary values** (Fred, 2026-11-18):
    when Exiv2 can't interpret a value (its `print` equals `toString`),
    byte data over 16 bytes and number lists over 64 values are left out
    (`raw_io._cards`), such as the MakerNote block and Canon's `ColorData`.
    Interpreted values stay whatever their storage, as do the decoded
    maker-note tags (`Exif.Canon.*` and so on).
  - Scans read only the metadata and layout (`raw_io.read_raw_layout`:
    levels, visible area, and LibRaw's small `raw_pattern` shifted by the
    visible margins). Pixels are decoded only for display, thumbnails and
    analysis. A real-sample test checks the layout against the full
    decode on all 18 files (`NIGHTCRATE_RAW_SAMPLES`).
- **Capture time** (`api/ingest.py:_coerce_date_obs`), in order:
  1. the header's `DATE-OBS` or `DATE-UTC`; XISF's `Observation:Time:Start`
     maps to `DATE-OBS` (`header`);
  2. EXIF `OffsetTimeOriginal` (`exif_offset`);
  3. Canon `TimeInfo` or Nikon `WorldTime` (`maker_note`);
  4. otherwise the project location's zone (`estimated_project_zone`), or
     the computer's zone with daylight-saving rules for the capture date
     (`estimated_computer_zone`);
  5. otherwise the file's time (`file_time`).

  Estimated sources show a pill in the frames table. Migration 0076
  relabels frames cataloged before v0.55.0 that had no header date as
  `file_time`.
- **Frame type from names** (`ingest_classify.classify_frame`):
  1. `IMAGETYP`;
  2. on-sky evidence;
  3. the file name's leading token;
  4. folder names, nearest first.

  Only folders below the bound folder count, plus the bound folder
  itself. In an archive, an archive's own name counts only when its root
  is the bound folder.
  A folder counts only if every word left after removing numbers, units,
  dates and separators is a keyword: "Darks 300s -10C" counts, "Dark Sky
  Site" doesn't. `frame_type_basis` records which rule decided, separately
  from correction ownership (`frame_type_source`).
- **Filter corrections** survive rescans (`filter_name_source`). A raw light
  or flat with no filter from the file takes the rig's single fixed filter,
  re-derived each pass. Filters stay text, not links to equipment records
  (removed in v0.41.1).
- **ISO** is its own field. Raw frames group into sessions by ISO, and raw
  darks match by ISO and exposure, without the ±1 °C cooled set-point
  rule. Hand-entered sessions can record ISO too. Raw exposures come from
  EXIF `ExposureTime` (an exact fraction); LibRaw's float is rounded to 6
  significant digits only when EXIF has none, because darks match by exact
  exposure.
- **Old quality results** (migration 0075): kept only where the old and
  new calculations agree, tagged `adu`: two-dimensional FITS without a
  colour pattern, stored as unsigned 16-bit (`BITPIX = 16`,
  `BZERO = 32768`, `BSCALE` absent or 1). Signed or scaled 16-bit FITS,
  every other sample format, colour or higher-dimensional FITS, and every
  XISF result are cleared. Analysis writes
  `quality_method = 2` and `quality_units`. A rescan clears pre-0.55
  results it finds on a mosaic. On Fred's workspace all 656 analysed
  frames were kept.
  - This is the one accepted compatibility break (Fred, 2026-11-17):
    users re-run the analysis, and frames on an unplugged archive have no
    results until it's reconnected. Keeping the values marked as older was
    the alternative.
- **Caches are versioned** (`RENDER_VERSION = 2`): catalog thumbnails,
  previews, project renditions, crops and plate-solve images. The
  aberration cache key carries a measurement version.
  - **Older generations stay usable** (the compatibility rule in
    CLAUDE.md). Renditions, crops and catalog thumbnails list their names
    newest first (`rendition_candidates`, `crop_candidates`,
    `_thumbnail_candidates`), and lookup and cleanup share that list.
    Plate-solve images use `_solve_image_candidates` for lookup only.
  - When only an older file exists, it is served at once and one
    background refresh writes the current one. A failed refresh (source
    offline) keeps the older file. When no file exists, the request
    renders as before.
  - A saved framing counts for the Gallery and Home when any generation of
    its file exists.
  - Project refreshes run one at a time and hold no thread while they
    wait. Shutdown cancels the ones not yet rendering, so a reload or quit
    isn't held up.
  - Once a new disk file is written, the older generations with the same
    identity in that folder are deleted, by exact name.
  - Plate-solve images aren't refreshed: a solve folder from before
    v0.55.0 keeps serving `{variant}.jpg`.
  - The preview cache is in memory and capped, so it needs no cleanup.
  - Aberration analyses saved before v0.55.0 (keyed without
    `measurement_version`) are served when the image file can't be read.
    A readable file is measured again once and saved under the new key;
    the old row stays.

## App shell

- **Three ways to run NightCrate** (v0.54.0):
  - **the installed app:** the Tauri shell runs the frozen backend;
  - **`make start`:** the production entrypoint, `nightcrate.serve`, serves
    the built frontend at `127.0.0.1:8765`;
  - **`make dev`:** the Vite development server, for development.

  Development runs still expose Vite's development-server advisories. For
  example, Vite 8.0.3's open-in-editor route could leak a Windows password
  hash to any web page visited while NightCrate ran. So `vite`,
  `@vitejs/plugin-react` and `@vitejs/plugin-basic-ssl` stay listed under
  `dependencies`, where `npm audit --omit=dev` covers them. `make install`
  uses `npm ci`, so installs never rewrite the lockfile. See Distribution
  and the installed app, below.
- `AppShell` keeps the Image Analyzer, Planner, PHD2 Analyzer, DSO Catalog,
  Weather, Gallery and Messier pages mounted after their first visit, hidden with `display: none`, so
  nested state such as chart zoom survives navigation. To add a page, register
  it in `PERSISTENT_ROUTES` (`components/AppShell.tsx`) and give its route
  `element: null` in `App.tsx` to avoid a second render.
- **A page crash stays inside the app** (v0.54.1). `RouteErrorPage`
  (`components/common/PageError.tsx`) is the `errorElement` of `/`, of a
  pathless route around every child, and of `/image-viewer`. Each
  always-mounted page is wrapped in `PageErrorBoundary`, keyed to reset on
  navigation, because those pages render beside the outlet, not in it. The
  panel shows the message, Reload and a closed Details. Errors in event
  handlers or async code aren't caught by either; handle those where they
  happen.
- **The joke wands share one toast slot,** provided by `AppShell`. A new line
  replaces the shown one and restarts its 15 s timer; moving the mouse away
  doesn't dismiss it. Separate per-wand toasts would stack when the nav's
  wand and a page's wand are both used.
- `apiFetch` formats server errors through `lib/errorText.ts` before exposing
  the message. Use `ApiError.detail` for structured fields, including plate
  solve attempts and workspace problems.

## The Home page

- **Nothing is ever blank while the backend starts** (v0.56.0). The wait
  after a start was the backend's own start-up, about 2.3 s on a typical
  workspace, plus health retries that backed off to 3 s. `/api/home`
  itself takes about 30 ms.
  - **`index.html`** puts a static "NightCrate is starting…" frame
    (inline styles, `prefers-color-scheme`) **inside a child of `#root`**
    (`#startup-frame`). React replaces it on mount. Styles on `#root`
    itself outlive the mount: a `display: flex` there squeezed the whole
    app into a narrow column. `check:startup` asserts that `#root` stays
    bare.
  - **`StartingView`** (router-free, no queries) mirrors AppShell's drawer,
    and shows Home's skeleton on `/`, until `/api/health` answers.
  - **Health polling** is every 300 ms for a minute, then every second
    (`lib/startup.ts`).
  - **`HomeSkeleton`** (the date from the browser's clock, every heading,
    a "Loading…" row per section) is shown while `/api/home` is pending.
    It uses the loaded page's layout, so nothing jumps.
  - The cache upkeep stays before the first answer. Moving it after
    start-up was dropped in plan review: "index ready" gates don't stop
    a thumbnail already being published.
- **One summary request, then one request per forecast row.**
  - `GET /api/home` (`api/home.py`, aggregation in `services/home.py`) is
    cheap and refetched on every visit (`staleTime` 0), so edits elsewhere
    never leave stale counts.
  - Each forecast row then calls `GET /api/weather/fortnight` on its own,
    so a slow or failing forecast never holds up the page.
- **Stages:**
  - Not started and Capturing split `status = 'active'` by integration time,
    the same `project_session` sum the Overview tab shows.
  - Ready to process is a status set by hand (migration 0073). Per-filter
    goals were removed in v0.41.1, so no stage is derived from goals.
  - "Active projects" anywhere on the page means `status = 'active'`.
- **Pictures use the project's saved framing** (v0.54.1, Fred: "cropped from
  the large thumbnail definition - not the entire original image").
  `GET /api/home` returns each recent project's and the latest picture's
  `crops`, loaded with `api/project_crops.load_project_crops`, which the
  gallery shares.
  - Recent cards use large, else medium, else small, else the main image.
  - The latest picture uses a framing of that picture, in the same order,
    else the picture itself (`lib/galleryRendition.homeFramingSize`).
  - The boxes keep their v0.53.0 sizes and crop to fill: Fred chose this on
    2026-11-16 over taller 4:3 boxes or dark side bars. A 4:3 framing loses its top
    and bottom in a wide card, so spread-out targets (the Leo Triplet's
    galaxies) can still be cut.
- **Dates:** session dates go through `valid_session_date` before ranking,
  grouping or windowing. Text that isn't a date never wins "recent", and two
  timestamps on one date are one night.
- **The 12-month window** starts on the first day of the month 11 months
  back and ends today, so its 12 bars are whole months. "Best night" is the
  date with the most integration across projects. It isn't "longest",
  because simultaneous rigs add up.
- **Location figures** count the sessions of projects whose
  `project.location_id` is that location; sessions record no location.
  Retired rigs and locations leave only the panels and forecast rows. Their
  projects' integration still counts.
- **Forecast builds run one at a time, off the event loop.**
  - `POST /api/weather/forecast` and `GET /api/weather/fortnight` await
    their I/O, then run all CPU work (night summaries, Moon altitudes,
    evaluation, the response) in `asyncio.to_thread`, under a module-level
    `threading.Lock`.
  - Measured with four cold builds and stubbed fetches, `GET /api/home`
    took 3 ms alone, 3.8 s with the builds inline, 629 ms with them in
    parallel threads, and 4 ms with them serialised. The work is GIL-bound,
    so parallel threads only add contention.
  - Use a threading lock, not an `asyncio.Semaphore`, which binds to one
    event loop.
- **The forecast grid's columns** are 14 nights from tonight by the
  browser's clock, before local noon counting the night that began
  yesterday. Rows match cells by ISO date, so a location in another time
  zone, or a missing night, leaves an empty cell instead of shifting the row.
- **The darkness line** (Fred, 2026-11-14) spans each night's own deepest
  darkness, astronomical, else nautical, else civil
  (`NightSummary.deepest_darkness_reached`), from start to end. It is not a
  fixed clock, so line lengths don't compare between cells; the figures do.
  - `NightSummary.moon_runs` splits that darkness where the Moon crosses
    −0.833°, interpolated between 5-minute samples (weather algorithms
    §2.7). It matches the rise/set search to within seconds and is cached
    with the summary, so the fortnight never computes it twice.
  - `NightSummary.moonless_dark_hours` is the Moon-down total of the same
    runs, so the figure, the line and Tonight at a Glance agree. (A separate
    5-minute sampler showed 5.8 h beside a 5.9 h line.) The Moon is up only
    strictly above the horizon.
  - The midnight tick is the first display-local midnight after darkness
    begins. The night's date belongs to the site's time zone, so a location
    shown in another zone can start its darkness a day earlier there.
- **Forecast rows** (at most four): the default, then the locations active
  projects use, then the rest by name (Fred, 2026-11-14). Without the last
  step, a location no project used never appeared, even with rows to spare.
- **Freshness:** each row carries `evaluated_at` and `stale_since`, the
  oldest fetch time among the sources the forecast marks stale. The grid
  says when it was updated, offers Refresh, and marks a stale row.

## Tablet and LAN behavior

- **Two different things share the word "LAN".** `make dev-lan` (below) is
  the unauthenticated developer path. **LAN mode** (v0.56.0, "LAN mode"
  section) is the user feature: pairing and NightCrate's own
  certificate, in the installed app and `make start` only.
- `make dev-lan` exposes **both** backend and frontend on the LAN. The backend
  has no authentication and widens CORS; this is opt-in for a trusted network.
- Vite prefers `frontend/.certs/{cert,key}.pem` (mkcert), otherwise uses
  `@vitejs/plugin-basic-ssl`. Trusted HTTPS is needed for tablet clipboard and
  pixel-inspection behavior. Proxy `/api`, `/docs`, `/openapi.json` to the backend.
- Pixel inspection samples a reusable **301×301 canvas** with nine-argument
  `drawImage`. A full-image canvas can silently fail to allocate on iOS and
  return zero pixels.
- Preserve the viewport's `maximum-scale=1.0,user-scalable=no` and image
  container `gesturestart/change/end` suppression: Safari otherwise adds its own
  zoom to the app's pinch handler. Touch zoom/pan updates transforms during the
  gesture and synchronizes state on completion.
- Chart touch listeners need `{ passive: false }` for `preventDefault`.
  Suppress touch callouts/text selection and set `touch-action: none` on SVGs
  where the chart owns the gesture.
- Detect touch tablets with `navigator.maxTouchPoints > 1`. iPadOS Safari sends
  a desktop Mac user agent by default, so user-agent tests miss iPads.
- Chip-style Autocomplete filters set `readOnly` on the input
  (`inputProps={{ ...params.inputProps, readOnly: true }}`): a tap opens the
  options without raising the iOS keyboard. See `PillFilter` and
  `FilterIntentSelect`.

## Equipment and seed data

- The My Equipment lists start new forms with the Mine box checked. Plain
  Add starts unchecked. Editing restores the saved flag.

- Normalize equipment; no generic `custom_fields` JSON. Vocabularies such as
  drive type, passband line, software/interface categories and sensor/Bayer type
  are CHECK-constrained. A telescope has exactly one native configuration and
  at least one configuration. Camera `effective_*` values override its sensor.
  Use measured optical-configuration focal lengths when available rather than
  assuming the nominal marketed focal length.
- The telescope form saves connectors, changed configurations and explicit
  retirements with the parent in one transaction. Adding a native configuration
  revives a retired native row in place so rigs retain its ID. Promoting an
  existing configuration clears the retired row's native flag to free the
  unique index slot.
- Retire equipment with `active=0`; support restore/include-retired. Selecting a
  default rig clears the other defaults in the same transaction. Removing a
  rig's filter wheel removes its slots in the same transaction.
- Switching to a smaller wheel keeps assignments within its capacity and
  lists the occupied slots removed from the draft.
- A filter's name alone cannot identify equipment. Different rigs can use
  different filters with the same band label. Equipment comes from user-declared
  rigs, not an automatic FITS resolver.
- Sensor read noise is split into **low/high gain**, not conversion mode:
  some sensors publish two values without a discrete HCG switch. `dual_gain` and
  `hcg_threshold_gain` describe that switch. Full-well capacity is the low-gain
  figure; use low-gain noise for dynamic range.
- Mount payload excludes counterweights; use photographic capacity where it is
  distinguished from visual. Harmonic mounts' with-counterweight rating has its
  own column. Peak QE is within **400–700 nm**, with wavelength stored separately.
- A `filter_passband` row represents an emission line usefully passed, not one
  physical window. Lines may share a bandwidth; **never sum bandwidth across rows**.
  The filter form requires a line name. The parent request saves new and edited
  passbands and retires explicit IDs in one transaction. Omitted rows stay active.
- Seed `rig` only for inseparable smart telescopes; ordinary rigs are user
  records. Load rigs last, after their components. `is_default`, `sort_order`,
  and `is_mine` are user-managed, not seeded. Renaming a seeded rig marks it edited.
- Seed hashes include field names. Self-heal a stale hash only when current data
  already equals incoming CSV data. A seeded-field rename also needs a step in
  `seed_loader/rehash.py`: reconstruct the old hash and update only untouched rows.
  Do not write CSV values into a migration to bypass edit protection.
- Never overwrite `source='user'` rows. Replace junction rows only for updated
  or inserted parents. Missing expected CSV files fail loudly. Test rehashes on
  a pre-migration DB copy; fresh databases cannot expose stranded seed records.
- **A new seed row named like a user's own row** links to it instead of
  stopping startup (v0.47.0): `SeedableTable.natural_key` is set only for
  `manufacturer` (`name`) and `software` (`manufacturer_id`, `name`). On that
  UNIQUE failure the seed key maps to the user's row in `fk_map`; nothing is
  written to it and it stays out of `inserted_or_updated`, so its junctions are
  never replaced. Other tables still fail loudly: linking a user's telescope
  would collide with its configurations (child path and native-configuration
  index), which needs its own design.
- **Software versions** (`software_version`) are user data, unique per
  program, listed newest first (`id DESC`). They save in the equipment
  factory's `before_commit` hook, in the same transaction as the program;
  `versions` omitted or `null` leaves them, `[]` removes them all, and a
  version a project uses can't be removed (409 `version_in_use`).
  `project_software`'s composite foreign key keeps a version on its own
  program; a program may appear twice with different versions, never twice
  with the same one or with none.
- Software pickers group by category in a fixed order: the rig form lists
  capture, guiding, plate solving, planetarium, utility, other, processing;
  the project field lists processing first (`orderSoftwareOptions`).
- **Equipment grids** (`EquipmentList.tsx`, v0.54.1):
  - **A dropdown filter column never changes type.** MUI X drops filter
    items for a removed column but throws on an operator the column's type
    lacks. So `lib/gridDropdownColumns.withDropdownFilters` makes each
    configured field `singleSelect` whether or not the loaded rows have
    values (empty options are fine), keeping each value's own type: a
    number option against a number cell, or `is` never matches. Before,
    a list that was briefly empty (Owned, Show Retired, a refetch) turned
    the column into text and crashed the page.
  - **Pages, not one long list.** MUI X Community caps a page at 100 rows,
    so the grid shows its footer (25/50/100, 100 by default). Cameras,
    telescopes and filters all have more than 100 seeded rows.
  - **`?select=ID`** finds the row through
    `gridFilteredSortedRowIdsSelector`, moves to its page, and scrolls again
    after the grid's `debouncedResize`, because the detail panel opening
    below shrinks the grid after the first scroll.
- **Owned items first in every equipment and software picker** (v0.54.1).
  `components/rigs/mineGroup.withMineGroup` adds a "My Equipment" or
  "My Software" group of owned items above the regular groups; owned items
  stay in their own group too.
  - Each such Autocomplete sets `getOptionKey={mineOptionKey}`, and its
    `renderOption` returns an element keyed with `props.key`.
  - A multi-select's `value` comes from the ungrouped list, so a chip is
    never doubled.
  - Telescope configurations take their telescope's `is_mine`.
  - Retained retired entries form one "Retired" group at the end.
    `withMineGroup` sorts `retired` options last whatever the order
    function: their manufacturer is empty, which would otherwise sort them
    first.
  - The session form's filter picker orders My Rig, My Equipment, Bandpass,
    then manufacturers.
- **"Processed with"** opens a list of its own width (`max-content`,
  280–420 px, `bottom-start`); its field is only 142 px wide.

## Rig history and project setups

Since v0.47.0. Spec: [v0.47.0 design](superpowers/specs/2026-11-07-v0.47.0-design.md).

- **A rig keeps one identity.** Never copy rig rows for history or project
  changes: calibration matching, the gallery rig filter, every picker and the
  UNIQUE rig name assume one row per rig. History is `rig_setup` rows attached
  to the rig; a project's own changes are one `project_rig_change` row per
  project and rig.
- **In use** means any `project_rig`, `project_session`, `session`,
  `sub_frame` or `project_source_folder` row. Wishlist plans and planner
  settings look forward and always use the current setup.
- **A project's rig list can't drop a rig the project uses** (Fred,
  2026-11-15): its frames, sessions or capture batches, or its untagged frames
  when it is the project's only rig. `PUT /api/projects/{id}/rigs` returns 409
  and the Equipment section shows no ×; dropping it only made the row come back
  unlisted.
  - **The badge** on a rig the project uses but didn't add says where it comes
    from (Fred, 2026-11-17, replacing "used, not listed").
    `services/rig_setups.project_setups` sets `provenance` and the API passes
    it on:
    - `files`: frames or folders use it. The badge reads "from files", and
      the hover note points to the folder's rig in the Files tab;
    - `manual_sessions`: only hand-entered sessions use it. The badge reads
      "from sessions";
    - `auto_sessions`: only stale automatic batches use it. The badge reads
      "from sessions", and the note suggests rebuilding.

    Never word the last case as "entered by hand". A missing value shows
    "source unknown", never a claim about files. An API test covers each
    value: the field was once dropped between the service and the response
    model.
- **Equipment changes on a rig in use need `apply_mode`.** Without it,
  `PUT /api/rigs/{id}` returns 409 `rig_change_needs_choice` (counts and the
  changed parts) and writes nothing. Name, description, notes, default and
  order never ask. The whole update is one `BEGIN IMMEDIATE` transaction from
  the first read of the old state, with slot validation before any write.
  - `from_now_on`: `save_earlier_setup` copies the current parts into a
    `rig_setup` and stamps every frame whose setup rig is this rig, and every
    batch of the rig; frames cataloged later have no stamp and use the
    current setup.
  - `existing`: the edit applies to the rig, and in each earlier setup a
    part group changes only where it still has the rig's old value.
- **Part groups:** telescope, camera, filters (wheel, single filter and slots
  together, because slots depend on the wheel), mount, focuser, guider (OAG
  or guide scope), guide camera, computer, software. Swapping the guider
  leaves the guide camera following the rig.
- **Stamps:** one `sub_frame_rig_setup` row per frame and rig, so a frame
  keeps its earlier setup for each rig it has been on. A stamp applies only
  while the frame is on that rig; `assign_rigs_and_sessions` never clears
  stamps, so re-tagging a folder away and back restores them. A batch has one
  `project_session.rig_setup_id`, kept a setup of its own rig (a rig-only
  PATCH clears a foreign one).
- **A frame's setup rig** is its `rig_id`, else the project's single rig (the
  derive fallback). Frame computations use `rig_id` only, so untagged frames
  still have no pixel scale; batches use the setup rig. When the project gains
  a second rig, untagged frames' batches lose their rig and setup, as the
  fallback refuses to guess; the stamps remain and tagging the folder restores
  both.
- **Effective equipment for records** comes from `sub_frame_equipment`:
  the project's change, else the applying stamp, else the rig. It feeds pixel
  scale, star sizes in arcseconds, the arcsec HFR sorts, full-scale ADU and
  the calibration views. The project setup panel uses
  `project_setups`. Rig calculators, the planner, star-catalog coverage and
  the wishlist use the rig's current setup.
- **Moving a night** (`PUT /api/projects/{id}/sessions/{session_id}/setup`)
  re-stamps every frame of that observing night on that setup rig,
  calibration frames included, and that night's derived batches; a manual
  batch's setup is its own column. This is how old files cataloged after a
  change are put right. Its menu offers every setup of the rig
  (`setup_options`), not only those the project used.
- **The project Overview** (Fred, 2026-11-08) puts the plate-solve line under
  the main targets and the processing software, description and integration
  in the side column; equipment is its own section below the picture, one
  row per rig with its camera, image scale, field of view and nights, and a
  row's setup panel opens directly under the rig list (scrolled into view),
  not at the foot of the page.
- **Project changes** store only swapped groups; a group set back to the
  rig's value is dropped, and no groups left deletes the row. They apply to
  all of the project's nights on that rig, whatever the setup, are never
  touched by rig edits, and go with the project.
- **Night counts** are distinct (project, observing night) over frames (by
  setup rig) and all batches, derived and manual; a stale derived batch with
  no frames left still counts, because the Sessions tab shows it.
- **Equipment usage** (`GET /api/equipment/{kind}/{id}/usage`) counts rigs
  whose current setup, earlier setups or project changes use the record, and
  projects whose resolved setups do (plus manual batches' filters). It uses
  grouped queries over all projects: calling `project_setups` per project
  took about 0.9 s on a 500-project library.

## Projects, catalog, and sessions

- Projects persist edits immediately: text on blur/Enter; gallery/order/main/crop
  actions on click. No staging area or global Save/Cancel. Abandoning a new
  project means deleting it.
- Gallery images are finished display images. The plate-solve image is separate,
  normally linear FITS/XISF. One solve per project today; mosaics are deferred.
- `project_solve` stores WCS; `project_dso` stores the in-frame objects found
  at solve time, from the 500 largest in the cone
  (`api/plate_solve.py:query_dsos_in_cone`). Searches compute membership from
  the WCS instead (see Gallery and project images).
  Pick the automatic main by nearest center, then largest on a tie. Reproject
  overlay coordinates from stored WCS on read, off the event loop.
  The stored solve is view-only; delete it with confirmation before re-solving.
- The first solve picks one main target (`services/main_target.py`): Messier and
  named objects first, then NGC/IC/Sharpless/Caldwell, then the rest; within a
  group, large and near the centre wins (Fred, 2026-12-30). The nearest object
  alone was often a faint knot inside the nebula. A project that already has
  main targets never gets another from a new solve.
- `project_target` is the single source for main targets (overview chips and
  solve-tab stars). Main targets survive deletion of a solve; derived solve
  objects and its rendered image do not. Reuse `DsoAnnotationOverlay` in both
  analyzers; the Image Analyzer keeps teal mains and blue others.
- **The project Plate Solve tab** (v0.55.0, Fred at acceptance; spec §12):
  - a "Filters" side panel (catalog, type and minimum-size filters)
    collapsing to a full-height strip; the image
    with zoom and pan; "Other objects" and "Main targets" tables under it.
    The tab fills the project page's height: the tables never show fewer
    than five rows, and the image shrinks first.
  - Marker states on this tab (`palette="project"`): other objects thin grey;
    main targets blue `#4fb0ff` 2.5 px; selected yellow `#ffd400` 2.5 px; a
    selected main target is the blue line with a touching 2 px yellow line
    outside it. No centre dot. Widths are CSS pixels at every zoom.
  - **Click targets, every overlay caller:** an outline's interior never
    takes clicks (a large nebula would hide everything inside it); the
    target is the outline ±6 px and the label, plus the interior of an
    outline under 12 px across. The overlay measures its own screen scale
    with `getScreenCTM`; the project viewer, which zooms with a CSS
    transform, passes its scale instead (`scaleFromCss`, `--dso-unit`).
  - Filters apply to other objects only; main targets always show. Catalog
    membership is the DSO Catalog page's (designations plus groups), returned
    as codes in `IdentifiedDso.catalogs`.
  - A drag never selects, and clears its click suppression at the next
    pointer-down, so the following click works. A double-click makes one
    main-target change. Main-target saves are optimistic with rollback; an
    inactive object can't be promoted.
  - 100% is 1:1 with the solved image, and zoom continues to 8×. The saved
    image is at most 4,000 px across, so past that the view enlarges it. The viewer must not
    keep `will-change: transform`: Chrome then stretches a stale raster and
    the labels blur.
  - Measured (headless, 1440 × 1000): 500 objects, zoom and pan p95 17 ms;
    a synthetic 3,000, p95 50 ms.
- Catalog objects keep their row identity by `(source_catalog_id, source_key)`,
  such as the exact OpenNGC `Name` or a normalized catalog number (each
  source's key is in the [catalog architecture](dso-catalog-architecture.md)).
  Reconciliation runs each matching pass across the complete object set;
  shared or former designations never prove identity. When an object's owner
  changes, its id follows its contributing entries (`dso_source_entry`), so
  removing and re-adding a catalog keeps ids and links. The one-time legacy
  pass is guarded by `dso_catalog_source.keys_assigned`. A loaded object source
  of a catalog that is on, with a missing file or an unfinished download,
  defers the whole object step rather than guessing; a removed catalog never
  defers.
- Only explicit OpenNGC duplicate rows, Sharpless cross-references, an
  unambiguous full Barnard identifier matching an OpenNGC object's parsed own
  name, and rule R for the catalogs added in v0.44.0 merge catalog objects.
  Rule R takes a reviewed override, then an own name already owned, then a
  catalog column naming an owned designation; position alone never merges.
  Alternate names never prove a Barnard merge, and an object's parsed own
  designation outranks another object's alternate claim. A merged entry adds
  names and provenance, never columns or notes. Known user links move to the
  survivor. Other unclaimed rows become inactive and retain their names,
  enrichment, and user relationships.
  Any new table with a foreign key to `dso` must be classified in
  `catalog_loader.user_links` as user-linked or catalog-derived; the fresh-DB
  foreign-key guard test must fail until that classification is made.
- **Removing a catalog** is the only path that deletes catalog objects. It
  needs positive evidence that removed catalogs alone provided the object:
  every `dso_source_entry` row of the object belongs to one, or, for a row with
  no entries, every catalog of its own source is removed. An empty set never
  counts. Unlinked objects are deleted. Objects referenced by
  `favorite_target`, `project_target` or an unclassified table stay inactive,
  with their names.
  - **A solve's in-frame list is not a link.** `project_dso` is computed when
    the solve is made; counting it would keep thousands of inactive MCG
    galaxies from galaxy-field solves after MCG is removed. Its rows go with
    the object. Merges still move them.
  - Existing solves are not recomputed when a catalog is added.
- **Never infer a catalog choice.** The choice is app-wide
  (`catalogs/choice.json`, beside the shared downloads); each database records
  what it applied in `dso_catalog_applied`. A missing or corrupt choice file,
  missing files or missing `version.json` entries keep what the database
  applied, and nothing is removed. Upgraded databases keep Sharpless and
  Barnard on with no choice file written. A database opened later applies a
  recorded removal once, without asking again. Rules:
  [optional catalogs](dso-catalog-architecture.md#optional-catalogs).
- `MarkdownEditor` defaults to rendered Markdown, enters editing explicitly,
  and saves only changed text. Reuse it for descriptions and notes.
- A project owns every `sub_frame`, `processed_image`, and `file_location` row.
  Identity is **(project, content hash)** for images and **(project, path)** for
  locations. The same physical file in two projects has independent rows.
  Re-ingest is idempotent within a project; tests need distinct pixels when they
  intend distinct files. Scope catalog queries directly by `project_id`.
- **A changed path** links to an existing image of the incoming hash when
  possible. Otherwise, reuse the original row of the same kind only if this
  path was its sole location and the old hash appeared nowhere in the scan.
  A second copy, even in an unscanned folder, keeps the original. A rename
  or swap can cross folders, so defer changed paths until all folders have
  saved. A change between sub and master clears the opposite location link.
  A scan clears stale links on older locations linked to both kinds of
  image, including offline paths. The category and stored file hash must
  identify exactly one of the two images. That repair waits for the final
  transaction with the orphan sweep, so cancelling can't leave a counted
  light without a file. When nothing tells the two apart, a changed file
  gets a new row, so old corrections can't move to a different exposure.
  - An incomplete FITS file never replaces a cataloged frame: it may still be
    copying. Its location becomes `hash_mismatch` until a complete file is
    scanned there.
  - Analysis hashes a recorded path before measuring it, and skips one that no
    longer holds the frame. Existing measurements stay.
  - In-place replacement refreshes the hash and header fields, preserves user
    type and filter corrections, rig assignment and setup stamps, and clears
    all quality measurements and analysis state. A late analysis result must
    still match the measured hash and frame type before it can write. A
    mismatch counts as skipped and leaves the pending state untouched.
  - After saving folders, sweep only this project's images with no remaining
    location, as on folder removal. This also removes old unlinked rows on
    single-folder scans. Clear a dangling cover reference and let the foreign
    keys remove setup stamps and detach related events. Missing, unreadable
    and offline files keep their locations. Preserve notes, attached session
    records and hand-entered batches.
  - A scan updates `file_location.last_verified_status`. Frame and master
    listings and thumbnails prefer verified copies, then legacy locations,
    then missing or unreadable ones. Quality analysis tries the other
    locations if the first read fails.
- Ingest commits then lets users correct facts. Classify from headers, never
  directory names. `NCOMBINE`, `STACKCNT`, master image types and PixInsight
  history route masters/stacks to `processed_image`, outside exposure totals.
  Keep logs and `.pxiproject` assets; skip generated `.xnml`, `.xdrz`, `.xpsm` sidecars.
- Infer dark-flats from a dark exposure matching a flat within **±20%** but not
  a light. Reclassification is project-scoped and idempotent; leave master darks
  and darks matching lights alone. Darks/dark-flats/bias have no filter.
- Ingest must accept incomplete equipment/filter metadata; do not restore a
  light-needs-filter CHECK. Keep unrecognized header values as hints.
- Scans verify each XISF image's pixel checksum (`xisf_io.verify_image`) without
  decompressing it. A file a scan can't catalog becomes a row in
  `uncataloged_file`, one per (project, path), with reason `damaged`,
  `unsupported` or `unreadable`. The project's Files tab lists them under
  "Not cataloged".
  - **Coverage:** a directory scan covers paths without `::` under its prefix.
    An archive folder covers its `folder_prefix`.
  - **Rows kept:** directories a scan couldn't list, and subtrees it
    deliberately skips (hidden folders, `.pxiproject` bundles), keep their rows.
  - **Unreadable folder:** an offline or unreadable folder changes nothing and
    reports a folder-level error.
  - **Transactions:** each folder is one transaction, with a savepoint per file.
    Only committed folders contribute replacement candidates. The post-pass
    saves those changes, sweeps orphans, reclassifies dark-flats and rebuilds
    rig assignments and sessions. It commits only with the run's final
    status. So a failed or cancelled run rolls back before recording its
    status: `CancelledError` isn't an `Exception`, and quitting the app
    mid-scan cancels the request after `serve.py`'s 10 s graceful
    shutdown. Before v0.54.1 an interruption committed a half-saved folder
    or frames without rigs.
  - **Folder removal** deletes the rows no other bound folder can retry.
    The Files tab requests empty-only removal first. If catalog entries
    exist, the user must confirm the loss of corrections and measurements
    for frames with no other copy. The server checks under a write lock.
  - **Permanent project deletion** moves the folder aside before deleting
    the project. A failed move refuses deletion. If cleanup fails after
    commit, show the remaining folder path with the successful deletion.
- A readable FITS header with a short primary data block still catalogs.
  The scan reports the incomplete copy in its problem list. This check uses
  the declared file extent and applies to archive members too.
- Adding project images verifies the XISF behind every path before inserting,
  including `.pxiproject::index` references to an XISF. The request is all or
  nothing: 422 `"{file}: {message}"`. Other resolution failures keep the earlier
  insert-then-render behaviour.
- **No automatic equipment identification.** The old resolver, alias queue,
  per-frame equipment overrides, and most equipment FKs were removed. A project's
  rig assignments and each folder's declared `rig_id` supply equipment context.
- Source folders declare `rig_id`. PATCH changes only supplied fields
  (`model_fields_set`). `assign_rigs_and_sessions` is the single owner of frame
  rig and session; run after the full walk and when folder tags change, never
  per file during scan.
- **Longest matching folder prefix wins**, regardless of scan/tag order. Use
  `ingest_sessions.folder_prefix` for platform and archive boundaries: a bound
  archive root ends in `.zip`, while entries start `.zip::`. Archive entries
  inherit archive mtime when a header date is absent.
- Form sessions by **(project, observing night, rig)**, with the night running
  noon-to-noon in the site's geographic timezone. Never conflate simultaneous
  rigs. NULL rig is a valid group (`IS`, not `=`); choose a stable existing row
  and sweep legacy empty duplicate sessions.
- **Frames carry no target** (v0.54.1, migration 0074; Fred: "I don't see the
  utility for it, not even later"). The per-folder target (0056) and the
  per-frame target were only shown in the frames table and the corrections
  dialog, and nothing else read them. A project's targets live in
  `project_target`. `OBJECT` is a hint, never an automatic target lookup.
- User corrections to `frame_type` survive rescans via `frame_type_source`. `filter_name_hint` remains **derived** from header FILTER plus effective
  frame type in both directions, even for corrected frames. Read stored header
  JSON so corrections work offline; never freeze the hint behind a type guard.
- `fits_header_map.FILTER_NAME_ALIASES` supplies display labels. The separate
  `line_names` service supplies canonical bandpasses. Keep its 15-value vocabulary,
  the TypeScript copy, and the database CHECK synchronized (including `R+`).
- **Scan progress** (v0.54.1). A scan is still one request
  (`POST /projects/{id}/ingest`), which the page doesn't wait on to show
  progress:
  - **The record:** `services/ingest_progress.py` keeps the running scan
    (stage, done of total, the last 10 files with `ok`) and each project's
    finished result for 300 s, keyed by `(session.workspace_key(),
    project_id)`, because activation swaps the database without a restart;
  - **The endpoint:** `GET /projects/{id}/ingest/progress`;
  - **Finishing:** the record is finished on every path after `start`,
    with a failed or cancelled result if nothing else was built. A record
    stuck at "running" would freeze the Files tab;
  - **Admission:** the lock is taken before the first `await`, so two
    simultaneous starts give one 409;
  - **Responsiveness:** listing runs in `asyncio.to_thread`, and inline
    header reads (one worker core) run in a thread one file at a time, so
    the endpoint keeps answering;
  - **The Files tab** polls (500 ms while running, else 5 s). Its panel
    and the disabled scan controls follow the record, so a scan started in
    another window, or before the tab was opened, shows too.
  - **Refreshing after a scan** stays in the scan request's `onSuccess`,
    which TanStack runs even after the Files tab unmounts. The project page
    mounts only the selected tab, so refreshing from the Files tab alone
    left Sessions and Info stale (v0.54.1 review).
  - **The summary message** comes only from the poll, once per `scan_id`,
    and only for a scan this page saw running or started
    (`lib/ingestCompletion.ts`). Seen and handled ids live in
    `stores/ingestProgressStore.ts`, mirrored to `sessionStorage`. Any
    other finished scan is marked handled silently, so a new browser tab
    doesn't replay a recent summary.
  - **A cancelled folder** restores the run's counters and errors before
    the cancellation propagates, so the run record counts only committed
    folders.
- `session` is the ingest rig/night group; `project_session` is a capture batch.
  **Automatic batches follow the light frames** (Fred, 2026-11-17).
  - `session_derivation.refresh_auto_sessions` runs inside each mutation's
    transaction:
    - scans;
    - folder add, rebind and removal;
    - catalog deletion;
    - frame-type corrections;
    - the folder rig;
    - the project's rig list and its location;
    - a location's coordinates or time zone. These first re-key the ingest
      nights with `assign_rigs_and_sessions`, so a night isn't counted twice.
  - It rebuilds when `auto_count > 0 or manual_count == 0`. So a project with
    only hand-entered batches keeps its first build manual, and the Sessions
    tab offers "Build from subs" whenever there are lights and no automatic
    batches.
  - **Explicit "Rebuild from subs"** re-assigns rigs, then derives,
    atomically. It repairs a scan whose post-pass failed after its folders
    committed.
  - Night setup moves and "from now on" rig changes keep updating batches
    directly.
  - Automatic refresh keeps identical batches and their IDs. Replace auto
    rows when the batches differ or the user explicitly rebuilds, and
    preserve manual rows. Derived rows are read-only
    (409 on edit/delete), and a setup edit on a replaced batch id refetches.
  - A no-change rescan of 3,000 frames over 60 nights costs about 13 ms more.
- Night counts and first/last imaging dates use light frames only. Calibration
  frames never count because they are often reused across projects (Fred,
  2026-11-15); their ingest rig/night groups still exist for calibration matching.
- **Night notes** (`project_night_note`, v0.47.0) hold one note per project
  and observing night, keyed by the civil night date (`YYYY-MM-DD`; the API
  rejects anything that doesn't round-trip, such as week dates). They live
  apart from capture batches so a rebuild never touches them, and a note
  whose night has no batches left keeps its block on the Sessions tab. The
  rig is not part of the key: a note records the night's conditions.
- The **Sessions tab** groups batches by night (newest first), then rig. Its
  totals use wall-clock minutes and physical subs (sessions' `num_subs`),
  never the passband lines, which credit a duoband batch twice. The
  per-night setup picker calls the batch setup endpoint once; the backend
  moves that night's derived batches and leaves hand-entered ones, which
  show their own setup when it differs.
- **Filter colours** (v0.47.0) live in `components/projects/filterColors.ts`
  and are used by the Sessions tab, the Overview's Integration bars and the
  Files tab. Colour follows wavelength, from the Okabe-Ito palette: B blue,
  OIII sky blue, G green, R orange, Hα vermillion, SII reddish purple; L
  black (near-white in dark mode). Hβ, OI and NII take their neighbour's
  colour with stripes; no filter, UV/IR cut and light-pollution filters take
  L's with stripes; unknown names get a grey outline. An equipment filter
  with several lines is split between their colours, red first. Don't use a
  mid grey for L: for green-weak vision it matches G. Check any palette
  change with a colour-vision validator (Machado 2009, deutan and protan);
  the filter's name always sits beside its colour. Order: L and the other
  whole-spectrum filters, then R, G, B, then narrowband from red to blue
  (SII, NII, Hα, OI, OIII, Hβ); a multi-line filter sits with its reddest
  line.
  - **Equipment filters with no lines on record** (v0.51.0) take their
    swatch from their type, but only when the filter is **linked** through
    a `filter_id`. That means a hand-entered batch with an equipment
    filter (a bandpass-only batch isn't linked), or an exposure row whose
    sessions all share one `filter_id`.
    - Light-pollution, UV/IR cut and neutral density filters get the
      striped whole-spectrum swatch; "other" filters stay grey.
    - An unlinked exposure label can still reuse passbands through the
      table's exact model-name lookup (since v0.47.0). It never gets the
      type rule and never becomes linked: inferring equipment from headers
      was removed on purpose.
  - The Sessions tab loads retired filters too, so old batches keep their
    colours. Pickers still offer active filters only.
  - **"Not recorded"** marks a batch built from frames (`source='auto'`)
    with `line_name='other'`, no `filter_label` and no `filter_id`, meaning
    the files named no filter.
    - It is an identity, not a label: `IntegrationLine.not_recorded` and
      `ExposureLine.not_recorded`, and the grouping keys include it. A
      header literally named "Not recorded" stays separate.
    - A hand-entered "Other" batch stays "other", sorted with the other
      unknown labels. "Not recorded" sorts last, after all of them.
    - On the Files tab its pill sends `filter_missing=true` (the list, the
      quality counts and Analyze). `FramePill` keeps it apart from a named
      filter.
- Derived grain: **night, rig, canonical filter, exposure, gain, binning**.
  Fall back to the project's rig only when it has exactly one. Round REAL gain
  to INTEGER; asymmetric binning becomes NULL; skip/report zero-exposure lights.
  `filter_label` preserves unrecognized names while `line_name='other'` satisfies
  the existing CHECK. Unknown labels stay distinct in integration totals.
  Order canonical lines by `LINE_NAMES`, then unknown labels alphabetically.
- Integration is derived from exposure × sub count. Equipment-filter sessions
  expand into their passband lines, so duoband contributes to both line totals
  while wall-clock exposure counts once. Per-filter goals were removed.
  The sub-count breakdown (`exposures`) instead labels the filter as shot: an
  equipment filter by model name, so a duoband filter is one row and its subs
  count once. It merges nights, rigs, gains, and binnings; exposures are keyed
  to three decimals as the derive groups them. A filter with no recorded
  passband (UV/IR cut, L-Pro) adds to the total and the breakdown but to no
  bar, so "no integration" means a zero total, not empty `lines`. Minutes are
  returned unrounded; the UI rounds them and shows nonzero time under 30 s as
  "<1m".
  A capture batch must provide an equipment `filter_id` or generic `line_name`.
  Manual/derived overlap and stale derived rows after catalog changes remain
  explicit limitations; nothing silently re-derives.
- Calibration matching stays **per project and rig**, not a global calibration
  library. Darks match exposure/gain/binning/set-temp ±1°C; flats match
  gain/binning/filter hint, not exposure; bias matches gain/binning. Both sides
  require `accepted=1`. Compare nullable matching keys with `IS`. Since
  v0.47.0, darks and bias also compare the effective camera and flats the
  effective camera and telescope configuration (`sub_frame_equipment`), so a
  "from now on" camera change never pairs old darks with new lights on a
  tagged rig. Known limit: frames from untagged folders have no rig, so
  their effective camera is NULL on both sides and they still match by
  settings alone, as before v0.47.0 (v0.47.0-R2; revisit with the
  calibration coverage UI).
- Removing a folder purges its file locations and orphaned subs/masters/sessions.
  In correlated orphan queries, qualify outer columns (`processed_image.id`):
  bare `id` can bind to `file_location.id` and delete the entire project's table.
- Deleting catalog entries does not exclude them from later scans. The source
  files remain; a rescan catalogs them again. Do not add silent exclusions.
- Reuse `FileBrowser` in `directoryMode` for folder/archive selection. The
  project's **Files** tab (named Catalog before v0.47.0; the side menu's DSO
  Catalog is something else) uses category tabs and an infinite-scroll table,
  with a thumbnail sheet for lights; MUI Community DataGrid's 100-row page cap
  is not a substitute. Sort/filter on the server, blanks last. Capture-time
  sorts order by `julianday(date_obs_utc)`, not text: stored timestamps mix
  `T`/space and zone suffixes, and text order can split a night. Night
  headings come from `CatalogFrame.observing_night` (the derivation's
  geographic zone and noon rule) and appear only between consecutive loaded
  rows, so a page boundary never repeats one. The pixel-only HFR sorts left
  the UI in v0.47.0; the arcsec order falls back to pixels when a frame's
  scale is unknown. The table keeps the cards' quality meanings: empty
  cells before analysis, "unreadable" and "no stars" in words, ADU against
  the camera's full scale.
- Catalog cells use their dedicated thumbnail endpoint, never the full-image
  endpoint: decimate raw data first, cache JPEGs by content hash/size, bound
  concurrency (3), and fetch lazily. The browser URL includes the content hash
  as `v` so a replacement under the same frame ID gets a fresh thumbnail.
  Ingest is single-flight (409 if busy), with
  per-run process pools and database writes in the main process.

## Gallery and project images

Design: [v0.46.0 spec](superpowers/specs/2026-11-04-v0.46.0-design.md) and its
2026-11-07 amendment.
- **Terminology (Fred):** a project is *plate solved* when it has a
  `project_solve` row: a plate-solved image from its Plate Solve tab.
- **Imaging dates** come only from `project_session.session_date`, manual and
  derived alike. A value counts only when its first ten characters match
  `YYYY-MM-DD` and parse (`services/gallery.py:valid_session_date`).
  - Edit, creation and file dates never stand in.
  - Dates show as runs of consecutive months ("Jan–Feb 2025, Jan 2026"),
    or as exact dates when every night is in one month. Runs are built by
    `imaging_runs`, which the integration summary reuses.
- **Integration** on cards is the project page's total. Each session counts
  once, and manual and derived rows that overlap still count twice. No
  gallery filter or sort uses integration until that overlap is resolved.
- **The gallery endpoint** loads every project, retired included, in a few
  batched queries. It filters, counts facets and sorts in the pure
  `build_gallery`, without paging.
  - Facets exclude their own filter and count a project once per option.
  - Targets on inactive (removed-catalog) objects still match.
  - Rigs are one list: rigs declared on the project, plus rigs its sessions
    name.
- **Search** (object search, [v0.49.0 spec](superpowers/specs/2026-11-10-v0.49.0-design.md)):
  - **Submitted searches:** designations match exactly
    (`dso_search_clause(..., exact_designations=True)`), so "M1" finds M 1
    and never M 10–M 19. Names and aliases match anywhere. Main targets on
    inactive (removed-catalog) objects still match.
  - **Project names** match anywhere, except when the query is a
    designation.
  - **Suggestions while typing** (`GET /api/gallery/suggest`, two
    characters or more) match designations from the start.
  - **"Also search plate-solved projects"** adds projects whose solve
    contains a matching active object. Membership is computed at search
    time from the stored solution (`services/object_search.py`), never
    from `project_dso`: those rows were computed once at solve time, from a
    capped list and the catalogs present then.
    - `objects_near` is a provable superset: an object's distance from the
      sky position of the image's centre pixel is at most (half diagonal +
      √2 × its half-size in pixels) × the larger singular value of CD.
    - The shared `project_dsos` then decides membership, as the Plate Solve
      tab does. Nothing is capped.
  - **Results** say "Main target", "In the plate-solved image", or both.
    In-image results show the solve image with the object marked
    (`SolveMarkedImage.tsx`). The solve image route takes `solve_id` and
    answers 204 when the project's solve has changed, so an old mark is
    never drawn on a new picture.
- **Images (Fred, 2026-11-07):** each view shows the user's framing for its
  size, otherwise the whole main image.
  - **Sizes and views:**
    - small: the Gallery list, Gallery small and Projects Compact;
    - medium: Gallery medium and Projects List;
    - large: Gallery large and Projects Pictures
      (`lib/galleryRendition.ts:cropSizeForView`).
  - **Every image box is 4:3** with `object-fit: contain` on black (only
    when there is an image). A framing file is exactly 4:3, so it fills its
    box.
  - **An unframed image** uses `thumb_sm/md/lg`, picked from the measured
    tile width and the pixel density (`pickRendition`). Renditions bound the
    long side, so `srcset` widths would be false for portraits.
  - **The full-size viewer** shows the image the view's framing was made
    from (`viewerImageId`), otherwise the main image.
  - **Images load as they come near the viewport,** on both pages
    (`components/common/NearViewportImage.tsx`, 400 px margin).
    - Its wrapper must stay a plain block box. As a grid, the image's
      `height: 100%` stopped resolving, and portraits overflowed their
      boxes.
- **Browser caching:**
  - project images are served `no-store`, because `FileResponse` sends no
    304s;
  - URLs carry `ws` (a token renewed by every activation) and, for
    thumbnails, `v`. They are cache-busters only, and the server ignores
    them.
  - **Since v0.56.0, URLs that name workspace data also carry `wsid`,**
    the stable workspace identity (`lib/workspaceIdentity.ts`
    `withWorkspaceId`). The server refuses a mismatch with 409
    (`api/workspace_pin.py`). `wsid` also gives each workspace its own URL,
    so a day-cached solve image can't show in the wrong workspace. URLs
    naming only files or sky positions (`imageUrl`, `previewUrl`,
    `regionCropUrl`, `skyTileUrl`) don't carry it.
  - Caching forever was considered during plan review and dropped: it
    needed version checks and workspace lifetimes.
- **Crops (framings):**
  - **Shape:**
    - every frame is 4:3 in real pixels, stored as fractions of the source
      image's width and height;
    - a frame may extend onto the mat, so a fraction can be negative or
      above 1.
  - **Limits:**
    - the frame stays inside the *fit box*, the smallest 4:3 box holding
      the whole image, centred (`services/project_images.py:fit_box`);
    - it must include part of the picture;
    - the server checks shape and fit box against the loaded image within
      1%, because the editor measures the aspect from `thumb_lg`.
  - **Output:**
    - `render_crop` maps the frame as sent and never recomputes its height;
    - it pastes the image's overlap with the frame onto a black canvas of
      the output size, never one the size of the frame;
    - output sizes are 480×360, 800×600 and 1200×900.
  - **Saving:**
    - each save creates a new row and file,
      `thumb_crop_{size}_{row_id}.jpg`;
    - temporary files are generated first. Rows are then replaced and files
      renamed in one transaction, which rechecks the main image; any
      failure changes nothing, and cleanup covers allocating temporary
      files;
    - after commit, the save deletes every `thumb_crop_*.jpg` in the
      project folder that no current row owns, never `.tmp` files.
  - **`remove_image` and `set_main_image`** take the write lock (`BEGIN
    IMMEDIATE`) before reading. A crop saved in between could otherwise
    survive its image's deletion as a follow-the-main crop (Codex
    reproduced this).
    - Removing an image deletes the crops that name it.
    - A new main image deletes the follow-the-main crops.
  - **A crop counts only when its file exists.** The gallery omits it, and
    `/thumbnail` serves the main rendition. There is no old-name fallback.
  - **Migration 0068** deleted every crop made before v0.46.0. They
    couldn't be trusted: the old editor kept each shape in image
    proportions, not pixels, so most were squashed. It uses DELETE, not a table rebuild, so crop ids, and so
    thumbnail versions, never repeat.
- **The thumbnail editor** (`ThumbnailCropEditor.tsx`,
  `lib/thumbnailFrame.ts`):
  - **The canvas:** the fit box, drawn black with the image inside it. The
    frame is a square in canvas units (u, v, s).
  - **Input:** pointer events with capture and `touch-action: none`. The
    frame must never remount mid-drag. Arrow keys move it, and + and −
    resize it.
  - **State:** one reducer for frames, unsaved sizes and the error. Each
    input event is one transition, and no-ops return the same state.
  - **Updaters stay pure.** A ref mutated inside an updater lost the
    restored frame under StrictMode's double call.
  - **No `FormControl` around the image `Select`.** In development its
    context changes every render, and `InputBase` re-ran an update after
    each one. Fast key repeat then hit React's nested-update limit.
  - **Saving:** only changed sizes are sent. The dialog stays open until
    the save succeeds, and shows the server's message if it fails.
- **View pickers** (`components/common/ViewToggle.tsx`), used by the Gallery
  and Projects pages: joined icon buttons, the selected one filled with the
  primary colour, each with a tooltip and an accessible name. Clicking the
  selected button again does nothing. The Projects page's views are
  Compact, List and Pictures.
- **No plate-solve focal length estimate** (removed in v0.55.0, Fred,
  2026-11-18). It assumed the image's pixels were the camera's, and plate
  solves are mostly of processed, often drizzled or binned, images. The
  tab, the solve response's `focal_length_estimates` and
  `estimate_focal_length_mm` are gone; nothing was stored.
- **The page** is persistent, and keeps its own scroll position.
  - It records `scrollTop` while visible. A hidden page reads 0, so it must
    never save on hide.
  - Turned cards survive a refetch; the viewer closes when the page hides.
  - No window-level key listeners: the viewer handles ← → ↑ ↓ and Space in
    its own `onKeyDown`. Its `onKeyUp` takes Space too, so Space on a
    focused button toggles once.
  - The viewer's arrows are pinned to the window, so repeated clicks need no
    pointer movement.
- **The slideshow** (v0.51.0; `components/gallery/useSlideshow.ts`,
  `slideshow.ts`, `SlideshowBar.tsx`, `GalleryViewer.tsx`) runs in the
  shared viewer, so the Messier page has it too.
  - **The interval** comes from fixed steps (2–30 s, default 5), stored in
    the `gallery_slideshow_seconds` setting. The viewer keeps it in its own
    state, so a failed save never changes the interval in use. ↑ lengthens
    it and ↓ shortens it; − and + match.
  - **The countdown starts when a picture settles**, meaning it appeared or
    failed for good, not when the step happens. A large full-size picture
    can take seconds to load.
    - Each source attempt (step, solve retry, fall-back to the project
      image) has a generation number.
    - Only the current generation's load, error and `onShown` events
      count.
  - **Removing entries while playing:** the Gallery drops solve-only
    entries whose picture is unavailable.
    - With two or more left, the viewer moves to the entry now at the same
      position and keeps playing.
    - With one left, it pauses (Play is disabled with one picture).
    - With none left, it closes.
  - **Controls fade** after 3 s while playing.
    - They come back on a key, real mouse movement or a tap, and stay while
      hovered or keyboard-focused (`:focus-visible` only; a clicked button
      keeps focus).
    - Mouse movement is read from `pointermove` with `pointerType ===
      "mouse"`. After a tap, touch browsers send imitation mouse events,
      and a `mousemove` handler would undo the tap that hid the controls.
  - **Swipes** use pointer events on the picture area, with
    `touch-action: none`.
    - Viewer images are `draggable={false}`, with no WebKit drag or touch
      callout. A native image drag fires `pointercancel` and loses the
      swipe.
  - **Layout** follows the viewer's own size, through container queries on
    the Dialog's `Paper`. It needs `container-type: size`, because
    `inline-size` can't answer the height query for a phone on its side.
  - **Pausing:** a hidden tab pauses and stays paused.
  - **Wake lock:** the screen wake lock is requested while playing and
    released on pause, hide and unmount. A request that resolves after
    those is released at once.
- **Object details** (v0.51.0; spec
  `superpowers/specs/2026-11-13-v0.51.0-object-details-design.md`).
  - **One source of facts.** `api/object_facts_db.py` builds each target's
    facts and the plate solve's other objects for both `GET /api/gallery` and
    `GET /api/projects/{id}/info`, so the Gallery, the viewer and the Info tab
    can't drift apart.
    - The Messier checklist, suggestions and image search keep the lean path
      (`load_project_records(with_object_facts=False)`). A test asserts that it
      issues no query on `dso_external_ref`.
    - Catalog numbers are the Messier then NGC designations, otherwise the
      primary one, minus whatever is already the name. Wikipedia is English
      only, lowest `id` first, as in the Planner.
    - "Other objects" are the solve's `project_dso` rows minus the targets. The
      Gallery carries only their distances (`other_distances`). With 200 per
      solve on 456 projects the response was 6.6 MB against 349 KB without, so
      keep that list lean.
  - **The distance ruler** (`components/objects/DistanceRuler.tsx`,
    `lib/distanceRuler.ts`).
    - **Scale:** logarithmic, 100 ly to 10 billion ly, the same on every ruler,
      so rulers compare at a glance.
    - **The shaded band is a size reference** ("Milky Way: about 100,000
      light-years across"), not membership: NGC 2419 belongs to our galaxy but
      lies beyond it, and M 54 lies inside it but belongs to the Sagittarius
      Dwarf.
    - **Rows, top to bottom:** value label, the lane for other objects, then the
      line with the targets. Each row must clear the largest merged marker.
    - **Merging:** markers that would overlap merge into one marker with a
      count. The threshold comes from the measured width and the marker
      diameters, and a second pass merges neighbours whose drawn markers still
      touch.
    - **Estimates:** a single estimate is a hollow ring; a merged marker is
      always filled.
  - **The viewer's details side** turns over only while the slideshow is
    paused.
    - The front face stays mounted while turned, so the picture's attempt
      generations and readiness are untouched.
    - Esc is caught in the Dialog's `onClose` (`escapeKeyDown`) to turn back
      first.
    - Gestures ignore events from interactive descendants, so a link never
      turns the panel.
    - The details panel is the scroll container, with `touch-action: pan-y`:
      a vertical drag scrolls it natively (the browser cancels the pointer),
      while a sideways swipe still steps.
    - The Messier page's entries have no details, so the viewer loads them
      with `projectInfoKey` only once the picture turns over.
  - **The Info tab** is second, after Overview (Fred, 2026-11-15). Tab
    numbers live in `TAB` in `ProjectDetailPage`; links open tabs by name
    (`?tab=info`, `?tab=plate-solve`), never by number.
    - Its query has `staleTime: 0`, and every place that invalidates
      `project-solve` also invalidates the project's info. Sessions edits do
      too, because the imaging summary changes.
    - Removing a source folder invalidates everything a scan or rig change
      does (`invalidateRigDependent`), including the info.
- **The sky chart** (v0.52.0) sits in the Info tab's right column, with a
  full-screen dialog for panning and zooming.
  - **Data:** `frontend/src/data/sky/sky.json` (CC BY-SA 4.0), built by
    `backend/scripts/build_sky_data.py` from five pinned inputs:
    - HYG v4.4 for the stars;
    - Stellarium's modern sky culture for the boundaries;
    - the IAU Catalog of Star Names for the names;
    - d3-celestial 0.7.35 for the figures and name positions.

    Only data with an explicit open licence ships (Fred, 2026-11-14).
    Modern bright-star lists derive from ESA's Hipparcos, which ESA
    licenses CC BY-NC, and the older Yale Bright Star Catalogue is
    copyrighted. Most of HYG's positions are Hipparcos's; 27 of the shipped
    stars are double-star components from the Yale and Gliese catalogues.
    `SOURCES.md` therefore credits ESA. Don't switch back to VizieR-hosted
    catalogues for bundled data.
    - **Stars:** every HYG row to magnitude 6, with identical positions
      merged. A figure vertex snaps to a kept star within 0.01°, and only
      if there's none is the nearest fainter star added (only Mira today).
      HYG has no HIP number for some double stars, such as ξ UMa, so the
      selection can't filter on HIP.
    - **Boundaries:** the B1875 edges are precessed with astropy and sampled
      adaptively against the frontend's linear RA/Dec fill-in. Each shared
      edge is built once and reversed for its other constellation. The
      error budget is 6″ (measured: 3.25″). The previous sparse VI/49
      vertices drew polar boundaries up to 0.44° off, because linear
      fill-in between them doesn't follow a precessed parallel near the
      pole.
    - **Names:** IAU names joined by HIP number, to magnitude 3.5.
      d3-celestial's own name list has non-IAU and wrong names.
    - Serpens keeps two named parts under `Ser`.
    - The file is fetched as an asset (`?url` and `fetch`), not imported as
      JSON, which keeps TypeScript from inferring a type for 213 KB.
  - **Star names** appear on the opened chart only. The magnitude limit is
    3.5 up to a 90° span and 1.5 from 150°, ramping in between: a step
    took a view from 10 names to 98 in one zoom. Names are placed right,
    left, above or below the star. They yield to the picture's reserved
    area (the outline's bounding box, or the whole reticle), its label,
    constellation names, and the dialog's buttons and scale bar
    (`SkyScene.reserved`).
  - **Projection:** stereographic, with north up and east left
    (`rotate([-ra, -dec]).reflectX(true)`). The scale is
    `m / (2 tan(S/4))` for a span S across the shorter side m, with S from
    0.1° to 180°.
  - **Pan and zoom re-centre the projection.** `anchorView` puts the grabbed
    sky point under the pointer exactly wherever geometry allows. It
    searches the circle at the right angular distance for the right
    bearing, then refines locally.
    - Near the poles, some anchors can't be reached while north stays up.
      It then returns the best view, never NaN.
    - A translate-only pan stretches the sky away from the opening view,
      and fixed-pass re-centring fails for points grabbed far from the
      centre. Don't go back to either.
  - **The picture in place:**
    - The Info endpoint sends the stored WCS. The frontend's
      `tanPixelToSky` mirrors `services/object_search.py:_tan_pixel_to_sky`
      (zero-based pixel centres, so the raster's edges are −0.5 and
      W − 0.5).
    - The solve image is drawn through an adaptive mesh.
      - It starts as one cell over the whole picture.
      - A cell splits when any of seven sample points is more than 0.25 px
        off (1 px for cells more than 90° from the view's centre), or when
        its longer edge spans more than 8° on the sky. Splitting stops at
        depth 10 or 1,024 triangles, worst cell first.
      - Without that budget, a wide picture at the edge of a whole-sky view
        grew to 2,791 triangles and about 100 ms per redraw.
      - Splitting happens before culling, and a cell is culled only when
        it is certainly invisible.
      - A small picture is two triangles. Starting from 8 × 8 cells cost
        20–45 ms per redraw at deep zoom.
    - Each triangle is clipped to its edges pushed out 0.6 px. It draws
      only its inverse-mapped source rectangle with
      `drawImage(img, sx, sy, sw, sh, sx, sy, sw, sh)` under
      `dpr × affine`.
    - A single transform through three corners, or a fixed mesh,
      misregisters wide fields: 10 px off-centre, and 80 px at deep zoom.
  - **Boundaries** are stroked as LineStrings, never as Polygons: a
    reversed winding fills the sphere and strokes the clip circle. They are
    filled in at 0.25° in RA and Dec before drawing, so edges that follow
    constant declination don't sag into great circles.
  - **Grid meridians** stop where they would come within 14 px of each
    other; the ones at multiples of 90° reach the pole. Without that,
    polar views show a starburst.
  - **Only what can be seen is generated:**
    - grid lines within the visible radius;
    - boundary segments that can reach the screen (culled before `geoPath`,
      whose adaptive resampling otherwise runs on off-screen arcs at deep
      zoom);
    - figure segments whose projected line crosses the canvas (not just
      those with a star on screen).

    Generating the whole-sphere grid at 0.25° steps cost about 170 ms per
    redraw.
  - **Taps:** a touch release counts as a tap only if the finger stayed
    within 10 px for at most 300 ms with no second finger. Otherwise a drag
    followed by a tap would zoom.
  - **The dialog's elements arrive through MUI's portal** after its first
    commit. Effects that attach listeners or observers must depend on the
    elements (callback refs), not on ref objects, or they never run.
  - **Touch:** default prevention goes on the canvas only. Preventing
    `touchstart` on the container stops iOS Safari from turning taps on the
    tool buttons into clicks.
  - **Lazy loading:** each lazy chunk sits inside `SkyChartBoundary`.
    `React.lazy` keeps a failed import's error, so the copy says "Reload
    the page to try again".
  - **"On the meridian at midnight around …"** is the day on which the
    Sun's GCRS RA is opposite the picture's centre
    (`services/astronomy.py:midnight_meridian_date`), sampled at 12:00 UTC
    each day of the current year. It is the same everywhere.
  - **Checks:** `npm run check:sky` runs the geometry assertions, which
    cover the anchors, the mesh registration cases and the drawing rules.
- **Line fitting** (`components/gallery/LineFitList.tsx`) shows as many items
  as fit in two lines, then a "+N" pill: first items for targets, latest
  runs ("+N earlier") for dates.
  - The ", " separator must sit outside each item's no-wrap span. Inside
    it, the list can't wrap: it measures as one line, is never shortened
    and overflows, clipped.
  - A line counts as the larger of the text's line height and 19 px,
    because the 18 px pill makes small-text lines taller.
- **Missing renditions** show "No preview" everywhere: gallery tiles, the
  project page's main image and its thumbnail strip. A 204 never leaves a
  spinner running.
- **The scratch workspace script** copies the source database with SQLite's
  backup API from a read-only connection. A live database's WAL is
  included, and the source is never written.
  - It gives about a third of the projects framings, made with the real
    renderer.
  - The source must already be at the current schema. A copy at 0067 lost
    its framings to 0068 on the first server start.
- **The nav order:** a route missing from a saved `nav_order` is inserted
  after its nearest default predecessor (`AppShell.tsx:normalizeNavOrder`),
  so new pages don't land at the bottom.
- **The project page:**
  - the status chip beside the title is the status choice;
  - a "Plate solved" pill (filled teal, or a dashed grey outline) opens the
    Plate Solve tab;
  - `MarkdownEditor` puts its edit toggle right after its label, as in
    "Main targets +".

## Messier checklist

Design: [v0.48.0 spec](superpowers/specs/2026-11-09-v0.48.0-design.md).
- **Slots:** 110, from `services/messier.py:MESSIER_NUMBERS`, matched to
  objects through their Messier designations; M 102 is NGC 5866 (v0.45.0).
- **Which project fills a slot:** only active projects with the object
  among their main targets. Projects with a main image come first, then
  the latest valid session date (dated before undated), creation time,
  and id (`order_candidates`).
- **Never rises:** `90 − |latitude − Dec| < −1`, a conservative test with
  a one-degree margin, for the location chosen on the page. It ignores
  the horizon profile.
- **Without a rig,** survey images span `max(1.5 × major axis, 0.15°)`,
  5′ when the size is unknown.
- **Rig view** (v0.49.0, [spec](superpowers/specs/2026-11-10-v0.49.0-design.md),
  "Rig view and the not-imaged ribbon"): with a rig whose field is known,
  survey pictures show the rig's whole view with the sky filled in, the
  frame drawn on it (`RigFieldBox`, `lib/messierFov.ts`).
  - The picture spans `rig_view_field_deg` = max(major, minor × 4/3) / 0.92
    across its 4:3 width. Only 0.05°–30° is supported; outside it, the
    close-up survey picture is shown with the frame drawn to scale
    (`fovGeometry`).
  - "{n}% of the field" is the Planner's `compute_coverage_pct`, shown
    when the object has a size, own pictures included.
  - **Own pictures never get the rig view** (Fred): with "Imaged as: Own
    image" they look as they do without a rig. Their tile has a teal
    border, 4 px (3 px small), round with the tile, around the whole tile
    rather than a letterboxed picture.
  - **The server owns the field.** The thumbnail route takes `rig_id`
    (checklist variant only) and derives the field from the active rig.
    With `render_key`, a mismatch (an equipment edit between loading the
    page and loading a picture) answers 204 `no-store`, never another
    field's pixels.
- **Not imaged:** a corner ribbon on survey pictures of slots not imaged,
  top-left, so it never covers a small central object.
- **In a solved picture:** a slot not imaged whose object lies in one of
  the user's plate-solved pictures (`marks_in_solve`, as in the Gallery's
  search) gets a pill on its tile, a teal outlined box with a dot on the
  map, and a count in the progress line.
- **The progress map** jumps to a box's tile: instant scroll (a smooth one
  used up the highlight), focus, and a 1.5 s ring. It never changes
  "Show"; a box whose tile the filter hides does nothing and keeps the
  default cursor.
- **Survey images** are the `checklist` thumbnail variant: 800 × 600,
  identified by `ChecklistRender` (centre and field quantised, plus a
  render revision). The same `render_key` names the cache row
  (migration 0071), the file and the browser URL, with the workspace key.
  Change the framing rule by bumping `CHECKLIST_FRAMING_REVISION`, never
  by reusing a key.
- **Loading survey images** (`lib/surveyRequestQueue.ts`,
  `MessierSkyImage`):
  - at most three requests in flight for the whole page, nearest the
    visible part first. Browsers allow six connections per server; in
    v0.48.0's first look about 100 long-polled requests from tiles
    scrolled past held all six, and the full-size viewer waited about a
    minute;
  - a tile's first request asks without waiting (`wait_ms=0`), so every
    tile near the view tells the server about its picture at once; while
    the answer is 202 it long-polls (`wait_ms=4000`) at least 1 s apart,
    for 75 s at most. First requests go ahead of polls in the queue;
  - every poll goes through the queue; a 202 releases its place;
  - a tile leaving the 400 px look-ahead cancels its request, and asks
    again with a fresh 75 s budget when it returns;
  - the `IntersectionObserver` root is the page's own scroll box.
    `rootMargin` only grows an explicit root; with the default root the
    scroll box still clips;
  - the browser keeps finished pictures: requests use the default cache
    mode, and the server sends `public, max-age=86400` on 200 and
    `no-store` on 202 and 204. The thumbnail cache's generation (`_g`) is
    in the URL, so clearing the cache in Admin replaces them;
  - a loaded image survives hiding and showing the page and the
    checklist's refetch on each visit. Its identity is the object, the
    render key, the workspace and the cache generation. On a changed
    identity the tile drops its picture at once, and the object URL is
    revoked after the `<img>` is gone, never before: v0.49.0 found a
    revoked URL shown again after a quick rig switch back, which left
    tiles blank for good. A refetch never repeats an in-flight request;
    it only retries tiles that failed. Readiness comes from the image's
    own `onLoad` and resets before paint when the image goes.
- **The server renders the most recently requested picture first**
  (`services/thumbnails.py`, `_MostRecentRequestGate`, all thumbnail
  variants, eight at a time). A request for a picture already waiting
  moves it up; nothing is dropped. A page abandons requests when tiles
  scroll away or the rig changes, but the server can't tell, and in
  arrival order the tiles on screen waited behind that work (Fred's
  report, v0.49.0). Each render's clean-up releases only the slot it
  reserved, never a newer render of the same picture.
- **The header is pinned** inside the page's scroll box. The scroll box's
  `scroll-padding-top` follows the header's measured height, so keyboard
  focus and the viewer's return never leave a tile under it.
  - Container queries on the header choose the layout: three areas from
    1,100 px, a compact form with a smaller map from 950 px, two rows
    below. The map column is fixed to the boxes' width; the legend wraps
    inside it.
  - The header's content is at most 1,552 px, the tile grid's width.
- **`FlipTile` hides the face turned away once the rotation ends**
  (v0.54.1). WebKit doesn't reliably hide positioned, `z-index`ed children
  of a `backface-visibility: hidden` face, so the expand button showed
  mirrored over a flipped card. A `settled` state is cleared on every
  change of `turned` and set by the rotating box's own `transitionend`
  (`transform`). Only a settled, turned-away face is `visibility: hidden`,
  so the face turning in is visible at once and focus moves as before.
  With reduced motion it settles at once. Descendants must not force
  `visibility: visible`: `MessierSkyImage` uses `inherit`.
- **Shared pieces with the Gallery:** `FlipTile` and the viewer. Viewer
  entries have their own key, so two slots showing one project image
  stay distinct.
- **The Planner's project pill** reads `GET /api/project-target-links`
  (active projects' main targets, with names, status and imaging dates).
  Every change to those calls `invalidateProjectLinks`: targets
  (`ProjectDetailPage`, `ProjectPlateSolveTab`), sessions
  (`ProjectSessionsTab`), name or status, retiring and restoring
  (`ProjectDetailPage`), and creating a project (`ProjectsPage`). The
  Planner also refreshes the links each time its card tabs show.
  - Its `select` must be a module-level function. An inline one returned
    a new Map every render and looped the Planner ("Maximum update depth
    exceeded").
- **"Open in Planner"** navigates to `/planner?object=<dso id>`. The
  persistent Planner opens that object's details once its settings have
  loaded, then removes the parameter.

## Frame quality

- Analyze requested catalog subsets in **client-driven batches of 60**. Pending
  IDs, progress/ETA, cancellation between batches and resume are already supported.
  The analysis lock is independent of ingest. Do not introduce a background job
  system without a concrete need.
- `quality_analyzed_at`, not `hfr IS NULL`, marks completion. Star metrics apply
  to lights; median/background apply to every frame type. `ok`, `no_stars`, and
  `unreadable` are distinct outcomes; stamp failures so offline files do not
  retry forever.
  A failed re-analysis reports the failure and preserves the existing
  measurements, status and stamp.
- Any change of effective frame type clears star measurements and the analysis
  stamp, including automatic classification on a same-hash rescan. Compare
  dark-flats after exposure matching. Median, background and their units remain valid.
- Keep `QUALITY_SETTINGS` frozen; changing detection settings makes stored
  measurements incomparable and requires invalidation. `analyze_array` is shared
  with the analyzer. Workers disable GPU and must not call `compute_image_stats`.
- HFR is stored in **pixels**. Convert on read using solved pixel scale, else
  `206.265 × pixel_size_um × binning / focal_length_mm` from the tagged rig;
  leave arcseconds absent if unknown. Multi-rig sorting uses arcseconds.
- Star count varies with PixInsight processing stage/noise floor; do not compare
  it as if raw and registered/calibrated data were equivalent.
- ADU metrics are on a 16-bit-equivalent scale: integer normalization recovers
  counts, while floating XISF values scaled by 65535 are equivalents. Display
  camera full scale from `2^adc_bit_depth − 1`, not the file container's bit depth.
  Source floats do not establish real camera ADU.

## DSO catalog and references

- Reload all treats intentionally skipped sources as normal. A skip with an
  error still warns. The update badge requires an installed version and a
  newer release or query revision. A first download uses the Fetch action.

- Vendor only NightCrate editorial CSVs, not external catalogs. Download sources
  on demand to `APP_DIR/catalogs/`. The Melotte list is NightCrate's own
  transcription of Melotte's 1915 catalogue: no downloadable Melotte table
  exists, and Wikipedia's list is CC BY-SA.
- **VizieR catalogs publish as one commit.** Stage every table of the catalog,
  write its `vizier/publishing/{catalog_id}.json` marker, move the files into
  place, then write `vizier/version.json` atomically and delete the marker.
  The `version.json` write is the commit point. The loader consumes only
  catalogs whose files match their `version.json` sha256 and have no marker,
  so an interrupted publication stays unavailable instead of half-loaded.
  Sharpless and Barnard alone also accept files from before v0.44.0 with no
  entry. GitHub downloads still write `version.json` last.
- **Screen before applying.** Run `catalog_loader.match_review` on every new
  catalog's full download before its first application to any database, and
  turn each confirmed error into a `dso_match_overrides.csv` row. Overrides
  take precedence over matches a catalog or OpenNGC states and reserve their
  designation: LBN 191 is the whole Cygnus Loop, never NGC 6960.
- **Messier and Caldwell cluster and PN distances are cited** (v0.51.0). Those
  rows in `dso_augment.csv` come from:
  - Baumgardt & Vasiliev 2021 for globular clusters;
  - Hunt & Reffert 2023 for open clusters;
  - González-Santamaría et al. 2021 or Chornay & Walton 2021 for planetary
    nebulae;
  - their own papers for a few single objects.

  Each row names its source in `notes`. Further rules:
  - Chance groupings get no distance: M 40, an optical double; M 73, an
    asterism; M 24, a star cloud; and C 37, with three candidate groups.
  - Key rows by the designation that names the measured object. C 50's row is
    `NGC 2244`, because OpenNGC folds NGC 2239 into it. NGC 2237 shares the
    NGC 2244 cluster distance with C 49, so the Rosette reads as one object.
  - Older nebula rows are not yet cited.
  - `tests/test_dso_augment_csv.py` checks the file's shape. When rows change,
    verify them by loading the file twice into a database copy.
- **Redshift estimates start at z = 0.01** (`MIN_HUBBLE_REDSHIFT`, v0.51.0).
  - Below about 3,000 km/s, galaxies' own motions swamp the expansion: NGC 4452,
    a Virgo cluster member at about 55 million ly, read 7.5 million. No
    distance is better than a wrong one. The cut removed 49 estimates.
  - A wrong catalog redshift needs a curated row: IC 3418 (VCC 1217) carries
    z = 0.0896 in OpenNGC and SIMBAD, but NED gives 0.000567. It gets the Virgo
    cluster distance.
- Distance precedence is curated, then 50 MGC, then redshift; augmenters fill
  only NULL distances. Object types and designation catalogs are closed CHECK
  vocabularies: update migrations and loader maps together (0066 added `hh`,
  `aco`, `png` and `wr`, and the types `HH`, `ClG` and `WR*`).
- **One "Emission nebula" type choice** (Fred, 2026-11-03). OpenNGC types
  nearly every emission nebula imagers target as `HII`, and uses `EmN` only
  for 8 nebulae in the Large Magellanic Cloud. The type lists therefore merge
  them: `dso_type_groups.FILTER_TYPE_MERGES` maps `HII` to `EmN` for the
  facets, filters and planner counts (mirrored by `filterTypeCode` in
  `dsoTypeNames.ts`), and a filter naming either code matches both, so saved
  planner filters keep working. Stored types are unchanged; an `HII` object's
  label reads "Emission nebula (HII region)".
- Keep values that aren't an object's own V magnitude or visual size out of
  `mag_v` and `maj_axis_arcmin`: the Wolf-Rayet narrow-band v, ACO's `m10` and
  the LDN area go in the notes. The LDN equivalent diameter is used only for
  the match size gate and never stored.
- Render external-reference chips for `wikipedia`, `simbad`, `ned`, then
  `google` and `google_images`, in server order. Store Wikidata QIDs without
  showing them as user-facing links. Verify Wikidata property IDs against the
  provider rather than trusting old specs.
- **Common names** (v0.45.0).
  - `dso.common_name` is the preferred name only and never holds a comma;
    the object's other names are in `dso_other_name`, in order.
  - **Every catalog name is kept:** the entry's names and those of every
    entry merged into it, in collector order. NightCrate's reviewed list
    (`common_names.csv`) adds names and orders them, its rank 1 being
    preferred, and removes a wrong name only through a `remove` row with
    evidence.
  - `common_name_augmented` is 1 exactly for listed objects. The augment
    file no longer touches names, and it is not an object input.
  - Group rows (`target=group`) name groups with no object of their own and
    never fall back to a member: with Arp off, "Arp 244" is one galaxy's
    designation, which must not take "Antennae Galaxies".
  - `dso_other_name` is catalog-derived (`user_links.CATALOG_DERIVED_TABLES`).
    Any new table referencing `dso` must be classified there, or an alias
    would protect an object from removal like a project link.
  - **Each name needs two independent sources:**
    - SIMBAD;
    - NED;
    - Wikidata or Wikipedia (counted as one);
    - agency, observatory or university pages, astronomical societies,
      published papers and magazines.
    - One organisation counts once, and Fred's decision is recorded as
      `Fred:<date>`. Forums, image-sharing sites and vendors don't count.
    - Names are checked one at a time, as facts; nothing is copied from
      another site's list. Rejected and single-source names are recorded in
      the [names review](superpowers/plans/2026-11-03-v0.45.0-names-review.md).
  - **M 102 is NGC 5866** (Fred, 2026-11-03), through a reviewed `assign`
    override. OpenNGC follows Méchain's 1783 note that M 102 repeated
    M 101.
  - An override on an OpenNGC duplicate row decides where the duplicate goes:
    `assign` moves it to the target; `separate`, or an `assign` whose target
    isn't loaded, drops it. A duplicate row has no data of its own, so it
    never becomes a standalone object.
  - The catalog table's designation and Common name cells show the names on
    hover only. Names inside the grid, a button or an option have no tab
    stop of their own, so Enter keeps opening the row; keyboard users reach
    the other names through the detail panel.
  - Results show other names on hover (`NameWithAlternates`) wherever a
    result's name appears, and as a line in the detail panels. List
    endpoints load `other_names` for the returned page only.
- **Google links are computed per request** (`api/dso.py:_search_refs`) and
  never stored, so `dso_external_ref`'s provider CHECK is unchanged. The query
  is the primary designation plus the preferred common name.
- **One search-key function.** Designation search keys come only from
  `designations.normalize_designation`, used by the loaders
  (`_build_search_key`) and every API search; don't add another normaliser.
  - Structured names keep their signs: `PN G000.0+02.0` and `PN G000.0-02.0`,
    or `MCG+02-05-050` and `MCG-02-05-050`, stay distinct, while padding
    differences (`PN G0.0+2.0`, `MCG-02-05-50`) match.
  - An unsigned MCG zone means `+`, the written convention. Only the repair of
    identifiers stored before 0066 reads it as `-`
    (`canonical_legacy_identifier`), because the old parser dropped the minus
    of tight `MCG-…` tokens.
  - Long names map to the stored prefix: "Melotte 25" finds `Mel 25`, and
    likewise "Collinder", "Herbig-Haro" and "Wolf-Rayet".
  - Partial MCG and PN G queries also try the zero-padded forms the typed
    digits could mean (`designation_search_prefixes`, at most four
    prefixes, built on `normalize_designation`): "MCG-1-2" finds
    MCG -01-02-003 and "PN G 10.8" finds PN G010.8-01.8. Until 2026-11-03
    such partial queries matched nothing.
  - `designations.py` imports nothing from `nightcrate`; `_common` imports
    `loader`, so a normal import from there would loop.
- **Compute constellations in batches.** Collectors leave `constellation`
  empty, and `reconcile.build_object_set` fills them all with one
  `astronomy.constellations_for_coords` call. A per-row astropy call made the
  object build take about 150 s with every catalog on, against 1.2 s batched
  (measured 2026-11-02).
- **Repair checks must settle.** Each `_…_due` check in `loader.py` forces
  the whole object step, so one that stays true rebuilds every catalog
  object on every start. From v0.44.0 until its PR review fixes,
  `_designation_canon_due` did: OpenNGC lists Pease 1's PN G065.0-27.3 on
  M 15, the reviewed `separate` override keeps it off, and with HASH not
  loaded no object claims it. A start with nothing changed took 4.1 s
  instead of 0.27 s (real database, 2026-11-03). The check now skips
  identifiers a match override names.
  - `_primary_designation_due` holds every stored primary name equal to
    its primary designation's display form. MCG primaries were stored as
    "MCG+07-02-016" until 2026-11-03; the first load after the fix renames
    them (22,914 in a real database). A retained inactive object gets the
    same name when its designations are rebuilt.
  - After changing a collector or a check, confirm that a second
    `load_catalogs(force=False)` runs no object step
    (`test_separate_png_override_does_not_repeat_repair`).
- **A bad downloaded row never stops the object step.** An Arp member name
  the parser can't read loads as an anonymous "Arp N" member with a
  warning, and a duplicate row is skipped. Errors in NightCrate's own lists
  still raise; tests guard the shipped files. A `dso_parts.csv` whole whose
  designation already names a collector group (`ldn`, `arp`) is skipped
  with a warning, and the collector's group stays.
- `hash.file_sha256` caches digests in process by resolved path, size,
  mtime, ctime and inode. A file that changes during three reads in a row
  returns its last digest uncached.
- One article/entity may describe several objects; do not enforce cross-DSO
  uniqueness. A partial index on `(dso_id, provider) WHERE language IS NULL`
  supplies the deduplication SQLite's nullable UNIQUE constraint does not.
- **VizieR mirrors.** Six hosts, in order: Strasbourg, Harvard and IDIA
  South Africa over HTTPS, then Tokyo, Beijing and India (Pune) over plain
  HTTP. Fred accepted plain HTTP on 2026-11-03 as a fallback, knowing a
  download could be altered in transit. Mirror availability changes, so
  recheck the list with real downloads before editing `VIZIER_HOSTS`.
  - **Checked 2026-11-01**, during the CDS outage that began about
    2026-10-21: Harvard and IDIA work; Tokyo and Beijing serve plain HTTP
    only; Pune and Moscow time out; `vizieridia.saao.ac.za` fails HTTPS on
    its certificate.
  - **Checked 2026-11-03:** Strasbourg unreachable and Harvard HTTP 502.
    Tokyo and Beijing serve every table NightCrate uses except HASH (V/163),
    and their Sharpless table matches IDIA's byte for byte. Only Strasbourg
    and Harvard carry V/163. Pune times out over both schemes; it uses HTTP,
    which also reaches a host that redirects to HTTPS. `vizier.ast.cam.ac.uk`
    and `vizier.hia.nrc.ca` no longer serve VizieR.
  - **Check every mirror at once first** (Fred, 2026-11-03). Before a table,
    if no check has run in the last hour (`MIRROR_DOWN_S`) or every host is
    marked down, request one Sharpless row (`-out=Sh2,Diam`) from all six
    hosts concurrently: one attempt each, 10 s limit. Hosts that don't
    answer with a valid VizieR TSV are skipped until the hour is up. If none
    answers, nothing is recorded, since the user's own connection is the
    likely cause. A transport error or HTTP 5xx during a download also marks
    that host down. VizieR's "Table or Catalog not found" reply (IDIA,
    Tokyo and Beijing for HASH), a 4xx or a bad body only moves on to the
    next host. This replaced the same day's "try failed mirrors last" rule.
  - **Fail fast.** Make one pass over the available hosts; each gets only the
    shared HTTP client's single retry, with a 10 s connect limit. Stacked
    retries on a dead host once cost about 7 minutes per host.
  - **Plain failure messages.** The Catalogs page names the catalog, the
    failed part of a multi-table catalog, and each mirror's outcome grouped
    by reason ("Strasbourg, Harvard and India are down and South Africa,
    Tokyo and Beijing don't have this table"); the technical text goes to the
    log. Measured live on 2026-11-03: the HASH failure took 15 s, against
    about 45 s trying hosts one by one.
  - **Name the failed mirror's own time** when moving on ("Strasbourg timed
    out after 21 s. Trying the Harvard mirror…"), measured around the host's
    whole download; the progress counter restarts with each message, so it
    always counts the attempt in progress. Harvard has been seen holding a
    connection silent for about 60 s; the 180 s silence limit is kept for
    slow large downloads.
- **Sky images.** Render DSS2 colour images directly from 512 px HiPS tiles.
  Try `HIPS_TILE_SOURCES` in order: CDS alasky, then ESA ESASky. Split each
  nested index at order `k+9`; in the decoded JPEG, `column = iy` and
  `row = ix`, then flip the completed FITS-order output vertically for JPEG.
  Coarsen until a render needs at most 32 tiles, mark timed-out sources down
  for 10 minutes, and keep validated compressed tiles in memory only. Do not
  add a disk tile cache. A render holds its permit until its worker thread
  exits, even after repeated cancellation (see the star-data operation rule).
- **Catalog actions** (fetches, reloads, and adding or removing an optional
  catalog on the Catalogs page) run one at a time; a second returns 409, and
  database create/add/activate/setup are refused while one runs. The page
  polls `GET /api/admin/catalogs/fetch-status` for the step, seconds and bytes
  (`services/catalog_progress.py`); fetchers report through
  `http_client.get`'s opt-in event callback. The catalog load
  stays on the event loop by design (0.1–3.1 s measured on a real-size
  database; the object step took 4.5 s with every optional catalog on,
  2026-11-02); moving it to a thread needs a database-contention policy first.
  The app's connections use SQLite's rollback journal with a 5 s lock wait,
  so a load in a thread could turn a waiting save into an error.
- **Removing a catalog** first prepares the object step with the removal
  (`prepare_removal_step`) and returns 409 if it is blocked, before the
  choice file or any download changes; it runs no dry run. The separate
  removal-preview endpoint keeps its dry run for the dialog's counts.
  Measured 2026-11-03 with every catalog on: preview 3.1 s, removal
  5.1–5.5 s (7.0 s with the earlier second dry run).
- **Sharpless and Barnard on a fresh install** load whenever their files
  appear (the legacy default), but `GET /catalogs/optional` reports them
  `off` until they are chosen, applied or installed, so the page offers Add
  rather than "Files missing". An applied or chosen catalog whose files are
  gone still shows "Files missing".
- **Designation order** uses one natural key (`services/dso_sorting.py`,
  registered as a SQLite function and mirrored in
  `frontend/src/lib/designationSort.ts`): display prefix case-insensitively,
  then each number numerically (M 2 before M 10; ESO 107-2 before 107-010),
  then `id`. With catalogs selected, the list shows and sorts by each
  object's name from those catalogs (`display_designation`), chosen by
  `catalog_rank` (Messier, NGC, IC, Caldwell, then other codes
  alphabetically), then its lowest number; rank only chooses the name and
  never orders rows. A group member with no name of its own in those
  catalogs shows the group's name ("Arp 244"); the planner's catalog filter
  chooses its displayed name the same way. With none selected, the primary
  name. Type and Constellation sort by the labels shown
  (`services/dso_display.py`, kept in step with the frontend maps by a parity
  test).
- The list response carries every designation of each row, in rank then
  natural order, and the groups it belongs to (`part_of`); the table shows
  "Part of" pills, then the other names, beside Designation. Keep the table's
  `sortModel` identity stable (memoized): MUI DataGrid treats a new array as a
  sort change and returns to page 1. Column-menu filters are off
  (`disableColumnFilter`, v0.54.1). They filtered only the current page of
  server results, while the count showed server totals. The page's own
  filters work on the server.
- **Groups ("part of")** are catalog-derived (`dso_group`,
  `dso_group_member`) and rebuilt in each object step. Searching a group's
  name, or its whole's designation or common name, returns its members, and
  catalog filters and facets count members. See the
  [catalog architecture](dso-catalog-architecture.md#groups-part-of).
- OpenNGC names whose catalog has no NightCrate code display their own prefix
  and number ("H 5", "MWSC 3561"), never a synthetic "OTHER"; HCG names map to
  `hickson`. A PGC number fused to the next name by a missing upstream comma
  ("PGC 056771SDSS J…", two OpenNGC rows) is split into both names.
- See [catalog architecture](dso-catalog-architecture.md) for source layering.

## Locations, horizons, and target planning

- `geo_timezone` is coordinate-derived and controls observing nights/astronomy;
  `timezone` is the user's display choice. Remote sites may legitimately differ.
- Opening a saved site keeps its stored `geo_timezone`, which may be a
  correction; look it up again only when the coordinates change.
- Keep `tzdata` as a backend dependency. Windows has no system time-zone
  database, so `ZoneInfo` fails without it. In issue #16, the weather forecast
  and the planner both returned 500 for `Europe/Rome`. Tests using the
  `no_system_tz_database` fixture (in `tests/conftest.py`) hide the system copy
  to simulate Windows. They cover `ZoneInfo`, `tonight_date`, the forecast
  route, and the time-zone list.
- Each location has at least one horizon and exactly one default; at most one
  custom polyline, any number of artificial flat horizons. Last-horizon deletion
  is 422. Location edits **stage horizons**; Save applies atomically, Cancel
  discards. This intentionally differs from immediate project saves.
- Horizon imports accept UTF-8 with or without a byte order mark. An
  automatically estimated Bortle class follows SQM edits until the user
  chooses a class. Editing a saved assignment preserves its horizon until
  the user changes the horizon or location.
- Store raw horizon points in `[0,360)`, never 360. Smoothing is derived, not
  persisted. Display wraps to `[-180,+180]` with virtual south-seam points.
  The chart interpolates both ends on the same circular profile as Planner.
  With 0°/0° and 90°/30° points, south is 20°.
- Duplicate bearings keep their altitude order. Use 0.01° spacing where
  possible and divide tighter gaps evenly before the next bearing or 360°.
  The point editor preserves the full bearing. All three exports use the
  shortest round-tripping bearing in plain decimal notation.
- Visibility samples all active DSOs every five minutes during astronomical
  darkness, then filters in memory. Cache by location/date/horizon and both
  location/horizon update timestamps, for 6 hours; catalog and database
  changes clear the cache (`api/admin.py:_clear_planner_visibility_cache`).
  Empty and NULL sort values always go last.
- **Apparent coordinates, transformed once.** Transit times and altitudes,
  and the five-minute altitude/azimuth grid, use each object's apparent
  (TETE) position at one instant and the apparent sidereal time at each
  sample, with the standard hour-angle formulas. The sky track's transit
  uses the same apparent RA.
  - Until 2026-11-03 the hour angle used the J2000 RA, so transits came out
    56–131 s early (439 s at Dec +85°) and transit altitudes near the
    zenith up to 0.37° low.
  - Checked against a dense astropy AltAz search: transits within 1 s,
    transit altitudes within 0.0002°, grid altitudes within 0.63″.
  - With 45,436 objects, the first Tonight request went from 3.9 s to 1.2 s.
- **Score every item, detail only the page.** The list scores every
  filtered item with `score_values`, sorts and paginates, then runs
  `score_targets` (breakdowns) and `compute_now_status` for the page only.
  Now status covers every item only when it is a sort key. Candidates are
  slotted dataclasses, and only page items become validated
  `PlannerTargetItem`s: in Pydantic 2, `model_construct` measured slower
  than validation. With 45,436 objects (2026-11-03), Tonight went from
  1.43 s to 0.29 s and Anytime from 0.39 s to 0.24 s. See
  [planner scoring](planner-scoring.md#4-combination--weighted-geometric-mean).
- **Filter counts are tonight's.** Once a planner response has loaded, the
  type, catalog and constellation lists count from it, and a value with
  nothing passing counts 0; the catalog-wide `/api/dso/facets` totals are
  only a placeholder before the first response. `PillFilter` hides zero
  counts but keeps a selected value, shown as "(0)". Until 2026-11-03 a
  missing count fell back to the catalog total, so "Emission nebula (8)"
  appeared although all 8 are in the Large Magellanic Cloud.
- **Planner limits show what is applied.** The server never falls back to the
  Settings magnitude and size limits: a missing `max_magnitude` or
  `min_size_arcmin` means no limit, in both modes. Only the visibility-hours
  minimum keeps its Tonight default.
  - Tonight opens with both boxes ticked at the saved slider values (last
    used, else Settings); Anytime opens with both unticked. Each mode keeps its
    own ticks.
  - A magnitude limit passes objects with no magnitude; a size limit drops
    objects with no size. The captions under the ticked boxes say so.
  - Picking or clearing a catalog never changes the limits.
- **No unbounded id lists in planner queries.** With every catalog on, the
  active objects exceed SQLite's variable limit (32,766 in the build tested),
  and a query binding one `?` per object fails with "too many SQL variables".
  Query by the same `active = 1` and coordinate conditions instead, or bind
  only a bounded page of ids. `test_anytime_with_40000_objects` guards this.
  The list reads coordinates and metadata in one such query; chunked id
  lists measured no faster (2026-11-03).
- Moon separation is closest approach during target visibility, not at transit.
  Annual grids use elapsed UTC time between local noons. Look up illumination
  at each following local midnight, including across daylight-saving changes.
  The saved Moon separation initializes the annual chart and new assignments
  with the filter off. Existing assignments restore their saved controls.
  Before comparing a distance-bearing astropy Sun/Moon coordinate with an ICRS
  target, use `astronomy.direction_only`; frame-origin translation otherwise
  corrupts the sky direction. Same-frame Sun–Moon separations are safe.
- Moonrise and moonset are the ones **between that evening's sunset and the
  next sunrise** (Fred, 2026-12-30; before v0.56.0 a 48 h search from midnight
  showed times already past). A time that doesn't occur then is null, and
  `up_at_start` lets Tonight say why (`lib/moonEvents.ts`); Weather leaves it
  out. Without a sunset or sunrise, noon to noon stands in. The Moon's effect on
  dark hours and verdicts comes from `moon_runs`, not from these times.
- **Dense crossing grids are splined** (v0.41.9).
  - **Where:** the 24 h Sun grid in `compute_night_summary` and the 48 h Moon
    grid in `_moon_rise_set`.
  - **How:** exact astropy altitudes at every 10th sample plus the last; a
    `CubicSpline` in elapsed seconds fills the samples between
    (`_spline_altitudes`, called explicitly at those two sites).
  - **Stays exact:** moonless sampling, `moon_altitudes_at`, the Moon polyline,
    the Moon phase and `compute_hourly_astro`.
  - **Before changing the node rule or extending the spline,** keep these
    passing:
    - `tests/test_astronomy_spline.py`: equivalence with exact sampling and
      exact-evaluation counts;
    - the forecast and Tonight equivalence tests in `test_weather_api.py` and
      `test_calculators.py`.
  - **Tolerances:** datetimes within 1 s; unrounded API durations within 2 s;
    everything shown identical.
  - [Spec](superpowers/specs/2026-10-23-forecast-astronomy-speed-design.md).
- `astronomy.tonight_date` rolls site-local time back 12 h. Use its frontend
  mirror `tonightDate` for planner dates/now markers; `todayInTimezone` is an
  ordinary calendar date. Backend annual charts stamp their location-local
  `today`; format UTC-anchored date points with `timeZone: 'UTC'`.
- Planner settings persist through the DB KV store and `usePlannerSettingsSync`.
  Search text and Plan-a-Night date are ephemeral. New persisted fields need
  Python Settings, TS Settings, store, and `buildPayload` entries. Coalesce writes
  and skip no-ops; do not restore browser-only persistence for these fields.
- Calendar drags reorder visible wishlist sections in their existing places
  in the full list. Ties resolve by section ID and a reorder renumbers the list.
- Removing a wishlist favourite cascades to its assignments, dates and notes.
  Every star button removes through `useRemoveFromWishlist`, which confirms
  first when the target has assignments. An unknown count requires a fresh read.
  The client sends the expected count and the server checks it under a write
  lock before deletion. A mismatch refreshes the dialog and requires another
  confirmation. Older clients can omit the count.
- Wishlist chart snaps retain the original `Date`; a pixel→date round trip can
  land 1 ms before a boundary and break range tooltips.
  A snapped crossing positions the marker. Its readout uses the same sampled
  night for the date, hours and Moon data.
- Wishlist drag previews are temporary. Cancel, dropping outside a section
  or dropping an item back where it started restores the previous order. Apply the final
  drop target to the order at drag start. A saved move refreshes both the full
  wishlist and calendar.
- The previewed card is itself a drop target, so releasing over it after it
  moved sections is a normal drop and is saved.
- Planner thumbnails use IntersectionObserver (`rootMargin: '400px'`) to mount
  images near the nested scroll viewport. Native image lazy loading stalled
  below the first viewport here. Keep eager callers eager.
- Score in the backend for Plan-a-Night only. Moon impact combines global sky
  glow and target proximity (default 60/40), with filter-specific sensitivities.
  Nights without astronomical darkness have no score even at a zero-hour
  minimum. The ideal coverage slider uses whole percentage points from 1 to
  500 and displays the saved value.
  Meridian timing uses true transit plus a default 2 h boundary buffer.
- Observability minimum altitude must be at least 10° for the airmass formula.
  Cluster modifiers apply to `OCl`, `GCl`, `*Ass`, not `Cl+N`. Detail-panel
  rig/horizon overrides require a new single-target score; list scores are frozen
  to the list's context. See [planner scoring](planner-scoring.md).

## PHD2 analyzer

- Services parse/measure; `api/phd2.py` owns HTTP/DB. Parse CSV columns by name
  for each section, not position. Use the log's ErrorDescription, not a
  hardcoded ErrorCode map. Empty/DROP positions stay `None`, never zero.
- Pixels are canonical; derive arcseconds from each section's pixel scale.
  When scale is absent, show pixels only. Exclude dither settle intervals from
  quality statistics; retain source timestamps and section boundaries.
- Preserve PHD2 metric conventions: population-standard-deviation RMS,
  corrections-subtracted RA drift, unguided-frame Dec drift, sign-preserving
  peak, and declination-aware polar-alignment error. Backend/viewport math agree.
- For disjoint selections, calculate drift within each uninterrupted run
  and weight each rate by its duration. Calculate polar alignment error
  from the combined Dec rate. Dispersion ellipses and elongation use the
  covariance principal angle `½ atan2(2 cov_xy, var_x − var_y)`.
- Tabs are Section Info, Guiding, Dispersion (guiding sections only), and Data.
  Spectrum/FFT and unguided RA reconstruction were removed as unreliable; do not
  restore them from historical plans.
- Recent files persist in `phd2_recent_files`; the API client owns requests,
  while the lib helper handles legacy localStorage migration/display utilities.
  Export returns the visible section/time range as a PHD2-format log.
  Change the export path together with the parsed log on a successful open.

## Plate solving

**ASTAP**

- Run ASTAP through `asyncio.create_subprocess_exec`; **never pass `-update`**.
  Direct outputs to a temporary directory with `-o` and read the `.ini` sidecar.
  Resolve macOS `.app` executables under `Contents/MacOS/`.
  The ASTAP picker treats a bundle as a selectable file. Standard image
  dimensions come from Width and Height when FITS axes are absent.
- Convert archive/project images, XISF, and FITS whose image is in an
  extension (HDU > 0) to temporary FITS, retaining focal length, pixel size and
  coordinate hints. Ordinary supported files pass directly. Use a fresh buffer
  for each header/dimension/image consumer. Resolve, read and prepare the file
  in worker threads, never on the event loop.
- ASTAP returns bottom-up FITS row order when PNG, JPG/JPEG, or TIF/TIFF files
  are passed through unchanged. Flip `CRPIX2` and the second CD column before
  returning or storing those solves. Archive entries, XISF, and `.pxiproject`
  inputs are converted to temporary FITS and must not be flipped again.
- Corrected solutions, and all ASTAP results without CROTA2, use
  `degrees(atan2(-CD1_2, CD2_2))` for rotation. Unflipped results with CROTA2
  retain ASTAP's value. Migration 0064 applies the same correction and rotation
  rule to existing standard-image project solves.
- ASTAP runs as a step chain under one 180-second deadline that includes file
  preparation:
  - **Near step:** used only when a position is known; `-r 30` and a
    timeout of the smaller of 60 seconds and the remaining time.
  - **Whole-sky step:** `-r 180`. It runs after `no_match` or a step
    timeout, and directly when there is no position.
  - **Field (`-fov`):** the pixel scale × the height of the file ASTAP reads,
    not the sensor's. With no scale, `-fov 0`.
  - **Stopping:** `too_few_stars`, `cancelled`, `error` and the overall time
    limit end the chain. A step whose own limit was the whole remaining
    budget counts as the overall time limit when it times out, even if the
    clock hasn't quite reached the deadline. Windows' timers (about 15.6 ms
    ticks) can fire just before it, which reported "no solution" (v0.54.1).
  - **Retries:** the old `-speed slow` retry is gone; the chain solved 130 of
    143 corpus images against 123.
  - **Results:** the result's `failure_reason` uses the built-in solver's
    vocabulary (`no_match`, `time_limit`, `cancelled`, `too_few_stars`,
    `error`). A result counts as solved only when its WCS is complete:
    CRVAL, CRPIX and all four CD values.
- An ASTAP command-line run with `-fov 0` rewrites the user's `astap.cfg`
  (search field, radius, position, last file), and later runs and the user's
  ASTAP GUI then use those values.
  - Every ASTAP subprocess runs with `HOME` and `XDG_CONFIG_HOME` pointing at a
    fresh temporary folder that holds a copy of the user's `astap.cfg`, so
    their settings apply and are never written. This is verified on macOS.
  - On Windows (`%LOCALAPPDATA%\astap\astap.cfg`, unverified), ASTAP may
    ignore the redirected variables. A guard restores the user's file if a
    solve changed it.
  - Run hand experiments the same way, with a private `HOME`.

**Built-in star data and field ranges**

- The source is the pinned Siril Astrometry Catalogue extracted from Gaia DR3,
  including its sizes and SHA-256 checksums; keep the authority in
  `services/star_catalog/store.py`. Under `APP_DIR/star_catalogs/`, the catalog
  and `version.json` live in `siril-astro-gaia-dr3-1.0.0/`, layer files live at
  `indexes/<layer>.ncidx`, the range manifest is `indexes/ranges.json`, and
  in-progress work lives in `.staging/`.
- Download and import only when the catalog is not installed. Downloads use
  four fixed byte-range pieces, resume each piece only from a validated range,
  then assemble and SHA-256-check a hidden temporary archive before publishing
  it. If a server does not honour ranges, keep piece 1 as the prefix and fall
  back to the resumable single stream. Claiming the single star-data operation
  removes stale staging left by a crashed operation while retaining resumable
  pieces.
  Publish the catalog first and write `version.json` last; its presence is the
  installed marker. An import never reads from inside `star_root()`: check
  containment by filesystem identity, not path spelling (macOS is
  case-insensitive), and reject hard links to the staging destinations. The
  import opens its destination for writing, so an alias would truncate the
  source.
- The star-data operation keeps ownership until its worker threads and network
  tasks have finished, however many times it is cancelled. Wait with
  `core/tasks.py:settle`, which re-raises the cancellation only afterwards.
  - A plain `await` after the first cancellation lets a second one release
    ownership while a thread still writes to staging.
  - Shielding the worker itself is not enough: in Python 3.14 each abandoned
    shield logs "exception in shielded future" when the worker later raises.
    `settle` shields a waiter that never raises (found in v0.43.1). The plate
    solver's ASTAP, native and project-save waits use it too; a project save
    runs its commit, `committed = True` and cleanup as one settled step, so a
    cancel never deletes committed images.
- Store one index file per layer, not per user-facing range. `ranges.json`
  records the ranges the user owns; a layer remains while any remaining
  manifest entry names it. Each layer build runs in one fresh child process and
  keeps all temporary files in its parent-owned staging directory. Never hold
  a file per partition open: a process started from a macOS terminal may open
  only 256 files, while agent shells often allow far more, so a limit failure
  shows only on users' machines. Tests that guard this lower the limit
  themselves. Publish
  layers and the manifest under the solve slot, after `handles.close_all()`, so
  no mapped file is replaced under a reader.
- Build requested ranges one at a time in `FIELD_RANGES` order (Standard
  first), and publish each as soon as its layers are ready, so Standard is
  usable while Narrow fields builds. Weight a range's progress by its layers'
  `estimated_bytes`; build time tracks size (about 16 MB/s per layer). A
  cancel or failure keeps ranges already published. A build request drops
  ranges already built, but a ready range missing from the manifest takes the
  publish-only path. `/status` reports a ready range as `built` before
  considering the operation's current range; remaining requested ranges are
  `building` or `waiting`, each with its own progress.
- Offer two user-facing index choices: recommended **Standard** covers 0.4°–10°
  with q008 through q256, while optional **Narrow fields** covers 0.2°–0.4°
  with q004. Neighbouring layers overlap, and a field near a layer's lower edge
  needs the next smaller layer, so exposing each layer as a separate field range
  would leave gaps near the boundaries.

**Built-in solve**

- Before brightness and spatial selection, reject extraction candidates wider
  than six times the median width of candidates that passed the existing shape,
  PSF and saturation checks. This applies to every extraction profile.
- Quads and verification use one saturation-inclusive detection population.
  - Rejecting stars with clipped cores removed every bright star from
    stretched finals. Verification compares detections with the brightest
    catalog stars, so the true pose of the NA Nebula final scored log-odds
    −208.
  - With the clipped stars kept, it solves in 0.35 s.
  - The corpus and the false-match trials were unchanged.
- Acceptance settings are fixed. Every index search uses `BlindSolverConfig`:
  at least 12 matches, at most 0.2° axis non-orthogonality, and code tolerance
  0.010. The catalog-only position search uses `SolverConfig`: 10 matches and
  3° axis non-orthogonality. Both require `log_odds_threshold = ln(1e18)` and
  three quadrants. Do not loosen any of these values without Fred's decision.
- An early-stopped ambiguity scan is never a solve. If deadline or cancellation
  arrives after a first acceptance but before ambiguity checking finishes,
  return `time_limit` or `cancelled` with no WCS.
- Keep the measured solve order:
  - position and scale: search the index near the position when that field range
    is built, otherwise use the catalog-only position search; if it misses, run
    blind scale-known and then blind unknown-scale;
  - position without scale: run blind unknown-scale, then the catalog-only
    position search if blind misses or cannot run;
  - no position: run blind only, scale-known first when a scale is available,
    then unknown-scale.

  Blind steps require at least one built layer. `ambiguous` and `cancelled` stop
  the sequence.
- Budgets are 20 seconds for a near/catalog step, 10 seconds for blind
  scale-known, 30 seconds for blind unknown-scale, and 60 seconds overall
  including image loading. A step receives the smaller of its budget and the
  remaining overall time. Index steps need 12 detections; catalog-only needs 10.
  Report `too_few_stars` only when the image is below every step that could run.
- When all attempted steps miss, outcome precedence is `field_not_built`, then
  `time_limit` if any search hit its deadline, then `no_match` when all searches
  exhausted their candidates.
- The native solve runs in a worker thread, but that thread retains the single
  solve slot until it actually stops, including after cancellation or request
  teardown. An ASTAP solve is owned the same way:
  - it runs as a task;
  - a cancel or shutdown sets its stop flag and kills the process;
  - no new step starts after the stop, and the flag is checked again
    once a new process exists, since a cancel during the launch has no
    process to kill;
  - the slot is released only when the task has ended, so the temporary
    directory outlives the worker.

  Native solving and star-catalog work are numpy-only and never use the GPU
  backend.
- Solver output uses top-down rows exactly as `pixel_loader` returns them,
  1-based `CRPIX` at `((width + 1) / 2, (height + 1) / 2)`, and CD in degrees
  per pixel. Compute rotation through the shared `rotation_from_cd` rule,
  `degrees(atan2(-CD1_2, CD2_2))`, without normalizing it.

**Results and display**

- Migration 0065 adds `solver` and the native metrics to `project_solve`:
  catalog, detected/matched stars, pixel RMS, log odds, solve path and scale
  stage. Existing rows are `solver = 'astap'`; ASTAP leaves the native metrics
  null.
- Image Analyzer solves are shown without persistence ("Shown here only. The
  file isn't changed."). A solved WCS always overrides the header's in
  annotations, and the annotation query key fingerprints the complete WCS.
  Project solves persist the WCS and object links. Keep these flows distinct.

**Hints**

- The scale hint is a pixel scale, `scale_hint_arcsec` (″/px), never a field
  height. A field computed from the full sensor was 14% wrong for a cropped
  final, and ASTAP's position search failed with it.
- **Precedence:** the request's scale, then the deprecated `fov_hint`, then
  the header (`YPIXSZ`, falling back to `XPIXSZ`, with `FOCALLEN`). Header
  pixel sizes already include binning.
- **Sending hints:**
  - while the user keeps the header choice, the client sends no scale or
    position, so the backend's header rule is the only one;
  - `position: "none"` and `scale: "none"` ignore the header explicitly;
  - rig and manual entries compute physical pixel × binning ÷ focal length.
- **Validation:** RA/Dec only as a finite, in-range pair; scales finite and
  > 0.

**Solve operations**

- **Identity.** Each solve has a client-generated `operation_id` (UUID),
  required on solve, cancel and progress requests. A request without one,
  and a request with an unknown field such as the removed `mode`, gets 422.
- **Cancel** touches only its own ID.
  - A cancel for an ID that hasn't started yet is kept (at most 64, for
    10 minutes). It is checked when the solve claims the slot and again
    before a project commit.
  - Used IDs can't be reused; the last 1,024 are remembered.
- **Progress** returns the finished attempts, the active step, the planned
  steps and the elapsed time. The UI never infers steps from time or text.
- **Lifetime.** The endpoint owns the operation through rendering and
  saving, not just the solver.
  - `begin_commit()` checks for a cancel and closes the cancel window in one
    locked step. A cancel after that returns `cancelled: false`, and the save
    completes.
  - The solve slot is shared with star-data publication.
- **Error detail.** Every error from either solve endpoint (Image Analyzer
  or project) has the detail `{message, failure_reason, attempts}`, never a
  bare string. FastAPI's own request-validation 422s are the exception.
  - **Reasons and statuses:**
    - `invalid_configuration` (422): ASTAP isn't set up, its path is
      invalid, or it can't be started;
    - `read_error` (422): the image can't be resolved, read or converted;
      a missing file adds the hint about a disconnected drive;
    - `busy` (409);
    - `solve_exists` (409);
    - `time_limit` (408);
    - `error` (500), for anything else, including internal invariants.

    Project solves add `invalid_image`, `invalid_wcs` and `render_failed`.
  - **Reading errors.** The solvers wrap failures at their read sites in
    `ImageReadError`, and an ASTAP launch failure in `AstapLaunchError`.
    A plain `ValueError` from a solve is therefore an internal error, not
    a reading error.
  - **Attempts.** An error never carries an attempt with a null outcome. A
    step still open is reported as `cancelled`, `overall_timeout` or
    `error`.

**Project solves**

- **Replace after success.** A replacement (`replace: true`) and a first
  solve both render into `solve/.staging-<operation id>/`. Then, under the
  per-project lock, in one transaction:
  - re-check for a cancel;
  - delete the old row (its objects cascade);
  - insert the new row and its objects;
  - remove any leftover folder for a reused row ID;
  - rename the staging folder to `solve/<new id>/`;
  - commit.
- **Failures and cleanup.**
  - Any failure before the commit, including a failed commit, removes the
    new folders and leaves the old row and images untouched.
  - **After the commit,** while the lock and slot are still held, every
    other entry in `solve/` is removed: older generations, legacy
    top-level images, and staging folders left by a crash. No render can
    be running then, because the solve slot is global.
  - **Delete** removes the row, the generations and legacy images, but
    leaves `.staging-*` folders: a replacement may be rendering into one
    outside the lock.
  - **A render failure saves nothing,** and neither does a failure to
    move the staging folder into place (`render_failed`).
- **Images.** The image route serves the current row's generation, falling
  back to the legacy `solve/<variant>.jpg`. Image URLs carry `?_v=<solve id>`;
  `solved_at` has one-second precision.
- **Main targets** live in `project_target` and survive a replacement.
- **HDU.** A project solve takes HDU 0 only. A FITS whose image is in an
  extension gets a 422 that points to the Image Analyzer.

**Preview route**

- `GET /api/images/preview?path=&hdu=&max_px=` returns a JPEG of the chosen
  image before any solve, for any path `path_resolver` handles.
- **It must look like the project's rendered image.**
  - PNG, JPEG and 8- or 16-bit TIFF are shown as they are.
  - FITS, XISF, float TIFF and project images are normalized by data type
    (`normalize_to_01`; FITS uses the type implied by `BITPIX`/`BSCALE`/`BZERO`).
    They are then stretched only when `resolve_auto_stretch`'s linear test
    says so.
  - This is mirrored in numpy, because the preview runs in concurrent
    threads. A single always-on stretch over-brightened processed finals.
- **Memory.** FITS samples a stride of the memory map before scaling;
  standard images use PIL's reduced decoding; full-decode formats run one at
  a time. A 540 MB XISF final peaked at 2.7 GB, against 5 GB for the
  project render.
- **Caching.** Only encoded JPEGs are cached, within 32 MB, keyed by a stat
  identity taken before decoding:
  - plain files: path, size and mtime;
  - archive entries: the archive's identity plus the member name;
  - project images: the manifest's identity, the image index and the backing
    file's identity.

  Responses carry an ETag with `Cache-Control: no-cache`.

**Solve UI**

- **The panel.** One inline `PlateSolvePanel` sits beside the image: in the
  project tab, and in the Image Analyzer's Identify sidebar.
  - The analyzer host supplies visibility, including the open project viewer.
    With stars installed, a blind solve needs a built field range. Offer to
    build a range or supply a starting position when neither is available.
  - Solving is never modal.
  - The old dialog was removed (Fred, 2026-10-30), together with "From
    Reference Image" and the equipment scale picker.
- **Requests.**
  - Each request's token is bound to its image and HDU; late results,
    progress and callbacks are dropped.
  - Leaving a page, changing the image or hiding the Analyzer route cancels
    the solve. Persistent routes stay mounted with `display: none`.
  - A stale project response refetches the saved solve rather than trusting
    the response.
- **Mount guards under StrictMode.** A hook that clears a mounted flag in an
  effect cleanup must set it again in the effect's setup. Otherwise
  StrictMode's mount → cleanup → mount leaves it false, and every result is
  treated as stale.
- **Setup round trip.** Applied hints and the solver survive a trip to setup
  through a session snapshot and `?tab=plate-solve&solve=&hdu=`. Setup links
  carry `?returnTo=`, which is accepted only as a same-origin app path (no
  `//`, no scheme, no backslash). Admin scrolls to `#plate-solving-stars`.
- **Failure reasons.** Both solvers share one list, and every reason has its
  own title.
  - **"Try again"** follows a cancel, a time limit, an error, a read error,
    a busy slot, a render failure, or a response without a reason. It also
    follows missing stars or ranges once the built-in solver is available.
  - **Every failure** also offers "Change hints", and the other solver when
    it is set up.
  - **Unfinished steps.** A finished step list never shows an unfinished
    step as "Done"; it reads "Stopped".

## Weather: personal imaging verdict

v0.41.9 replaced the 0–100 imaging score with a per-night verdict. The design
and its reasons are in the
[spec](superpowers/specs/2026-10-17-weather-redesign-design.md) and the
[plan](superpowers/plans/2026-10-17-weather-verdict.md). They were revised by the
[forecaster revisions spec](superpowers/specs/2026-10-17-forecaster-revisions-design.md)
(its §11 holds the agreed clarifications) and its
[plan](superpowers/plans/2026-10-17-forecaster-revisions.md). The previous model is
archived in [imaging-quality-model.md](archive/imaging-quality-model.md).

**Verdict and rules**

- **Verdicts:** Go / Uncertain / No / Not enough data, plus Night over. Every
  non-Go verdict has a reason. There is **no blended score anywhere**: not in
  an API field, not as a sort key, not in the UI.
- **Evaluation** is server-side only, in `services/imaging_verdict.py`. The
  frontend never derives a verdict.
- **Rules** live per location in `location_imaging_rules` (1:1, typed, CHECK
  vocabularies).
  - No row means the `attended_session` default preset, and the UI shows
    presets only then.
  - Thresholds are user settings; do not hard-code them into the evaluator.
- **Usable time** (called "clear time" in the code) counts the exact dark
  minutes, for the rules' darkness threshold, that pass every counted check.
  User-facing text says "usable", never "clear", because wind, dew, the Moon
  and precipitation also remove time (2026-10-18).
  - All-night rules apply the fraction ("at least", 1–100%), minimum-hours
    and "longest interruption" tests.
  - Short sessions need one contiguous run.
  - Runs and gaps never bridge non-dark time.
- **Cloud is each model's reported total.** Layers never count, and a missing
  total is unknown, never rebuilt from layers. For ECMWF on Open-Meteo, the
  layers are humidity estimates; they are shown under "For information".
- **Precipitation.**
  - **Chance comes only from the main forecast,** with **one limit** applied
    to every hourly value as reported (Fred, 2026-10-18).
    - Further ahead, the US forecast gives one chance per 6-hour stretch and
      repeats it in each hour.
    - A second "per-period" limit, with hour-or-block classification, was
      built and then removed (spec §11 F3). It couldn't be explained in plain
      words. Do not reintroduce it without a new decision.
  - **The amount** fails only above `rain_amount_threshold_mm`.
  - **"Any model"** (`rain_forecasts`) adds ECMWF's, GFS's and ICON's own
    amounts inside their coverage.
  - **Under `night_off`,** precipitation is judged over the exposure interval
    and acts as a night-level veto. Session states used for the cloud verdict
    exclude it, and displayed states include it.
- **Saved rules were reset by 0059** (Fred, 2026-10-18). The table had never
  shipped, so the new schema starts empty.
- **Missing data.**
  - A known fail beats unknown.
  - Unknowns are evaluated twice: pessimistic passes → Go; optimistic fails →
    No (with an `at_most` or `at_least` bound); otherwise Not enough data.
  - Checks that cannot affect the verdict (cloud/wind/dew/moon outside the
    imaging interval, precipitation outside its interval) are `not_counted`,
    never unknown.
  - **The verdict guarantee:** with rules, intervals and declared coverage
    fixed, replacing a known value with unknown never turns a non-Go into Go.
    `tests/test_imaging_guarantee.py` enforces it. Any new branch must keep
    it, and every Go condition must be a pessimistic pass.
- **Display conditions.** Each hour also carries `conditions`: every enabled
  rule judged regardless of darkness. The hour strip draws its icons from it so
  twilight and outside-imaging hours show the full forecast (Fred, 2026-10-17);
  elapsed hours stay blank. The verdict uses only `checks`.
- **The hour strip is frozen** (Fred, 2026-10-18): its icons, sizing, geometry
  and colours. Data may change what it shows: `disagrees`, which is set only on
  Uncertain nights and only where an expected comparison model's known state
  differs from the primary's, and positions from UTC timestamps for
  fractional-offset zones. Its look may not change. The rendered check
  compares pixels with reference screenshots.
- **Horizon: 14 nights** (Fred, 2026-10-17), the reach of ECMWF cloud. The
  Weather page has a "7-day forecast" tab (default) and an "Outlook" tab for
  nights 8–14, whose far-range hourly cloud changes between runs; a date link
  opens the tab holding that night. The rules editor's "this week" counts cover
  nights 1–7. With more than one forecast ticked, night details show a cloud
  row for each of ECMWF, GFS and ICON, unticked ones marked "Not used for the
  cloud decision"; with one ticked, only that row, plus a "Show each model's
  cloud" toggle.
- **Night-detail hour cells.** A cell fits three characters ("-74", "8.3")
  at 12 px: hour columns are at least 26 px, the hours track grows with the
  number of columns (so the darkness band, which spans the track, stays
  aligned), and a narrower window scrolls the panel sideways. Decimal values
  keep one decimal only while they fit in three characters ("4.5", but "16"
  for 16.1); the night summary and checklist keep the exact figure. Longer
  text ("fair", inches like "1.25") uses 10 px; inches drop the leading zero
  (".02"). Transparency's "no aerosol data" note is in the cell's tooltip.
  On a daylight-saving fall-back night one clock column holds two hours, so
  every column widens to fit two cells. Wind and gusts have a row each even
  when the wind rule is off ("12/34" in one cell couldn't fit). At 28 px
  columns, "16.1" ran into the next hour (Fred, 2026-11-15).
- **Darkness band.** The Tonight card and the night-detail grid draw darkness
  from each night's `darkness_intervals` (exact −6°/−12°/−18° crossings), not
  from the per-hour `darkness_category`: one label per hour hides the half-hour
  twilight stretches (Fred, 2026-10-17).
- **Rest of the night.** A night under way is judged from now on. It shows
  Night over once darkness or the imaging interval has ended (Fred,
  2026-10-17), and stays listed until local noon. The exposure tail after
  darkness is not evaluated, and no wording may imply that exposure has ended.
- **Per-night controls** (session state, never saved) are aware timestamps:
  - "Gear out at" and "Gear in at" bound the exposure (`night_off`);
  - "Imaging from" and "Imaging until" narrow imaging, inside the exposure
    under `night_off`.

  The UI offers only valid combinations. The API returns 422 for invalid ones,
  and the UI resets them. Controls that don't apply (gear under `hours_lost`,
  or nights no longer listed) are ignored and reported back. The night's hours
  always cover the natural span plus any control times.
  The whole-hour grid spans the gear times and every returned hour, including
  hours added by imaging controls.
- **The night anchor** is the display-timezone wall clock: before local noon it
  is the previous date (`tonight_date`, and the frontend `tonightDate`).
- **The darkness setting is independent of the Moon.** The Moon only counts
  when "Moon must be down" is set.

**Data and time**

- **Connection limit** (v0.51.0). Every Open-Meteo request passes
  `connect_timeout=10` (`OPEN_METEO_CONNECT_TIMEOUT_S`). On 2026-11-13 a US West
  server hung on new connections (open-meteo/open-meteo#2329). With the 30 s
  default, one retry made a forecast wait about a minute before falling back to
  the saved one; now a hung server costs about 21 s. Transfers keep the 30 s
  budget, and the retry and fallback are unchanged.
- **UTC everywhere.** Open-Meteo uses one fixed offset per response and ignores
  DST, so every request uses `timezone=GMT` and `timeformat=unixtime`, and
  series are parsed to aware UTC.
  - Legacy cache rows are decoded with their own `utc_offset_seconds`.
  - Rows off the whole-UTC-hour grid are ignored.
  - Display labels come from `ZoneInfo`.
- **Preceding-hour fields.** `precipitation`, `precipitation_probability` and
  `wind_gusts_10m` describe the preceding hour: the value at `T+1h` covers
  `[T, T+1h)`. The other fields are instantaneous at `T`.
- **Complete inputs.** `services/forecast_inputs.py` builds one input per whole
  UTC hour of the night. Each field is resolved from its own timestamp and
  source; a missing source row leaves only that row's fields `None`.
- **Darkness.**
  - `NightSummary.dark_intervals` are the maximal runs at or below
    −18 / −12 / −6°, found from the sampled sun altitude **independently of
    sunset**. This covers polar twilight without a sunset, continuous polar
    night, and two intervals in one night.
  - `darkness_hours`, `moonless_dark_hours`, `deepest_darkness_reached` and
    `no_imaging_window` derive from the intervals.
  - The `DarknessWindow` boundary fields are still chained from sunset; use
    the intervals for any duration.
- **Cloud sources and coverage.**
  - **Declared coverage** (`services/forecast_coverage.py`) decides which
    models are expected for each hour: fetch time + a fixed per-model value,
    capped by the request's own range. It is never derived from which values
    arrived. Missing values inside it are unknown; values outside it are
    informational. It applies to model cloud and to "Any model" amounts. The
    main forecast's own fields always count: missing is unknown.
  - **The rules choose the cloud forecasts** (Fred, 2026-10-18, spec §11
    F4).
    - Users tick one to three of ECMWF, GFS and ICON, with a preferred one.
    - **"Majority for each hour"** (the default) decides each hour's cloud
      check by the ticked models expected at that hour. A tie goes to the
      preferred model, or, beyond its reach, to the first expected ticked
      model in the order ECMWF, GFS, ICON. Unknown votes are bracketed. The
      night is then judged on that one sequence and is never Uncertain from
      disagreement.
    - **A per-night vote was rejected:** two models can each allow a session
      at different hours with no hour most models support. So was a "follow
      the preferred forecast" mode: ticking only that model does the same.
    - **"Show Uncertain"** keeps the comparison rules. All night: a Go/No
      split is Uncertain. Short session: all expected models must share one
      usable window, or the night is Uncertain.
      The checklist describes agreement on the session result in this mode.
      Only a majority comparison can report agreement hour by hour.
    - **Default forecast and missing values, by mode:**
      - **Majority:** `best_match` decides an hour, labelled, only where no
        ticked model is *expected* at that hour.
      - **Show Uncertain:** `best_match` replaces the whole night's primary
        only when no ticked model is *expected* for the night.
      - **In both modes,** a missing expected value is an unknown vote, never
        a substitution. It gives Not enough data only when it could change
        the outcome; under the majority, two known agreeing votes still
        decide the hour.
    - The cloud choice never changes the "Any model" precipitation check.
    - Unticked models still show in night details, marked "Not used for the
      cloud decision".
  - **Sources** follow Fred's decision not to pursue accuracy work. Do not add
    sources, medians or benchmarks without a new decision.
- **Freshness** is tracked per source.
  - "Stale" means past its TTL **and** the refresh failed. A row within its
    TTL is never stale, even when incomplete; its gaps are unknown hours.
  - Rows that are incomplete or from an older contract are refetched at most
    once an hour per location and source, and concurrent requests share the
    refetch. Polling once a minute cannot flood Open-Meteo.
  - A night's staleness counts the main forecast, and the cloud row when it
    was used (a ticked model's cloud, or "Any model" amounts). Model
    metadata never makes a verdict stale.
  - Stale data turns Go, Uncertain and Not enough data into Not enough data;
    a No stays No and shows the forecast's age.
  - The cloud row and its `model_meta` row are written in one transaction
    with the same full-precision `fetched_at`, and are read in one statement.
  - The startup purge keeps 8 days of rows. No main-forecast row at all →
    503.
- **Re-evaluation.** Verdicts are not cached: every request evaluates against
  now.
  - Weather and Tonight poll every 60 s, only while their route is active.
    Persistent routes stay mounted while hidden.
  - On the browser's clock, a result older than 3 minutes, or one whose
    refresh failed, is shown as "Last result: … — not current". The frontend
    never computes a verdict.
- **Context estimates.** Seeing and transparency are labels only
  (good/fair/poor). Their required inputs are explicit, and missing stays
  missing: never a neutral 50.
- **Dew** has one definition: the temperature − dew-point spread, compared
  with the rules' `dew_min_spread_c` whether counted or advisory.
- **"How the verdict works"** comes only from
  `api/weather_methodology.py`: `METHODOLOGY_SUMMARY` ("In one minute") and
  `METHODOLOGY_DETAILS` (Fred, 2026-10-18).
  - The summary stays readable in about a minute.
  - Both use bullets, short tables and `>` callouts, not paragraphs.
  - Both use plain words. The API test bans internal terms such as "period",
    "coverage", "primary" and "fallback".
- **Rules editor hover notes.** Every setting's label carries a one- or
  two-sentence hover note on the label text: no icons, no underline. The
  wording was agreed by Claude and Codex (2026-10-18).
  - **They never block the next field** (v0.55.0, Fred: "really annoying to
    try and then select a field that's where the popup is covering"). A note
    opens after 0.6 s, lets the pointer through (`disableInteractive`),
    closes as soon as its control is used (click, tick or typing) and stays
    closed until the pointer leaves or focus moves on; keyboard focus still
    shows it (`components/weather/RulesEditor.tsx:NoteTooltip`).

## Calculators, settings, and diagnostics

- JD and MJD clocks use the browser's UTC-based Unix time. Temperature
  conversions reject values below absolute zero.

- Calculator math runs server-side. The sidereal clock ticks locally between
  60 s refreshes. Backend `HH:MM` strings are already display-local; pass them
  through without interpreting them as UTC. Render formulas with
  `components/calculators/Math.tsx` (`Inline`/`Block`), which calls KaTeX
  directly. `react-katex` was removed because it pinned KaTeX 0.16. Formulas
  are hard-coded TeX; keep KaTeX's default `trust: false`.
- Pixel Scale, Field of View, File Size and Airmass clear the previous answer
  when validation or the calculation fails. Airmass keeps its last loaded
  reference table visible. A blank manual observation time
  in RA/Dec conversion is invalid. Only "Use current time" sends a null time.
- Clock order persists in DB settings; use single-container dnd-kit sorting
  plus click-to-add. Location-aware calculators declare `aware: true` and share
  `CalculatorLocationBar` / the session-only calculators location store.
- Moon Altitude (Year) reuses `planner_annual_hours.compute_moon_year` and
  `/api/planner/moon-year`; phase dates come from illumination extrema.
- Tonight links to Moon Altitude with a year and Weather with location/date.
  Read and clear URL params. Weather is persistent and loads asynchronously:
  retain `pendingDate` in state until the matching forecast arrives, then apply
  only dates in its range. Declare this effect after default-location selection.
- Cache budgets/clear controls belong in **Admin → Caches**, not Settings.
- **Settings persistence** (v0.51.0, `core/config.py`, `stores/settingsStore.ts`):
  - **Loading** never writes.
    - A stored field that fails validation falls back to its default alone.
    - A failing cross-field rule drops only its own fields: the three
      thresholds when out of order, the minimum altitude, or each negative
      weight. The validator names them in a `cross_field` error's
      `ctx["fields"]`, judged on parsed values.
    - The warning about dropped fields is logged once while the same set
      keeps being dropped. A clean load resets that, so damage that returns
      is reported again.
  - **Saving** is `PATCH /api/settings` with only the changed fields.
    Numeric fields keep drafts while typing and validate on blur or Enter.
    Worker limits are positive whole numbers, with blank meaning automatic.
    - Read, merge, validate and write share one `BEGIN IMMEDIATE`
      transaction, so two saves at once can't break the threshold order
      between them.
    - Only the patch's rows are written. The one exception: a threshold edit
      while the stored trio was dropped writes all three as the user sees
      them.
    - The response always equals the next load. Whole-object `PUT` stays
      for the API page.
  - **The store** sends one request at a time, coalescing later changes.
    - It keeps unconfirmed local choices over each response.
    - On failure it rolls back only fields no later change has touched.
    - `update` resolves `true` or `false` and never rejects.
  - **The Planner** sends only fields that differ from what it last sent.
    It tracks a send version per field, so a failed older save can't erase
    a newer pending one, and a failed field goes out again with the next
    Planner change.
- **Rendered-image caches** (`services/image_cache.py`): rows store the file's
  name, resolved inside today's `APP_DIR` cache folder; legacy absolute paths
  resolve by their name, never at the old location, so a moved app-data folder
  keeps its images. Thumbnails and planner cells share one budget, one lock
  (publication, eviction, clearing, reconciliation and the sweep) and one
  "Clear All", which also deletes recognized cache files without a row and
  leaves unknown files alone. A render that started before a clear never
  publishes after it.
- **The cache folders are shared by every workspace; the files on disk are
  the shared record** (v0.56.0). Each workspace's table is only its lookup.
  Before v0.56.0, switching to B deleted cached pictures of objects only A
  had, which then failed to come back offline.
  - **`reconcile()`** holds the lock across the re-index and the sweep. A
    failed re-index never sweeps.
  - **The sweep** deletes only NightCrate's own `.tmp` files and retired
    variants. Never "not in this workspace's table".
  - **A hit** touches the file's `mtime` before any database await, so the
    file's time is its last use by any workspace.
  - **Eviction and statistics are physical:** every recognised file in
    both folders, oldest `mtime` first. Victims are unlinked in one
    synchronous step, then the caller's rows are deleted. Another
    workspace's row for a removed file is dropped by its next lookup,
    which refetches.
  - **The running physical total follows the file system,** not SQLite:
    it is adjusted right after `os.replace` and `unlink`, even if the row
    write then fails.
  - **The budget is read, never passed or published:**
    `current_budget()` reads the active (unpinned) workspace's stored
    `thumbnail_cache_max_mb`. It is cached against the active identity
    and a revision that settings saves bump, and validated against a
    switch during the read. With no active workspace, or an unreadable
    one, eviction is skipped. A captured or published value raised
    ordering races in plan review (rounds 5–8). The cache-clear endpoints
    write only `thumbnail_cache_generation`, so a clear can't restore an
    old limit.
- Diagnostics middleware records requests. Use `X-Activity` for fetch and
  `_activity` for image URLs; keep an image's activity label stable from file
  open so cache busting does not split request groups.

## Distribution and the installed app

v0.54.0. The design is in the spec
(`docs/superpowers/specs/2026-11-14-v0.54.0-installers-and-updates-design.md`);
these are the constraints and traps found while building it.

- **One backend per app-data folder.** Every backend, `make dev` included,
  takes an OS lock on `APP_DIR/instance.lock`, and `APP_DIR/instance.json`
  says who holds it. The installed app and a source run share
  `APP_DIR`. So with the lock in place, never run them at once against the
  same workspace; the second one refuses with a clear message.
  On Windows the lock is `msvcrt.locking` on byte 0, and another process
  can't even read a locked byte (`PermissionError`). So the lock file is
  sized with `os.fstat`, never read, and any `OSError` while preparing or
  locking means "held". Reading it made a second launch crash instead of
  refusing; the first Windows CI run found it (v0.54.1). Windows releases
  a dead process's lock asynchronously, so a relaunch right after a crash
  can briefly refuse; tests retry for up to 10 s. On Windows the venv's
  `python.exe` is a launcher, so a test stops the holder by the pid it
  reports, not by `Popen.pid`.
- **Workspace activation is one guarded path,**
  `db/workspace_upgrade.initialize_workspace`. It runs at startup, from
  setup, and from Admin. In order:
  1. a marker classification from files only;
  2. SQLite's own journal recovery;
  3. a read-only refusal of newer databases (yoyo's API would create or
     upgrade its tables, so it isn't used for that);
  4. a backup;
  5. migrations;
  6. loaders;
  7. a durable completion record.

  A leftover `backups/upgrade-in-progress.json` marker restores its backup
  unless `nightcrate-workspace.json`'s `completed_upgrade` matches the
  marker's id. **Residual:** versions before v0.54.0 ignore markers; if one
  opens a half-upgraded workspace, its writes are lost when a later version
  restores.
- **Removing a workspace with its folder deletes the whole folder,** so
  `DELETE /api/admin/database?delete_file=true` refuses when the folder
  holds another known workspace (the active one included). For the same
  reason, creating a workspace in a folder that already holds files asks first
  (409 `folder_not_empty`, then `confirmed: true`). New workspaces
  default to the folder *beside* the active one; on Windows a `/`-only
  parent rule once proposed a folder inside it (v0.54.0).
  The Admin dialog warns about original images directly above the button
  that deletes the folder.
- The startup recovery screen uses setup when the active workspace is
  blocked. The Admin dialog uses create then activate when another workspace
  remains open. Both display activation errors.
- **While a workspace is refused, nothing opens its database.**
  `get_db_path()` raises `WorkspaceUnavailable`, which becomes a 409, and
  code that read `config.active_db` itself uses `active_db_path_or_none()`.
  New database openers must use one of the two.
- **Every request is pinned to one workspace** (v0.56.0,
  `api/workspace_pin.py`, `db/session.py`). A switch mid-request used to
  write or delete files in the other workspace's folder.
  - The middleware sets a `ContextVar` pin (path, key, identity).
    `get_db_path()`, `workspace_key()`, `get_projects_root()`, `get_db()`
    and `get_settings()` read it. `asyncio.create_task` and `to_thread`
    copy it, so background work finishes in its own workspace.
  - **Only `active_identity()` and `active_db_path()` ignore the pin**
    (the cache budget uses them). Never read `config.json` for the active
    workspace in request code.
  - **`adopt_workspace()`** sets path, key, identity and the cleared
    problem in one step; activation and setup then re-pin. Calling
    `set_db_path` and then clearing the problem pinned `db_path=None`.
  - **Identity:** the SHA-256 of the folder path and the first
    `_yoyo_migration.applied_at_utc`. It is stable across restarts, and
    differs for a new workspace in the same folder. Every response carries
    `X-NightCrate-Workspace`, except an unpaired device's minimal health
    answer; a request carrying a different identity, as a header or `wsid`,
    gets `409 workspace_changed`. The page then reloads with a one-line
    notice. Requests without it are allowed.
  - **Memory keyed by database ids** (weather cooldowns and locks, solve
    locks, the thumbnail and sky-tile in-flight, gate and backoff maps) is
    keyed by `(workspace_identity(), …)`, not cleared.
- **A switch is refused while work runs** (`_guard_database_change`,
  `api/admin.py`), for create, add, activate and setup:
  - `running_kinds()`;
  - `admitted_work > 1` (admitted, not yet claimed);
  - a second concurrent change.

  Frame analysis counts as running for 20 s after its last batch, because
  the browser drives the batches. The passing path from the guard to
  `adopt_workspace` contains no `await`, so no work can be admitted
  between the check and the switch. `running_activity()`, which awaits,
  runs only when refusing.
- **`with sqlite3.connect(...) as conn` doesn't close the connection.** Use
  `contextlib.closing`. On Windows an open connection blocks `os.replace`
  of the database, so a backup or a restore would fail.
- **Durability:** backups, markers and the workspace file are written with
  `db/durable_fs.py` (fsync of the file and of its directory). Windows has
  no directory fsync; NTFS journaling covers the rename.
- **Hard-linked `nightcrate.db` files are refused,** and symlinked ones are
  resolved: a restore replaces only one directory entry.
- **Child processes:** every pool, standalone process and subprocess is
  registered in `core/child_processes.py`. Shutdown and the shell-EOF
  deadline call `terminate_all()`, which rescans until no child is left,
  with handle-based termination. **uvicorn runs on uvloop** wherever it's
  installed (`uvicorn[standard]`, not Windows), and uvloop's subprocess
  transport exposes no `Popen`. Asyncio children (ASTAP) therefore use a
  POSIX adapter. Tests that run on pytest's standard loop can't see this;
  `test_terminate_all_under_uvloop` covers it.
- **The production entrypoint's stdout is a protocol:** `NIGHTCRATE_STEP`,
  `NIGHTCRATE_ALIVE`, `NIGHTCRATE_READY` and `NIGHTCRATE_LOCKED`, plus
  exit codes 3–6. The shell must keep draining stdout and stderr after
  ready, or the backend blocks once the pipe fills.
- **Port binding:** `choose_port` sets `SO_REUSEADDR` on POSIX
  (`SO_EXCLUSIVEADDRUSE` on Windows). Without it, ports in TIME_WAIT after
  a quit can't be re-bound for a while, so the app would move off 8765 and
  lose its `localStorage` origin.
- **The Host check compares the full `host:port`.** Starlette's
  `TrustedHostMiddleware` ignores the port.
- **The page is served with `Cache-Control: no-cache`** (`serve.py`), as
  are the other unhashed files; `/assets` names carry a content hash. The
  app keeps its origin across updates, so without it the window reused
  the previous version's `index.html`, and with it the old scripts, for a
  tenth of that file's age at download: in Fred's acceptance test, build
  24's backend ran build 21's page (2026-11-15).
- **`APP_DIR/updates.json`, not `config.json`,** holds the update answers,
  because older versions rewrite `config.json` and drop unknown keys.
  Automatic checks run only when the frontend asks and 24 h have passed
  since the last *attempt*. "Check now" and opening the Catalogs section
  still contact GitHub.
  With automatic checks enabled, the visible host refreshes local update
  status every minute so an open window can detect when a check becomes due.
  Admin uses `available_app_version` to name a newer release even after
  Later or Skip this version hides its notice.
- **Minimum OS per platform** (v0.55.0).
  - `release.yml` writes `"min_os"` into a platform's `latest.json` entry,
    from `tauri.conf.json`'s `minimumSystemVersion` (macOS `14.0`, which
    `exiv2`'s Mac builds need). The feed writer is
    `packaging/release_feed.py`.
  - The updater plugin ignores unknown fields in a platform entry
    (`tauri-plugin-updater` 2.14.1, `updater.rs:80`).
  - On an older Mac the backend still shows the notice, with
    `installable` false and `install_blocked` set to the sentence the panel
    shows instead of an install: "This update needs macOS 14 or later."
  - Both checks fail closed. A Mac whose version can't be read gets the
    same refusal. An unreadable `min_os` gets "This update can't be
    checked against this Mac's system version."
  - The shell's `install_inner` refuses on its own too, reading the
    manifest's `raw_json`.
  - Releases from before v0.55.0 have no guard, but no release exists
    yet.
- **The install reservation** (`api/app_activity.py`) is owned by a token;
  the shell renews it while downloading and sets a non-expiring barrier
  just before stopping the backend. `admit_work` guards every
  work-starting route. The decision uses only in-memory signals, with no
  `await` between check and set.
- **The app's version** lives in `VERSION`, `backend/pyproject.toml`,
  `frontend/package.json` and the shell's `Cargo.toml`.
  `tauri.conf.json` reads `frontend/package.json` (it said `0.0.0` until
  v0.54.0), and `release.yml` checks that all four agree.
- **cx_Freeze:**
  - it drops migrations whose file names aren't module names, so
    `freeze.py` copies the migrations folder whole and `check_build.py`
    compares it;
  - on macOS it moves `libmlx.dylib` without `mlx.metallib`, and the first
    GPU call then kills the process;
  - on Linux it rewrites RPATHs, so the frozen files' hashes differ from
    their wheels' `RECORD` entries;
  - `freeze.py` bundles `rawpy` and `exiv2` on macOS and Windows. On Linux
    it excludes both, and `check_build.py` rejects a frozen build containing
    either package or its libraries. The shell self-test calls
    `POST /api/admin/raw-check` (`raw_support.self_check`): Linux expects
    exactly "Raw files can't be read on this computer"; elsewhere it expects
    `available` after decoding an in-memory DNG and reading its EXIF.
    `/api/health` reports `raw_files`;
  - its interpreter leaves SIGPIPE at the default, unlike standard
    Python. A force-quit shell closes the backend's stdin and stdout
    together, and the backend died logging "Shutting down", leaving its
    workers running. `serve.py` ignores SIGPIPE and sends its output to the
    null device when stdin closes; `smoke.py` checks the force-quit case
    on the frozen build.
- **Windows refuses `os.fsync` on a read-only handle** (EBADF). Flush
  through a handle opened for writing; until v0.54.0's update rehearsal,
  every workspace backup and restore failed on Windows this way.
- **Tauri:**
  - on macOS it refuses to run from a path with a symlink in any ancestor
    (`/var` → `/private/var` breaks CI temp folders);
  - `open_devtools` exists only in debug builds or with the
    `test-devtools` feature;
  - the resource path in `tauri.conf.json` is relative to
    `packaging/shell/src-tauri`;
  - the main window's IPC permission is added at runtime for exactly
    `http://127.0.0.1:{port}`;
  - a locked macOS screen suspends WebKit pages, so a local self-test needs
    an unlocked session;
  - the window-state plugin restores a saved size after the window is
    built, whatever it is; the shell resets a too-small main window on
    `Resized`. Calling `restore_state` by hand deadlocked on the plugin's
    lock. Test builds keep their own state file;
  - `on_download` runs on the main thread, where the Save dialog (`rfd`)
    opens; on macOS the finished event never carries the path, so the shell
    remembers the chosen one;
  - only one instance per app ID runs: a second copy hands over to the
    first and exits, so a test build can't start beside an open one.
- **The page in the installed app (WebKit):**
  - it handles the zoom keys itself (`lib/desktopZoom.ts`, through
    `set_webview_zoom`, allowed for the main window only) so it can show
    the level; Tauri's own zoom keys are off;
  - WebKit loads a dropped link when the page *declines* the drop;
    `lib/dropGuard.ts` accepts stray drops and ignores them;
  - dnd-kit stops the click that ends a drag from propagating but doesn't
    cancel it, so a sortable link navigates by itself: a full page load.
    `lib/dragClickGuard.ts` cancels it (the sidebar is the only sortable
    list with links). The guard must end itself: dnd-kit calls neither
    `onDragEnd` nor `onDragCancel` when a touch is cancelled before React
    renders the drag's start, which left every sidebar link dead on a
    tablet (v0.56.0; `check:drag-click`);
  - `<main>` is `position: relative`, or an absolutely positioned hidden
    element escapes it and the whole window scrolls;
  - "Use My Location": on macOS, WebKit fetches a location for a page
    only when the app gives it a location provider; wry doesn't, so the
    page's own request either fails at once or waits forever (WebKit's
    `WebGeolocationManagerProxy::providerStartUpdating`; Codex, confirmed
    with a test app, 2026-11-15). The page calls the shell's
    `current_location` command instead (`shell/src-tauri/src/location.rs`,
    `lib/currentLocation.ts`), which asks Core Location on the main thread,
    so macOS shows its own prompt the first time. It needs the
    `NSLocation…UsageDescription` strings (`Info.plist`) and, under the
    hardened runtime, the location entitlement (`Entitlements.plist`).
    Each failure has its own code and message; the deadline is 2 minutes,
    since it includes the first prompt, and covers the Location Services
    check too. It listens for continuous updates and takes the first reading
    under a minute old: Core Location may first deliver a cached position
    from wherever the computer last was. Windows and Linux answer
    "unsupported" and use the browser's request, which
    `on_permission_request` allows for the backend's page (WebKitGTK
    refuses by default; on Linux it also needs a working GeoClue). An
    ad-hoc signed update counts as a new app, so macOS asks again (seen
    with a rebuilt test app), or may not ask at all, which the page reports
    as no answer (Fred, 2026-11-15);
  - wry asks `on_navigation` about loads inside frames too, so the
    Locations map (`https://www.openstreetmap.org/export/embed.html`) is
    allowed by URL in `links.rs`; anything else from outside still opens in
    the browser.
- **Checks and the merge gate** (v0.54.1).
  - `checks.yml` runs on pull requests, on manual runs
    (`workflow_dispatch`), and on pushes to throwaway `ci/**` branches;
    never after a merge. Merging needs `checks (macos-15)`,
    `checks (ubuntu-22.04)` and `checks (windows-2022)` to pass, with
    branches up to date and administrators exempt (Fred's override).
  - Keep those job names: they are the required contexts. Each is a
    summary job that passes only when every test shard of its system
    succeeded (a failed, cancelled or skipped shard fails it).
  - **Shards** keep each job under 10 minutes (Fred, 2026-11-16): macOS 3,
    Ubuntu 4, Windows 6 parallel jobs. `NIGHTCRATE_TEST_SHARD=i/n` selects
    one; unset, everything runs. `tests/shard_selection.py` keeps a test when
    the SHA-256 of its `xdist_group` name (else its node id) modulo `n`
    picks that shard, so a group stays together. Never use Python's
    `hash()`, which varies per process. Measured on 2026-11-17: 8 minutes
    for the whole run; slowest jobs 7.9 min (macOS shard 1, which also
    lints and builds), 6.6 (Ubuntu) and 7.2 (Windows). Add a shard when
    a system's slowest job nears 10 minutes.
  - The PR is opened last (`finalize-session`), so its run is the one that
    counts. A newer push cancels the older run.
  - Shard 1 alone installs Node and the frontend, runs ruff, format and
    bandit, and builds the frontend. A test that needs the frontend (one
    runs Vite) is marked `requires_frontend`, which pins it, with its whole
    group, to shard 1.
  - pytest runs with `-n logical --dist=loadgroup` and
    `-o faulthandler_timeout=600`, so a hung test prints every thread's
    stack. Tests that share an expensive module fixture (the planner's
    full-year computations) carry one `xdist_group`, so one worker computes
    it once; a session-scoped fixture alone is still recomputed on every
    worker.
  - **Tests must pass on Windows.** Build absolute paths from `tmp_path`,
    never `/data/...` literals (not absolute on Windows, so the API answers
    400 instead of 404). Start fake programs through `sys.executable`
    (Windows won't run an extensionless script). Read text with
    `encoding="utf-8"`. Close every SQLite connection before replacing its
    file. Skip a test on Windows only when the behaviour itself is POSIX-only
    (the execute bit), with the reason; for file modes, assert Windows'
    meaning (readable and writable) rather than skipping. Scripts imported by
    tests import POSIX-only modules such as `resource` lazily.
- **The test database is a per-worker template** (v0.54.1).
  `tests/conftest.py` runs the app's real migration path once per xdist
  worker, with `APP_DIR` redirected, and copies the result for each test
  with `shutil.copyfile`:
  - an unseeded copy for schema tests;
  - a snapshot before each migration from 0064 on, for migration tests
    (`pre_migration_db`). Each test still inserts its own rows and runs the
    real upgrade;
  - a seeded copy for everything else.

  Never hard-link a copy: `initialize_workspace` refuses hard-linked
  files. Building per test cost about 1 s, and about 100 s on Windows,
  where every autocommitted DDL statement writes and deletes a journal
  file. GitHub's runners never finished the suite. A test-only backend
  subclass gives every yoyo connection `journal_mode=MEMORY` and
  `synchronous=OFF` while building templates: yoyo runs each migration on
  a copied connection, so pragmas on the root connection don't reach it.
  - yoyo calls `socket.getfqdn()` for every `_yoyo_log` row, and on
    GitHub's Mac runner one call took 70 s. The app's
    `db/migrations.MigrationSQLiteBackend` overrides `get_log_data` with
    `socket.gethostname()`, so creating a workspace (74 rows) never waits on
    the network; a test checks its fields still match yoyo's. Tests that
    open yoyo directly get a fixed name from `conftest.py`, which replaces
    yoyo's own `socket` reference without touching the `socket` module.
  - `http.server.HTTPServer` looks up its address's network name when it
    binds, so test servers bind without it (`tests/test_serve.py`).
- **Background downloads end with their test, and with the app** (v0.55.0).
  - **What runs in the background:** a sky-tile, thumbnail or HiPS-tile
    miss, and the update check, start a task that outlives the request
    (`_in_flight` maps, `updates._check_task`).
  - **Draining:** each module's `drain_background_fetches()` cancels and
    awaits a snapshot of its tasks, then removes exactly those entries.
    HiPS tiles drain last, because the others await them. Lifespan
    shutdown drains before `child_processes.terminate_all()` and before
    the instance lock is released.
  - **Connections:** the background wrappers open and close their
    aiosqlite connection through `core.tasks.settle`, so a cancellation
    can't interrupt either. aiosqlite 0.22 calls `stop()` without awaiting
    it when cancelled while connecting, which left a worker thread to post
    into a closed event loop.
  - **Tests:**
    - an autouse fixture drains after every test;
    - a test that starts such a download over HTTP uses `AsyncClient`
      over `ASGITransport`, not `TestClient(app)`, whose short-lived loop
      orphaned the task;
    - the fixture fails a test that leaves an aiosqlite worker thread
      alive;
    - `PytestUnhandledThreadExceptionWarning` and
      `PytestUnraisableExceptionWarning` are errors.

    These showed only on CI as "Event loop is closed" annotations (PR #34).
- **Test hooks**, read only when set: `NIGHTCRATE_TEST_STARTUP_DELAY`,
  `NIGHTCRATE_TEST_BUSY_POOL`, `NIGHTCRATE_TEST_BASE_PORT` and
  `NIGHTCRATE_TEST_LAN_NAMES` (fixed LAN names, since CI runners have no
  private address) (backend);
  the `NIGHTCRATE_TEST_*` compile-time options (shell), which
  `release.yml` refuses in release builds.
- **Licences:** `packaging/notices.py` inventories every native file the
  installers ship, fails closed, and renders `licences/` plus a
  per-platform LGPL source archive. The policy and the reasoning behind
  each accepted licence are in `packaging/licence_policy.toml`. The MSVC
  runtime counts as a GPLv3 System Library. GCC runtimes whose exact
  release can't be determined (numpy's and scipy's Linux wheels) are
  flagged; with `--allow-unresolved-gcc`, which release builds pass too
  (Fred, 2026-11-15), they point to upstream GCC's source and carry the
  wheels' own licence files. Vendor builds are treated the same: GNU
  releases are numbered X.Y.0, so scipy's GCC 14.2.1 (a gcc-toolset
  snapshot) has no upstream source to attach.
  - The Linux build runs `apt-get upgrade` before building. The runner
    image can lag Ubuntu's updates, and once Ubuntu supersedes a version
    it stops serving that version's source, so the notices can't ship
    it. Gstreamer's 2026-11-18 security update failed a v0.56.0 build
    this way.
  - Every licence the policy selects needs its text in
    `packaging/licence-texts/`. `fetch_licence_texts.py` derives the list
    from the policy. v0.55.0's installers were never built on GitHub, so
    their missing rules and texts showed up only in v0.56.0's builds.
- **App icon:** the source drawing is `packaging/shell/app-icon.svg`;
  `npx tauri icon app-icon.svg` in `packaging/shell` regenerates the set;
  keep only the seven desktop files already in `src-tauri/icons/` and delete
  the mobile and Windows Store sizes it also writes.
  `frontend/public/favicon.svg` is the same drawing cropped to the rounded
  square.

## LAN mode

v0.56.0. The design is in the spec
(`docs/superpowers/specs/2026-11-22-v0.56.0-lan-mode-design.md`). These are
the constraints and the traps found while building it.

- **Three doors, one app.** `serve.py` runs the loopback door unchanged,
  plus, when `APP_DIR/lan/settings.json` has it on:
  - an **HTTPS door** for paired devices: the same app, wrapped in
    `serve_lan.DoorMarker`;
  - a **setup door:** plain HTTP, a separate small Starlette app
    (`api/lan_setup_app.py`) that physically can't serve the API.

  Which door served a request is the scope key
  `services/lan/runtime.DOOR_SCOPE_KEY`, set by the server, never by
  anything a client sends. `make dev` opens neither LAN door, and
  `runtime.available` is false there.
- **`CoordinatedServer` owns signals and the lifespan.** The extra
  servers never call `serve()`.
  - They start only after the app's lifespan succeeds. Each first gets
    `config.load()` and `lifespan = config.lifespan_class(config)`, which
    `_serve` would normally do; calling `startup()` directly otherwise
    fails. Each extra's failure is isolated and recorded in
    `door_problems`.
  - Shutdown stops admission everywhere first: listeners closed, and
    `connection.shutdown()` on every server. Then the extras drain
    concurrently, then the app's cleanup runs.
  - `handle_exit` forwards `should_exit` and `force_exit`. With LAN open,
    the shell-EOF deadline is 14 s, under the shell's 15 s `STOP_TIMEOUT`.
- **Access rules for the HTTPS door,** in order (`api/lan_access.py`):
  1. **Host:** a certificate name or address with the port, else 400.
  2. **Origin:** on unsafe methods it must be `https://` plus the host,
     else 403.
  3. **Pairing:** a valid `nightcrate_device` cookie, else 401
     `not_paired` or `forgotten`. Public: the page and its assets,
     `/api/health` (answered as just `{"status": "ok"}` for an unpaired
     client, because the full answer can include a workspace problem's
     paths), and `/api/lan/pair`, `/device-status` and `/trust-check`.
  4. **Host-only (403):** everything else under `/api/lan/`, non-GET
     `/api/updates/`, and `/api/app/install-*`.

  The loopback door's `_ExactHostMiddleware` passes LAN-door scopes through.
- **Pairing** (`services/lan/pairing.py`):
  - codes are 6 characters from a 32-symbol alphabet, valid once, for
    10 minutes, with 5 tries; more than 20 failures in 10 minutes closes
    pairing until a new code;
  - codes travel only in request bodies, because diagnostics record query
    strings (and redact `token`);
  - the cookie is `HttpOnly; Secure; SameSite=Strict`, 400 days, renewed
    when `last_used_at` is written, at most hourly. `devices.json` stores
    only a SHA-256 of the secret;
  - re-pairing under a name whose entry sits on an old number replaces
    that entry;
  - forgotten devices are kept 90 days, so their page can say why.
- **Certificates** (`services/lan/certs.py`):
  - **the authority:** P-256, 10 years; basic constraints `ca`,
    `path_length=0`; name constraints (DNS `local` and the private
    ranges), critical;
  - **the server certificate:** P-256, 397 days (Apple's 825-day limit
    applies to every TLS server certificate; its 398-day one only to
    preinstalled roots);
  - **both need SKI/AKI,** and the server certificate needs `ca=False`
    and `digitalSignature`. Python 3.13+'s default context
    (`VERIFY_X509_STRICT`) rejects a server certificate without an
    Authority Key Identifier, and so may strict devices. The sandboxed
    run skipped the handshake tests that would have shown it; run them
    outside the sandbox;
  - **both start a day early** (`CLOCK_ALLOWANCE`), so a device whose clock
    runs behind the computer's accepts a new one. The total lifetimes stay
    at 10 years and 397 days;
  - **common names are cut to 64 bytes,** the X.509 limit, which
    `cryptography` enforces. Devices check the full names in the alternative
    names, never this label;
  - **a server certificate the current authority didn't sign is replaced,**
    even when its names and dates are fine. Those are read from the
    certificate itself, not from a separate record;
  - **an unreadable existing authority is never overwritten:** the doors
    stay closed, and Admin says so. Deleting `APP_DIR/lan/` starts over.
- **Addresses:**
  - `services/lan/addresses.py`: interface addresses come from psutil,
    filtered to the permitted ranges; the primary one comes from a UDP
    `connect` (nothing sent);
  - a computer name with non-ASCII characters is left out, since a
    certificate can't hold it. Devices then use the number;
  - the QR code and Admin show the primary number first;
  - the setup page checks the `.local` name and uses it when it resolves;
  - `watch_addresses` re-issues the server certificate and calls
    `load_cert_chain` on uvicorn's live `config.ssl` within a minute of a
    change, with no restart. One failed check never ends the watch, and a
    failed watcher never blocks shutdown;
  - recording a change only feeds Admin's notice, so a failed save never
    keeps NightCrate or its doors from starting.
- **Changing `devices.json` or `settings.json`** goes through the store's
  `update_devices` and `update_settings`, never a load followed by a save:
  - the plain loaders return an empty default when a file can't be read, and
    saving that would erase every paired device. The update functions wait
    out a brief lock, then raise (Admin says nothing was changed), and keep a
    damaged file as `<name>.unreadable-*.json`;
  - each holds a thread lock for the whole read, change and save, in one
    worker call. An asyncio lock isn't enough: cancelling a request releases
    it while the worker is still writing, which once let a forgotten device
    come back.
- **Failed requests are shown through `lib/errorText.ts`.** `ApiError.message`
  is the raw response body, so showing it puts JSON on screen when the
  server's detail is structured.
- **The setup page detects iPads by `Macintosh` plus touch.** iPhone user
  agents contain "like Mac OS X", so `/Mac OS X/` with touch matched
  iPhones.
- **Linux plus touch counts as Android.** Samsung Internet (10.1" and
  larger) and Chrome (premium tablets) request desktop sites, so they report
  `X11; Linux` without `Android`. A Samsung tablet got the Mac steps in
  Fred's acceptance test (2026-12-29). Linux without touch gets the Linux
  steps, so a Linux laptop with a touchscreen opens on Android and needs the
  Linux tab. `lib/deviceName.ts` has the same rules.
- **The frontend gate** is `lib/startup.ts` `startupView(health,
  device)`. Nothing protected, such as thumbnail stats, settings or the
  router, runs until it says `app`, so an unpaired device never loops on
  401s. Paired devices see update notices as information only, and none of
  the host-only actions.
- **Restart** (Admin, installed app): the frontend reserves through the
  install reservation, which refuses while work runs. The shell's
  `restart_app` then takes the barrier, stops the backend and calls
  `app.restart()`. Install and restart share one `LifecycleGuard`.
- **Licence notices:** `cryptography`'s single native file embeds OpenSSL
  and Rust crates.
  - Its `[[bundled_native]]` rule lists them under `embedded`, with
    versions, and stores each crate's own licence file under
    `packaging/licence-texts/cryptography-50.0.2/`.
  - `reviewed_version = "50.0.2"` makes the notices check fail on any
    upgrade, until the list is reviewed again.
  - Build-only and proc-macro crates aren't listed.
- **Tests:**
  - the socket, handshake and subprocess tests skip only when binding is
    denied (sandbox), and run in review;
  - helper threads are daemons, stopped in `finally`: one failing test
    once kept the interpreter alive.
