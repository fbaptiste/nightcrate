"""Tests for the directory-scan ingest pipeline (v0.40.0).

Two layers:
  * Pure helpers (classification, stack detection, session formation) — no DB.
  * End-to-end API flow against a temp folder of synthetic FITS files: folder
    binding, ingest, idempotent re-ingest, catalog summary/frames, partial
    equipment (NULL FKs), and master routing to processed_image.
"""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits
from httpx import ASGITransport, AsyncClient

from nightcrate.db.session import get_db
from nightcrate.main import app
from nightcrate.services.ingest_classify import (
    CATEGORY_LOG,
    CATEGORY_OTHER,
    CATEGORY_PROCESSED,
    CATEGORY_PXIPROJECT,
    CATEGORY_SUB,
    classify_extension,
    classify_frame,
    is_stack,
)
from nightcrate.services.ingest_scanner import (
    parse_image_file,
    scan_directory,
)
from nightcrate.services.ingest_sessions import observing_night
from nightcrate.services.ingest_sessions import observing_window_utc as _observing_window_utc
from tests.rig_setup_fixtures import make_equipment, make_rig

# ── Pure: extension classification ───────────────────────────────────────────


class TestClassifyExtension:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("M31_Ha_001.fits", CATEGORY_SUB),
            ("frame.fit", CATEGORY_SUB),
            ("frame.fts", CATEGORY_SUB),
            ("stack.xisf", CATEGORY_SUB),
            ("final.tif", CATEGORY_OTHER),
            ("export.png", CATEGORY_OTHER),
            ("readme.md", CATEGORY_OTHER),
            ("PHD2_GuideLog_2026-03-07.txt", CATEGORY_LOG),
            ("Autorun_Log_2026.txt", CATEGORY_LOG),
            ("session.autofocus", CATEGORY_LOG),
        ],
    )
    def test_extension(self, name, expected):
        assert classify_extension(name) == expected

    def test_pxiproject_dir(self):
        assert classify_extension("MyProject.pxiproject", is_dir=True) == CATEGORY_PXIPROJECT
        assert classify_extension("MyProject.pxiproject", is_dir=False) == CATEGORY_PXIPROJECT


class TestScanReport:
    def test_reports_unlisted_unreadable_and_skipped_paths(self, tmp_path, monkeypatch):
        hidden = tmp_path / ".stash"
        hidden.mkdir()
        project = tmp_path / "Session.pxiproject"
        project.mkdir()
        unlisted = tmp_path / "offline"
        unlisted.mkdir()
        unreadable = tmp_path / "bad.fits"
        unreadable.write_bytes(b"bad")
        original_iterdir = Path.iterdir
        original_stat = Path.stat

        def iterdir(path):
            if path == unlisted:
                raise PermissionError("not allowed")
            return original_iterdir(path)

        def stat(path, *args, **kwargs):
            if path == unreadable:
                raise PermissionError("not allowed")
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "iterdir", iterdir)
        monkeypatch.setattr(Path, "stat", stat)

        report = scan_directory(str(tmp_path))

        assert report.root_error is None
        assert report.unlisted_dirs == [(str(unlisted), "PermissionError: not allowed")]
        assert report.unreadable_files == [(str(unreadable), "PermissionError: not allowed")]
        assert report.skipped_dirs == [str(hidden), str(project)]


# ── Pure: frame classification + stack detection ─────────────────────────────


class TestClassifyFrame:
    @pytest.mark.parametrize(
        ("imagetyp", "expected"),
        [
            ("LIGHT", "light"),
            ("Light Frame", "light"),
            ("DARK", "dark"),
            ("FLAT", "flat"),
            ("BIAS", "bias"),
            ("Bias Frame", "bias"),
        ],
    )
    def test_light_dark_flat_bias(self, imagetyp, expected):
        route, frame_type, _basis = classify_frame({}, {"IMAGETYP": imagetyp})
        assert route == CATEGORY_SUB
        assert frame_type == expected

    def test_flat_dark(self):
        route, frame_type, _basis = classify_frame({}, {"IMAGETYP": "FlatDark"})
        assert route == CATEGORY_SUB
        assert frame_type == "dark_flat"

    def test_unknown_imagetyp(self):
        route, frame_type, _basis = classify_frame({}, {"IMAGETYP": "Whatever"})
        assert route == CATEGORY_SUB
        assert frame_type == "unknown"

    def test_missing_imagetyp(self):
        route, frame_type, _basis = classify_frame({}, {})
        assert route == CATEGORY_SUB
        assert frame_type == "unknown"

    # --- IMAGETYP absent entirely (smart scopes: DWARF, ZWO Seestar) ---
    #
    # Verified against a DWARF mini folder: a light carries OBJECT / RA / DEC /
    # EXPTIME / FILTER, while its dark and flat carry only structural keywords
    # plus BAYERPAT. Nothing anywhere writes IMAGETYP.

    _DWARF_LIGHT_META = {
        "exposure_time": 60.0,
        "object_name": "HD 200178",
        "ra": 315.1261,
        "dec": 43.56413,
        "filter_name": "Duo-Band",
    }

    def test_on_sky_header_without_imagetyp_is_a_light(self):
        route, frame_type, _basis = classify_frame(
            self._DWARF_LIGHT_META,
            {"BAYERPAT": "RGGB"},
            filename="HD 200178_60s60_Duo-Band_20260901-204952011_38C.fits",
        )
        assert route == CATEGORY_SUB
        assert frame_type == "light"

    def test_on_sky_evidence_outranks_a_misleading_filename(self):
        """A light of "Dark Horse Nebula" must not read as a dark."""
        route, frame_type, _basis = classify_frame(
            self._DWARF_LIGHT_META | {"object_name": "Dark Horse Nebula"},
            {},
            filename="Dark Horse Nebula_60s_20260901-204952_38C.fits",
        )
        assert route == CATEGORY_SUB
        assert frame_type == "light"

    def test_coordinates_alone_are_on_sky_evidence(self):
        route, frame_type, _basis = classify_frame(
            {"exposure_time": 60.0, "ra": 315.1261, "dec": 43.56413},
            {},
            filename="20260901-204952011_38C.fits",
        )
        assert frame_type == "light"

    @pytest.mark.parametrize(
        "filename,expected",
        [
            ("dark_exp_60.000000_gain_60_bin_1_39C_stack_1.fits", "dark"),
            ("flat_gain_2_bin_1_ir_1.fits", "flat"),
            ("Light_M31_10.0s_IRCUT_20260101-201500.fit", "light"),
            ("Dark_10.0s_20260101-201500.fit", "dark"),
            ("bias_gain_100_bin_1.fits", "bias"),
            ("darkflat_2.2s_gain_100.fits", "dark_flat"),
            ("dark_flat_2.2s_gain_100.fits", "dark_flat"),
            ("flat-dark-2.2s.fits", "dark_flat"),
        ],
    )
    def test_filename_token_when_header_is_silent(self, filename, expected):
        route, frame_type, _basis = classify_frame({}, {"BAYERPAT": "RGGB"}, filename=filename)
        assert route == CATEGORY_SUB
        assert frame_type == expected

    def test_no_exposure_is_not_a_light(self):
        """Pointing keywords without a real exposure are not enough."""
        route, frame_type, _basis = classify_frame(
            {"object_name": "HD 200178", "ra": 315.1261, "dec": 43.56413},
            {},
            filename="something.fits",
        )
        assert frame_type == "unknown"

    def test_zero_exposure_is_not_a_light(self):
        route, frame_type, _basis = classify_frame(
            self._DWARF_LIGHT_META | {"exposure_time": 0.0}, {}, filename="x.fits"
        )
        assert frame_type == "unknown"

    def test_unrecognized_filename_stays_unknown(self):
        """Never guessed at — the catalog surfaces it for correction instead."""
        route, frame_type, _basis = classify_frame({}, {}, filename="IMG_4021.fits")
        assert route == CATEGORY_SUB
        assert frame_type == "unknown"

    def test_filename_is_never_consulted_when_imagetyp_exists(self):
        """A header type always wins, even against a contradicting filename."""
        route, frame_type, _basis = classify_frame(
            {}, {"IMAGETYP": "DARK"}, filename="light_something.fits"
        )
        assert frame_type == "dark"

    def test_token_must_lead_the_filename(self):
        """A type word buried mid-name is not a classification signal."""
        route, frame_type, _basis = classify_frame(
            {}, {}, filename="NGC7000_shot_through_flat_clouds.fits"
        )
        assert frame_type == "unknown"

    def test_stack_by_ncombine(self):
        assert is_stack({}, {"IMAGETYP": "Light", "NCOMBINE": "25"}) is True
        route, _, _basis = classify_frame({}, {"IMAGETYP": "Light", "NCOMBINE": "25"})
        assert route == CATEGORY_PROCESSED

    def test_stack_by_stackcnt(self):
        assert is_stack({}, {"STACKCNT": "40"}) is True

    def test_stack_by_master_imagetyp(self):
        assert is_stack({}, {"IMAGETYP": "Master Flat"}) is True
        route, frame_type, _basis = classify_frame({}, {"IMAGETYP": "Master Flat"})
        assert route == CATEGORY_PROCESSED

    def test_single_frame_not_stack(self):
        assert is_stack({}, {"IMAGETYP": "Light", "NCOMBINE": "1"}) is False
        assert is_stack({}, {"IMAGETYP": "Light"}) is False


# ── Pure: session formation ──────────────────────────────────────────────────


class TestSessionFormation:
    def test_evening_and_predawn_same_night(self):
        # 22:00 and 02:00-next-day belong to the same observing night.
        a = observing_night("2026-03-15T22:00:00+00:00", "UTC")
        b = observing_night("2026-03-16T02:00:00+00:00", "UTC")
        assert a == b == "2026-03-15"

    def test_afternoon_starts_new_night(self):
        # Noon is the boundary: 11:00 belongs to the prior night, 13:00 to the new.
        assert observing_night("2026-03-16T11:00:00+00:00", "UTC") == "2026-03-15"
        assert observing_night("2026-03-16T13:00:00+00:00", "UTC") == "2026-03-16"

    def test_timezone_shifts_night(self):
        # 04:00 UTC in Phoenix (UTC-7) is 21:00 the previous evening → prior night.
        night = observing_night("2026-03-16T04:00:00+00:00", "America/Phoenix")
        assert night == "2026-03-15"

    def test_invalid_tz_falls_back_to_utc(self):
        assert observing_night("2026-03-15T22:00:00+00:00", "Not/AZone") == "2026-03-15"

    def test_observing_window_utc_uses_site_offset(self):
        # Local noon-to-noon in the site tz, converted to UTC — NOT a literal
        # noon-UTC stamp (the old bug). Phoenix is UTC-7 → local noon = 19:00 UTC.
        start, end = _observing_window_utc("2026-03-15", "America/Phoenix")
        assert start == "2026-03-15T19:00:00+00:00"
        assert end == "2026-03-16T19:00:00+00:00"

    def test_observing_window_utc_defaults_to_utc(self):
        start, end = _observing_window_utc("2026-03-15", None)
        assert start == "2026-03-15T12:00:00+00:00"
        assert end == "2026-03-16T12:00:00+00:00"

    def test_observing_window_utc_bad_zone_falls_back(self):
        start, _ = _observing_window_utc("2026-03-15", "Not/AZone")
        assert start == "2026-03-15T12:00:00+00:00"


# ── Scanner + worker (no DB) ─────────────────────────────────────────────────


class TestScanner:
    def test_scan_skips_hidden_and_classifies(self, tmp_path: Path):
        (tmp_path / "sub").mkdir()
        (tmp_path / ".hidden").mkdir()
        (tmp_path / "sub" / "light.fits").write_bytes(b"x")
        (tmp_path / "notes.txt").write_text("n")
        (tmp_path / ".secret.fits").write_bytes(b"x")
        (tmp_path / "Proj.pxiproject").mkdir()
        (tmp_path / ".Hidden.pxiproject").mkdir()

        entries = {e.name: e for e in scan_directory(str(tmp_path))}
        assert "light.fits" in entries
        assert entries["light.fits"].category == CATEGORY_SUB
        assert entries["Proj.pxiproject"].category == CATEGORY_PXIPROJECT
        assert entries[".Hidden.pxiproject"].category == CATEGORY_PXIPROJECT
        # Hidden file/dir excluded; pxiproject not descended into.
        assert ".secret.fits" not in entries
        assert all(
            not e.name.startswith(".") or e.name.endswith(".pxiproject") for e in entries.values()
        )

    def test_scan_walks_inside_a_zip(self, tmp_path: Path):
        """A source folder may live inside an archive; entries get :: virtual paths."""
        import zipfile

        staged = tmp_path / "staged"
        (staged / "lights").mkdir(parents=True)
        (staged / "calib").mkdir()
        _write_fits(staged / "lights" / "light_001.fits", imagetyp="LIGHT", filt="Ha")
        _write_fits(staged / "calib" / "dark_001.fits", imagetyp="DARK")
        (staged / "notes.md").write_text("hi")
        (staged / ".hidden.fits").write_bytes(b"x")

        archive = tmp_path / "night.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for f in sorted(staged.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(staged).as_posix())

        entries = {e.name: e for e in scan_directory(str(archive))}
        assert set(entries) == {"light_001.fits", "dark_001.fits", "notes.md"}
        assert entries["light_001.fits"].path == f"{archive}::lights/light_001.fits"
        assert entries["light_001.fits"].category == CATEGORY_SUB
        assert entries["notes.md"].category == CATEGORY_OTHER
        assert entries["light_001.fits"].size_bytes > 0

        # A directory *within* the archive scopes the walk.
        sub = {e.name for e in scan_directory(f"{archive}::lights")}
        assert sub == {"light_001.fits"}

    def test_parse_entry_inside_zip_matches_the_loose_file(self, tmp_path: Path):
        """Same bytes, same content hash — archived or not."""
        import zipfile

        loose = tmp_path / "frame.fits"
        _write_fits(loose, imagetyp="LIGHT", filt="Ha")
        archive = tmp_path / "night.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(loose, "sub/frame.fits")

        direct = parse_image_file(str(loose))
        zipped = parse_image_file(f"{archive}::sub/frame.fits")

        assert zipped["error"] is None
        assert zipped["content_hash"] == direct["content_hash"]
        assert zipped["size_bytes"] == direct["size_bytes"]
        assert zipped["raw_header"]["IMAGETYP"] == direct["raw_header"]["IMAGETYP"]

    def test_parse_missing_zip_entry_is_a_recorded_error(self, tmp_path: Path):
        import zipfile

        archive = tmp_path / "night.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("a.txt", "x")
        result = parse_image_file(f"{archive}::nope.fits")
        assert result["error"] is not None
        assert "path" in result

    def test_scan_missing_dir_returns_empty(self, tmp_path: Path):
        report = scan_directory(str(tmp_path / "nope"))
        assert report.entries == []
        assert report.root_error is not None

    def test_parse_image_file_reads_header_and_hash(self, tmp_path: Path):
        path = tmp_path / "frame.fits"
        data = np.full((8, 8), 7, dtype=np.uint16)
        hdu = fits.PrimaryHDU(data)
        hdu.header["IMAGETYP"] = "LIGHT"
        hdu.header["EXPTIME"] = 120.0
        hdu.header["FILTER"] = "Ha"
        hdu.writeto(path)

        result = parse_image_file(str(path))
        assert result["error"] is None
        assert len(result["content_hash"]) == 64  # sha256 hex
        assert result["raw_header"]["IMAGETYP"] == "LIGHT"
        assert result["meta"]["frame_type"] == "light"
        assert result["meta"]["exposure_time"] == "120.0"

    def test_parse_image_file_records_error(self, tmp_path: Path):
        bad = tmp_path / "broken.fits"
        bad.write_bytes(b"not a real fits file")
        result = parse_image_file(str(bad))
        assert result["error"] is not None
        assert "content_hash" not in result


# ── End-to-end API ───────────────────────────────────────────────────────────


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


_PIXEL_SEED = __import__("itertools").count(1)


def _write_fits(
    path: Path,
    *,
    imagetyp: str,
    filt: str | None = None,
    exptime: float = 300.0,
    extra: dict | None = None,
) -> None:
    # Unique pixel data per file so each gets a distinct content hash (real subs
    # are never byte-identical; identical data would correctly dedupe on hash).
    data = np.full((8, 8), next(_PIXEL_SEED), dtype=np.uint16)
    hdu = fits.PrimaryHDU(data)
    hdu.header["IMAGETYP"] = imagetyp
    hdu.header["EXPTIME"] = exptime
    hdu.header["GAIN"] = 100
    hdu.header["CCD-TEMP"] = -9.8
    hdu.header["SET-TEMP"] = -10.0
    hdu.header["XBINNING"] = 1
    hdu.header["YBINNING"] = 1
    hdu.header["INSTRUME"] = "ZWO ASI2600MM Pro"
    hdu.header["TELESCOP"] = "Celestron C11"
    hdu.header["DATE-OBS"] = "2026-03-15T23:30:00"
    hdu.header["OBJECT"] = "Tulip Nebula"
    if filt is not None:
        hdu.header["FILTER"] = filt
    for k, v in (extra or {}).items():
        hdu.header[k] = v
    hdu.writeto(path, overwrite=True)


def _xisf_pair(seed: int = 0) -> tuple[bytes, bytes]:
    from tests.test_xisf_io import _make_xisf

    raw = (np.arange(16, dtype=np.uint16) + seed).tobytes()
    checksum = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    good = _make_xisf(4, 4, 1, "UInt16", raw, checksum=checksum)
    damaged = bytearray(good)
    damaged[-1] ^= 1
    return good, bytes(damaged)


async def _bind_folder(client: AsyncClient, project_id: int, path: str | Path) -> dict:
    response = await client.post(f"/api/projects/{project_id}/folders", json={"path": str(path)})
    assert response.status_code == 201, response.text
    return response.json()


async def _uncataloged(client: AsyncClient, project_id: int) -> dict:
    response = await client.get(f"/api/projects/{project_id}/catalog/uncataloged")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def imaging_folder(tmp_path: Path) -> Path:
    """A folder mimicking a real capture layout (folder names are decoys)."""
    folder = tmp_path / "Tulip"
    (folder / "raw" / "H").mkdir(parents=True)
    (folder / "calibration" / "darks").mkdir(parents=True)
    (folder / "calibration" / "flats").mkdir(parents=True)
    (folder / "masters").mkdir(parents=True)

    _write_fits(folder / "raw" / "H" / "light_001.fits", imagetyp="LIGHT", filt="Ha")
    _write_fits(folder / "raw" / "H" / "light_002.fits", imagetyp="LIGHT", filt="Ha")
    # A dark mislabeled into a folder called "darks" but IMAGETYP is authoritative.
    _write_fits(folder / "calibration" / "darks" / "dark_001.fits", imagetyp="DARK")
    _write_fits(folder / "calibration" / "flats" / "flat_001.fits", imagetyp="FLAT", filt="Ha")
    # A master stack routes to processed_image.
    _write_fits(
        folder / "masters" / "master_ha.fits",
        imagetyp="LIGHT",
        filt="Ha",
        extra={"NCOMBINE": 25},
    )
    # Non-image files.
    (folder / "PHD2_GuideLog_2026-03-15.txt").write_text("guiding\n")
    (folder / "notes.md").write_text("hello\n")
    (folder / "MyProject.pxiproject").mkdir()
    return folder


async def _make_project(client: AsyncClient, name: str = "Ingest Test") -> int:
    resp = await client.post("/api/projects", json={"name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


class TestFolderBinding:
    async def test_add_folder_refreshes_auto_sessions_once(self, client, tmp_path, monkeypatch):
        from nightcrate.api import ingest as ingest_api

        folder_path = tmp_path / "add-refresh"
        folder_path.mkdir()
        pid = await _make_project(client, "Add refresh")
        original_refresh = ingest_api.refresh_auto_sessions
        calls = 0

        async def counted_refresh(*args, **kwargs):
            nonlocal calls
            calls += 1
            return await original_refresh(*args, **kwargs)

        monkeypatch.setattr(ingest_api, "refresh_auto_sessions", counted_refresh)
        response = await client.post(
            f"/api/projects/{pid}/folders", json={"path": str(folder_path)}
        )

        assert response.status_code == 201, response.text
        assert calls == 1

    async def test_add_first_folder_is_primary(self, client):
        pid = await _make_project(client, "FolderProj")
        resp = await client.post(f"/api/projects/{pid}/folders", json={"path": "/data/a"})
        assert resp.status_code == 201, resp.text
        assert resp.json()["is_primary"] is True

    async def test_second_folder_not_primary_and_switch(self, client):
        pid = await _make_project(client, "FolderProj2")
        await client.post(f"/api/projects/{pid}/folders", json={"path": "/data/a"})
        r2 = await client.post(f"/api/projects/{pid}/folders", json={"path": "/data/b"})
        assert r2.json()["is_primary"] is False
        fid2 = r2.json()["id"]
        rp = await client.put(f"/api/projects/{pid}/folders/{fid2}/primary")
        assert rp.json()["is_primary"] is True
        listing = (await client.get(f"/api/projects/{pid}/folders")).json()
        primaries = [f for f in listing if f["is_primary"]]
        assert len(primaries) == 1 and primaries[0]["id"] == fid2

    async def test_duplicate_folder_409(self, client):
        pid = await _make_project(client, "FolderProj3")
        await client.post(f"/api/projects/{pid}/folders", json={"path": "/data/a"})
        dup = await client.post(f"/api/projects/{pid}/folders", json={"path": "/data/a"})
        assert dup.status_code == 409

    async def test_removal_checks_catalog_under_lock(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "capture"
        folder.mkdir()
        bound = await _bind_folder(client, pid, folder)
        url = f"{base}/folders/{bound['id']}"
        _write_fits(folder / "light.fits", imagetyp="LIGHT")
        await client.post(f"{base}/ingest")
        refused = await client.delete(url + "?confirmed=false")
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "cataloged_folder"
        assert (await client.get(f"{base}/catalog/summary")).json()["lights"] == 1
        assert (await client.delete(url + "?confirmed=true")).status_code == 204
        assert (folder / "light.fits").exists()
        empty = await _bind_folder(client, pid, tmp_path / "empty")
        assert (
            await client.delete(f"{base}/folders/{empty['id']}?confirmed=false")
        ).status_code == 204

    async def test_remove_folder(self, client):
        pid = await _make_project(client, "FolderProj4")
        r = await client.post(f"/api/projects/{pid}/folders", json={"path": "/data/a"})
        fid = r.json()["id"]
        rd = await client.delete(f"/api/projects/{pid}/folders/{fid}")
        assert rd.status_code == 204
        assert (await client.get(f"/api/projects/{pid}/folders")).json() == []

    async def test_ingest_without_folders_422(self, client):
        pid = await _make_project(client, "NoFolders")
        resp = await client.post(f"/api/projects/{pid}/ingest")
        assert resp.status_code == 422

    async def test_rig_change_rebuilds_existing_auto_batches_only(self, client, tmp_path):
        folder_path = tmp_path / "rig-change"
        folder_path.mkdir()
        _write_fits(folder_path / "light.fits", imagetyp="LIGHT", filt="Ha")
        pid = await _make_project(client, "Rig change")
        async with get_db() as conn:
            equipment = await make_equipment(conn)
            rig_a = await make_rig(conn, equipment, "Rig A")
            rig_b = await make_rig(conn, equipment, "Rig B")
            await conn.executemany(
                "INSERT INTO project_rig (project_id, rig_id) VALUES (?, ?)",
                [(pid, rig_a), (pid, rig_b)],
            )
            await conn.commit()

        folder = (
            await client.post(
                f"/api/projects/{pid}/folders",
                json={"path": str(folder_path), "rig_id": rig_a},
            )
        ).json()
        assert (await client.post(f"/api/projects/{pid}/ingest")).status_code == 200
        assert (await client.post(f"/api/projects/{pid}/sessions/derive")).status_code == 200

        manual = (
            await client.post(
                f"/api/projects/{pid}/sessions",
                json={
                    "rig_id": rig_b,
                    "line_name": "Oiii",
                    "exposure_seconds": 180,
                    "gain": 75,
                    "num_subs": 7,
                    "binning": 2,
                    "session_date": "2026-08-31",
                    "notes": "Keep every field",
                },
            )
        ).json()
        async with get_db() as conn:
            rows = await (
                await conn.execute(
                    "SELECT * FROM project_session "
                    "WHERE project_id = ? AND source = 'auto' ORDER BY id",
                    (pid,),
                )
            ).fetchall()
            before_rig_change = [dict(row) for row in rows]

        same_rig = await client.patch(
            f"/api/projects/{pid}/folders/{folder['id']}", json={"rig_id": rig_a}
        )
        assert same_rig.status_code == 200, same_rig.text
        async with get_db() as conn:
            rows = await (
                await conn.execute(
                    "SELECT * FROM project_session "
                    "WHERE project_id = ? AND source = 'auto' ORDER BY id",
                    (pid,),
                )
            ).fetchall()
            assert [dict(row) for row in rows] == before_rig_change

        changed = await client.patch(
            f"/api/projects/{pid}/folders/{folder['id']}", json={"rig_id": rig_b}
        )
        assert changed.status_code == 200, changed.text
        sessions = (await client.get(f"/api/projects/{pid}/sessions")).json()
        assert {row["rig_id"] for row in sessions if row["source"] == "auto"} == {rig_b}
        assert next(row for row in sessions if row["source"] == "manual") == manual

        async with get_db() as conn:
            for table in ("sub_frame", "session", "project_session"):
                count = await (
                    await conn.execute(
                        f"SELECT COUNT(*) AS n FROM {table} "  # nosec B608 - fixed test table names
                        "WHERE project_id = ? AND rig_id = ?",
                        (pid, rig_a),
                    )
                ).fetchone()
                assert count["n"] == 0

    async def test_rig_change_refreshes_first_scan_auto_batch(self, client, tmp_path):
        folder_path = tmp_path / "rig-change-no-auto"
        folder_path.mkdir()
        _write_fits(folder_path / "light.fits", imagetyp="LIGHT", filt="Ha")
        pid = await _make_project(client, "No automatic batches")
        async with get_db() as conn:
            equipment = await make_equipment(conn)
            rig_a = await make_rig(conn, equipment, "No auto A")
            rig_b = await make_rig(conn, equipment, "No auto B")
            await conn.commit()
        folder = (
            await client.post(
                f"/api/projects/{pid}/folders",
                json={"path": str(folder_path), "rig_id": rig_a},
            )
        ).json()
        await client.post(f"/api/projects/{pid}/ingest")

        changed = await client.patch(
            f"/api/projects/{pid}/folders/{folder['id']}", json={"rig_id": rig_b}
        )

        assert changed.status_code == 200, changed.text
        sessions = (await client.get(f"/api/projects/{pid}/sessions")).json()
        assert len(sessions) == 1
        assert sessions[0]["source"] == "auto"
        assert sessions[0]["rig_id"] == rig_b

    async def test_untagged_frames_use_only_listed_rig_for_removal_guard(self, client, tmp_path):
        folder_path = tmp_path / "single-rig-fallback"
        folder_path.mkdir()
        _write_fits(folder_path / "light.fits", imagetyp="LIGHT", filt="Ha")
        pid = await _make_project(client, "Single rig fallback")
        async with get_db() as conn:
            equipment = await make_equipment(conn)
            rig_a = await make_rig(conn, equipment, "Fallback A")
            rig_b = await make_rig(conn, equipment, "Fallback B")
            await conn.execute(
                "INSERT INTO project_rig (project_id, rig_id) VALUES (?, ?)",
                (pid, rig_a),
            )
            await conn.commit()

        folder = await _bind_folder(client, pid, folder_path)
        assert (await client.post(f"/api/projects/{pid}/ingest")).status_code == 200

        setups = (await client.get(f"/api/projects/{pid}/rig-setups")).json()
        assert [(item["rig_id"], item["in_use"]) for item in setups] == [(rig_a, True)]
        rejected = await client.put(f"/api/projects/{pid}/rigs", json={"rig_ids": []})
        assert rejected.status_code == 409

        tagged = await client.patch(
            f"/api/projects/{pid}/folders/{folder['id']}", json={"rig_id": rig_a}
        )
        assert tagged.status_code == 200, tagged.text
        setups = (await client.get(f"/api/projects/{pid}/rig-setups")).json()
        assert [(item["rig_id"], item["in_use"]) for item in setups] == [(rig_a, True)]
        rejected = await client.put(f"/api/projects/{pid}/rigs", json={"rig_ids": []})
        assert rejected.status_code == 409

        expanded = await client.put(f"/api/projects/{pid}/rigs", json={"rig_ids": [rig_a, rig_b]})
        assert expanded.status_code == 200, expanded.text
        cleared = await client.patch(
            f"/api/projects/{pid}/folders/{folder['id']}", json={"rig_id": None}
        )
        assert cleared.status_code == 200, cleared.text

        setups = (await client.get(f"/api/projects/{pid}/rig-setups")).json()
        assert {item["rig_id"]: item["in_use"] for item in setups} == {
            rig_a: False,
            rig_b: False,
        }


class TestIngestEndToEnd:
    @pytest.mark.parametrize("archived", [False, True])
    async def test_incomplete_fits_is_cataloged_and_reported(self, client, tmp_path, archived):
        import json

        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "source"
        folder.mkdir()
        path = folder / "light.fits"
        _write_fits(path, imagetyp="LIGHT")
        path.write_bytes(path.read_bytes()[:2890])
        if archived:
            folder = tmp_path / "night.zip"
            with zipfile.ZipFile(folder, "w") as zf:
                zf.write(path, "light.fits")
        await _bind_folder(client, pid, folder)
        run = (await client.post(f"{base}/ingest")).json()
        assert (await client.get(f"{base}/catalog/summary")).json()["lights"] == 1
        assert run["errors_count"] == 1 and "incomplete" in run["first_error"]
        async with get_db() as conn:
            cursor = await conn.execute(
                "SELECT errors_json FROM ingestion_run WHERE id=?", (run["run_id"],)
            )
            problems = json.loads((await cursor.fetchone())[0])
        assert problems[0]["path"] == (f"{folder}::light.fits" if archived else str(path))
        assert "incomplete" in problems[0]["error"]

    @pytest.mark.parametrize("move", ["file", "folder", "archive", "copy", "offline"])
    async def test_rescan_prefers_available_copy(self, client, tmp_path, move):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        root = tmp_path / "source"
        root.mkdir()
        original = root / "a.fits"
        if move == "folder":
            original = root / "a" / "light.fits"
            original.parent.mkdir()
        _write_fits(original, imagetyp="DARK")
        data = original.read_bytes()
        archive = tmp_path / "night.zip"
        if move == "archive":
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("a.fits", data)
            await _bind_folder(client, pid, archive)
        else:
            await _bind_folder(client, pid, root)
        await client.post(f"{base}/ingest")
        frame = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        new = root / "z.fits"
        if move == "archive":
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("z.fits", data)
            expected = f"{archive}::z.fits"
        elif move == "folder":
            original.parent.rename(root / "z")
            new = root / "z" / "light.fits"
            expected = str(new)
        elif move == "offline":
            root.rename(tmp_path / "disconnected")
            new = tmp_path / "online" / "z.fits"
            new.parent.mkdir()
            new.write_bytes(data)
            await _bind_folder(client, pid, new.parent)
            expected = str(new)
        elif move == "copy":
            new.write_bytes(data)
            expected = str(original)
        else:
            original.rename(new)
            expected = str(new)
        await client.post(f"{base}/ingest")
        rows = (await client.get(f"{base}/catalog/frames")).json()["rows"]
        assert [(r["id"], r["path"]) for r in rows] == [(frame["id"], expected)]
        assert (
            await client.get(f"{base}/catalog/frames/{frame['id']}/thumbnail")
        ).status_code == 200
        if move == "copy":
            original.unlink()
        result = await client.post(f"{base}/catalog/analyze", json={"frame_ids": [frame["id"]]})
        assert result.json()["analyzed"] == 1
        if move == "offline":
            async with get_db() as conn:
                cursor = await conn.execute(
                    "SELECT path FROM file_location WHERE project_id=?", (pid,)
                )
                assert {r["path"] for r in await cursor.fetchall()} == {str(original), str(new)}

    async def test_failed_reanalysis_preserves_quality(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "source"
        folder.mkdir()
        path = folder / "light.fits"
        _write_fits(path, imagetyp="LIGHT")
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        frame = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        body = {"frame_ids": [frame["id"]], "force": True}
        assert (await client.post(f"{base}/catalog/analyze", json=body)).json()["analyzed"] == 1
        before = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        assert before["median_adu"] is not None
        path.unlink()
        result = (await client.post(f"{base}/catalog/analyze", json=body)).json()
        assert result["unreadable"] == 1 and str(path) in result["errors"][0]
        assert (await client.get(f"{base}/catalog/frames")).json()["rows"][0] == before

    async def test_reanalysis_never_measures_another_file(self, client, tmp_path):
        """One recorded copy is offline and the other place now holds a new file."""
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "source"
        folder.mkdir()
        first, second = folder / "a.fits", folder / "b.fits"
        _write_fits(first, imagetyp="LIGHT")
        second.write_bytes(first.read_bytes())
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        frame = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        body = {"frame_ids": [frame["id"]], "force": True}
        assert (await client.post(f"{base}/catalog/analyze", json=body)).json()["analyzed"] == 1
        before = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]

        first.unlink()
        _write_fits(second, imagetyp="LIGHT", exptime=77)
        result = (await client.post(f"{base}/catalog/analyze", json=body)).json()
        assert (result["analyzed"], result["unreadable"]) == (0, 1)
        assert (await client.get(f"{base}/catalog/frames")).json()["rows"][0] == before

    def test_a_file_swapped_while_measuring_is_not_used(self, tmp_path, monkeypatch):
        from nightcrate.api import ingest
        from nightcrate.services.ingest_scanner import path_content_hash

        path, other = tmp_path / "a.fits", tmp_path / "b.fits"
        _write_fits(path, imagetyp="LIGHT")
        _write_fits(other, imagetyp="LIGHT", exptime=77)
        digest = path_content_hash(str(path))
        real = ingest.analyze_frame_file
        assert ingest._analyze_copies([str(path)], digest, False)["median_adu"] is not None

        def swap_then_measure(name, with_stars):
            other.replace(path)
            return real(name, with_stars)

        monkeypatch.setattr(ingest, "analyze_frame_file", swap_then_measure)
        out = ingest._analyze_copies([str(path)], digest, False)
        assert "has changed" in out["error"]

    async def test_a_half_copied_file_keeps_the_exposure_it_overwrites(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "source"
        folder.mkdir()
        path = folder / "light.fits"
        _write_fits(path, imagetyp="LIGHT", exptime=30)
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        frame = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        body = {"frame_ids": [frame["id"]], "force": True}
        await client.post(f"{base}/catalog/analyze", json=body)
        before = (await client.get(f"{base}/catalog/frames")).json()["rows"]
        assert before[0]["median_adu"] is not None

        async def status() -> str:
            async with get_db() as conn:
                cursor = await conn.execute(
                    "SELECT last_verified_status FROM file_location WHERE project_id=?", (pid,)
                )
                return (await cursor.fetchone())[0]

        assert await status() == "ok"
        _write_fits(path, imagetyp="LIGHT", exptime=90)
        whole = path.read_bytes()
        path.write_bytes(whole[:2890])
        run = (await client.post(f"{base}/ingest")).json()
        assert "incomplete" in run["first_error"]
        assert (await client.get(f"{base}/catalog/frames")).json()["rows"] == before
        assert await status() == "hash_mismatch"

        path.write_bytes(whole)
        run = (await client.post(f"{base}/ingest")).json()
        assert run["errors_count"] == 0
        rows = (await client.get(f"{base}/catalog/frames")).json()["rows"]
        assert [(r["id"], r["exposure_seconds"], r["median_adu"]) for r in rows] == [
            (frame["id"], 90, None)
        ]
        assert await status() == "ok"

    async def test_single_folder_replacement_links_existing_hash(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        a, b = tmp_path / "first", tmp_path / "second"
        a.mkdir()
        b.mkdir()
        path, other = a / "a.fits", b / "b.fits"
        _write_fits(path, imagetyp="LIGHT", exptime=30)
        _write_fits(other, imagetyp="LIGHT", exptime=90)
        bound = await _bind_folder(client, pid, a)
        await _bind_folder(client, pid, b)
        await client.post(f"{base}/ingest")
        rows = (await client.get(f"{base}/catalog/frames")).json()["rows"]
        path.write_bytes(other.read_bytes())
        run = (await client.post(f"{base}/ingest?folder_id={bound['id']}")).json()
        assert (run["files_scanned"], run["subs_inserted"], run["subs_updated"]) == (1, 0, 1)
        assert (await client.get(f"{base}/catalog/summary")).json()["lights"] == 1
        async with get_db() as conn:
            links = await (
                await conn.execute(
                    "SELECT path, sub_frame_id FROM file_location WHERE project_id=? ORDER BY path",
                    (pid,),
                )
            ).fetchall()
            assert [tuple(link) for link in links] == [
                (str(path), rows[1]["id"]),
                (str(other), rows[1]["id"]),
            ]
        batches = (await client.get(f"{base}/sessions")).json()
        assert [(s["num_subs"], s["exposure_seconds"]) for s in batches] == [(1, 90)]

    @pytest.mark.parametrize("cancel", [False, True])
    async def test_interrupted_replacement_keeps_original(
        self, client, tmp_path, monkeypatch, cancel
    ):
        import asyncio

        from nightcrate.api import ingest

        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        path = folder / "light.fits"
        _write_fits(path, imagetyp="LIGHT")
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        before = (await client.get(f"{base}/catalog/frames")).json()
        _write_fits(path, imagetyp="LIGHT", extra={"NCOMBINE": 5})

        async def interrupt(*args, **kwargs):
            if cancel:
                raise asyncio.CancelledError
            raise RuntimeError("failed folder")

        monkeypatch.setattr(ingest, "_reconcile_uncataloged", interrupt)
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await client.post(f"{base}/ingest")
        else:
            run = (await client.post(f"{base}/ingest")).json()
            assert (run["errors_count"], run["files_scanned"]) == (1, 0)
        assert (await client.get(f"{base}/catalog/frames")).json() == before
        assert (await client.get(f"{base}/catalog/summary")).json()["processed"] == 0

    async def test_cancel_grouping_rolls_back_replacement_and_sweep(
        self, client, tmp_path, monkeypatch
    ):
        import asyncio

        from nightcrate.api import ingest

        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        path = folder / "light.fits"
        _write_fits(path, imagetyp="LIGHT", exptime=300)
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        frames = (await client.get(f"{base}/catalog/frames")).json()
        fid = frames["rows"][0]["id"]
        original_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        _write_fits(path, imagetyp="LIGHT", extra={"NCOMBINE": 5})
        _write_fits(folder / "new.fits", imagetyp="LIGHT", exptime=90)

        async def cancel_grouping(conn, project_id, tz_name):
            cursor = await conn.execute(
                "SELECT sub_frame_id, processed_image_id FROM file_location "
                "WHERE project_id=? AND path=?",
                (project_id, str(path)),
            )
            link = await cursor.fetchone()
            assert link["sub_frame_id"] is None and link["processed_image_id"] is not None
            cursor = await conn.execute("SELECT id FROM sub_frame WHERE id=?", (fid,))
            assert await cursor.fetchone() is None
            raise asyncio.CancelledError

        monkeypatch.setattr(ingest, "assign_rigs_and_sessions", cancel_grouping)
        with pytest.raises(asyncio.CancelledError):
            await client.post(f"{base}/ingest")
        assert (await client.get(f"{base}/catalog/frames")).json()["total"] == 2
        summary = (await client.get(f"{base}/catalog/summary")).json()
        assert (summary["lights"], summary["processed"], summary["total_files"]) == (2, 0, 2)
        batches = (await client.get(f"{base}/sessions")).json()
        assert [(b["num_subs"], b["exposure_seconds"]) for b in batches] == [(1, 300)]
        async with get_db() as conn:
            cursor = await conn.execute(
                "SELECT category, file_hash, sub_frame_id, processed_image_id FROM file_location "
                "WHERE project_id=? AND path=?",
                (pid, str(path)),
            )
            assert tuple(await cursor.fetchone()) == ("sub_frame", original_hash, fid, None)
            cursor = await conn.execute(
                "SELECT status, files_scanned, subs_inserted, subs_updated, subs_skipped, "
                "errors_count FROM ingestion_run WHERE project_id=? ORDER BY id DESC LIMIT 1",
                (pid,),
            )
            assert tuple(await cursor.fetchone()) == ("cancelled", 2, 1, 0, 0, 0)

    @pytest.mark.parametrize(
        ("original", "corrected"), [("light", None), ("light", "dark"), ("dark", "light")]
    )
    async def test_late_quality_result_cannot_restore_replaced_measurements(
        self, client, tmp_path, monkeypatch, original, corrected
    ):
        from nightcrate.api import ingest

        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        path = folder / "light.fits"
        _write_fits(path, imagetyp=original.upper())
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        frame = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]

        async def replace_during_analysis(todo, n_workers):
            assert todo[0]["frame_type"] == original
            if corrected:
                response = await client.patch(
                    f"{base}/catalog/frames/{frame['id']}/classification",
                    json={"frame_type": corrected},
                )
                assert response.status_code == 200
            else:
                _write_fits(path, imagetyp="LIGHT", exptime=60)
                await client.post(f"{base}/ingest")
            return [
                {
                    "hfr": 2 if original == "light" else None,
                    "star_count": 9 if original == "light" else None,
                    "median_adu": 50,
                    "background_adu": 30,
                    "snr_estimate": 3,
                    "status": "ok",
                    "quality_units": "adu",
                }
            ]

        monkeypatch.setattr(ingest, "_analyze_in_pool", replace_during_analysis)
        result = await client.post(f"{base}/catalog/analyze", json={"frame_ids": [frame["id"]]})
        assert result.json()["skipped"] == 1
        row = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        assert row["frame_type"] == (corrected or original)
        pending = (await client.get(f"{base}/catalog/analyze/pending")).json()
        assert pending["frame_ids"] == [frame["id"]]
        assert (row["id"], row["exposure_seconds"], row["hfr"], row["quality_analyzed_at"]) == (
            frame["id"],
            frame["exposure_seconds"] if corrected else 60,
            None,
            None,
        )

    @pytest.mark.parametrize("change", ["reset", "rename", "infer", "unchanged"])
    async def test_same_hash_quality_follows_effective_type(self, client, tmp_path, change):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        path = folder / "dark.fits"
        _write_fits(path, imagetyp="DARK", exptime=2)
        if change == "rename":
            with fits.open(path, mode="update") as hdus:
                del hdus[0].header["IMAGETYP"]
                del hdus[0].header["OBJECT"]
        if change == "unchanged":
            _write_fits(folder / "flat.fits", imagetyp="FLAT", exptime=2)
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        frame = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        assert frame["frame_type"] == ("dark_flat" if change == "unchanged" else "dark")
        fid = frame["id"]
        correction = f"{base}/catalog/frames/{fid}/classification"
        if change == "reset":
            assert (await client.patch(correction, json={"frame_type": "light"})).status_code == 200
        async with get_db() as conn:
            await conn.execute(
                "UPDATE sub_frame SET hfr=2, star_count=10, snr_estimate=3, median_adu=50, "
                "background_adu=30, quality_units='adu', quality_method=2, quality_status='ok', "
                "quality_analyzed_at='2026-03-16', quality_error='old' WHERE id=?",
                (fid,),
            )
            await conn.commit()
        if change == "reset":
            response = await client.patch(correction, json={"reset_to_auto": ["frame_type"]})
            assert response.status_code == 200
        elif change == "rename":
            path.rename(folder / "light.fits")
        elif change == "infer":
            _write_fits(folder / "flat.fits", imagetyp="FLAT", exptime=2)
        run = (await client.post(f"{base}/ingest")).json()
        assert run["errors_count"] == 0
        async with get_db() as conn:
            cursor = await conn.execute("SELECT * FROM sub_frame WHERE id=?", (fid,))
            row = await cursor.fetchone()
        assert row["frame_type"] == {"reset": "dark", "rename": "light"}.get(change, "dark_flat")
        assert (row["median_adu"], row["background_adu"], row["quality_units"]) == (50, 30, "adu")
        assert row["quality_method"] == 2
        for field in (
            "hfr",
            "star_count",
            "snr_estimate",
            "quality_status",
            "quality_error",
            "quality_analyzed_at",
        ):
            if change == "unchanged":
                assert row[field] is not None
            else:
                assert row[field] is None

    async def test_swapped_paths_follow_hashes(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        a, b = folder / "a.fits", folder / "b.fits"
        _write_fits(a, imagetyp="LIGHT", exptime=30)
        _write_fits(b, imagetyp="LIGHT", exptime=90)
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        first = (await client.get(f"{base}/catalog/frames")).json()["rows"]
        a_id, b_id = [row["id"] for row in first]
        a_bytes, b_bytes = a.read_bytes(), b.read_bytes()
        a.write_bytes(b_bytes)
        b.write_bytes(a_bytes)
        run = (await client.post(f"{base}/ingest")).json()
        assert (run["subs_inserted"], run["subs_updated"]) == (0, 2)
        rows = (await client.get(f"{base}/catalog/frames")).json()["rows"]
        assert [(r["path"], r["id"], r["exposure_seconds"]) for r in rows] == [
            (str(a), b_id, 90),
            (str(b), a_id, 30),
        ]
        batches = (await client.get(f"{base}/sessions")).json()
        await client.post(f"{base}/ingest")
        assert (await client.get(f"{base}/catalog/frames")).json()["rows"] == rows
        assert (await client.get(f"{base}/sessions")).json() == batches
        assert (await client.get(f"{base}/catalog/summary")).json()["lights"] == 2

    @pytest.mark.parametrize("copy_first", [False, True])
    async def test_rename_or_copy_across_folders(self, client, tmp_path, copy_first):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        a, b = tmp_path / "first", tmp_path / "second"
        a.mkdir()
        b.mkdir()
        original = a / "light.fits"
        other = b / "another.fits"
        _write_fits(original, imagetyp="LIGHT", exptime=120)
        bound = await _bind_folder(client, pid, a)
        await _bind_folder(client, pid, b)
        await client.post(f"{base}/ingest")
        old = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        if copy_first:
            other.write_bytes(original.read_bytes())
            await client.post(f"{base}/ingest")
            assert (await client.get(f"{base}/catalog/summary")).json()["lights"] == 1
            other.unlink()
        else:
            original.rename(other)
        _write_fits(original, imagetyp="LIGHT", exptime=60)
        scope = f"?folder_id={bound['id']}" if copy_first else ""
        run = (await client.post(f"{base}/ingest{scope}")).json()
        assert run["subs_inserted"] == 1
        assert (await client.get(f"{base}/catalog/summary")).json()["lights"] == 2
        rows = (await client.get(f"{base}/catalog/frames")).json()["rows"]
        assert [(r["path"], r["exposure_seconds"]) for r in rows] == [
            (str(original), 60),
            (str(other), 120),
        ]
        assert rows[1]["id"] == old["id"]
        assert rows[0]["id"] != old["id"]
        batches = (await client.get(f"{base}/sessions")).json()
        assert sorted((s["num_subs"], s["exposure_seconds"]) for s in batches) == [
            (1, 60),
            (1, 120),
        ]

    async def test_missing_offline_and_unreadable_locations_survive(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        a, b = folder / "a.fits", folder / "b.fits"
        _write_fits(a, imagetyp="LIGHT")
        _write_fits(b, imagetyp="LIGHT")
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        rows = (await client.get(f"{base}/catalog/frames")).json()["rows"]
        a.unlink()
        b.write_bytes(b"bad FITS")
        for offline in (False, True):
            if offline:
                folder.rename(tmp_path / "offline")
            run = (await client.post(f"{base}/ingest")).json()
            assert run["errors_count"] == 1
            assert (await client.get(f"{base}/catalog/frames")).json()["rows"] == rows
            assert (await client.get(f"{base}/catalog/summary")).json()["lights"] == 2

    async def test_sub_master_replacement_and_back(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        path = folder / "image.fits"
        await _bind_folder(client, pid, folder)
        master_id = None
        for count in (None, 5, 8, None):
            _write_fits(path, imagetyp="LIGHT", extra={"NCOMBINE": count} if count else None)
            run = (await client.post(f"{base}/ingest")).json()
            assert run["errors_count"] == 0
            summary = (await client.get(f"{base}/catalog/summary")).json()
            assert (summary["lights"], summary["processed"], summary["total_files"]) == (
                int(count is None),
                int(count is not None),
                1,
            )
            async with get_db() as conn:
                link = await (
                    await conn.execute(
                        "SELECT sub_frame_id, processed_image_id FROM file_location "
                        "WHERE project_id=?",
                        (pid,),
                    )
                ).fetchone()
                if count:
                    assert link["sub_frame_id"] is None
                    master = (await client.get(f"{base}/catalog/masters")).json()["rows"][0]
                    assert master["ncombine"] == count
                    assert master["id"] == link["processed_image_id"]
                    if master_id:
                        assert master["id"] == master_id
                    master_id = master["id"]
                else:
                    assert link["processed_image_id"] is None
                    assert link["sub_frame_id"] is not None
                assert not await (await conn.execute("PRAGMA foreign_key_check")).fetchall()

    @pytest.mark.parametrize(
        ("category", "hash_source", "keep_sub", "keep_master"),
        [
            ("processed", "master", False, True),
            ("sub_frame", "sub", True, False),
            ("processed", "sub", True, True),
            ("sub_frame", "missing", True, True),
            ("other", "master", True, True),
            ("processed", "both", True, True),
        ],
    )
    async def test_offline_legacy_dual_links(
        self, client, tmp_path, category, hash_source, keep_sub, keep_master
    ):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        offline, online = tmp_path / "offline", tmp_path / "online"
        offline.mkdir()
        online.mkdir()
        sub, master = offline / "sub.fits", offline / "master.fits"
        _write_fits(sub, imagetyp="LIGHT", exptime=300)
        _write_fits(master, imagetyp="LIGHT", extra={"NCOMBINE": 5})
        _write_fits(online / "light.fits", imagetyp="LIGHT", exptime=90)
        await _bind_folder(client, pid, offline)
        bound = await _bind_folder(client, pid, online)
        await client.post(f"{base}/ingest")
        async with get_db() as conn:
            cursor = await conn.execute(
                "SELECT * FROM file_location WHERE project_id=? AND path IN (?,?)",
                (pid, str(sub), str(master)),
            )
            links = {row["path"]: row for row in await cursor.fetchall()}
            sub_id = links[str(sub)]["sub_frame_id"]
            master_id = links[str(master)]["processed_image_id"]
            digest = {
                "sub": links[str(sub)]["file_hash"],
                "master": links[str(master)]["file_hash"],
                "both": links[str(master)]["file_hash"],
                "missing": None,
            }[hash_source]
            if hash_source == "both":
                await conn.execute(
                    "UPDATE sub_frame SET content_hash=? WHERE id=?", (digest, sub_id)
                )
            await conn.execute("DELETE FROM file_location WHERE id=?", (links[str(sub)]["id"],))
            await conn.execute(
                "UPDATE file_location SET category=?, file_hash=?, sub_frame_id=? WHERE id=?",
                (category, digest, sub_id, links[str(master)]["id"]),
            )
            await conn.commit()
        offline.rename(tmp_path / "disconnected")
        run = (await client.post(f"{base}/ingest?folder_id={bound['id']}")).json()
        assert run["errors_count"] == 0
        summary = (await client.get(f"{base}/catalog/summary")).json()
        assert (summary["lights"], summary["processed"]) == (1 + keep_sub, int(keep_master))
        batches = (await client.get(f"{base}/sessions")).json()
        assert sum(s["num_subs"] * s["exposure_seconds"] for s in batches) == (
            390 if keep_sub else 90
        )
        async with get_db() as conn:
            cursor = await conn.execute(
                "SELECT sub_frame_id, processed_image_id FROM file_location WHERE id=?",
                (links[str(master)]["id"],),
            )
            assert tuple(await cursor.fetchone()) == (
                sub_id if keep_sub else None,
                master_id if keep_master else None,
            )

    async def test_ambiguous_dual_link_keeps_corrections_off_a_new_exposure(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        sub, master = folder / "sub.fits", folder / "master.fits"
        _write_fits(sub, imagetyp="LIGHT", exptime=300)
        _write_fits(master, imagetyp="LIGHT", extra={"NCOMBINE": 5})
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        async with get_db() as conn:
            await conn.execute(
                "UPDATE sub_frame SET frame_type='dark', frame_type_source='user' "
                "WHERE project_id=?",
                (pid,),
            )
            cursor = await conn.execute(
                "SELECT sub_frame_id FROM file_location WHERE path=?", (str(sub),)
            )
            sub_id = (await cursor.fetchone())[0]
            await conn.execute("DELETE FROM file_location WHERE path=?", (str(sub),))
            # Without a stored hash, nothing says which image the path held.
            await conn.execute(
                "UPDATE file_location SET sub_frame_id=?, file_hash=NULL WHERE path=?",
                (sub_id, str(master)),
            )
            await conn.commit()
        sub.unlink()
        _write_fits(master, imagetyp="LIGHT", exptime=90)
        await client.post(f"{base}/ingest")
        summary = (await client.get(f"{base}/catalog/summary")).json()
        assert (summary["lights"], summary["processed"], summary["total_files"]) == (1, 0, 1)

    async def test_cancel_during_folder_commit_reports_what_was_saved(
        self, client, tmp_path, monkeypatch
    ):
        import asyncio

        import aiosqlite

        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        _write_fits(folder / "light.fits", imagetyp="LIGHT")
        await _bind_folder(client, pid, folder)
        original = aiosqlite.Connection.commit
        scan = None
        cancelled = False

        async def cancel_then_commit(conn):
            nonlocal cancelled
            cursor = await conn.execute("SELECT COUNT(*) FROM sub_frame")
            if (await cursor.fetchone())[0] and not cancelled:
                cancelled = True
                asyncio.get_running_loop().call_soon(scan.cancel)
            await original(conn)

        with monkeypatch.context() as patch:
            patch.setattr(aiosqlite.Connection, "commit", cancel_then_commit)
            scan = asyncio.create_task(client.post(f"{base}/ingest"))
            with pytest.raises(asyncio.CancelledError):
                await scan
        async with get_db() as conn:
            cursor = await conn.execute("SELECT COUNT(*) FROM sub_frame WHERE project_id=?", (pid,))
            saved = (await cursor.fetchone())[0]
            cursor = await conn.execute(
                "SELECT status, files_scanned, subs_inserted FROM ingestion_run WHERE project_id=?",
                (pid,),
            )
            assert (saved, *await cursor.fetchone()) == (1, "cancelled", 1, 1)

    @pytest.mark.parametrize("connected", [False, True])
    async def test_cancel_grouping_keeps_legacy_dual_links(
        self, client, tmp_path, monkeypatch, connected
    ):
        import asyncio

        from nightcrate.api import ingest

        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        archive, online = tmp_path / "archive", tmp_path / "online"
        archive.mkdir()
        online.mkdir()
        sub, master = archive / "sub.fits", archive / "master.fits"
        _write_fits(sub, imagetyp="LIGHT", exptime=300)
        _write_fits(master, imagetyp="LIGHT", extra={"NCOMBINE": 5})
        _write_fits(online / "light.fits", imagetyp="LIGHT", exptime=90)
        await _bind_folder(client, pid, archive)
        await _bind_folder(client, pid, online)
        await client.post(f"{base}/ingest")
        async with get_db() as conn:
            cursor = await conn.execute(
                "SELECT sub_frame_id FROM file_location WHERE project_id=? AND path=?",
                (pid, str(sub)),
            )
            sub_id = (await cursor.fetchone())[0]
            await conn.execute("DELETE FROM file_location WHERE path=?", (str(sub),))
            await conn.execute(
                "UPDATE file_location SET sub_frame_id=? WHERE path=?", (sub_id, str(master))
            )
            await conn.commit()
        sub.unlink()
        if not connected:
            archive.rename(tmp_path / "disconnected")

        async def links():
            async with get_db() as conn:
                cursor = await conn.execute(
                    "SELECT sub_frame_id, processed_image_id FROM file_location "
                    "WHERE project_id=? AND path=?",
                    (pid, str(master)),
                )
                return tuple(await cursor.fetchone())

        before = await links()
        assert None not in before

        async def cancel(*args):
            raise asyncio.CancelledError

        with monkeypatch.context() as patch:
            patch.setattr(ingest, "assign_rigs_and_sessions", cancel)
            with pytest.raises(asyncio.CancelledError):
                await client.post(f"{base}/ingest")
        assert await links() == before

        await client.post(f"{base}/ingest")
        assert await links() == (None, before[1])
        summary = (await client.get(f"{base}/catalog/summary")).json()
        assert (summary["lights"], summary["processed"]) == (1, 1)

    async def test_sweep_legacy_orphans_preserves_notes_and_manual_sessions(self, client, tmp_path):
        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        folder = tmp_path / "images"
        folder.mkdir()
        _write_fits(folder / "light.fits", imagetyp="LIGHT")
        _write_fits(folder / "master.fits", imagetyp="LIGHT", extra={"NCOMBINE": 3})
        await _bind_folder(client, pid, folder)
        await client.post(f"{base}/ingest")
        manual = await client.post(
            f"{base}/sessions",
            json={
                "line_name": "Ha",
                "exposure_seconds": 60,
                "num_subs": 4,
                "session_date": "2026-03-15",
                "notes": "Manual",
            },
        )
        assert manual.status_code == 201, manual.text
        async with get_db() as conn:
            await conn.execute(
                "INSERT INTO project_night_note(project_id,night_date,notes) "
                "VALUES (?, '2026-03-15', 'Night')",
                (pid,),
            )
            await conn.execute(
                "UPDATE project SET cover_sub_frame_id = "
                "(SELECT id FROM sub_frame WHERE project_id=?) WHERE id=?",
                (pid, pid),
            )
            await conn.execute(
                "UPDATE session SET conditions_notes='Conditions' WHERE project_id=?", (pid,)
            )
            await conn.execute(
                "INSERT INTO session_event(session_id,event_utc,event_type,related_sub_frame_id) "
                "SELECT session_id,date_obs_utc,'other',id FROM sub_frame WHERE project_id=?",
                (pid,),
            )
            await conn.execute("DELETE FROM file_location WHERE project_id=?", (pid,))
            await conn.commit()
        for file in folder.iterdir():
            file.unlink()
        run = (await client.post(f"{base}/ingest")).json()
        assert run["status"] == "completed"
        assert (await client.get(f"{base}/catalog/summary")).json()["total_files"] == 0
        assert (await client.get(f"{base}/sessions")).json() == [manual.json()]
        async with get_db() as conn:
            for query, expected in (
                ("SELECT notes FROM project_night_note WHERE project_id=?", "Night"),
                ("SELECT conditions_notes FROM session WHERE project_id=?", "Conditions"),
                ("SELECT cover_sub_frame_id FROM project WHERE id=?", None),
                (
                    "SELECT related_sub_frame_id FROM session_event "
                    "JOIN session ON session_id=session.id WHERE project_id=?",
                    None,
                ),
            ):
                assert (await (await conn.execute(query, (pid,))).fetchone())[0] == expected
            assert not await (await conn.execute("PRAGMA foreign_key_check")).fetchall()

    async def test_replaced_light_keeps_corrections_and_clears_quality(self, client, tmp_path):
        from nightcrate.services.rig_setups import save_earlier_setup

        pid = await _make_project(client)
        base = f"/api/projects/{pid}"
        path = tmp_path / "images" / "light.fits"
        path.parent.mkdir()
        _write_fits(path, imagetyp="LIGHT", filt="R")
        async with get_db() as conn:
            rig = await make_rig(conn, await make_equipment(conn), "Replacement rig")
            await conn.commit()
        await client.post(f"{base}/folders", json={"path": str(path.parent), "rig_id": rig})
        await client.post(f"{base}/ingest")
        frame = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        fid = frame["id"]
        correction = await client.patch(
            f"{base}/catalog/frames/{fid}/classification",
            json={"frame_type": "light", "filter": "Ha"},
        )
        assert correction.status_code == 200, correction.text
        async with get_db() as conn:
            setup = await save_earlier_setup(conn, rig, until_at="2026-06-01T00:00:00Z")
            await conn.execute(
                "UPDATE sub_frame SET hfr=2, star_count=12, median_adu=100, background_adu=80, "
                "snr_estimate=4, quality_status='ok', quality_units='adu', quality_method=2, "
                "quality_analyzed_at='2026-03-16', quality_error='old' WHERE id=?",
                (fid,),
            )
            await conn.commit()
        _write_fits(path, imagetyp="FLAT", filt="B", exptime=120, extra={"GAIN": 75})
        run = (await client.post(f"{base}/ingest")).json()
        assert (run["subs_inserted"], run["subs_updated"]) == (0, 1)
        summary = (await client.get(f"{base}/catalog/summary")).json()
        assert (summary["lights"], summary["flats"], summary["total_files"]) == (1, 0, 1)
        updated = (await client.get(f"{base}/catalog/frames")).json()["rows"][0]
        assert updated["thumbnail_version"] != frame["thumbnail_version"]
        assert updated["thumbnail_version"] == hashlib.sha256(path.read_bytes()).hexdigest()
        async with get_db() as conn:
            row = await (
                await conn.execute("SELECT * FROM sub_frame WHERE id=?", (fid,))
            ).fetchone()
            assert row["content_hash"] == hashlib.sha256(path.read_bytes()).hexdigest()
            assert (row["frame_type"], row["filter_name_hint"], row["rig_id"]) == (
                "light",
                "Ha",
                rig,
            )
            assert (row["exposure_seconds"], row["gain"]) == (120, 75)
            for field in (
                "hfr",
                "star_count",
                "median_adu",
                "background_adu",
                "snr_estimate",
                "quality_status",
                "quality_units",
                "quality_method",
                "quality_analyzed_at",
                "quality_error",
            ):
                assert row[field] is None
            batch = await (
                await conn.execute(
                    "SELECT num_subs, exposure_seconds, rig_setup_id FROM project_session "
                    "WHERE project_id=? AND source='auto'",
                    (pid,),
                )
            ).fetchall()
            assert [tuple(b) for b in batch] == [(1, 120, setup)]

    async def test_damaged_xisf_is_listed_then_cleared_after_repair(self, client, tmp_path):
        from tests.test_xisf_io import _make_xisf

        folder = tmp_path / "xisf"
        folder.mkdir()
        raw = np.arange(16, dtype=np.uint16).tobytes()
        checksum = f"sha256:{hashlib.sha256(raw).hexdigest()}"
        good_bytes = _make_xisf(4, 4, 1, "UInt16", raw, checksum=checksum)
        image = folder / "light.xisf"
        image.write_bytes(good_bytes)

        pid = await _make_project(client, "Damaged XISF")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(folder)})
        initial = (await client.post(f"/api/projects/{pid}/ingest")).json()
        assert initial["errors_count"] == 0
        damaged = bytearray(good_bytes)
        damaged[-1] ^= 1
        image.write_bytes(damaged)
        run = (await client.post(f"/api/projects/{pid}/ingest")).json()

        assert run["errors_count"] == 1
        assert run["first_error"].startswith("light.xisf: This XISF file is damaged.")
        summary = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        assert summary["uncataloged"] == 1
        listing = (await client.get(f"/api/projects/{pid}/catalog/uncataloged")).json()
        assert listing["files"][0]["reason"] == "damaged"
        assert listing["files"][0]["path"] == str(image)
        assert listing["files"][0]["cataloged_earlier"] is True
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()
        assert frames["total"] == 1
        assert frames["rows"][0]["path"] == str(image)

        image.write_bytes(good_bytes)
        repaired = (await client.post(f"/api/projects/{pid}/ingest")).json()
        assert repaired["errors_count"] == 0
        assert (await client.get(f"/api/projects/{pid}/catalog/uncataloged")).json()["files"] == []

    async def test_damaged_archive_xisf_is_listed(self, client, tmp_path):
        from tests.test_xisf_io import _make_xisf

        raw = np.arange(16, dtype=np.uint16).tobytes()
        checksum = f"sha256:{hashlib.sha256(raw).hexdigest()}"
        damaged = bytearray(_make_xisf(4, 4, 1, "UInt16", raw, checksum=checksum))
        damaged[-1] ^= 1
        archive = tmp_path / "night.zip"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("bad.xisf", damaged)
        pid = await _make_project(client, "Damaged archive")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(archive)})

        run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        listing = (await client.get(f"/api/projects/{pid}/catalog/uncataloged")).json()

        assert run["errors_count"] == 1
        assert listing["files"][0]["path"] == f"{archive}::bad.xisf"
        assert listing["files"][0]["reason"] == "damaged"

    async def test_file_savepoint_rolls_back_one_file_and_its_counters(
        self, client, tmp_path, monkeypatch
    ):
        from nightcrate.api import ingest as ingest_api

        folder = tmp_path / "atomic-files"
        folder.mkdir()
        good = folder / "good.fits"
        bad = folder / "bad.fits"
        _write_fits(good, imagetyp="LIGHT")
        _write_fits(bad, imagetyp="LIGHT")
        original = ingest_api._persist_parsed

        async def fail_after_persist(
            conn, project_id, run_id, result, counters, geo_tz, bound_folder
        ):
            await original(conn, project_id, run_id, result, counters, geo_tz, bound_folder)
            if result["path"] == str(bad):
                raise RuntimeError("injected after persistence")

        monkeypatch.setattr(ingest_api, "_persist_parsed", fail_after_persist)
        pid = await _make_project(client, "Atomic file")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(folder)})

        run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()
        failures = (await client.get(f"/api/projects/{pid}/catalog/uncataloged")).json()

        assert run["subs_inserted"] == 1
        assert frames["total"] == 1
        assert frames["rows"][0]["path"] == str(good)
        assert failures["files"][0]["path"] == str(bad)
        assert failures["files"][0]["reason"] == "unreadable"

    async def test_reconciliation_failure_rolls_back_the_folder(
        self, client, tmp_path, monkeypatch
    ):
        from nightcrate.api import ingest as ingest_api
        from tests.test_xisf_io import _make_xisf

        folder = tmp_path / "atomic-folder"
        folder.mkdir()
        raw = np.arange(16, dtype=np.uint16).tobytes()
        checksum = f"sha256:{hashlib.sha256(raw).hexdigest()}"
        good_bytes = _make_xisf(4, 4, 1, "UInt16", raw, checksum=checksum)
        image = folder / "frame.xisf"
        damaged = bytearray(good_bytes)
        damaged[-1] ^= 1
        image.write_bytes(damaged)
        pid = await _make_project(client, "Atomic folder")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        image.write_bytes(good_bytes)
        original = ingest_api._reconcile_uncataloged

        async def fail_after_reconcile(*args, **kwargs):
            await original(*args, **kwargs)
            raise RuntimeError("injected reconciliation failure")

        monkeypatch.setattr(ingest_api, "_reconcile_uncataloged", fail_after_reconcile)

        run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        failures = (await client.get(f"/api/projects/{pid}/catalog/uncataloged")).json()
        summary = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()

        assert run["errors_count"] == 1
        assert run["files_scanned"] == 0
        assert "scan results couldn't be saved" in run["first_error"]
        assert len(failures["files"]) == 1
        assert summary["unknown_frames"] == 0

    async def test_mixed_good_damaged_truncated_and_corrupt_files(self, client, tmp_path):
        folder = tmp_path / "mixed-failures"
        folder.mkdir()
        good_a, damaged = _xisf_pair(10)
        good_b, _ = _xisf_pair(20)
        (folder / "good-a.xisf").write_bytes(good_a)
        (folder / "good-b.xisf").write_bytes(good_b)
        (folder / "damaged.xisf").write_bytes(damaged)
        (folder / "truncated.xisf").write_bytes(good_a[:20])
        (folder / "corrupt.fits").write_bytes(b"not a FITS file")
        pid = await _make_project(client, "Mixed failures")
        await _bind_folder(client, pid, folder)

        run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        listing = await _uncataloged(client, pid)
        summary = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()

        assert run["errors_count"] == 3
        assert run["first_error"].split(":", 1)[0] in {
            "corrupt.fits",
            "damaged.xisf",
            "truncated.xisf",
        }
        assert {Path(row["path"]).name: row["reason"] for row in listing["files"]} == {
            "corrupt.fits": "unreadable",
            "damaged.xisf": "damaged",
            "truncated.xisf": "unreadable",
        }
        assert {Path(row["path"]).name for row in frames["rows"]} == {
            "good-a.xisf",
            "good-b.xisf",
        }
        assert summary["uncataloged"] == 3

    @pytest.mark.parametrize(
        ("scan_target", "binding_order"),
        [
            ("child", ("parent", "child")),
            ("parent", ("parent", "child")),
            ("all", ("parent", "child")),
            ("all", ("child", "parent")),
        ],
        ids=["scan-child", "scan-parent", "scan-all-parent-first", "scan-all-child-first"],
    )
    async def test_nested_folder_repair_clears_failure(
        self, client, tmp_path, scan_target, binding_order
    ):
        parent = tmp_path / f"nested-{scan_target}-{binding_order[0]}"
        child = parent / "child"
        child.mkdir(parents=True)
        good, damaged = _xisf_pair(30)
        image = child / "frame.xisf"
        image.write_bytes(damaged)
        pid = await _make_project(client, f"Nested {scan_target} {binding_order[0]}")
        paths = {"parent": parent, "child": child}
        bindings = {}
        for label in binding_order:
            bindings[label] = await _bind_folder(client, pid, paths[label])
        await client.post(f"/api/projects/{pid}/ingest?folder_id={bindings['child']['id']}")
        assert len((await _uncataloged(client, pid))["files"]) == 1

        image.write_bytes(good)
        url = f"/api/projects/{pid}/ingest"
        if scan_target != "all":
            url += f"?folder_id={bindings[scan_target]['id']}"
        run = (await client.post(url)).json()

        assert run["errors_count"] == 0
        assert (await _uncataloged(client, pid))["files"] == []

    async def test_scanning_one_folder_leaves_unrelated_failure_rows(self, client, tmp_path):
        good, damaged = _xisf_pair(40)
        folders = [tmp_path / "unrelated-a", tmp_path / "unrelated-b"]
        for folder in folders:
            folder.mkdir()
            (folder / "bad.xisf").write_bytes(damaged)
        pid = await _make_project(client, "Unrelated failures")
        bindings = [await _bind_folder(client, pid, folder) for folder in folders]
        await client.post(f"/api/projects/{pid}/ingest")
        (folders[0] / "bad.xisf").write_bytes(good)

        await client.post(f"/api/projects/{pid}/ingest?folder_id={bindings[0]['id']}")

        rows = (await _uncataloged(client, pid))["files"]
        assert [row["path"] for row in rows] == [str(folders[1] / "bad.xisf")]

    async def test_missing_root_keeps_rows_and_reports_folder_error(self, client, tmp_path):
        folder = tmp_path / "missing-root"
        folder.mkdir()
        _, damaged = _xisf_pair(50)
        image = folder / "bad.xisf"
        image.write_bytes(damaged)
        pid = await _make_project(client, "Missing root")
        await _bind_folder(client, pid, folder)
        await client.post(f"/api/projects/{pid}/ingest")
        folder.rename(tmp_path / "root-offline")

        run = (await client.post(f"/api/projects/{pid}/ingest")).json()

        assert run["errors_count"] == 1
        assert run["first_error"].startswith(f"{folder}: couldn't be read")
        assert [row["path"] for row in (await _uncataloged(client, pid))["files"]] == [str(image)]

    async def test_unlistable_subdir_keeps_its_rows_and_reconciles_rest(
        self, client, tmp_path, monkeypatch
    ):
        folder = tmp_path / "partially-offline"
        blocked = folder / "blocked"
        visible = folder / "visible"
        blocked.mkdir(parents=True)
        visible.mkdir()
        good, damaged = _xisf_pair(60)
        blocked_image = blocked / "bad.xisf"
        visible_image = visible / "bad.xisf"
        blocked_image.write_bytes(damaged)
        visible_image.write_bytes(damaged)
        pid = await _make_project(client, "Partially offline")
        await _bind_folder(client, pid, folder)
        await client.post(f"/api/projects/{pid}/ingest")
        blocked_image.write_bytes(good)
        visible_image.write_bytes(good)
        original_iterdir = Path.iterdir

        def iterdir(path):
            if path == blocked:
                raise PermissionError("offline")
            return original_iterdir(path)

        monkeypatch.setattr(Path, "iterdir", iterdir)
        run = (await client.post(f"/api/projects/{pid}/ingest")).json()

        assert run["errors_count"] == 1
        assert [row["path"] for row in (await _uncataloged(client, pid))["files"]] == [
            str(blocked_image)
        ]

    async def test_unstatable_fits_is_listed_as_unreadable(self, client, tmp_path, monkeypatch):
        folder = tmp_path / "unstatable"
        folder.mkdir()
        image = folder / "frame.fits"
        _write_fits(image, imagetyp="LIGHT")
        original_stat = Path.stat

        def stat(path, *args, **kwargs):
            if path == image:
                raise PermissionError("cannot stat")
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)
        pid = await _make_project(client, "Unstatable FITS")
        await _bind_folder(client, pid, folder)

        run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        rows = (await _uncataloged(client, pid))["files"]

        assert run["errors_count"] == 1
        assert rows[0]["path"] == str(image)
        assert rows[0]["reason"] == "unreadable"

    async def test_archive_listing_failure_keeps_rows_without_archive_row(
        self, client, tmp_path, monkeypatch
    ):
        from nightcrate.services import archive_io

        _, damaged = _xisf_pair(70)
        archive = tmp_path / "offline.zip"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("bad.xisf", damaged)
        pid = await _make_project(client, "Offline archive")
        await _bind_folder(client, pid, archive)
        await client.post(f"/api/projects/{pid}/ingest")

        def fail_listing(*_args, **_kwargs):
            raise OSError("archive unavailable")

        monkeypatch.setattr(archive_io, "list_contents", fail_listing)
        run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        rows = (await _uncataloged(client, pid))["files"]
        others = (await client.get(f"/api/projects/{pid}/catalog/others")).json()["rows"]

        assert run["errors_count"] == 1
        assert [row["path"] for row in rows] == [f"{archive}::bad.xisf"]
        assert all(row["path"] != str(archive) for row in others)

    async def test_archive_failure_survives_parent_scan_then_archive_repair(self, client, tmp_path):
        good, damaged = _xisf_pair(80)
        parent = tmp_path / "archive-parent"
        parent.mkdir()
        archive = parent / "night.zip"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("bad.xisf", damaged)
        pid = await _make_project(client, "Archive overlap")
        archive_binding = await _bind_folder(client, pid, archive)
        parent_binding = await _bind_folder(client, pid, parent)
        await client.post(f"/api/projects/{pid}/ingest?folder_id={archive_binding['id']}")

        parent_run = (
            await client.post(f"/api/projects/{pid}/ingest?folder_id={parent_binding['id']}")
        ).json()
        assert parent_run["errors_count"] == 0
        assert len((await _uncataloged(client, pid))["files"]) == 1

        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("bad.xisf", good)
        await client.post(f"/api/projects/{pid}/ingest?folder_id={archive_binding['id']}")
        assert (await _uncataloged(client, pid))["files"] == []

    @pytest.mark.parametrize("child_name", ["Session.pxiproject/raw", ".stash"])
    async def test_skipped_filesystem_subtree_preserves_child_failure(
        self, client, tmp_path, child_name
    ):
        good, damaged = _xisf_pair(90)
        parent = tmp_path / ("skipped-pxi" if "pxiproject" in child_name else "skipped-hidden")
        child = parent / child_name
        child.mkdir(parents=True)
        image = child / "bad.xisf"
        image.write_bytes(damaged)
        pid = await _make_project(client, f"Skipped {child_name}")
        child_binding = await _bind_folder(client, pid, child)
        parent_binding = await _bind_folder(client, pid, parent)
        await client.post(f"/api/projects/{pid}/ingest?folder_id={child_binding['id']}")

        parent_run = (
            await client.post(f"/api/projects/{pid}/ingest?folder_id={parent_binding['id']}")
        ).json()
        assert parent_run["errors_count"] == 0
        assert [row["path"] for row in (await _uncataloged(client, pid))["files"]] == [str(image)]

        image.write_bytes(good)
        await client.post(f"/api/projects/{pid}/ingest?folder_id={child_binding['id']}")
        assert (await _uncataloged(client, pid))["files"] == []

    async def test_skipped_archive_hidden_subtree_preserves_child_failure(self, client, tmp_path):
        good, damaged = _xisf_pair(100)
        archive = tmp_path / "hidden.zip"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr(".stash/bad.xisf", damaged)
        pid = await _make_project(client, "Archive hidden subtree")
        child_binding = await _bind_folder(client, pid, f"{archive}::.stash")
        root_binding = await _bind_folder(client, pid, archive)
        await client.post(f"/api/projects/{pid}/ingest?folder_id={child_binding['id']}")

        root_run = (
            await client.post(f"/api/projects/{pid}/ingest?folder_id={root_binding['id']}")
        ).json()
        assert root_run["errors_count"] == 0
        assert len((await _uncataloged(client, pid))["files"]) == 1

        with zipfile.ZipFile(archive, "w") as output:
            output.writestr(".stash/bad.xisf", good)
        await client.post(f"/api/projects/{pid}/ingest?folder_id={child_binding['id']}")
        assert (await _uncataloged(client, pid))["files"] == []

    @pytest.mark.parametrize(
        ("child_name", "expect_kept"),
        [("ordinary", True), (".stash", False)],
        ids=["parent-can-retry", "parent-skips-child"],
    )
    async def test_remove_child_folder_reconciles_failure_ownership(
        self, client, tmp_path, child_name, expect_kept
    ):
        _, damaged = _xisf_pair(110)
        parent = tmp_path / f"remove-{child_name}"
        child = parent / child_name
        child.mkdir(parents=True)
        (child / "bad.xisf").write_bytes(damaged)
        pid = await _make_project(client, f"Remove {child_name}")
        await _bind_folder(client, pid, parent)
        child_binding = await _bind_folder(client, pid, child)
        await client.post(f"/api/projects/{pid}/ingest?folder_id={child_binding['id']}")

        response = await client.delete(f"/api/projects/{pid}/folders/{child_binding['id']}")

        assert response.status_code == 204
        assert bool((await _uncataloged(client, pid))["files"]) is expect_kept

    async def test_remove_only_covering_folder_deletes_failure(self, client, tmp_path):
        _, damaged = _xisf_pair(120)
        folder = tmp_path / "only-cover"
        folder.mkdir()
        (folder / "bad.xisf").write_bytes(damaged)
        pid = await _make_project(client, "Only covering folder")
        binding = await _bind_folder(client, pid, folder)
        await client.post(f"/api/projects/{pid}/ingest")

        await client.delete(f"/api/projects/{pid}/folders/{binding['id']}")

        assert (await _uncataloged(client, pid))["files"] == []

    async def test_second_failure_insert_rolls_back_entire_folder(
        self, client, tmp_path, monkeypatch
    ):
        from nightcrate.api import ingest as ingest_api

        folder = tmp_path / "mid-reconcile"
        folder.mkdir()
        stable = folder / "stable.fits"
        _write_fits(stable, imagetyp="LIGHT")
        repaired, damaged = _xisf_pair(130)
        old = folder / "old.xisf"
        old.write_bytes(damaged)
        pid = await _make_project(client, "Mid reconcile")
        await _bind_folder(client, pid, folder)
        await client.post(f"/api/projects/{pid}/ingest")
        before = await _uncataloged(client, pid)
        old.write_bytes(repaired)
        (folder / "new-a.fits").write_bytes(b"bad a")
        (folder / "new-b.fits").write_bytes(b"bad b")

        async def fail_on_second_insert(
            conn, project_id, run_id, _folder, failures, _unlisted, _skipped
        ):
            await conn.execute("DELETE FROM uncataloged_file WHERE project_id = ?", (project_id,))
            first = failures[0]
            await conn.execute(
                "INSERT INTO uncataloged_file "
                "(project_id, path, reason, message, run_id) VALUES (?, ?, ?, ?, ?)",
                (
                    project_id,
                    first["path"],
                    first.get("reason", "unreadable"),
                    first["error"],
                    run_id,
                ),
            )
            raise RuntimeError("injected second failure insert")

        monkeypatch.setattr(ingest_api, "_reconcile_uncataloged", fail_on_second_insert)
        run = (await client.post(f"/api/projects/{pid}/ingest")).json()

        assert run["errors_count"] == 1
        assert run["files_scanned"] == 0
        assert run["subs_inserted"] == 0
        assert run["subs_updated"] == 0
        assert (await _uncataloged(client, pid))["files"] == before["files"]
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()
        assert frames["total"] == 1
        assert frames["rows"][0]["path"] == str(stable)

    async def test_post_pass_failure_keeps_committed_parse_results(
        self, client, tmp_path, monkeypatch
    ):
        from nightcrate.api import ingest as ingest_api

        folder = tmp_path / "post-pass"
        folder.mkdir()
        good = folder / "good.fits"
        _write_fits(good, imagetyp="LIGHT")
        bad = folder / "bad.fits"
        bad.write_bytes(b"bad FITS")
        pid = await _make_project(client, "Post-pass failure")
        async with get_db() as conn:
            equipment = await make_equipment(conn)
            rig_id = await make_rig(conn, equipment, "Repair rig")
            await conn.commit()
        bound = await client.post(
            f"/api/projects/{pid}/folders", json={"path": str(folder), "rig_id": rig_id}
        )
        assert bound.status_code == 201, bound.text
        original_assign = ingest_api.assign_rigs_and_sessions

        async def fail_post_pass(*_args, **_kwargs):
            raise RuntimeError("injected post-pass failure")

        monkeypatch.setattr(ingest_api, "assign_rigs_and_sessions", fail_post_pass)
        run = (await client.post(f"/api/projects/{pid}/ingest")).json()

        assert run["status"] == "failed"
        assert run["errors_count"] == 2
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()
        assert [row["path"] for row in frames["rows"]] == [str(good)]
        async with get_db() as conn:
            before_repair = await (
                await conn.execute("SELECT rig_id FROM sub_frame WHERE project_id = ?", (pid,))
            ).fetchone()
        assert before_repair["rig_id"] is None
        assert [row["path"] for row in (await _uncataloged(client, pid))["files"]] == [str(bad)]

        monkeypatch.setattr(ingest_api, "assign_rigs_and_sessions", original_assign)
        rebuilt = await client.post(f"/api/projects/{pid}/sessions/derive")
        assert rebuilt.status_code == 200, rebuilt.text
        async with get_db() as conn:
            after_repair = await (
                await conn.execute("SELECT rig_id FROM sub_frame WHERE project_id = ?", (pid,))
            ).fetchone()
        assert after_repair["rig_id"] == rig_id
        sessions = (await client.get(f"/api/projects/{pid}/sessions")).json()
        assert len(sessions) == 1
        assert sessions[0]["rig_id"] == rig_id

    async def test_uncataloged_list_contract_order_timezone_and_404(self, client):
        from nightcrate.db.session import get_db

        pid = await _make_project(client, "Uncataloged contract")
        async with get_db() as conn:
            cursor = await conn.execute(
                "INSERT INTO location (name, latitude, longitude, timezone) "
                "VALUES ('Catalog site', 33, -112, 'America/Phoenix')"
            )
            await conn.execute(
                "UPDATE project SET location_id = ? WHERE id = ?", (cursor.lastrowid, pid)
            )
            rows = [
                ("/fail/a.fits", "unreadable", "a", "2026-01-01T00:00:00Z"),
                ("/fail/c.fits", "unsupported", "c", "2026-01-02T00:00:00Z"),
                ("/fail/b.fits", "damaged", "b", "2026-01-02T00:00:00Z"),
            ]
            for path, reason, message, detected_at in rows:
                await conn.execute(
                    "INSERT INTO uncataloged_file "
                    "(project_id, path, reason, message, detected_at) VALUES (?, ?, ?, ?, ?)",
                    (pid, path, reason, message, detected_at),
                )
            await conn.execute(
                "INSERT INTO file_location (project_id, path, category) "
                "VALUES (?, '/fail/b.fits', 'other')",
                (pid,),
            )
            await conn.commit()

        response = await client.get(f"/api/projects/{pid}/catalog/uncataloged")
        missing = await client.get("/api/projects/999999/catalog/uncataloged")

        assert response.status_code == 200
        body = response.json()
        assert body["timezone"] == "America/Phoenix"
        assert [row["path"] for row in body["files"]] == [
            "/fail/b.fits",
            "/fail/c.fits",
            "/fail/a.fits",
        ]
        assert set(body["files"][0]) == {
            "id",
            "path",
            "reason",
            "message",
            "detected_at",
            "cataloged_earlier",
        }
        assert body["files"][0]["cataloged_earlier"] is True
        assert body["files"][1]["cataloged_earlier"] is False
        assert missing.status_code == 404

    async def test_ingest_classifies_and_counts(self, client, imaging_folder):
        pid = await _make_project(client, "E2E")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})

        resp = await client.post(f"/api/projects/{pid}/ingest")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "completed"
        assert body["errors_count"] == 0
        # 2 lights + 1 dark + 1 flat + 1 master = 5 header-bearing inserts.
        assert body["subs_inserted"] == 5

        summary = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        assert summary["lights"] == 2
        assert summary["darks"] == 1
        assert summary["flats"] == 1
        assert summary["processed"] == 1  # the NCOMBINE master
        assert summary["logs"] == 1
        assert summary["pxiprojects"] == 1
        assert summary["other"] == 1  # notes.md
        # One observing night → one session.
        assert summary["sessions"] == 1

    async def test_ingest_a_folder_inside_a_zip(self, client, imaging_folder):
        """The same capture layout, zipped, catalogs identically."""
        import zipfile

        archive = imaging_folder.parent / "night.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for f in sorted(imaging_folder.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(imaging_folder).as_posix())

        pid = await _make_project(client, "Zipped")
        resp = await client.post(f"/api/projects/{pid}/folders", json={"path": str(archive)})
        assert resp.status_code == 201, resp.text

        run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        assert run["status"] == "completed"
        assert run["errors_count"] == 0
        assert run["subs_inserted"] == 5

        summary = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        assert summary["lights"] == 2
        assert summary["darks"] == 1
        assert summary["flats"] == 1
        assert summary["processed"] == 1
        assert summary["sessions"] == 1

        # Re-scan stays idempotent through the archive.
        again = (await client.post(f"/api/projects/{pid}/ingest")).json()
        assert again["subs_inserted"] == 0
        assert again["subs_updated"] == 5

    async def test_ingest_a_subdirectory_inside_a_zip(self, client, imaging_folder):
        """Binding `archive::sub` scopes the catalog to that directory."""
        import zipfile

        archive = imaging_folder.parent / "scoped.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for f in sorted(imaging_folder.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(imaging_folder).as_posix())

        pid = await _make_project(client, "Zipped subdir")
        await client.post(f"/api/projects/{pid}/folders", json={"path": f"{archive}::raw/H"})
        run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        assert run["errors_count"] == 0
        assert run["subs_inserted"] == 2  # only the two lights under raw/H

        summary = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        assert summary["lights"] == 2
        assert summary["darks"] == 0

    async def test_idempotent_reingest(self, client, imaging_folder):
        pid = await _make_project(client, "Idem")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        first = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()

        second_run = (await client.post(f"/api/projects/{pid}/ingest")).json()
        assert second_run["subs_inserted"] == 0
        assert second_run["subs_updated"] == 5
        second = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        # Counts must not grow on re-ingest.
        assert second["lights"] == first["lights"]
        assert second["darks"] == first["darks"]
        assert second["processed"] == first["processed"]
        assert second["sessions"] == first["sessions"]

    async def test_ingest_single_folder_scope(self, client, tmp_path):
        # Two bound folders; scanning one by folder_id catalogs only its files.
        a = tmp_path / "folderA"
        a.mkdir()
        _write_fits(a / "a_light.fits", imagetyp="LIGHT", filt="Ha", exptime=300.0)
        b = tmp_path / "folderB"
        b.mkdir()
        _write_fits(b / "b_light.fits", imagetyp="LIGHT", filt="Oiii", exptime=300.0)

        pid = await _make_project(client, "PerFolder")
        fa = (await client.post(f"/api/projects/{pid}/folders", json={"path": str(a)})).json()
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(b)})

        # Scan only folder A.
        run = (await client.post(f"/api/projects/{pid}/ingest?folder_id={fa['id']}")).json()
        assert run["status"] == "completed"
        assert run["subs_inserted"] == 1
        assert (await client.get(f"/api/projects/{pid}/catalog/summary")).json()["lights"] == 1

        # Scanning all folders now picks up B too (A re-scans idempotently).
        run2 = (await client.post(f"/api/projects/{pid}/ingest")).json()
        assert run2["subs_inserted"] == 1
        assert run2["subs_updated"] == 1
        assert (await client.get(f"/api/projects/{pid}/catalog/summary")).json()["lights"] == 2

    async def test_ingest_bad_folder_id_404(self, client, imaging_folder):
        pid = await _make_project(client, "BadFolder")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        r = await client.post(f"/api/projects/{pid}/ingest?folder_id=999999")
        assert r.status_code == 404

    async def test_remove_folder_purges_catalog(self, client, tmp_path):
        # Removing a folder drops its cataloged frames + emptied auto-sessions;
        # other folders' frames remain.
        a = tmp_path / "remA"
        a.mkdir()
        _write_fits(
            a / "a_light.fits",
            imagetyp="LIGHT",
            filt="Ha",
            exptime=300.0,
            extra={"DATE-OBS": "2026-03-15T23:30:00"},
        )
        b = tmp_path / "remB"
        b.mkdir()
        _write_fits(
            b / "b_light.fits",
            imagetyp="LIGHT",
            filt="Oiii",
            exptime=300.0,
            extra={"DATE-OBS": "2026-03-20T23:30:00"},
        )
        pid = await _make_project(client, "RemoveFolder")
        fa = (await client.post(f"/api/projects/{pid}/folders", json={"path": str(a)})).json()
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(b)})
        await client.post(f"/api/projects/{pid}/ingest")
        s = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        assert s["lights"] == 2
        assert s["sessions"] == 2  # different nights

        r = await client.delete(f"/api/projects/{pid}/folders/{fa['id']}")
        assert r.status_code == 204
        s2 = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        assert s2["lights"] == 1
        assert s2["sessions"] == 1  # A's session was emptied and dropped
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames?frame_type=light")).json()[
            "rows"
        ]
        assert {f["filter_name"] for f in frames} == {"Oiii"}
        batches = (await client.get(f"/api/projects/{pid}/sessions")).json()
        assert [(row["filter_label"], row["num_subs"]) for row in batches] == [("Oiii", 1)]

    async def test_remove_folder_keeps_subs_with_other_location(self, client, tmp_path):
        # Same file under two folders dedupes to one sub with two file_locations.
        # Removing one folder drops only that location; the sub survives via the other.
        import shutil

        a = tmp_path / "dupA"
        a.mkdir()
        b = tmp_path / "dupB"
        b.mkdir()
        _write_fits(a / "light.fits", imagetyp="LIGHT", filt="Ha", exptime=300.0)
        shutil.copy(a / "light.fits", b / "light.fits")  # identical bytes → same hash

        pid = await _make_project(client, "DupFolder")
        fa = (await client.post(f"/api/projects/{pid}/folders", json={"path": str(a)})).json()
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(b)})
        await client.post(f"/api/projects/{pid}/ingest")
        assert (await client.get(f"/api/projects/{pid}/catalog/summary")).json()["lights"] == 1

        await client.delete(f"/api/projects/{pid}/folders/{fa['id']}")
        s = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        assert s["lights"] == 1  # survives via folder B
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()["rows"]
        assert frames[0]["path"].startswith(str(b))

    async def test_same_file_in_two_projects_creates_two_rows(self, client, tmp_path):
        # The same physical file cataloged into two DIFFERENT projects yields two
        # independent rows — each project owns its files, nothing is shared. Under
        # the old global model the second ingest silently reassigned the single
        # global row, so the first project would have shown 0 lights.
        import shutil

        a = tmp_path / "ownA"
        a.mkdir()
        b = tmp_path / "ownB"
        b.mkdir()
        _write_fits(a / "light.fits", imagetyp="LIGHT", filt="Ha", exptime=300.0)
        shutil.copy(a / "light.fits", b / "light.fits")  # identical bytes → same hash

        pid_a = await _make_project(client, "OwnA")
        pid_b = await _make_project(client, "OwnB")
        await client.post(f"/api/projects/{pid_a}/folders", json={"path": str(a)})
        await client.post(f"/api/projects/{pid_b}/folders", json={"path": str(b)})
        await client.post(f"/api/projects/{pid_a}/ingest")
        await client.post(f"/api/projects/{pid_b}/ingest")

        # Each project independently shows exactly one light.
        assert (await client.get(f"/api/projects/{pid_a}/catalog/summary")).json()["lights"] == 1
        assert (await client.get(f"/api/projects/{pid_b}/catalog/summary")).json()["lights"] == 1

        # Distinct rows, each owned by its project (different ids, paths under each folder).
        fa = (await client.get(f"/api/projects/{pid_a}/catalog/frames")).json()["rows"]
        fb = (await client.get(f"/api/projects/{pid_b}/catalog/frames")).json()["rows"]
        assert len(fa) == 1 and len(fb) == 1
        assert fa[0]["id"] != fb[0]["id"]
        assert fa[0]["path"].startswith(str(a))
        assert fb[0]["path"].startswith(str(b))

    async def test_lights_ingest_with_null_filter(self, client, imaging_folder):
        # Nothing identifies equipment, so the FILTER header IS the filter fact:
        # it is stored as filter_name_hint and surfaces as the frame's filter_name.
        pid = await _make_project(client, "PartialEq")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()
        lights = [f for f in frames["rows"] if f["frame_type"] == "light"]
        assert len(lights) == 2
        for light in lights:
            assert light["filter_name"] == "Ha"  # from filter_name_hint
            assert light["exposure_seconds"] == 300.0
            assert light["object_hint"] == "Tulip Nebula"

    async def test_catalog_frames_pagination(self, client, imaging_folder):
        pid = await _make_project(client, "Paginate")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        page = (await client.get(f"/api/projects/{pid}/catalog/frames?limit=2&offset=0")).json()
        # 4 sub frames (2 light + 1 dark + 1 flat; master is a processed_image).
        assert page["total"] == 4
        assert len(page["rows"]) == 2


# ── Thumbnails ───────────────────────────────────────────────────────────────


class TestThumbnailService:
    """Pure render path — exercised on a moderately large image (not 8x8) so the
    decimate-before-render path actually runs."""

    def test_mono_thumbnail(self, tmp_path: Path):
        from nightcrate.services.catalog_thumbnail import render_thumbnail_bytes

        path = tmp_path / "big_mono.fits"
        rng = np.random.default_rng(3)
        data = rng.integers(1400, 1600, size=(1200, 1600), dtype=np.uint16)
        data[500:700, 700:900] = 60000  # a bright blob to stretch
        fits.PrimaryHDU(data).writeto(path)

        png = render_thumbnail_bytes(str(path), max_px=96)
        assert png[:3] == b"\xff\xd8\xff"  # JPEG magic
        from io import BytesIO

        from PIL import Image

        img = Image.open(BytesIO(png))
        assert max(img.size) <= 96
        assert img.mode in ("L", "RGB")

    def test_color_thumbnail(self, tmp_path: Path):
        from nightcrate.services.catalog_thumbnail import render_thumbnail_bytes

        path = tmp_path / "big_color.fits"
        rng = np.random.default_rng(4)
        data = rng.integers(1000, 2000, size=(3, 900, 1200), dtype=np.uint16)
        fits.PrimaryHDU(data).writeto(path)

        png = render_thumbnail_bytes(str(path), max_px=96)
        assert png[:3] == b"\xff\xd8\xff"

    def test_unreadable_raises(self, tmp_path: Path):
        from nightcrate.services.catalog_thumbnail import render_thumbnail_bytes

        bad = tmp_path / "broken.fits"
        bad.write_bytes(b"not fits")
        with pytest.raises(Exception):  # noqa: B017 - any load failure is fine; caller maps to 404
            render_thumbnail_bytes(str(bad))

    def test_render_never_uses_gpu_backend(self, tmp_path: Path, monkeypatch):
        """REGRESSION GUARD: the thumbnail path must never touch the mlx/GPU backend.

        mlx (Apple Metal) is not thread-safe; the catalog grid renders several
        thumbnails concurrently, and routing through the GPU stretch segfaults the
        process. Patch get_array_module to blow up if the thumbnail render reaches
        it (e.g. someone reintroduces imaging.stretch_plane / resolve_auto_stretch).
        """
        from nightcrate.services.catalog_thumbnail import render_thumbnail_bytes

        def _boom():
            raise AssertionError("thumbnail render must not use the GPU array module")

        monkeypatch.setattr("nightcrate.core.compute.get_array_module", _boom)
        monkeypatch.setattr("nightcrate.services.imaging.get_array_module", _boom)

        path = tmp_path / "guard.fits"
        rng = np.random.default_rng(11)
        data = rng.integers(1400, 1600, size=(600, 800), dtype=np.uint16)
        data[200:300, 300:400] = 60000
        fits.PrimaryHDU(data).writeto(path)

        png = render_thumbnail_bytes(str(path), max_px=96)
        assert png[:3] == b"\xff\xd8\xff"

    def test_concurrent_renders_complete(self, tmp_path: Path):
        """Many concurrent renders must all succeed (no native crash / corruption)."""
        from concurrent.futures import ThreadPoolExecutor

        from nightcrate.services.catalog_thumbnail import render_thumbnail_bytes

        paths = []
        for i in range(4):
            p = tmp_path / f"c{i}.fits"
            rng = np.random.default_rng(100 + i)
            d = rng.integers(1400, 1700, size=(800, 1000), dtype=np.uint16)
            d[300:500, 400:600] = 60000
            fits.PrimaryHDU(d).writeto(p)
            paths.append(str(p))

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(render_thumbnail_bytes, paths * 6))
        assert all(r[:3] == b"\xff\xd8\xff" for r in results)
        assert len(results) == 24


class TestThumbnailEndpoint:
    async def test_thumbnail_served_and_cached(self, client, imaging_folder):
        pid = await _make_project(client, "Thumbs")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()
        frame_id = frames["rows"][0]["id"]

        r1 = await client.get(f"/api/projects/{pid}/catalog/frames/{frame_id}/thumbnail")
        assert r1.status_code == 200, r1.text
        assert r1.headers["content-type"] == "image/jpeg"
        assert r1.content[:3] == b"\xff\xd8\xff"

        # Second request is served from the on-disk cache (still 200, same bytes).
        r2 = await client.get(f"/api/projects/{pid}/catalog/frames/{frame_id}/thumbnail")
        assert r2.status_code == 200
        assert r2.content[:3] == b"\xff\xd8\xff"

    async def test_thumbnail_regeneration_removes_only_older_generations(
        self, client, imaging_folder
    ):
        from nightcrate.api.ingest import _thumb_cache_dir
        from nightcrate.services.catalog_thumbnail import DEFAULT_MAX_PX, RENDER_VERSION

        pid = await _make_project(client, "Thumbnail generations")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        frame = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()["rows"][0]
        async with get_db() as conn:
            row = await (
                await conn.execute(
                    "SELECT content_hash FROM sub_frame WHERE id = ?", (frame["id"],)
                )
            ).fetchone()
        stem = f"{row['content_hash']}_{DEFAULT_MAX_PX}"
        cache_dir = _thumb_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        old_unversioned = cache_dir / f"{stem}.jpg"
        old_versioned = cache_dir / f"{stem}_v1.jpg"
        current = cache_dir / f"{stem}_v{RENDER_VERSION}.jpg"
        unrelated = cache_dir / "unrelated_96_v1.jpg"
        old_unversioned.write_bytes(b"old")
        old_versioned.write_bytes(b"old")
        unrelated.write_bytes(b"keep")
        current.unlink(missing_ok=True)

        response = await client.get(f"/api/projects/{pid}/catalog/frames/{frame['id']}/thumbnail")
        assert response.status_code == 200
        assert response.content == b"old"
        from nightcrate.api.ingest import drain_background_thumbnail_refreshes

        await drain_background_thumbnail_refreshes()
        assert current.is_file()
        assert not old_unversioned.exists()
        assert not old_versioned.exists()
        assert unrelated.read_bytes() == b"keep"

    def test_thumbnail_generation_cleanup_logs_and_ignores_delete_failure(
        self, tmp_path, monkeypatch, caplog
    ):
        from nightcrate.api.ingest import _delete_older_thumbnail_generations

        old = tmp_path / "digest_96.jpg"
        old.write_bytes(b"old")
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == old:
                raise PermissionError("cache is read-only")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        _delete_older_thumbnail_generations(tmp_path, "digest", 96)
        assert old.is_file()
        assert "could not remove obsolete thumbnail digest_96.jpg" in caplog.text

    async def test_thumbnail_unknown_frame_404(self, client, imaging_folder):
        pid = await _make_project(client, "ThumbMiss")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        r = await client.get(f"/api/projects/{pid}/catalog/frames/999999/thumbnail")
        assert r.status_code == 404


# ── Classification refinements (dark-flats, filterless darks, grid filter) ────


@pytest.fixture
def calib_folder(tmp_path: Path) -> Path:
    """Mimics a real capture set: lights @300s; flats auto-exposed @2.208s; dark-flats
    at the NOMINAL 2.2s (IMAGETYP=DARK, exposure NOT exactly equal to the flats — the
    case that broke exact matching); a real dark @300s with a stray FILTER; and a
    stacked master dark (IMAGETYP='Master Dark', NCOMBINE)."""
    folder = tmp_path / "Calib"
    folder.mkdir()
    _write_fits(folder / "light1.fits", imagetyp="LIGHT", filt="Ha", exptime=300.0)
    _write_fits(folder / "light2.fits", imagetyp="LIGHT", filt="Ha", exptime=300.0)
    _write_fits(folder / "flat1.fits", imagetyp="FLAT", filt="Ha", exptime=2.208)
    _write_fits(folder / "flat2.fits", imagetyp="FLAT", filt="Ha", exptime=2.208)
    # Dark-flats: IMAGETYP=DARK at the nominal 2.2s (flats are 2.208s — mismatched).
    _write_fits(folder / "df1.fits", imagetyp="DARK", exptime=2.2)
    _write_fits(folder / "df2.fits", imagetyp="DARK", exptime=2.2)
    # A real dark at the lights' 300 s exposure, carrying a stray FILTER.
    _write_fits(folder / "dark1.fits", imagetyp="DARK", filt="Ha", exptime=300.0)
    # A stacked master dark (processed_image, frame_type should parse to 'dark').
    _write_fits(
        folder / "MasterDark.fits",
        imagetyp="Master Dark",
        exptime=300.0,
        extra={"NCOMBINE": 20},
    )
    return folder


class TestClassificationRefinements:
    async def test_dark_flats_reclassified_by_exposure(self, client, calib_folder):
        pid = await _make_project(client, "Calib")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        summary = (await client.get(f"/api/projects/{pid}/catalog/summary")).json()
        # Two 2 s darks → dark_flats; the 300 s dark stays a real dark.
        assert summary["dark_flats"] == 2
        assert summary["darks"] == 1
        assert summary["flats"] == 2
        assert summary["lights"] == 2

    async def test_darks_have_null_filter(self, client, calib_folder):
        pid = await _make_project(client, "CalibNull")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        frames = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()["rows"]
        # The real dark was written with FILTER=Ha but darks are filterless.
        darks = [f for f in frames if f["frame_type"] == "dark"]
        dark_flats = [f for f in frames if f["frame_type"] == "dark_flat"]
        assert darks and all(f["filter_name"] is None for f in darks)
        assert all(f["filter_name"] is None for f in dark_flats)
        # Lights keep their filter hint.
        lights = [f for f in frames if f["frame_type"] == "light"]
        assert all(f["filter_name"] == "Ha" for f in lights)

    async def test_frame_type_filter_param(self, client, calib_folder):
        pid = await _make_project(client, "CalibFilter")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        page = (await client.get(f"/api/projects/{pid}/catalog/frames?frame_type=dark_flat")).json()
        assert page["total"] == 2
        assert {r["frame_type"] for r in page["rows"]} == {"dark_flat"}

        lights = (await client.get(f"/api/projects/{pid}/catalog/frames?frame_type=light")).json()
        assert lights["total"] == 2
        assert {r["frame_type"] for r in lights["rows"]} == {"light"}

    async def test_filter_name_scope_param(self, client, calib_folder):
        # The Lights/Flats filter pills scope the grid via ?filter_name=.
        pid = await _make_project(client, "CalibFilterName")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        ha = (
            await client.get(f"/api/projects/{pid}/catalog/frames?frame_type=light&filter_name=Ha")
        ).json()
        assert ha["total"] == 2
        assert {r["filter_name"] for r in ha["rows"]} == {"Ha"}
        # A filter present nowhere in the project yields an empty, well-formed page.
        none = (
            await client.get(
                f"/api/projects/{pid}/catalog/frames?frame_type=light&filter_name=Oiii"
            )
        ).json()
        assert none["total"] == 0
        assert none["rows"] == []

    async def test_filter_missing_with_name_422(self, client, calib_folder):
        pid = await _make_project(client, "ConflictingFilterScope")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        for suffix in ("frames", "analyze/pending", "analyze/summary"):
            response = await client.get(
                f"/api/projects/{pid}/catalog/{suffix}",
                params={"filter_name": "Ha", "filter_missing": True},
            )
            assert response.status_code == 422
            assert response.json()["detail"] == "Choose filter_name or filter_missing, not both."

    async def test_master_frame_type_parsed(self, client, calib_folder):
        pid = await _make_project(client, "Masters")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        masters = (await client.get(f"/api/projects/{pid}/catalog/masters")).json()
        assert masters["total"] == 1
        m = masters["rows"][0]
        assert m["frame_type"] == "dark"  # parsed from "Master Dark"
        assert m["type_label"] == "Master: Dark"
        assert m["ncombine"] == 20

    async def test_deleting_a_plain_file_keeps_masters_that_still_have_files(
        self, client, tmp_path
    ):
        """Regression: the orphan sweep must only remove genuinely orphaned masters.

        The sweep's subquery said ``fl.processed_image_id = id``. A bare ``id``
        binds to ``file_location.id`` — the subquery's own table — which makes the
        subquery uncorrelated, so ``NOT EXISTS`` was true for every row and
        deleting any plain file wiped **every** master in the project.
        """
        folder = tmp_path / "MastersAndLog"
        folder.mkdir()
        _write_fits(
            folder / "MasterDark.fits",
            imagetyp="Master Dark",
            exptime=300.0,
            extra={"NCOMBINE": 20},
        )
        (folder / "session.log").write_text("a cataloged non-image file\n")

        pid = await _make_project(client, "SweepGuard")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(folder)})
        await client.post(f"/api/projects/{pid}/ingest")

        assert (await client.get(f"/api/projects/{pid}/catalog/masters")).json()["total"] == 1
        others = (await client.get(f"/api/projects/{pid}/catalog/others")).json()["rows"]
        log_ids = [o["id"] for o in others if str(o.get("path", "")).endswith(".log")]
        assert len(log_ids) == 1, others

        resp = await client.post(f"/api/projects/{pid}/catalog/delete", json={"file_ids": log_ids})
        assert resp.status_code == 200, resp.text

        # The master still has its own file_location, so it must survive.
        masters = (await client.get(f"/api/projects/{pid}/catalog/masters")).json()
        assert masters["total"] == 1, "orphan sweep deleted a master that still has a file"
        assert masters["rows"][0]["ncombine"] == 20

    async def test_flats_sorted_by_filter(self, client, tmp_path):
        # Flats sort by filter name even when the path would order them otherwise.
        folder = tmp_path / "Flats"
        folder.mkdir()
        # File names chosen so path order is Oiii-first; filter order must be Ha-first.
        _write_fits(folder / "a_flat.fits", imagetyp="FLAT", filt="Oiii", exptime=3.0)
        _write_fits(folder / "b_flat.fits", imagetyp="FLAT", filt="Ha", exptime=2.0)
        pid = await _make_project(client, "FlatSort")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        rows = (await client.get(f"/api/projects/{pid}/catalog/frames?frame_type=flat")).json()[
            "rows"
        ]
        assert [r["filter_name"] for r in rows] == ["Ha", "Oiii"]

    async def test_frame_dimensions_and_size(self, client, imaging_folder):
        # Catalog frames expose pixel dimensions + on-disk size for the cards.
        pid = await _make_project(client, "FrameMeta")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        rows = (await client.get(f"/api/projects/{pid}/catalog/frames?frame_type=light")).json()[
            "rows"
        ]
        assert rows
        for r in rows:
            assert r["image_width"] == 8  # synthetic 8x8 FITS
            assert r["image_height"] == 8
            assert r["file_size_bytes"] > 0

    async def test_master_filter_and_dimensions(self, client, tmp_path):
        # A master flat carries FILTER + NAXIS → Masters tab shows the bandpass
        # canonicalized from FILTER, plus dimensions from NAXIS.
        folder = tmp_path / "MMeta"
        folder.mkdir()
        _write_fits(
            folder / "masterFlat_Ha.fits",
            imagetyp="Master Flat",
            filt="Ha",
            exptime=2.2,
            extra={"NCOMBINE": 30},
        )
        pid = await _make_project(client, "MasterMeta")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        m = (await client.get(f"/api/projects/{pid}/catalog/masters")).json()["rows"][0]
        assert m["frame_type"] == "flat"
        assert m["filter_name"] == "Ha"  # from FILTER → line_name
        assert m["ncombine"] == 30
        assert m["dimensions"] == "8x8"  # from NAXIS1/NAXIS2
        assert m["total_exposure_seconds"] == 66.0  # EXPTIME 2.2 × NCOMBINE 30
        assert m["file_size_bytes"] > 0

    async def test_master_thumbnail(self, client, calib_folder):
        pid = await _make_project(client, "MasterThumb")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        master_id = (await client.get(f"/api/projects/{pid}/catalog/masters")).json()["rows"][0][
            "id"
        ]
        r = await client.get(f"/api/projects/{pid}/catalog/masters/{master_id}/thumbnail")
        assert r.status_code == 200
        assert r.content[:3] == b"\xff\xd8\xff"

    async def test_filter_summary(self, client, calib_folder):
        pid = await _make_project(client, "FilterSummary")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        stats = (
            await client.get(f"/api/projects/{pid}/catalog/filter-summary?frame_type=light")
        ).json()
        by_filter = {s["filter_name"]: s for s in stats}
        # calib_folder has 2 Ha lights @300s.
        assert by_filter["Ha"]["count"] == 2
        assert by_filter["Ha"]["total_seconds"] == 600.0
        # flats: 2 Ha @2.208s.
        fstats = (
            await client.get(f"/api/projects/{pid}/catalog/filter-summary?frame_type=flat")
        ).json()
        assert {s["filter_name"] for s in fstats} == {"Ha"}
        assert next(s for s in fstats if s["filter_name"] == "Ha")["count"] == 2

    async def test_filter_summary_rejects_bad_frame_type(self, client, calib_folder):
        pid = await _make_project(client, "FilterSummaryBad")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        r = await client.get(f"/api/projects/{pid}/catalog/filter-summary?frame_type=dark")
        assert r.status_code == 422

    async def test_frames_page_timezone_defaults_utc(self, client, calib_folder):
        pid = await _make_project(client, "TzDefault")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(calib_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        page = (await client.get(f"/api/projects/{pid}/catalog/frames")).json()
        assert page["timezone"] == "UTC"  # no location set on the project

    async def test_others_lists_files(self, client, imaging_folder):
        # imaging_folder has a PHD2 log, a notes.md (other), and a .pxiproject.
        pid = await _make_project(client, "Others")
        await client.post(f"/api/projects/{pid}/folders", json={"path": str(imaging_folder)})
        await client.post(f"/api/projects/{pid}/ingest")
        others = (await client.get(f"/api/projects/{pid}/catalog/others")).json()
        labels = {r["type_label"] for r in others["rows"]}
        assert "Log" in labels
        assert "PixInsight Project" in labels
        assert "Other" in labels

    async def test_non_frame_counts_are_project_scoped(self, client, tmp_path):
        # file_location has no project FK; non-frame counts/listings must be scoped
        # to the project's source folders (path prefix), not workspace-wide.
        a = tmp_path / "projA"
        a.mkdir()
        _write_fits(a / "a_light.fits", imagetyp="LIGHT", filt="Ha")
        (a / "Autorun_Log_A.txt").write_text("log a\n")
        b = tmp_path / "projB"
        b.mkdir()
        _write_fits(b / "b_light.fits", imagetyp="LIGHT", filt="Oiii")
        (b / "Autorun_Log_B.txt").write_text("log b\n")
        (b / "Autorun_Log_B2.txt").write_text("log b2\n")

        pa = await _make_project(client, "ScopeA")
        await client.post(f"/api/projects/{pa}/folders", json={"path": str(a)})
        await client.post(f"/api/projects/{pa}/ingest")
        pb = await _make_project(client, "ScopeB")
        await client.post(f"/api/projects/{pb}/folders", json={"path": str(b)})
        await client.post(f"/api/projects/{pb}/ingest")

        sa = (await client.get(f"/api/projects/{pa}/catalog/summary")).json()
        sb = (await client.get(f"/api/projects/{pb}/catalog/summary")).json()
        assert sa["logs"] == 1  # only projA's log, not projB's two
        assert sb["logs"] == 2
        # Others listing is likewise scoped to each project's folder.
        oa = (await client.get(f"/api/projects/{pa}/catalog/others")).json()["rows"]
        assert all(Path(r["path"]).is_relative_to(a) for r in oa if r["path"])
        assert all(not Path(r["path"]).is_relative_to(b) for r in oa if r["path"])


def test_scan_summary_names_up_to_three_problems():
    from nightcrate.api.ingest import _first_error

    errors = [{"path": f"/data/{n}.fits", "error": f"Problem {n}."} for n in range(1, 6)]
    assert _first_error([]) is None
    assert _first_error(errors[:1]) == "1.fits: Problem 1"
    assert _first_error(errors[:3]) == "1.fits: Problem 1; 2.fits: Problem 2; 3.fits: Problem 3"
    assert _first_error(errors) == (
        "1.fits: Problem 1; 2.fits: Problem 2; 3.fits: Problem 3; and 2 more"
    )
