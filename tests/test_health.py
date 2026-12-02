from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)
client.__enter__()  # run lifespan (creates tables)


def test_healthz_ok():
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_root_serves_dashboard_html():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
