"""Tests for the API service."""
import os
import sqlite3
import pytest
from pathlib import Path


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Create a test client with isolated DB."""
    db_path = str(tmp_path / "test.db")
    monkeypatch.setenv("DB_PATH", db_path)
    
    # Initialize the schema in the temp DB
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    schema = Path(__file__).parent.parent / "db" / "schema.sql"
    with open(schema) as f:
        conn.executescript(f.read())
    conn.commit()
    conn.close()
    
    # Patch settings.db_path so get_db() uses temp path
    from shared.config import settings
    monkeypatch.setattr(settings, "db_path", db_path)
    
    # Import app after patching
    from api.main import app
    from fastapi.testclient import TestClient
    
    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


def test_health(client):
    """Test the health endpoint."""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_config_add_vip(client):
    """Test adding a VIP sender."""
    response = client.post(
        "/config/vip",
        json={"pattern": "@important.com", "label": "Important Corp"}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["pattern"] == "@important.com"
    assert data["label"] == "Important Corp"
    assert "id" in data


def test_config_add_keyword(client):
    """Test adding a keyword."""
    response = client.post(
        "/config/keywords",
        json={"keyword": "urgent", "weight": 10, "match_body": True}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["keyword"] == "urgent"
    assert data["weight"] == 10
    assert data["match_body"] == 1  # SQLite stores as int
    assert "id" in data


def test_config_list_vip(client):
    """Test listing VIP senders."""
    # Add a VIP first
    client.post("/config/vip", json={"pattern": "*@vip.com", "label": "VIP"})
    
    response = client.get("/config/vip")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["pattern"] == "*@vip.com"


def test_config_list_keywords(client):
    """Test listing keywords."""
    # Add a keyword first
    client.post("/config/keywords", json={"keyword": "important", "weight": 5})
    
    response = client.get("/config/keywords")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["keyword"] == "important"


def test_search_returns_results(client):
    """Test email search."""
    # Insert a test email into DB
    from shared.config import settings
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    
    # Insert email
    conn.execute(
        "INSERT INTO emails (id, subject, sender_email, sender_name, received_at, is_read, body_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("test-id-1", "Invoice for services", "billing@example.com", "Billing Dept", 
         "2024-01-15 10:00:00", 0, "Please find attached your invoice")
    )
    conn.commit()
    conn.close()
    
    # Search for the email
    response = client.get("/search?q=invoice")
    assert response.status_code == 200
    data = response.json()
    assert len(data) > 0
    assert data[0]["subject"] == "Invoice for services"


def test_summaries_history(client):
    """Test listing summaries."""
    response = client.get("/summaries")
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)


def test_config_delete_vip(client):
    """Test deleting a VIP sender."""
    r = client.post("/config/vip", json={"pattern": "del@b.com", "label": "Del"})
    vip_id = r.json()["id"]
    r = client.delete(f"/config/vip/{vip_id}")
    assert r.status_code == 200
    assert r.json()["deleted"] == vip_id


def test_config_duplicate_vip_returns_400(client):
    """Test that duplicate VIP patterns return 400."""
    client.post("/config/vip", json={"pattern": "dup@b.com", "label": "Dup"})
    r = client.post("/config/vip", json={"pattern": "dup@b.com", "label": "Dup2"})
    assert r.status_code == 400


def test_delete_nonexistent_vip_returns_404(client):
    """Test that deleting non-existent VIP returns 404."""
    r = client.delete("/config/vip/99999")
    assert r.status_code == 404


def test_config_page_advertises_vip_patterns_that_actually_match(client):
    """Every pattern form the VIP form suggests must be one check_vip honours.

    A glob-looking hint such as '*@domain.com' is stored happily but never
    matches any sender, leaving a silently dead VIP rule.
    """
    import re
    import sqlite3

    from scorer.vip import check_vip

    html = client.get("/config").text
    placeholder = re.search(
        r'name="pattern"[^>]*placeholder="([^"]*)"', html
    ).group(1)
    advertised = re.findall(r"\S*@\S+", placeholder)
    assert advertised, f"VIP form suggests no pattern at all: {placeholder!r}"

    for pattern in advertised:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE vip_senders (pattern TEXT)")
        conn.execute("INSERT INTO vip_senders (pattern) VALUES (?)", (pattern,))

        # a domain form matches anyone there; an exact form matches only itself
        stripped = pattern.lstrip("*")
        sender = "someone" + stripped if stripped.startswith("@") else pattern

        assert check_vip(sender, conn), (
            f"placeholder advertises {pattern!r}, which does not match {sender!r}"
        )


def test_cross_site_post_is_refused(client):
    """Another site's form must not be able to drive the dashboard."""
    r = client.post(
        "/config/vip",
        json={"pattern": "@evil.com"},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403
    assert client.get("/config/vip").json() == []


def test_same_origin_post_is_allowed(client):
    r = client.post(
        "/config/vip",
        json={"pattern": "@ok.com"},
        headers={"Origin": "http://testserver"},
    )
    assert r.status_code == 200


def test_basic_auth_enforced_when_password_set(client, monkeypatch):
    from pydantic import SecretStr
    from shared.config import settings

    monkeypatch.setattr(settings, "dashboard_password", SecretStr("s3cret"))

    assert client.get("/").status_code == 401
    assert client.get("/emails", auth=("admin", "wrong")).status_code == 401
    assert client.get("/emails", auth=("admin", "s3cret")).status_code == 200
    # health stays open for container probes
    assert client.get("/health").status_code == 200


def test_htmx_served_locally(client):
    assert "/static/htmx.min.js" in client.get("/").text
    assert client.get("/static/htmx.min.js").status_code == 200


HX = {"HX-Request": "true"}


def test_settings_form_adds_vip_via_htmx(client):
    """The Settings page posts form-encoded data, not JSON."""
    r = client.post("/config/vip", data={"pattern": "@Corp.com", "label": "Corp"}, headers=HX)
    assert r.status_code == 200
    assert "@corp.com" in r.text and "form-error" not in r.text
    assert client.get("/config/vip").json()[0]["pattern"] == "@corp.com"


def test_settings_form_adds_keyword_via_htmx(client):
    r = client.post(
        "/config/keywords",
        data={"keyword": "invoice", "weight": "7", "match_body": "true"},
        headers=HX,
    )
    assert r.status_code == 200
    assert "invoice" in r.text and "weight=7" in r.text


def test_settings_form_reports_duplicate_inline(client):
    client.post("/config/vip", data={"pattern": "@dup.com"}, headers=HX)
    r = client.post("/config/vip", data={"pattern": "@dup.com"}, headers=HX)
    assert r.status_code == 200  # htmx ignores non-2xx bodies
    assert "form-error" in r.text and "already exists" in r.text
    assert len(client.get("/config/vip").json()) == 1


def test_settings_form_rejects_out_of_range_weight(client):
    r = client.post("/config/keywords", data={"keyword": "x", "weight": "11"}, headers=HX)
    assert "form-error" in r.text
    assert client.get("/config/keywords").json() == []


def test_json_out_of_range_weight_is_422(client):
    r = client.post("/config/keywords", json={"keyword": "x", "weight": 0})
    assert r.status_code == 422


def test_plain_form_post_redirects_back(client):
    r = client.post("/config/vip", data={"pattern": "@plain.com"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/config"
    assert client.get("/config/vip").json()[0]["pattern"] == "@plain.com"


def test_htmx_delete_returns_empty_fragment(client):
    vip_id = client.post("/config/vip", json={"pattern": "@gone.com"}).json()["id"]
    r = client.delete(f"/config/vip/{vip_id}", headers=HX)
    assert r.status_code == 200 and r.text == ""
    assert client.get("/config/vip").json() == []


def test_pages_have_no_dead_delete_links(client):
    client.post("/config/vip", json={"pattern": "@x.com"})
    for page in ("/", "/config"):
        assert "/delete" not in client.get(page).text
