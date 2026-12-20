"""Human-facing REST session listings hide internal run sources by default."""

from starlette.testclient import TestClient


def _seed(_isolate_hermes_home):
    from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    with open_persistence(profile_scope()) as store:
        for sid, source in (("chat", "cli"), ("probe", "oneshot"), ("worker", "kanban"),
                            ("integration", "tool"), ("nightly", "cron")):
            seed_session(store, sid, source)
            seed_messages(store, sid, {"role": "user", "content": "hello"})
    return client


def _ids(resp):
    assert resp.status_code == 200
    return {row["id"] for row in resp.json()["sessions"]}


def test_sessions_listing_hides_internal_sources_without_explicit_scope(_isolate_hermes_home):
    client = _seed(_isolate_hermes_home)
    ids = _ids(client.get("/api/sessions?profile=default&limit=50"))
    assert {"chat", "nightly"} <= ids
    assert ids.isdisjoint({"probe", "worker", "integration"})
    explicit = _ids(client.get("/api/sessions?profile=default&limit=50&source=oneshot"))
    assert explicit == {"probe"}


def test_profiles_sessions_listing_hides_internal_sources_by_default(_isolate_hermes_home):
    client = _seed(_isolate_hermes_home)
    ids = _ids(client.get("/api/profiles/sessions?profile=default&limit=50"))
    assert ids.isdisjoint({"probe", "worker", "integration"})
    assert {"chat", "nightly"} <= ids
    assert _ids(client.get("/api/profiles/sessions?profile=default&limit=50&source=oneshot")) == {"probe"}


def test_sidebar_recents_hide_internal_sources(_isolate_hermes_home):
    client = _seed(_isolate_hermes_home)
    resp = client.get("/api/profiles/sessions/sidebar?recents_profile=default&recents_limit=50")
    assert resp.status_code == 200
    recents = {row["id"] for row in resp.json()["recents"]["sessions"]}
    assert recents.isdisjoint({"probe", "worker", "integration"})
    assert "chat" in recents
