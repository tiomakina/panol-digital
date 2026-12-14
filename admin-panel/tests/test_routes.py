"""Smoke test: verifica que las rutas principales renderizan sin crashear."""
import pytest
from starlette.testclient import TestClient


@pytest.fixture(scope="module")
def client():
    import sys
    sys.path.insert(0, "/app")  # docker path; works locally too via PYTHONPATH
    from main import app  # noqa: PLC0415
    return TestClient(app, raise_server_exceptions=True)


def test_login_page_renders(client):
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 200
    assert b"<html" in r.content.lower() or b"<!doctype" in r.content.lower()


def test_login_bad_credentials(client):
    r = client.post(
        "/login",
        data={"username": "wrong", "password": "wrong", "next": "/"},
        follow_redirects=False,
    )
    assert r.status_code == 401  # re-renders login con error
    assert b"incorrectos" in r.content or b"error" in r.content.lower()
