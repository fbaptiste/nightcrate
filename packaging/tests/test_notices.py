from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

import notices  # noqa: E402
from notices import (  # noqa: E402
    NoticeError,
    _attach_bundled_licence_files,
    _check_mpl_tree,
    _frozen_distribution_versions,
    _frozen_python_inventory,
    _gcc_runtime_version,
    _gcc_source_versions,
    _installed_distributions,
    _interpreter_native_candidates,
    _licence_identifiers,
    _notices_text,
    _owner_for_python_native,
    _python_components,
    _run,
    _system_natives,
    bundled_native_component,
    evaluate_licence,
    has_applied_mpl_incompatibility,
    load_policy,
    render,
)

POLICY = load_policy(Path(__file__).parents[1] / "licence_policy.toml")


def test_library_zip_modules_are_attributed_to_python_components(
    tmp_path: Path,
) -> None:
    backend = tmp_path / "backend"
    library = backend / "lib"
    library.mkdir(parents=True)
    distributions = _installed_distributions()
    aiofiles_version = distributions["aiofiles"].version
    with zipfile.ZipFile(library / "library.zip", "w") as frozen_zip:
        frozen_zip.writestr("typing_extensions.pyc", b"third party")
        frozen_zip.writestr("json/__init__.pyc", b"stdlib")
        frozen_zip.writestr(
            f"aiofiles-{aiofiles_version}.dist-info/METADATA",
            f"Metadata-Version: 2.4\nName: aiofiles\nVersion: {aiofiles_version}\n",
        )
    frozen_versions = _frozen_distribution_versions(backend)

    components, modules = _python_components(
        backend,
        [],
        distributions,
        POLICY,
        frozen_versions,
    )

    assert any(component["name"] == "typing_extensions" for component in components)
    assert any(component["name"] == "aiofiles" for component in components)
    module_owners = {item["path"]: item["owner"] for item in modules}
    assert module_owners["lib/library.zip!typing_extensions.pyc"]["name"] == (
        "typing_extensions"
    )
    assert module_owners["lib/library.zip!json/__init__.pyc"] == {
        "kind": "cpython",
        "name": "CPython",
        "version": notices.platform.python_version(),
    }


def test_unknown_library_zip_module_fails_with_its_name(tmp_path: Path) -> None:
    library = tmp_path / "backend" / "lib"
    library.mkdir(parents=True)
    with zipfile.ZipFile(library / "library.zip", "w") as frozen_zip:
        frozen_zip.writestr("mystery.pyc", b"unknown")

    with pytest.raises(NoticeError, match="mystery.pyc.*no distribution owner"):
        _frozen_python_inventory(tmp_path / "backend", _installed_distributions())


class _RecordDistribution:
    def __init__(self, name: str, files: list[str]):
        self.metadata = {"Name": name}
        self.version = "1.0"
        self.files = files

    def read_text(self, _name: str) -> str | None:
        return None


def test_wheel_library_folder_under_lib_is_attributed_to_its_wheel(
    tmp_path: Path,
) -> None:
    library = tmp_path / "backend" / "lib"
    (library / "numpy.libs").mkdir(parents=True)
    (library / "numpy.libs" / "libscipy_openblas64_-abc.dll").write_bytes(b"MZ")
    distributions = {
        "numpy": _RecordDistribution(
            "numpy",
            [
                "numpy/__init__.py",
                "numpy.libs/libscipy_openblas64_-abc.dll",
                "numpy-2.3.4.dist-info/RECORD",
            ],
        )
    }

    modules, names = _frozen_python_inventory(tmp_path / "backend", distributions)

    assert modules == []
    assert names == {"numpy"}


def test_unowned_folder_under_lib_fails_with_its_path(tmp_path: Path) -> None:
    library = tmp_path / "backend" / "lib"
    (library / "mystery.libs").mkdir(parents=True)

    with pytest.raises(NoticeError, match=r"lib/mystery\.libs.*no distribution owner"):
        _frozen_python_inventory(tmp_path / "backend", {})


def test_subprocess_output_is_decoded_as_strict_utf8() -> None:
    output = _run(
        [
            sys.executable,
            "-c",
            "import os; os.write(1, 'Ł'.encode('utf-8'))",
        ]
    )

    assert output == "Ł"


def test_invalid_utf8_subprocess_output_fails_with_command_name() -> None:
    command = [
        sys.executable,
        "-c",
        "import os; os.write(1, b'\\x81')",
    ]

    with pytest.raises(NoticeError, match="produced output that is not valid UTF-8"):
        _run(command)


def test_or_expression_accepts_one_allowed_alternative() -> None:
    assert evaluate_licence("example", "MIT OR Proprietary", POLICY) == "MIT"


def test_r_efi_uses_the_reviewed_mit_alternative() -> None:
    expression = "MIT OR Apache-2.0 OR LGPL-2.1-or-later"
    assert evaluate_licence("r-efi", expression, POLICY) == "MIT"


def test_choice_keys_are_canonicalised() -> None:
    policy = {
        "accepted": ["Apache-2.0", "GPL-2.0-only"],
        "choices": {"self_cell": "Apache-2.0"},
    }
    assert (
        evaluate_licence(
            "self-cell",
            "GPL-2.0-only OR Apache-2.0",
            policy,
        )
        == "Apache-2.0"
    )


def test_scoped_cdla_exception_is_limited_to_webpki_root_certs() -> None:
    assert (
        evaluate_licence("webpki-root-certs", "CDLA-Permissive-2.0", POLICY)
        == "CDLA-Permissive-2.0"
    )
    with pytest.raises(NoticeError, match="other-roots"):
        evaluate_licence("other-roots", "CDLA-Permissive-2.0", POLICY)


def test_unknown_licence_fails_with_package_name() -> None:
    with pytest.raises(NoticeError, match="mystery-package"):
        evaluate_licence("mystery-package", "LicenseRef-Unknown", POLICY)


def test_raw_wheel_native_files_have_one_reviewed_component() -> None:
    distributions = _installed_distributions()
    components: set[str] = set()
    for package in ("rawpy", "exiv2"):
        distribution = distributions[package]
        native_files = [
            Path(str(item)).name
            for item in distribution.files or []
            if notices._is_native(Path(str(item)))
        ]
        assert native_files
        for filename in native_files:
            component = bundled_native_component(package, filename, POLICY)
            assert component is not None
            components.add(component["name"])

    assert {
        "rawpy native extension",
        "LibRaw",
        "JasPer",
        "libjpeg-turbo",
        "Little CMS",
        "python-exiv2 native extension",
        "Exiv2",
        "INIReader",
        "inih",
        "Brotli",
        "GNU libintl",
    } <= components


def test_declared_wheel_with_new_native_file_fails_closed() -> None:
    with pytest.raises(NoticeError, match="rawpy.*no bundled-library policy"):
        bundled_native_component("rawpy", "libmystery.1.dylib", POLICY)


@pytest.mark.parametrize(
    ("package", "filename", "expected_name", "expected_licence"),
    [
        ("rawpy", "raw_r.dll", "LibRaw", "LGPL-2.1-only"),
        ("rawpy", "vcomp140.dll", "Microsoft Visual C++ runtime", "system"),
        (
            "rawpy",
            "libgomp-962b742a.so.1.0.0",
            "GCC OpenMP runtime",
            "GPL-3.0-or-later WITH GCC-exception-3.1",
        ),
        (
            "exiv2",
            "exiv2-02581fd3ca2d7d4259bb8bcbdc81715d.dll",
            "Exiv2",
            "GPL-2.0-or-later",
        ),
        (
            "exiv2",
            "libcurl-7643f11d0a648efcf5f1013d74ccde8e.dll",
            "libcurl",
            "curl",
        ),
        (
            "exiv2",
            "msvcp140-a4c2229bdc2a2a630acdc095b4d86008.dll",
            "Microsoft Visual C++ runtime",
            "system",
        ),
    ],
)
def test_ci_wheel_native_files_have_one_reviewed_component(
    package: str,
    filename: str,
    expected_name: str,
    expected_licence: str,
) -> None:
    component = bundled_native_component(package, filename, POLICY)

    assert component is not None
    assert component["name"] == expected_name
    assert component["selected_licence"] == expected_licence
    if expected_licence == "system":
        assert component["system_library"] is True


def test_windows_exiv2_libcurl_declares_embedded_openssl() -> None:
    component = bundled_native_component(
        "exiv2",
        "libcurl-7643f11d0a648efcf5f1013d74ccde8e.dll",
        POLICY,
    )

    assert component is not None
    assert component["embedded_components"] == [
        {
            "name": "OpenSSL",
            "version": "3.3.2",
            "licence": "Apache-2.0",
            "selected_licence": "Apache-2.0",
            "source_url": "https://www.openssl.org/",
            "notice_file": "Apache-2.0.txt",
        }
    ]


def test_every_policy_licence_has_canonical_text() -> None:
    text_dir = Path(__file__).parents[1] / "licence-texts"
    expressions = [
        *POLICY["accepted"],
        *POLICY["scoped"],
        *POLICY["choices"].values(),
    ]
    identifiers = {
        identifier
        for expression in expressions
        for identifier in _licence_identifiers(expression)
    }

    missing = sorted(
        identifier
        for identifier in identifiers
        if not (text_dir / f"{identifier}.txt").is_file()
    )
    assert missing == []


def test_embedded_native_components_render_with_their_own_notices(
    tmp_path: Path,
) -> None:
    policy = {
        "accepted": ["MIT", "Apache-2.0"],
        "bundled_native": [
            {
                "package": "demo",
                "files": r"demo\.so",
                "component": "demo extension",
                "licence": "MIT",
                "source_url": "https://example.test/demo",
                "embedded": [
                    {
                        "component": "embedded crypto",
                        "licence": "Apache-2.0",
                        "source_url": "https://example.test/crypto",
                        "notice_file": "embedded/LICENCE",
                    }
                ],
            }
        ],
    }
    component = bundled_native_component("demo", "demo.so", policy)
    assert component is not None
    embedded_notice = tmp_path / "embedded" / "LICENCE"
    embedded_notice.parent.mkdir()
    embedded_notice.write_text(
        "Copyright Embedded Authors\n\nApache notice",
        encoding="utf-8",
    )
    _attach_bundled_licence_files(
        component,
        _RecordDistribution("demo", []),
        tmp_path,
    )
    inventory = {
        "project": {"version": "1"},
        "platform": "test",
        "architecture": "test",
        "components": [],
        "native_libraries": [
            {
                "path": "demo.so",
                "sha256": "abc",
                "owner": {
                    "kind": "python",
                    "name": "demo",
                    "version": "1",
                    "bundled_component": component,
                },
            }
        ],
    }
    (tmp_path / "MIT.txt").write_text("MIT notice", encoding="utf-8")

    rendered = _notices_text(inventory, "sources.tar.gz", tmp_path)

    assert "Bundled component: demo extension" in rendered
    assert "Embedded component: embedded crypto" in rendered
    assert "MIT notice" in rendered
    assert "Apache notice" in rendered
    assert "Copyright Embedded Authors" in rendered


def test_embedded_native_component_without_licence_file_fails() -> None:
    policy = {
        "accepted": ["MIT"],
        "bundled_native": [
            {
                "package": "demo",
                "files": r"demo\.so",
                "component": "demo extension",
                "licence": "MIT",
                "source_url": "https://example.test/demo",
                "embedded": [
                    {
                        "component": "missing notice",
                        "licence": "MIT",
                        "source_url": "https://example.test/missing",
                    }
                ],
            }
        ],
    }

    with pytest.raises(NoticeError, match="missing notice.*no licence file"):
        bundled_native_component("demo", "demo.so", policy)


def test_reviewed_native_version_mismatch_fails() -> None:
    policy = {
        "accepted": ["MIT"],
        "bundled_native": [
            {
                "package": "demo",
                "files": r"demo\.so",
                "component": "demo extension",
                "licence": "MIT",
                "source_url": "https://example.test/demo",
                "reviewed_version": "1.2.3",
            }
        ],
    }

    with pytest.raises(NoticeError, match="1.2.4.*reviewed version 1.2.3"):
        bundled_native_component(
            "demo",
            "demo.so",
            policy,
            package_version="1.2.4",
        )


def test_lan_dependency_native_files_match_reviewed_rules() -> None:
    distributions = _installed_distributions()
    cryptography = distributions["cryptography"]
    cryptography_native = [
        Path(str(item)).name
        for item in cryptography.files or []
        if notices._is_native(Path(str(item)))
    ]
    assert cryptography_native
    component = bundled_native_component(
        "cryptography",
        cryptography_native[0],
        POLICY,
        package_version=cryptography.version,
    )
    assert component is not None
    assert component["name"] == "cryptography native extension"
    embedded = {item["name"]: item for item in component["embedded_components"]}
    assert set(embedded) == {
        "OpenSSL",
        "cryptography-cffi",
        "cryptography-crypto",
        "cryptography-keepalive",
        "cryptography-key-parsing",
        "cryptography-openssl",
        "cryptography-x509",
        "cryptography-x509-verification",
        "asn1",
        "base64",
        "bitflags",
        "cfg-if",
        "foreign-types",
        "foreign-types-shared",
        "itoa",
        "libc",
        "once_cell",
        "openssl",
        "openssl-sys",
        "pem",
        "portable-atomic",
        "pyo3",
        "pyo3-ffi",
        "self_cell",
    }
    assert all(item.get("version") for item in embedded.values())
    assert all(item.get("notice_file") for item in embedded.values())
    assert embedded["base64"]["licence"] == "MIT OR Apache-2.0"
    assert embedded["base64"]["selected_licence"] == "MIT"
    assert embedded["itoa"]["selected_licence"] == "Apache-2.0"
    assert embedded["once_cell"]["selected_licence"] == "Apache-2.0"
    assert embedded["self_cell"]["licence"] == "Apache-2.0 OR GPL-2.0-only"
    assert embedded["self_cell"]["selected_licence"] == "Apache-2.0"
    _attach_bundled_licence_files(component, cryptography)
    assert component["licence_files"]
    assert all(item["licence_files"] for item in embedded.values())
    rendered = _notices_text(
        {
            "project": {"version": "1"},
            "platform": "test",
            "architecture": "test",
            "components": [],
            "native_libraries": [
                {
                    "path": "_rust.abi3.so",
                    "sha256": "abc",
                    "owner": {
                        "kind": "python",
                        "name": "cryptography",
                        "version": cryptography.version,
                        "bundled_component": component,
                    },
                }
            ],
        },
        "sources.tar.gz",
    )
    for name, item in embedded.items():
        assert f"Embedded component: {name} {item['version']}" in rendered

    psutil = distributions["psutil"]
    psutil_native = [
        Path(str(item)).name
        for item in psutil.files or []
        if notices._is_native(Path(str(item)))
    ]
    assert psutil_native
    assert {
        bundled_native_component("psutil", filename, POLICY)["name"]
        for filename in psutil_native
    } == {"psutil native extension"}


def test_ambiguous_embedded_native_rules_still_fail() -> None:
    policy = {
        "accepted": ["MIT"],
        "bundled_native": [
            {
                "package": "demo",
                "files": r"demo\.so",
                "component": name,
                "licence": "MIT",
                "source_url": "https://example.test",
            }
            for name in ("one", "two")
        ],
    }
    with pytest.raises(NoticeError, match="ambiguous"):
        bundled_native_component("demo", "demo.so", policy)


def test_applied_mpl_incompatibility_notice_fails(tmp_path: Path) -> None:
    header = """/* This Source Code Form is Incompatible With Secondary Licenses,
    as defined by the Mozilla Public License, v. 2.0. */
    """
    assert has_applied_mpl_incompatibility(header)
    (tmp_path / "source.rs").write_text(header, encoding="utf-8")
    with pytest.raises(NoticeError, match="mpl-component"):
        _check_mpl_tree("mpl-component", tmp_path)


def test_plain_mpl_licence_template_does_not_apply_exhibit_b(tmp_path: Path) -> None:
    standard_text = "\n".join(
        [
            "Mozilla Public License Version 2.0",
            "1. Definitions",
            "Exhibit A - Source Code Form License Notice",
            "Exhibit B - Incompatible With Secondary Licenses Notice",
            "This Source Code Form is Incompatible With Secondary Licenses",
        ]
    )
    assert not has_applied_mpl_incompatibility(standard_text)
    (tmp_path / "NOTICE").write_text(standard_text, encoding="utf-8")
    _check_mpl_tree("plain-mpl-component", tmp_path)


def test_gcc_runtime_rejects_scipy_version_mismatch() -> None:
    with pytest.raises(NoticeError, match="does not match frozen version"):
        _gcc_runtime_version(
            "scipy",
            "1.17.1",
            "1.17.0",
            {"name": "gcc", "version": "13.4.0"},
            Path("libquadmath.0.dylib"),
        )


def test_gcc_runtime_without_compiler_evidence_is_unresolved() -> None:
    assert (
        _gcc_runtime_version(
            "scipy",
            "1.17.1",
            "1.17.1",
            None,
            Path("libquadmath.0.dylib"),
        )
        is None
    )


def _native_owner(
    frozen_file: Path,
    candidates: dict[str, list[tuple[Path, dict[str, object]]]],
) -> dict[str, object]:
    return _owner_for_python_native(
        frozen_file,
        frozen_file.parent,
        {},
        {},
        {},
        candidates,
    )


def test_unlisted_windows_dlls_file_is_attributed_by_name_and_hash(
    tmp_path: Path,
) -> None:
    interpreter = tmp_path / "python"
    dlls = interpreter / "DLLs"
    dlls.mkdir(parents=True)
    source = dlls / "zlib1.dll"
    source.write_bytes(b"CPython bundled DLL")
    frozen = tmp_path / "frozen" / "zlib1.dll"
    frozen.parent.mkdir()
    frozen.write_bytes(source.read_bytes())
    candidates = _interpreter_native_candidates(
        interpreter,
        tmp_path / "platstdlib",
        "3.14.0",
    )

    owner = _native_owner(frozen, candidates)

    assert owner == {"kind": "cpython", "name": "CPython", "version": "3.14.0"}


def test_posix_lib_dynload_extension_is_attributed_to_cpython(
    tmp_path: Path,
) -> None:
    platstdlib = tmp_path / "platstdlib"
    lib_dynload = platstdlib / "lib-dynload"
    lib_dynload.mkdir(parents=True)
    source = lib_dynload / "_asyncio.cpython-314-test.so"
    source.write_bytes(b"CPython POSIX extension")
    frozen = tmp_path / "frozen" / source.name
    frozen.parent.mkdir()
    frozen.write_bytes(source.read_bytes())
    candidates = _interpreter_native_candidates(
        tmp_path / "python",
        platstdlib,
        "3.14.0",
    )

    owner = _native_owner(frozen, candidates)

    assert owner == {"kind": "cpython", "name": "CPython", "version": "3.14.0"}


def test_unknown_pyd_still_fails(tmp_path: Path) -> None:
    interpreter = tmp_path / "python"
    dlls = interpreter / "DLLs"
    dlls.mkdir(parents=True)
    (dlls / "unknown.pyd").write_bytes(b"different interpreter extension")
    frozen = tmp_path / "frozen" / "unknown.pyd"
    frozen.parent.mkdir()
    frozen.write_bytes(b"unknown extension")
    candidates = _interpreter_native_candidates(
        interpreter,
        tmp_path / "platstdlib",
        "3.14.0",
    )

    with pytest.raises(NoticeError, match="unknown.pyd.*no unique owner"):
        _native_owner(frozen, candidates)


class _FakeDistribution:
    def __init__(self, name: str = "pycryptodomex", version: str = "3.23.0"):
        self.metadata = {"Name": name}
        self.version = version


def test_hash_mismatched_elf_record_path_is_attributed_with_freezer_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notices.sys, "platform", "linux")
    record_path = "Cryptodome/Cipher/_ARC4.abi3.so"
    source = tmp_path / "installed" / record_path
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\x7fELForiginal")
    appimage = tmp_path / "appimage"
    backend = tmp_path / "backend"
    backend.mkdir()
    frozen = appimage / "usr" / "lib" / "NightCrate" / "backend" / "lib" / record_path
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(b"\x7fELFpatched-rpath")
    distribution = _FakeDistribution()
    by_basename = {source.name: [(distribution, record_path, source)]}

    monkeypatch.setattr(
        notices,
        "_dpkg_owner",
        lambda _path: pytest.fail("distribution-owned binary reached dpkg"),
    )
    natives, system_components = _system_natives(
        appimage,
        backend,
        by_basename,
        {str(source): notices._sha256(source)},
        {},
        [],
    )

    assert system_components == []
    assert len(natives) == 1
    owner = natives[0]["owner"]
    assert owner["name"] == "pycryptodomex"
    assert owner["notice"] == "binary patched by the freezer (RPATH)"


def test_hash_mismatched_elf_without_record_path_falls_through_to_dpkg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notices.sys, "platform", "linux")
    appimage = tmp_path / "appimage"
    frozen = (
        appimage
        / "usr"
        / "lib"
        / "NightCrate"
        / "backend"
        / "lib"
        / "Cryptodome"
        / "Cipher"
        / "_ARC4.abi3.so"
    )
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(b"\x7fELFpatched-rpath")
    backend = tmp_path / "backend"
    backend.mkdir()
    dpkg_calls: list[Path] = []

    def failing_dpkg(path: Path) -> tuple[dict[str, str], str]:
        dpkg_calls.append(path)
        raise NoticeError("dpkg lookup failed")

    monkeypatch.setattr(notices, "_dpkg_owner", failing_dpkg)

    with pytest.raises(
        NoticeError,
        match=r"usr/lib/NightCrate/backend/lib/Cryptodome/Cipher/"
        r"_ARC4\.abi3\.so.*dpkg lookup failed",
    ):
        _system_natives(
            appimage,
            backend,
            {},
            {},
            {},
            [],
        )

    assert dpkg_calls == [frozen]


def test_appimage_copy_inherits_frozen_backend_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = tmp_path / "backend"
    backend_library = backend / "lib" / "pkg.libs" / "libX-abc.so"
    backend_library.parent.mkdir(parents=True)
    backend_library.write_bytes(b"same bundled library")
    owner = {"kind": "python", "name": "pkg", "version": "1.0"}
    backend_natives = [
        {
            "path": "lib/pkg.libs/libX-abc.so",
            "sha256": notices._sha256(backend_library),
            "owner": owner,
        }
    ]
    appimage = tmp_path / "appimage"
    copied = appimage / "usr" / "lib" / "libX-abc.so"
    copied.parent.mkdir(parents=True)
    copied.write_bytes(backend_library.read_bytes())
    monkeypatch.setattr(
        notices,
        "_dpkg_owner",
        lambda _path: pytest.fail("backend copy reached dpkg"),
    )

    natives, system_components = _system_natives(
        appimage,
        backend,
        {},
        {},
        {},
        backend_natives,
    )

    assert system_components == []
    assert natives == [
        {
            "path": "usr/lib/libX-abc.so",
            "sha256": notices._sha256(copied),
            "owner": {
                **owner,
                "notice": "copied by the AppImage bundler",
            },
        }
    ]


def _patched_appimage_copy(tmp_path: Path, name: str) -> tuple[Path, Path, list]:
    backend = tmp_path / "backend"
    backend_library = backend / "lib" / "imagecodecs.libs" / name
    backend_library.parent.mkdir(parents=True)
    backend_library.write_bytes(b"\x7fELF wheel library, RPATH $ORIGIN")
    backend_natives = [
        {
            "path": f"lib/imagecodecs.libs/{name}",
            "sha256": notices._sha256(backend_library),
            "owner": {"kind": "python", "name": "imagecodecs", "version": "2025.8.2"},
        }
    ]
    appimage = tmp_path / "appimage"
    copied = appimage / "usr" / "lib" / name
    copied.parent.mkdir(parents=True)
    copied.write_bytes(b"\x7fELF wheel library, RPATH $ORIGIN/../lib")
    return appimage, backend, backend_natives


def test_appimage_copy_with_rewritten_rpath_keeps_wheel_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    appimage, backend, backend_natives = _patched_appimage_copy(
        tmp_path, "libLerc-d21eeb01.so.4"
    )
    monkeypatch.setattr(
        notices,
        "_dpkg_owner",
        lambda _path: pytest.fail("wheel library copy reached dpkg"),
    )

    natives, system_components = _system_natives(
        appimage, backend, {}, {}, {}, backend_natives
    )

    assert system_components == []
    assert [item["path"] for item in natives] == ["usr/lib/libLerc-d21eeb01.so.4"]
    assert natives[0]["owner"] == {
        "kind": "python",
        "name": "imagecodecs",
        "version": "2025.8.2",
        "notice": "copied by the AppImage bundler, which rewrote its library path",
    }


def test_appimage_library_without_wheel_tag_is_not_matched_by_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    appimage, backend, backend_natives = _patched_appimage_copy(
        tmp_path, "libLerc.so.4"
    )

    def dpkg_owner(_path: Path) -> tuple[dict[str, str], str]:
        raise NoticeError("reached dpkg")

    monkeypatch.setattr(notices, "_dpkg_owner", dpkg_owner)

    with pytest.raises(NoticeError, match=r"usr/lib/libLerc\.so\.4: reached dpkg"):
        _system_natives(appimage, backend, {}, {}, {}, backend_natives)


def _shared_runtime_backend(
    tmp_path: Path, scipy_bytes: bytes
) -> tuple[Path, Path, list[dict[str, object]]]:
    name = "libgfortran-040039e1-0352e75f.so.5.0.0"
    backend = tmp_path / "backend"
    natives: list[dict[str, object]] = []
    for package, content in (("numpy", b"\x7fELF gfortran"), ("scipy", scipy_bytes)):
        library = backend / "lib" / f"{package}.libs" / name
        library.parent.mkdir(parents=True)
        library.write_bytes(content)
        natives.append(
            {
                "path": f"lib/{package}.libs/{name}",
                "sha256": notices._sha256(library),
                "owner": {"kind": "python", "name": package, "version": "2.0"},
            }
        )
    appimage = tmp_path / "appimage"
    copied = appimage / "usr" / "lib" / name
    copied.parent.mkdir(parents=True)
    copied.write_bytes(b"\x7fELF gfortran, RPATH rewritten")
    return appimage, backend, natives


def test_appimage_copy_of_runtime_shipped_identically_by_two_wheels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    appimage, backend, backend_natives = _shared_runtime_backend(
        tmp_path, b"\x7fELF gfortran"
    )
    monkeypatch.setattr(
        notices,
        "_dpkg_owner",
        lambda _path: pytest.fail("wheel library copy reached dpkg"),
    )

    natives, _ = _system_natives(appimage, backend, {}, {}, {}, backend_natives)

    assert natives[0]["owner"] == {
        "kind": "python",
        "name": "numpy",
        "version": "2.0",
        "notice": (
            "copied by the AppImage bundler, which rewrote its library path; "
            "identical copies also ship with scipy"
        ),
    }


def test_appimage_copy_of_unresolved_gcc_runtime_names_both_wheels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    appimage, backend, backend_natives = _shared_runtime_backend(
        tmp_path, b"\x7fELF gfortran"
    )
    for item, provider in zip(backend_natives, ("scipy", "numpy"), strict=True):
        item["owner"] = {
            "kind": "gcc-unresolved",
            "name": "GCC runtime library, exact GCC release undetermined",
            "provider": provider,
            "provider_version": "2.0",
        }
    monkeypatch.setattr(
        notices,
        "_dpkg_owner",
        lambda _path: pytest.fail("wheel library copy reached dpkg"),
    )

    natives, _ = _system_natives(appimage, backend, {}, {}, {}, backend_natives)

    owner = natives[0]["owner"]
    assert owner["provider"] == "numpy"
    assert owner["notice"].endswith("identical copies also ship with scipy")


def test_appimage_copy_of_differing_same_named_libraries_fails(
    tmp_path: Path,
) -> None:
    appimage, backend, backend_natives = _shared_runtime_backend(
        tmp_path, b"\x7fELF a different gfortran build"
    )

    with pytest.raises(NoticeError, match="libgfortran-040039e1.*differ"):
        _system_natives(appimage, backend, {}, {}, {}, backend_natives)


def test_source_archive_fetches_a_shared_ubuntu_source_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_apt_source(component: dict[str, object], directory: Path) -> list[Path]:
        calls.append(str(component["name"]))
        path = directory / "avahi_0.8.orig.tar.gz"
        path.write_bytes(b"source")
        return [path]

    monkeypatch.setattr(notices, "_download_apt_source", fake_apt_source)
    system = {
        "kind": "system",
        "source_required": True,
        "source_package": "avahi",
        "source_version": "0.8-5ubuntu5.5",
    }
    inventory_data = {
        "project": {"version": "0.54.0"},
        "platform": "linux",
        "components": [
            {**system, "name": "libavahi-client3", "version": "0.8-5ubuntu5.5"},
            {**system, "name": "libavahi-common3", "version": "0.8-5ubuntu5.5"},
        ],
        "native_libraries": [],
    }

    archive = notices._source_archive(inventory_data, tmp_path)

    assert calls == ["libavahi-client3"]
    with notices.tarfile.open(archive) as tar:
        assert tar.getnames() == ["ubuntu/avahi-0.8-5ubuntu5.5/avahi_0.8.orig.tar.gz"]


def test_lgpl_21_only_gets_the_same_source_offer_as_or_later(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_python_sdist(component: dict[str, object], directory: Path) -> Path:
        calls.append(str(component["name"]))
        path = directory / f"{component['name']}-source.tar.gz"
        path.write_bytes(b"source")
        return path

    monkeypatch.setattr(notices, "_download_python_sdist", fake_python_sdist)
    inventory_data = {
        "project": {"version": "0.55.0"},
        "platform": "test",
        "components": [
            {
                "kind": "python",
                "name": "libraw-only",
                "version": "1.0",
                "selected_licence": "LGPL-2.1-only",
            },
            {
                "kind": "python",
                "name": "libintl-or-later",
                "version": "1.0",
                "selected_licence": "LGPL-2.1-or-later",
            },
        ],
        "native_libraries": [],
    }

    archive = notices._source_archive(inventory_data, tmp_path)

    assert calls == ["libraw-only", "libintl-or-later"]
    with notices.tarfile.open(archive) as tar:
        assert tar.getnames() == [
            "python/libintl-or-later-1.0/libintl-or-later-source.tar.gz",
            "python/libraw-only-1.0/libraw-only-source.tar.gz",
        ]


def test_linux_freeze_core_relocation_is_attributed_by_basename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notices.sys, "platform", "linux")
    filename = "_bz2.cpython-314-x86_64-linux-gnu.so"
    record_path = f"freeze_core/lib/{filename}"
    source = tmp_path / "installed" / record_path
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\x7fELForiginal")
    backend = tmp_path / "backend"
    frozen = backend / "lib" / filename
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(b"\x7fELFpatched-rpath")
    distribution = _FakeDistribution("freeze-core", "0.8.1")

    owner = _owner_for_python_native(
        frozen,
        backend,
        {filename: [(distribution, record_path, source)]},
        {str(source): notices._sha256(source)},
        {},
        {},
    )

    assert owner["name"] == "freeze-core"
    assert owner["notice"] == "binary patched by the freezer (RPATH)"


def test_ambiguous_relocated_basename_still_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notices.sys, "platform", "linux")
    filename = "libshared.so"
    first = tmp_path / "installed" / "alpha.libs" / filename
    second = tmp_path / "installed" / "beta.libs" / filename
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_bytes(b"\x7fELFalpha")
    second.write_bytes(b"\x7fELFbeta")
    backend = tmp_path / "backend"
    frozen = backend / "lib" / filename
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(b"\x7fELFpatched-without-owner-path")
    alpha = _FakeDistribution("alpha")
    beta = _FakeDistribution("beta")
    candidates = [
        (alpha, f"alpha.libs/{filename}", first),
        (beta, f"beta.libs/{filename}", second),
    ]

    with pytest.raises(NoticeError, match="ambiguous owners.*alpha.*beta"):
        _owner_for_python_native(
            frozen,
            backend,
            {filename: candidates},
            {
                str(first): notices._sha256(first),
                str(second): notices._sha256(second),
            },
            {},
            {},
        )


@pytest.mark.parametrize(
    ("libs_directory", "expected_owner"),
    [("numpy.libs", "numpy"), ("scipy.libs", "scipy")],
)
def test_identical_hashes_are_disambiguated_by_frozen_record_path(
    tmp_path: Path,
    libs_directory: str,
    expected_owner: str,
) -> None:
    filename = "x.so"
    shared_bytes = b"\x7fELFidentical-library"
    numpy_source = tmp_path / "installed" / "numpy.libs" / filename
    scipy_source = tmp_path / "installed" / "scipy.libs" / filename
    numpy_source.parent.mkdir(parents=True)
    scipy_source.parent.mkdir(parents=True)
    numpy_source.write_bytes(shared_bytes)
    scipy_source.write_bytes(shared_bytes)
    backend = tmp_path / "backend"
    frozen = backend / "lib" / libs_directory / filename
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(shared_bytes)
    numpy = _FakeDistribution("numpy", "2.4.4")
    scipy = _FakeDistribution("scipy", "1.17.1")
    candidates = [
        (numpy, f"numpy.libs/{filename}", numpy_source),
        (scipy, f"scipy.libs/{filename}", scipy_source),
    ]

    owner = _owner_for_python_native(
        frozen,
        backend,
        {filename: candidates},
        {
            str(numpy_source): notices._sha256(numpy_source),
            str(scipy_source): notices._sha256(scipy_source),
        },
        {},
        {},
    )

    assert owner["name"] == expected_owner


@pytest.mark.parametrize("filename", ["vcruntime140.dll", "vcomp140.dll"])
def test_msvc_runtime_is_a_system_library(tmp_path: Path, filename: str) -> None:
    interpreter = tmp_path / "python"
    interpreter.mkdir()
    source = interpreter / filename
    source.write_bytes(b"MSVC runtime")
    frozen = tmp_path / "frozen" / filename
    frozen.parent.mkdir()
    frozen.write_bytes(source.read_bytes())
    candidates = _interpreter_native_candidates(
        interpreter,
        tmp_path / "platstdlib",
        "3.14.0",
    )

    owner = _native_owner(frozen, candidates)

    assert owner["name"] == "Microsoft Visual C++ runtime"
    assert owner["system_library"] is True
    assert "GPLv3 §1 System Library" in str(owner["notice"])


def test_linux_elf_comment_is_second_gcc_version_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notices.sys, "platform", "linux")
    monkeypatch.setattr(notices, "_elf_gcc_version", lambda _path: "12.3.0")

    version = _gcc_runtime_version(
        "numpy",
        "2.4.4",
        "2.4.4",
        {"name": "clang", "version": "18.0.0"},
        Path("libgfortran.so.5"),
    )

    assert version == "12.3.0"


@pytest.mark.parametrize(
    ("version", "upstream"),
    [
        ("14.2.0", True),
        ("12.3.0", True),
        ("4.9.4", True),
        ("14.2.1", False),
        ("15.0.1", False),
        ("13.2.1-20231205", False),
        ("", False),
    ],
)
def test_only_gcc_release_numbers_have_upstream_source(
    version: str, upstream: bool
) -> None:
    assert notices._gcc_has_upstream_release(version) is upstream


def test_unresolved_gcc_requires_flag_and_renders_warning_without_source_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unresolved = {
        "path": "lib/numpy.libs/libgfortran.so.5",
        "sha256": "abc123",
        "owner": {
            "kind": "gcc-unresolved",
            "name": "GCC runtime library, exact GCC release undetermined",
            "provider": "numpy",
            "provider_version": "2.4.4",
            "source_url": "https://gcc.gnu.org/",
            "licence_files": [
                {"name": "LICENSE.txt", "text": "Provider bundled licence"}
            ],
        },
    }
    inventory = {
        "schema": 1,
        "project": {"version": "1.2.3"},
        "platform": "linux",
        "architecture": "x86_64",
        "cpython_licence": "CPython licence",
        "cx_freeze_licence": "cx_Freeze licence",
        "components": [],
        "native_libraries": [unresolved],
    }
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(json.dumps(inventory), encoding="utf-8")

    with pytest.raises(NoticeError, match="libgfortran.so.5"):
        render(inventory_path, tmp_path / "blocked")

    def fake_source_archive(data: dict[str, object], out: Path) -> Path:
        assert _gcc_source_versions(data) == set()
        archive = out / "sources.tar.gz"
        archive.write_bytes(b"")
        return archive

    monkeypatch.setattr(notices, "_source_archive", fake_source_archive)
    out = tmp_path / "allowed"
    render(inventory_path, out, allow_unresolved_gcc=True)

    warning = capsys.readouterr().err
    rendered = (out / "licences" / "THIRD_PARTY_NOTICES.txt").read_text(
        encoding="utf-8"
    )
    assert "lib/numpy.libs/libgfortran.so.5" in warning
    assert "omitted from the exact-source archive" in warning
    assert "GCC runtime library, exact GCC release undetermined" in rendered
    assert "https://gcc.gnu.org/" in rendered
    assert "Provider bundled licence" in rendered


def _inventory_with(component: dict[str, object]) -> dict[str, object]:
    return {
        "project": {"version": "1.2.3"},
        "platform": "test",
        "architecture": "test",
        "components": [component],
        "native_libraries": [],
    }


def test_missing_package_licence_renders_canonical_text_and_authors(
    tmp_path: Path,
) -> None:
    canonical_text = "MIT License\n\nPermission is hereby granted, free of charge"
    (tmp_path / "MIT.txt").write_text(canonical_text, encoding="utf-8")
    inventory = _inventory_with(
        {
            "kind": "rust",
            "name": "license-less-crate",
            "version": "1.0.0",
            "licence": "MIT",
            "selected_licence": "MIT",
            "source_url": "https://example.invalid/license-less-crate",
            "authors": ["Ada Example", "Grace Example"],
            "licence_files": [],
        }
    )

    notices = _notices_text(inventory, "sources.tar.gz", tmp_path)

    assert "Copyright: Ada Example, Grace Example" in notices
    assert canonical_text in notices
    assert "license-less-crate 1.0.0 (SPDX MIT)" in notices


def test_missing_canonical_licence_fails_with_component_name(tmp_path: Path) -> None:
    inventory = _inventory_with(
        {
            "kind": "frontend",
            "name": "missing-canonical-text",
            "version": "2.0.0",
            "licence": "MIT",
            "selected_licence": "MIT",
            "source_url": "https://example.invalid/missing-canonical-text",
            "authors": [],
            "licence_files": [],
        }
    )

    with pytest.raises(NoticeError, match="missing-canonical-text"):
        _notices_text(inventory, "sources.tar.gz", tmp_path)
