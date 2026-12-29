from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

import check_build  # noqa: E402


def _fake_build(tmp_path: Path, monkeypatch, platform: str) -> Path:
    build_dir = tmp_path / "backend"
    (build_dir / "lib" / "nightcrate" / "db" / "migrations").mkdir(parents=True)
    executable = build_dir / (
        "nightcrate-backend.exe" if platform == "win32" else "nightcrate-backend"
    )
    executable.touch()
    if platform == "darwin":
        mlx_dir = build_dir / "lib" / "mlx"
        mlx_dir.mkdir()
        (mlx_dir / "libmlx.dylib").touch()
        (mlx_dir / "mlx.metallib").touch()

    with (check_build.ROOT / "backend" / "pyproject.toml").open("rb") as handle:
        version = tomllib.load(handle)["project"]["version"]

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        stdout = "LAN_SELFTEST_OK\n" if "--lan-selftest" in command else f"{version}\n"
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(check_build, "tree", lambda _path: {})
    monkeypatch.setattr(check_build.subprocess, "run", fake_run)
    return build_dir


def test_linux_rejects_frozen_exiv2_directory(tmp_path: Path, monkeypatch) -> None:
    build_dir = _fake_build(tmp_path, monkeypatch, "linux")
    (build_dir / "lib" / "exiv2").mkdir()

    assert check_build.check_build(build_dir) == [
        "Linux installer must leave rawpy and exiv2 out (Fred, 2026-11-22): lib/exiv2"
    ]


def test_linux_without_raw_libraries_passes(tmp_path: Path, monkeypatch) -> None:
    build_dir = _fake_build(tmp_path, monkeypatch, "linux")

    assert check_build.check_build(build_dir) == []


def test_macos_allows_frozen_exiv2_directory(tmp_path: Path, monkeypatch) -> None:
    build_dir = _fake_build(tmp_path, monkeypatch, "darwin")
    (build_dir / "lib" / "exiv2").mkdir()

    assert check_build.check_build(build_dir) == []
