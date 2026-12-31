import time
from dataclasses import replace

from fastapi.testclient import TestClient

from conftest import ME, configure
from social_portal.timeutil import now
from social_portal.web import create_app


def test_background_jobs_run_inside_the_app(portal, graph, smtp):
    """Start the real app with its background jobs: a new DM ends up stored and emailed."""
    configure(portal)
    portal.settings.update({"dm_initial_sync_done": True, "notify_delay": 0})
    portal.worker_start_delay = 0
    graph.add_message("c_9", "m_9", {"id": "77", "username": "carol"},
                      {"id": ME["user_id"], "username": ME["username"]}, "Hello from the live test", now())
    app = create_app(replace(portal.config, workers=True), portal)
    with TestClient(app) as client:
        deadline = time.time() + 20
        while time.time() < deadline and not smtp.sent:
            time.sleep(0.2)
        assert client.get("/healthz").json()["ok"]
    assert portal.db.scalar("SELECT text FROM messages WHERE id = 'm_9'") == "Hello from the live test"
    assert smtp.sent and smtp.sent[0]["subject"] == "New Instagram message from @carol"
