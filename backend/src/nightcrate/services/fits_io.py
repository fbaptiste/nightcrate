"""FITS file I/O — loading image data, reading headers, listing extensions."""

import os
import shutil
import stat
import tempfile
from pathlib import Path
from threading import Lock
from typing import BinaryIO

import numpy as np
from astropy.io import fits

from nightcrate.services.fits_header_map import get_keyword_description
from nightcrate.services.imaging import normalize_to_01, reshape_color


def _hdu_index(hdul: fits.HDUList, hdu: int) -> fits.ImageHDU | fits.PrimaryHDU:
    if hdu < 0 or hdu >= len(hdul):
        raise ValueError(f"HDU index {hdu} out of range (file has {len(hdul)} HDUs)")
    return hdul[hdu]


def load_image_data(source: Path | BinaryIO, hdu: int = 0) -> np.ndarray:
    """Load image data as float64 array normalized to [0, 1].

    Returns shape (H, W) for mono or (3, H, W) for color.
    """
    with fits.open(source, memmap=False) as hdul:
        target = _hdu_index(hdul, hdu)
        if target.data is None:
            raise ValueError(f"HDU {hdu} contains no image data")
        data = normalize_to_01(target.data)
    return reshape_color(data)


def read_header(source: Path | BinaryIO, hdu: int = 0) -> list[dict]:
    """Return all header cards for the given HDU as {key, value, comment, description} dicts."""
    with fits.open(source, memmap=False) as hdul:
        return _header_cards(_hdu_index(hdul, hdu).header)


def read_scan_header(source: Path | BinaryIO) -> tuple[list[dict], bool]:
    """Check the primary data block's declared extent without loading pixels."""
    if isinstance(source, Path):
        size = source.stat().st_size
        with source.open("rb") as stream:
            plain = stream.read(6) == b"SIMPLE"
    else:
        size = source.seek(0, os.SEEK_END)
        source.seek(0)
        plain = source.read(6) == b"SIMPLE"
        source.seek(0)
    with fits.open(source, memmap=False) as hdul:
        target = _hdu_index(hdul, 0)
        info = target.fileinfo()
        # datSpan includes the padding to a full 2880-byte block. A file without
        # it still holds every pixel, so compare the data alone.
        # astropy also opens a compressed file named .fits, whose size on disk says
        # nothing about its pixels.
        incomplete = plain and info is not None and info["datLoc"] + target.size > size
        return _header_cards(target.header), incomplete


def _display_value(value) -> str:
    return str(value).strip("'\"")


def _header_cards(header: fits.Header) -> list[dict]:
    return [
        {
            "key": card.keyword,
            "value": _display_value(card.value),
            "comment": card.comment,
            "description": get_keyword_description(card.keyword),
        }
        for card in header.cards
    ]


STRUCTURAL_KEYWORDS = frozenset(
    {
        "SIMPLE",
        "NAXIS",
        "NAXIS1",
        "NAXIS2",
        "NAXIS3",
        "EXTEND",
        "BZERO",
        "BSCALE",
        "COMMENT",
        "HISTORY",
        "END",
        "",
        "BITPIX",
    }
)


def _coerce_value(raw: str, existing=None):
    """Coerce a string value to its original FITS type when possible.

    For updates, matches the type of the existing value (int, float, bool).
    For adds, attempts int then float, falling back to string.
    """
    if existing is not None:
        if isinstance(existing, bool):
            spelling = raw.strip().upper()
            if spelling in ("TRUE", "T", "1", "YES"):
                return True
            if spelling in ("FALSE", "F", "0", "NO"):
                return False
            raise ValueError("Invalid Boolean value. Use True or False.")
        if isinstance(existing, int):
            try:
                return int(raw)
            except ValueError:
                pass
        if isinstance(existing, float):
            try:
                return float(raw)
            except ValueError:
                pass
        return raw

    # New keyword — try int, then float, then string
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


_replace_lock = Lock()


def update_header(
    path: Path,
    hdu: int,
    operations: list[dict],
) -> list[dict]:
    """Publish a verified FITS edit in one replacement, preserving symlinks."""
    path = path.resolve(strict=True)
    original = path.stat()
    # Astropy creates its own temporary files when a header grows. Keep those
    # hidden and clean them up too, even if its resize fails midway.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".nightcrate-") as directory:
        staged = Path(directory) / "header.tmp"
        shutil.copyfile(path, staged)
        expected = _edit_copy(staged, hdu, operations)
        with staged.open("r+b") as saved:
            os.fsync(saved.fileno())
        cards = _verify_copy(path, staged, hdu, expected)
        staged.chmod(stat.S_IMODE(original.st_mode))
        with _replace_lock:
            current = path.stat()
            if (
                not os.path.samestat(original, current)
                or current.st_size != original.st_size
                or current.st_mtime_ns != original.st_mtime_ns
            ):
                raise ValueError("The FITS file changed during editing. Reload it and try again.")
            os.replace(staged, path)
        return cards


def _edit_copy(path: Path, hdu: int, operations: list[dict]) -> dict:
    # Edit compressed images as binary tables. Editing the image view makes
    # Astropy recompress the tiles, which can change quantized pixel values.
    with fits.open(path, mode="update", memmap=False, disable_image_compression=True) as hdul:
        target = _hdu_index(hdul, hdu)
        header = target.header
        image_header = fits.getheader(path, hdu) if header.get("ZIMAGE") else None

        # Validate all operations first (fail-fast)
        for op_dict in operations:
            op = op_dict["op"]
            key = op_dict["key"].upper()

            if key in STRUCTURAL_KEYWORDS or key.startswith("NAXIS"):
                raise ValueError(f"Cannot modify structural keyword: {key}")
            if image_header is not None and key in header and key not in image_header:
                raise ValueError(f"Cannot modify compression keyword: {key}")

            if op == "update":
                if key not in header:
                    raise ValueError(f"Keyword not found: {key}")
            elif op == "add":
                if key in header:
                    raise ValueError(f"Keyword already exists: {key}")
            elif op == "delete":
                if key not in header:
                    raise ValueError(f"Keyword not found: {key}")
            else:
                raise ValueError(f"Unknown operation: {op}")

        expected = {}
        for op_dict in operations:
            op = op_dict["op"]
            key = op_dict["key"].upper()

            if op == "update":
                raw = op_dict.get("value")
                existing = header[key]
                if raw is not None and raw != _display_value(existing):
                    header[key] = _coerce_value(raw, existing)
                comment = op_dict.get("comment")
                if comment is not None:
                    header.comments[key] = comment
            elif op == "add":
                raw = op_dict.get("value") or ""
                value = _coerce_value(raw)
                comment = op_dict.get("comment") or ""
                header.append((key, value, comment))
            elif op == "delete":
                del header[key]

            expected[key] = None if op == "delete" else (header[key], header.comments[key])

    # Update mode flushes on close. A second flush can reuse a closed file
    # after Astropy resizes a compressed extension.
    return expected


def _verify_copy(original: Path, staged: Path, hdu: int, expected: dict) -> list[dict]:
    with (
        fits.open(original, memmap=False) as before,
        fits.open(staged, memmap=False) as after,
        original.open("rb") as source,
        staged.open("rb") as saved,
    ):
        header = _hdu_index(after, hdu).header
        for key, edit in expected.items():
            if edit is None:
                matches = key not in header
            else:
                value, comment = edit
                matches = (
                    key in header
                    and type(header[key]) is type(value)
                    and header[key] == value
                    and header.comments[key] == comment
                )
            if not matches:
                raise ValueError(f"Could not verify the saved FITS keyword {key}.")

        if len(before) != len(after):
            raise ValueError("The number of FITS extensions changed during editing.")
        # Compare on-disk blocks (including compressed tiles and table heaps).
        # Header growth can move each block to a different offset.
        for old, new in zip(before, after, strict=True):
            left, right = old.fileinfo(), new.fileinfo()
            remaining = left["datSpan"]
            if remaining != right["datSpan"]:
                raise ValueError("The FITS data size changed during editing.")
            source.seek(left["datLoc"])
            saved.seek(right["datLoc"])
            while remaining:
                size = min(remaining, 1024 * 1024)
                block = source.read(size)
                if len(block) != size or block != saved.read(size):
                    raise ValueError("The FITS data changed during editing.")
                remaining -= size
        return _header_cards(header)


def list_extensions(source: Path | BinaryIO) -> list[dict]:
    """Return a summary of all HDUs: index, name, type, has_image."""
    with fits.open(source, memmap=False) as hdul:
        result = []
        for i, hdu_obj in enumerate(hdul):
            has_image = (
                isinstance(hdu_obj, (fits.PrimaryHDU, fits.ImageHDU))
                and int(hdu_obj.header.get("NAXIS", 0)) >= 2
                and int(hdu_obj.header.get("NAXIS1", 0)) > 0
                and int(hdu_obj.header.get("NAXIS2", 0)) > 0
            )
            result.append(
                {
                    "index": i,
                    "name": hdu_obj.name or f"HDU {i}",
                    "type": type(hdu_obj).__name__,
                    "has_image": has_image,
                }
            )
        return result
