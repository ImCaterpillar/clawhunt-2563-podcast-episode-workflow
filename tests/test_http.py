"""Exercise real JSON and status codes on an ephemeral IPv4 loopback socket."""
from concurrent.futures import ThreadPoolExecutor
from socket import socket
from time import monotonic, sleep

import httpx
import uvicorn

from test_episode_flow import REASONS, rig


def test_http_round_trip_on_loopback(rig):
    draft, guest, ready = (rig.add(status) for status in ("draft", "guest_confirming", "ready"))
    config = uvicorn.Config(rig.app(), lifespan="off", log_config=None, access_log=False, ws="none")
    server = uvicorn.Server(config)
    with socket() as sock, ThreadPoolExecutor(max_workers=1) as pool:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = pool.submit(server.run, sockets=[sock])
        try:
            until = monotonic() + 6
            while not server.started:
                if thread.done():
                    thread.result()
                    raise RuntimeError("HTTP test server stopped")
                assert monotonic() < until, "HTTP test server startup timed out"
                sleep(0.01)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
                def post(episode, action, status):
                    resp = client.post(f"/api/admin/podcast/episodes/{episode}/transitions",
                                       json={"action": action, "comment": "本地复核"})
                    assert resp.status_code == status, resp.text
                    return resp.json()

                assert post(draft, "publish", 409)["detail"]["current_status"] == "draft"
                for action in ("guest_confirmed", "guest_requested_changes"):
                    post(guest, action, 403)
                rig.reasons = REASONS
                assert post(ready, "publish", 422)["detail"]["reasons"] == REASONS
                rig.reasons = []
                assert post(ready, "publish", 200)["status"] == "published"
                assert post(ready, "publish", 409)["detail"]["current_status"] == "published"
        finally:
            server.should_exit = True
            thread.result(timeout=8)
    assert rig.logs(draft) == rig.logs(guest) == []
    event, = rig.logs(ready)
    assert event["action"] == "publish" and event["comment"] == "本地复核"
    print("HTTP loopback: 409 draft, 403 x2 guest-only, 422 two reasons, 200 publish, 409 replay; logs=1")
