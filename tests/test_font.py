import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.main import create_app, find_bn_oria
from tests.conftest import FakeProvider


@pytest.fixture
def fonts(tmp_path, monkeypatch):
    d = tmp_path / "fonts"
    d.mkdir()
    monkeypatch.setattr(main_module, "FONTS_DIR", d)
    return d


def test_no_font_installed(fonts, settings):
    assert find_bn_oria("regular") is None
    with TestClient(create_app(settings, FakeProvider())) as c:
        assert c.get("/fonts/bn-oria/regular").status_code == 404
        assert c.get("/health").json()["font_installed"] is False


def test_font_discovered_by_name_and_best_format_preferred(fonts, settings):
    (fonts / "BN Oria Regular.ttf").write_bytes(b"ttf-bytes")
    (fonts / "bnoria-regular.woff2").write_bytes(b"woff2-bytes")
    (fonts / "BNOria-Bold.otf").write_bytes(b"otf-bold")
    (fonts / "OtherFont.woff2").write_bytes(b"not ours")
    assert find_bn_oria("regular").name == "bnoria-regular.woff2"
    assert find_bn_oria("bold").name == "BNOria-Bold.otf"
    with TestClient(create_app(settings, FakeProvider())) as c:
        r = c.get("/fonts/bn-oria/regular")
        assert r.status_code == 200 and r.content == b"woff2-bytes"
        assert r.headers["content-type"] == "font/woff2"
        r = c.get("/fonts/bn-oria/bold")
        assert r.content == b"otf-bold" and r.headers["content-type"] == "font/otf"
        assert c.get("/health").json()["font_installed"] is True


def test_font_route_rejects_anything_else(fonts, settings):
    (fonts / "BNOria.woff2").write_bytes(b"x")
    with TestClient(create_app(settings, FakeProvider())) as c:
        for bad in ["italic", "..%2F..%2Fapp%2Fconfig.py", "regular.woff2"]:
            assert c.get(f"/fonts/bn-oria/{bad}").status_code == 404


def test_csp_allows_self_hosted_fonts(fonts, settings):
    with TestClient(create_app(settings, FakeProvider())) as c:
        assert "font-src 'self'" in c.get("/").headers["content-security-policy"]
