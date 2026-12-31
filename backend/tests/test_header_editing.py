"""Tests for FITS header editing — PATCH /api/images/header."""

import errno
import os
import stat
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits
from httpx import ASGITransport, AsyncClient

from nightcrate.main import app
from nightcrate.services import fits_io


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
def editable_fits(tmp_path: Path) -> Path:
    """Create a FITS file with known headers for editing tests."""
    rng = np.random.default_rng(42)
    data = rng.integers(1400, 1600, size=(50, 60), dtype=np.uint16)
    hdu = fits.PrimaryHDU(data)
    hdu.header["OBJECT"] = ("M42", "Target name")
    hdu.header["FILTER"] = ("Ha", "Filter used")
    hdu.header["EXPTIME"] = 300.0
    hdu.header["OBSERVER"] = "Fred"
    hdu.header["GAIN"] = 1
    hdu.header["TRACKING"] = True
    hdu.header["IMGID"] = "'00123'"
    path = tmp_path / "images" / "editable.fits"
    path.parent.mkdir()
    hdu.writeto(path, overwrite=True)
    return path


async def test_failed_batch_preserves_exact_bytes(client: AsyncClient, editable_fits: Path):
    before = editable_fits.read_bytes()
    operations = [
        {"op": "update", "key": "OBJECT", "value": "New target"},
        {"op": "update", "key": "GAIN", "value": "bad\nvalue"},
    ]
    response = await client.patch(
        "/api/images/header", json={"path": str(editable_fits), "operations": operations}
    )
    assert response.status_code == 400
    assert editable_fits.read_bytes() == before
    assert list(editable_fits.parent.iterdir()) == [editable_fits]


@pytest.mark.parametrize("send_value", [False, True])
async def test_description_only_keeps_value_and_type(
    client: AsyncClient, editable_fits: Path, send_value: bool
):
    before = fits.getheader(editable_fits)
    operations = []
    for key in ("GAIN", "EXPTIME", "TRACKING", "IMGID"):
        operation = {"op": "update", "key": key, "comment": "New description"}
        if send_value:
            operation["value"] = str(before[key]).strip("'\"")
        operations.append(operation)
    response = await client.patch(
        "/api/images/header", json={"path": str(editable_fits), "operations": operations}
    )
    assert response.status_code == 200
    after = fits.getheader(editable_fits)
    for operation in operations:
        key = operation["key"]
        assert type(after[key]) is type(before[key])
        assert after[key] == before[key]
        assert after.comments[key] == "New description"


async def test_bad_boolean_rejected(client: AsyncClient, editable_fits: Path):
    before = editable_fits.read_bytes()
    operations = [{"op": "update", "key": "TRACKING", "value": "maybe"}]
    response = await client.patch(
        "/api/images/header", json={"path": str(editable_fits), "operations": operations}
    )
    assert response.status_code == 400
    assert "boolean" in response.json()["detail"].lower()
    assert editable_fits.read_bytes() == before


@pytest.mark.parametrize("stage", ["write", "verify", "replace"])
async def test_failure_preserves_file_and_cleans_up(
    client: AsyncClient, editable_fits: Path, monkeypatch: pytest.MonkeyPatch, stage: str
):
    before = editable_fits.read_bytes()

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "Disk full")

    if stage == "write":
        monkeypatch.setattr(fits.HDUList, "flush", fail)
    elif stage == "verify":
        monkeypatch.setattr(fits_io, "_verify_copy", fail)
    else:
        monkeypatch.setattr(os, "replace", fail)
    operations = [{"op": "update", "key": "OBJECT", "value": "New target"}]
    response = await client.patch(
        "/api/images/header", json={"path": str(editable_fits), "operations": operations}
    )
    assert response.status_code == 507
    assert "disk space" in response.json()["detail"]
    assert editable_fits.read_bytes() == before
    assert list(editable_fits.parent.iterdir()) == [editable_fits]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="Requires POSIX permissions")
async def test_read_only_folder(client: AsyncClient, editable_fits: Path):
    before = editable_fits.read_bytes()
    folder = editable_fits.parent
    mode = stat.S_IMODE(folder.stat().st_mode)
    folder.chmod(0o555)
    try:
        response = await client.patch(
            "/api/images/header",
            json={"path": str(editable_fits), "operations": [{"op": "delete", "key": "GAIN"}]},
        )
    finally:
        folder.chmod(mode)
    assert response.status_code == 403
    assert "read-only" in response.json()["detail"]
    assert editable_fits.read_bytes() == before
    assert list(folder.iterdir()) == [editable_fits]


def test_symlink_and_mode_preserved(editable_fits: Path):
    link = editable_fits.with_name("link.fits")
    link.symlink_to(editable_fits.name)
    editable_fits.chmod(0o640)
    mode = stat.S_IMODE(editable_fits.stat().st_mode)
    fits_io.update_header(link, 0, [{"op": "delete", "key": "GAIN"}])
    assert link.is_symlink()
    assert "GAIN" not in fits.getheader(editable_fits)
    assert stat.S_IMODE(editable_fits.stat().st_mode) == mode
    assert set(editable_fits.parent.iterdir()) == {editable_fits, link}


@pytest.mark.parametrize("change", ["mtime", "size"])
def test_concurrent_change_preserved(editable_fits: Path, monkeypatch: pytest.MonkeyPatch, change):
    before = editable_fits.read_bytes()
    original = editable_fits.stat()
    verify = fits_io._verify_copy

    def change_original(*args):
        cards = verify(*args)
        if change == "size":
            editable_fits.write_bytes(before + b"external change")
            os.utime(editable_fits, ns=(original.st_atime_ns, original.st_mtime_ns))
        else:
            os.utime(editable_fits, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000))
        return cards

    monkeypatch.setattr(fits_io, "_verify_copy", change_original)
    with pytest.raises(ValueError, match="changed during editing"):
        fits_io.update_header(editable_fits, 0, [{"op": "delete", "key": "GAIN"}])
    if change == "size":
        assert editable_fits.read_bytes() == before + b"external change"
    else:
        assert editable_fits.stat().st_mtime_ns != original.st_mtime_ns
        assert editable_fits.read_bytes() == before
    assert list(editable_fits.parent.iterdir()) == [editable_fits]


def _data_blocks(path: Path) -> list[bytes]:
    contents = path.read_bytes()
    with fits.open(path, disable_image_compression=True) as hdul:
        blocks = []
        for hdu in hdul:
            info = hdu.fileinfo()
            start = info["datLoc"]
            blocks.append(contents[start : start + info["datSpan"]])
        return blocks


def test_compression_metadata_is_protected(editable_fits: Path):
    with fits.open(editable_fits, mode="append") as hdul:
        hdul.append(fits.CompImageHDU(np.ones((10, 10), dtype=np.int16)))
    before = editable_fits.read_bytes()
    with pytest.raises(ValueError, match="compression keyword"):
        fits_io.update_header(editable_fits, 1, [{"op": "delete", "key": "ZIMAGE"}])
    assert editable_fits.read_bytes() == before
    assert list(editable_fits.parent.iterdir()) == [editable_fits]


@pytest.mark.parametrize("kind", ["image", "compressed", "quantized"])
def test_growing_header_preserves_all_data_blocks(editable_fits: Path, kind: str):
    image = np.arange(400, dtype=np.int16).reshape(20, 20)
    if kind == "quantized":
        image = np.random.default_rng(4).normal(size=(100, 100)).astype(np.float32)
    extension = fits.ImageHDU(image) if kind == "image" else fits.CompImageHDU(image)
    with fits.open(editable_fits, mode="append") as hdul:
        hdul.append(extension)
        hdul.append(fits.ImageHDU(image + 1))
    before = _data_blocks(editable_fits)
    decoded = fits.getdata(editable_fits, 1, memmap=False)
    operations = [{"op": "add", "key": f"TEST{i}", "value": str(i)} for i in range(40)]
    fits_io.update_header(editable_fits, 1, operations)
    assert _data_blocks(editable_fits) == before
    with fits.open(editable_fits) as hdul:
        assert hdul[1].header["TEST39"] == 39
        np.testing.assert_array_equal(hdul[1].data, decoded)
        np.testing.assert_array_equal(hdul[2].data, image + 1)
    assert list(editable_fits.parent.iterdir()) == [editable_fits]


@pytest.mark.parametrize(
    "damage",
    [
        "keyword",
        "data",
        pytest.param(
            "truncate",
            marks=pytest.mark.filterwarnings("ignore:File may have been truncated"),
        ),
    ],
)
def test_verification_rejects_damaged_copy(
    editable_fits: Path, monkeypatch: pytest.MonkeyPatch, damage: str
):
    before = editable_fits.read_bytes()
    edit = fits_io._edit_copy

    def damage_copy(path, *args):
        expected = edit(path, *args)
        content = path.read_bytes()
        if damage == "keyword":
            path.write_bytes(content.replace(b"New target", b"Bad target"))
        elif damage == "data":
            path.write_bytes(content[:-1] + b"X")
        else:
            path.write_bytes(content[:-1])
        return expected

    monkeypatch.setattr(fits_io, "_edit_copy", damage_copy)
    with pytest.raises(ValueError, match="FITS"):
        fits_io.update_header(
            editable_fits, 0, [{"op": "update", "key": "OBJECT", "value": "New target"}]
        )
    assert editable_fits.read_bytes() == before
    assert list(editable_fits.parent.iterdir()) == [editable_fits]


class TestUpdateOperation:
    async def test_update_value(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "update", "key": "OBJECT", "value": "NGC 1234"}],
            },
        )
        assert resp.status_code == 200
        cards = resp.json()
        obj = next(c for c in cards if c["key"] == "OBJECT")
        assert obj["value"] == "NGC 1234"

    async def test_update_value_and_comment(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [
                    {
                        "op": "update",
                        "key": "OBJECT",
                        "value": "IC 1396",
                        "comment": "Elephant Trunk",
                    }
                ],
            },
        )
        assert resp.status_code == 200
        cards = resp.json()
        obj = next(c for c in cards if c["key"] == "OBJECT")
        assert obj["value"] == "IC 1396"
        assert obj["comment"] == "Elephant Trunk"

    async def test_update_preserves_comment_when_omitted(
        self, client: AsyncClient, editable_fits: Path
    ):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "update", "key": "OBJECT", "value": "NGC 7000"}],
            },
        )
        assert resp.status_code == 200
        cards = resp.json()
        obj = next(c for c in cards if c["key"] == "OBJECT")
        assert obj["comment"] == "Target name"

    async def test_update_nonexistent_key_400(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "update", "key": "NOSUCHKEY", "value": "x"}],
            },
        )
        assert resp.status_code == 400
        assert "not found" in resp.json()["detail"].lower()


class TestAddOperation:
    async def test_add_keyword(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [
                    {"op": "add", "key": "TELESCOP", "value": "C11", "comment": "Telescope"}
                ],
            },
        )
        assert resp.status_code == 200
        cards = resp.json()
        tel = next(c for c in cards if c["key"] == "TELESCOP")
        assert tel["value"] == "C11"
        assert tel["comment"] == "Telescope"

    async def test_add_duplicate_key_400(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "add", "key": "OBJECT", "value": "duplicate"}],
            },
        )
        assert resp.status_code == 400
        assert "already exists" in resp.json()["detail"].lower()


class TestDeleteOperation:
    async def test_delete_keyword(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "delete", "key": "OBSERVER"}],
            },
        )
        assert resp.status_code == 200
        cards = resp.json()
        keys = {c["key"] for c in cards}
        assert "OBSERVER" not in keys

    async def test_delete_nonexistent_key_400(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "delete", "key": "NOSUCHKEY"}],
            },
        )
        assert resp.status_code == 400
        assert "not found" in resp.json()["detail"].lower()


class TestStructuralKeywordProtection:
    @pytest.mark.parametrize("key", ["SIMPLE", "BITPIX", "NAXIS", "NAXIS1", "NAXIS2"])
    async def test_cannot_update_structural(self, client: AsyncClient, editable_fits: Path, key):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "update", "key": key, "value": "bad"}],
            },
        )
        assert resp.status_code == 400
        assert "structural" in resp.json()["detail"].lower()

    async def test_cannot_delete_structural(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "delete", "key": "BITPIX"}],
            },
        )
        assert resp.status_code == 400

    async def test_cannot_add_structural(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "add", "key": "NAXIS3", "value": "1"}],
            },
        )
        assert resp.status_code == 400


class TestPathValidation:
    async def test_archive_path_rejected(self, client: AsyncClient, tmp_path: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": f"{tmp_path}/archive.zip::entry.fits",
                "hdu": 0,
                "operations": [{"op": "update", "key": "OBJECT", "value": "x"}],
            },
        )
        assert resp.status_code == 400
        assert "virtual path" in resp.json()["detail"].lower()

    async def test_file_not_found_404(self, client: AsyncClient, tmp_path: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(tmp_path / "nonexistent.fits"),
                "hdu": 0,
                "operations": [{"op": "update", "key": "OBJECT", "value": "x"}],
            },
        )
        assert resp.status_code == 404

    async def test_non_fits_rejected(self, client: AsyncClient, tmp_path: Path):
        png = tmp_path / "image.png"
        png.write_bytes(b"\x89PNG\r\n")
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(png),
                "hdu": 0,
                "operations": [{"op": "update", "key": "OBJECT", "value": "x"}],
            },
        )
        assert resp.status_code == 422


class TestBatchOperations:
    async def test_multiple_operations(self, client: AsyncClient, editable_fits: Path):
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [
                    {"op": "update", "key": "OBJECT", "value": "NGC 2024"},
                    {"op": "add", "key": "TELESCOP", "value": "C11"},
                    {"op": "delete", "key": "OBSERVER"},
                ],
            },
        )
        assert resp.status_code == 200
        cards = resp.json()
        keys = {c["key"] for c in cards}
        obj = next(c for c in cards if c["key"] == "OBJECT")
        assert obj["value"] == "NGC 2024"
        assert "TELESCOP" in keys
        assert "OBSERVER" not in keys

    async def test_file_actually_modified_on_disk(self, client: AsyncClient, editable_fits: Path):
        """Verify the FITS file on disk is actually modified after editing."""
        await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "update", "key": "OBJECT", "value": "DiskCheck"}],
            },
        )
        # Re-read directly from disk
        with fits.open(editable_fits) as hdul:
            assert hdul[0].header["OBJECT"] == "DiskCheck"

    async def test_numeric_type_preserved_on_update(self, client: AsyncClient, editable_fits: Path):
        """Updating a numeric keyword preserves its FITS type (not converted to string)."""
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "update", "key": "EXPTIME", "value": "600.0"}],
            },
        )
        assert resp.status_code == 200
        with fits.open(editable_fits) as hdul:
            val = hdul[0].header["EXPTIME"]
            assert isinstance(val, float)
            assert val == 600.0

    async def test_added_numeric_value_stored_as_number(
        self, client: AsyncClient, editable_fits: Path
    ):
        """Adding a keyword with a numeric string stores it as a number in FITS."""
        resp = await client.patch(
            "/api/images/header",
            json={
                "path": str(editable_fits),
                "hdu": 0,
                "operations": [{"op": "add", "key": "AIRMASS", "value": "1.23"}],
            },
        )
        assert resp.status_code == 200
        with fits.open(editable_fits) as hdul:
            val = hdul[0].header["AIRMASS"]
            assert isinstance(val, float)
            assert val == 1.23


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="Requires POSIX permissions")
async def test_write_protected_file_is_left_alone(client: AsyncClient, editable_fits: Path):
    before = editable_fits.read_bytes()
    editable_fits.chmod(0o444)
    response = await client.patch(
        "/api/images/header",
        json={"path": str(editable_fits), "operations": [{"op": "delete", "key": "GAIN"}]},
    )
    assert response.status_code == 403
    assert "read-only" in response.json()["detail"]
    assert editable_fits.read_bytes() == before
    assert list(editable_fits.parent.iterdir()) == [editable_fits]


def test_long_value_keeps_as_much_comment_as_fits(editable_fits: Path):
    comment = "Name of the object as entered in the sequencer"
    fits.setval(editable_fits, "OBJECT", value="M 31", comment=comment)
    value = "NGC 7000 North America Nebula mosaic"
    fits_io.update_header(editable_fits, 0, [{"op": "update", "key": "OBJECT", "value": value}])
    header = fits.getheader(editable_fits)
    assert header["OBJECT"] == value
    assert header.comments["OBJECT"]
    assert comment.startswith(header.comments["OBJECT"])


def test_long_number_is_stored_as_the_card_can_hold_it(editable_fits: Path):
    operation = {"op": "add", "key": "RA", "value": "-0.012345678901234567"}
    fits_io.update_header(editable_fits, 0, [operation])
    assert fits.getheader(editable_fits)["RA"] == pytest.approx(-0.012345678901234567, abs=1e-15)


@pytest.mark.parametrize("extra_cards", [0, 60])
def test_file_without_final_padding_can_be_edited(editable_fits: Path, extra_cards: int):
    pixels = fits.getdata(editable_fits, memmap=False)
    with fits.open(editable_fits) as hdul:
        end = hdul[0].fileinfo()["datLoc"] + hdul[0].size
    editable_fits.write_bytes(editable_fits.read_bytes()[:end])
    operations = [{"op": "update", "key": "OBJECT", "value": "M43"}]
    operations += [{"op": "add", "key": f"KEY{n}", "value": str(n)} for n in range(extra_cards)]
    fits_io.update_header(editable_fits, 0, operations)
    assert fits.getheader(editable_fits)["OBJECT"] == "M43"
    np.testing.assert_array_equal(fits.getdata(editable_fits), pixels)


def test_file_missing_pixels_is_not_edited(editable_fits: Path):
    with fits.open(editable_fits) as hdul:
        end = hdul[0].fileinfo()["datLoc"] + hdul[0].size
    editable_fits.write_bytes(editable_fits.read_bytes()[: end - 2])
    before = editable_fits.read_bytes()
    with pytest.raises(ValueError, match="incomplete"):
        fits_io.update_header(editable_fits, 0, [{"op": "update", "key": "OBJECT", "value": "M43"}])
    assert editable_fits.read_bytes() == before


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("BIGNUM", "1" * 71),
        ("A" * 55, "12345678901234567890"),
        ("LABEL", "A" * 70 + "&"),
        ("A" * 55, "1.0000000000001"),
    ],
)
def test_value_that_would_be_cut_is_refused(editable_fits: Path, key: str, value: str):
    before = editable_fits.read_bytes()
    with pytest.raises(ValueError, match="too long to store"):
        fits_io.update_header(editable_fits, 0, [{"op": "add", "key": key, "value": value}])
    assert editable_fits.read_bytes() == before


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TFORM1", "E"),
        ("HIERARCH TFORM1", "E"),
        ("tform1 ", "E"),
        ("PCOUNT", "100"),
        ("TFIELDS", "0"),
        ("TZERO1", "5"),
    ],
)
def test_table_layout_is_protected(tmp_path: Path, key: str, value: str):
    path = tmp_path / "table.fits"
    column = fits.Column(name="N", format="J", array=np.array([1, 2], dtype=np.int32))
    fits.HDUList([fits.PrimaryHDU(), fits.BinTableHDU.from_columns([column])]).writeto(path)
    before = path.read_bytes()
    op = "add" if key == "TZERO1" else "update"
    with pytest.raises(ValueError, match="structural keyword"):
        fits_io.update_header(path, 1, [{"op": op, "key": key, "value": value}])
    assert path.read_bytes() == before


def test_text_table_is_padded_with_spaces(tmp_path: Path):
    path = tmp_path / "text.fits"
    column = fits.Column(name="N", format="A5", array=np.array(["one", "two"]))
    table = fits.TableHDU.from_columns([column])
    fits.HDUList([fits.PrimaryHDU(), table]).writeto(path)
    with fits.open(path) as hdul:
        end = hdul[1].fileinfo()["datLoc"] + hdul[1].size
    rows = path.read_bytes()[end - table.size : end]
    path.write_bytes(path.read_bytes()[:end])
    fits_io.update_header(path, 1, [{"op": "add", "key": "NOTE", "value": "x"}])
    data = path.read_bytes()
    assert len(data) % 2880 == 0
    assert data.endswith(rows + b" " * (2880 - len(rows)))


@pytest.mark.parametrize("extra_cards", [0, 60])
def test_file_with_stray_bytes_at_the_end_can_be_edited(editable_fits: Path, extra_cards: int):
    pixels = fits.getdata(editable_fits, memmap=False)
    with editable_fits.open("ab") as stream:
        stream.write(b"abc")
    operations = [{"op": "update", "key": "OBJECT", "value": "M43"}]
    operations += [{"op": "add", "key": f"KEY{n}", "value": str(n)} for n in range(extra_cards)]
    fits_io.update_header(editable_fits, 0, operations)
    assert fits.getheader(editable_fits)["OBJECT"] == "M43"
    np.testing.assert_array_equal(fits.getdata(editable_fits), pixels)


def test_keyword_too_long_for_its_value_is_a_readable_error(editable_fits: Path):
    with fits.open(editable_fits) as hdul:
        header = hdul[0].header
        header.append(fits.Card.fromstring(f"HIERARCH {'A' * 66}= 'M'"))
        hdul.writeto(editable_fits.with_name("long.fits"))
    path = editable_fits.with_name("long.fits")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="too long"):
        fits_io.update_header(path, 0, [{"op": "update", "key": "A" * 66, "value": "NN"}])
    assert path.read_bytes() == before


def _block_swaps(monkeypatch: pytest.MonkeyPatch, count: int, winerror: int | None, during=None):
    """Make the first ``count`` replacements fail as Windows does."""
    replace, calls, sleeps = os.replace, [], []

    def blocked(source, target):
        calls.append(target)
        if len(calls) <= count:
            if during:
                during()
            error = PermissionError(errno.EACCES, "Access is denied")
            if winerror:
                error.winerror = winerror
            raise error
        replace(source, target)

    monkeypatch.setattr(fits_io.os, "replace", blocked)
    monkeypatch.setattr(fits_io.time, "sleep", sleeps.append)
    return calls, sleeps


@pytest.mark.parametrize("winerror", [5, 32])
def test_briefly_locked_file_is_retried(editable_fits: Path, monkeypatch, winerror: int):
    calls, sleeps = _block_swaps(monkeypatch, 2, winerror)
    fits_io.update_header(editable_fits, 0, [{"op": "delete", "key": "GAIN"}])
    assert (len(calls), sleeps) == (3, [0.05, 0.1])
    assert "GAIN" not in fits.getheader(editable_fits)


@pytest.mark.parametrize(("winerror", "attempts"), [(5, 6), (None, 1)])
def test_locked_file_is_left_alone(editable_fits: Path, monkeypatch, winerror, attempts: int):
    before = editable_fits.read_bytes()
    calls, _ = _block_swaps(monkeypatch, 99, winerror)
    with pytest.raises(PermissionError):
        fits_io.update_header(editable_fits, 0, [{"op": "delete", "key": "GAIN"}])
    assert len(calls) == attempts
    assert editable_fits.read_bytes() == before
    assert list(editable_fits.parent.iterdir()) == [editable_fits]


def test_change_while_waiting_to_retry_is_preserved(editable_fits: Path, monkeypatch):
    changed = editable_fits.read_bytes() + b"external change"
    _block_swaps(monkeypatch, 1, 32, during=lambda: editable_fits.write_bytes(changed))
    with pytest.raises(ValueError, match="changed during editing"):
        fits_io.update_header(editable_fits, 0, [{"op": "delete", "key": "GAIN"}])
    assert editable_fits.read_bytes() == changed
