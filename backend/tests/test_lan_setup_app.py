from __future__ import annotations

import ipaddress
import plistlib
import re

import pytest
from cryptography import x509
from httpx import ASGITransport, AsyncClient

from nightcrate.api.lan_setup_app import build_setup_app
from nightcrate.core import app_config
from nightcrate.services.lan import runtime
from nightcrate.services.lan.addresses import NetworkNames


@pytest.fixture(autouse=True)
def _setup_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    monkeypatch.setattr(
        runtime,
        "names",
        NetworkNames(
            ("my-mac.local",),
            (ipaddress.ip_address("192.168.1.20"),),
        ),
    )
    monkeypatch.setattr(runtime, "https_port", 8790)
    monkeypatch.setattr(runtime, "setup_port", 8791)


def _transport():
    return ASGITransport(app=build_setup_app())


@pytest.mark.anyio
async def test_only_listed_routes():
    async with AsyncClient(transport=_transport(), base_url="http://192.168.1.20:8791") as client:
        assert (await client.get("/")).status_code == 200
        assert (await client.get("/api/health")).status_code == 404


@pytest.mark.anyio
async def test_host_check():
    async with AsyncClient(transport=_transport(), base_url="http://192.168.1.20:8791") as client:
        assert (await client.get("/", headers={"host": "evil.example"})).status_code == 400
        assert (await client.get("/", headers={"host": "my-mac.local:8791"})).status_code == 200


@pytest.mark.anyio
async def test_certificate_downloads():
    async with AsyncClient(transport=_transport(), base_url="http://192.168.1.20:8791") as client:
        certificate = await client.get("/nightcrate.crt")
        profile = await client.get("/nightcrate.mobileconfig")

    parsed = x509.load_der_x509_certificate(certificate.content)
    assert "NightCrate on my-mac" in parsed.subject.rfc4514_string()
    loaded = plistlib.loads(profile.content)
    assert loaded["PayloadContent"][0]["PayloadContent"] == certificate.content
    assert certificate.headers["content-disposition"] == 'attachment; filename="nightcrate.crt"'


@pytest.mark.anyio
async def test_continue_redirects_by_via():
    async with AsyncClient(transport=_transport(), base_url="http://192.168.1.20:8791") as client:
        by_name = await client.get("/continue?via=name", follow_redirects=False)
        by_number = await client.get("/continue?via=number", follow_redirects=False)
    assert by_name.status_code == 302
    assert by_name.headers["location"] == "https://my-mac.local:8790/pair"
    assert by_number.headers["location"] == "https://192.168.1.20:8790/pair"


@pytest.mark.anyio
async def test_name_check_cors():
    runtime.names = NetworkNames(
        ("my-mac.local",),
        (
            ipaddress.ip_address("192.168.1.20"),
            ipaddress.ip_address("10.0.0.20"),
            ipaddress.ip_address("fd00::20"),
        ),
    )
    async with AsyncClient(transport=_transport(), base_url="http://my-mac.local:8791") as client:
        allowed = await client.get("/name-check", headers={"origin": "http://192.168.1.20:8791"})
        secondary = await client.get("/name-check", headers={"origin": "http://10.0.0.20:8791"})
        ipv6 = await client.get("/name-check", headers={"origin": "http://[fd00::20]:8791"})
        refused = await client.get("/name-check", headers={"origin": "http://evil.example"})
    assert allowed.headers["access-control-allow-origin"] == "http://192.168.1.20:8791"
    assert secondary.headers["access-control-allow-origin"] == "http://10.0.0.20:8791"
    assert ipv6.headers["access-control-allow-origin"] == "http://[fd00::20]:8791"
    assert "access-control-allow-origin" not in refused.headers


@pytest.mark.anyio
async def test_page_escapes_values(monkeypatch):
    monkeypatch.setattr(
        runtime,
        "names",
        NetworkNames(
            ('bad"><script>alert(1)</script>.local',),
            (ipaddress.ip_address("192.168.1.20"),),
        ),
    )
    async with AsyncClient(transport=_transport(), base_url="http://192.168.1.20:8791") as client:
        page = await client.get("/")
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "navigator.maxTouchPoints > 1" in page.text


@pytest.mark.anyio
async def test_page_recognises_android_tablets_that_report_linux():
    async with AsyncClient(transport=_transport(), base_url="http://192.168.1.20:8791") as client:
        page = (await client.get("/")).text
    assert "(navigator.maxTouchPoints > 0 && /Linux/.test(ua))" in page
    android = page.split('id="android-steps"')[1].split("</ol>")[0]
    assert "Install from device storage" in android
    assert "Encryption &amp; credentials" in android
    assert "Keychain" not in android


@pytest.mark.anyio
async def test_every_setup_tab_has_its_own_steps():
    async with AsyncClient(transport=_transport(), base_url="http://192.168.1.20:8791") as client:
        page = (await client.get("/")).text
    tabs = re.findall(r'data-tab="(\w+)"', page)
    assert tabs == ["ios", "android", "mac", "windows", "linux"]
    assert re.findall(r'data-panel="(\w+)"', page) == tabs
