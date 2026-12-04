"""End-to-end and concurrency test suite verifying booking guarantees G1-G5."""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import get_connection
from app.main import create_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture()
def client(tmp_path: Path):
    db_file = str(tmp_path / "test_booking.db")
    cfg = Settings(
        db_path=db_file,
        secret_key="test-secret-key",
        default_hold_ttl_seconds=120,
        sweeper_interval_seconds=0.2,
    )
    app = create_app(cfg)
    with TestClient(app) as c:
        c.db_path = db_file  # type: ignore[attr-defined]
        yield c


@pytest.fixture()
def live_server(tmp_path: Path):
    """Run a real multi-threaded uvicorn server for true concurrent HTTP rush tests."""
    db_file = str(tmp_path / "live_booking.db")
    port = _find_free_port()
    cfg = Settings(
        db_path=db_file,
        secret_key="live-test-secret",
        default_hold_ttl_seconds=120,
        sweeper_interval_seconds=0.2,
    )
    app = create_app(cfg)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base_url}/api/health", timeout=1.0)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.05)
    else:
        server.should_exit = True
        raise RuntimeError("Live test server failed to start")

    try:
        yield base_url, db_file
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _signup(client: TestClient, username: str, password: str = "secret123") -> dict[str, str]:
    r = client.post("/api/auth/signup", json={"username": username, "password": password})
    assert r.status_code == 201, r.text
    token = r.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_auth_and_browse_flow(client: TestClient):
    # Unauthenticated requests are rejected
    assert client.get("/api/events").status_code == 401
    assert client.post("/api/events", json={"name": "Show", "capacity": 5}).status_code == 401

    headers = _signup(client, "alice")
    # Duplicate signup fails
    dup = client.post("/api/auth/signup", json={"username": "alice", "password": "secret123"})
    assert dup.status_code == 409

    # Bad login fails
    bad = client.post("/api/auth/login", json={"username": "alice", "password": "wrongpass"})
    assert bad.status_code == 401

    # Good login succeeds
    ok = client.post("/api/auth/login", json={"username": "alice", "password": "secret123"})
    assert ok.status_code == 200

    # Create & browse event
    ev = client.post("/api/events", json={"name": "Bus #42", "capacity": 12}, headers=headers)
    assert ev.status_code == 201
    event_data = ev.json()["event"]
    assert event_data["capacity"] == 12
    assert event_data["available_seats"] == 12
    assert event_data["reconciled"] is True

    bob_headers = _signup(client, "bob")
    listed = client.get("/api/events", headers=bob_headers)
    assert listed.status_code == 200
    assert len(listed.json()["events"]) == 1
    assert listed.json()["events"][0]["name"] == "Bus #42"


def test_g1_database_check_constraint_prevents_negative_seats(client: TestClient):
    headers = _signup(client, "organiser")
    ev = client.post("/api/events", json={"name": "Workshop", "capacity": 2}, headers=headers).json()["event"]

    conn = get_connection(client.db_path)  # type: ignore[attr-defined]
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE events SET available_seats = -1 WHERE id = ?;",
                (ev["id"],),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE events SET available_seats = 3 WHERE id = ?;",
                (ev["id"],),
            )
    finally:
        conn.close()


def test_g1_concurrent_last_seat_rush(live_server):
    base_url, db_file = live_server
    with httpx.Client(base_url=base_url, timeout=10.0) as http:
        org = http.post("/api/auth/signup", json={"username": "org1", "password": "password123"})
        assert org.status_code == 201
        org_headers = {"Authorization": f"Bearer {org.json()['access_token']}"}

        ev = http.post(
            "/api/events",
            json={"name": "Last Seat Concert", "capacity": 1},
            headers=org_headers,
        )
        assert ev.status_code == 201
        event_id = ev.json()["event"]["id"]

        user_headers = []
        for i in range(20):
            u = http.post("/api/auth/signup", json={"username": f"rush_{i}", "password": "password123"})
            assert u.status_code == 201
            user_headers.append({"Authorization": f"Bearer {u.json()['access_token']}"})

    barrier = threading.Barrier(20)

    def attempt_hold(hdrs: dict[str, str]) -> int:
        with httpx.Client(base_url=base_url, timeout=10.0) as c:
            barrier.wait(timeout=10.0)
            resp = c.post(
                f"/api/events/{event_id}/holds",
                json={"quantity": 1, "ttl_seconds": 120},
                headers=hdrs,
            )
            return resp.status_code

    with ThreadPoolExecutor(max_workers=20) as pool:
        statuses = list(pool.map(attempt_hold, user_headers))

    assert statuses.count(201) == 1
    assert statuses.count(409) == 19

    with httpx.Client(base_url=base_url, timeout=10.0) as http:
        ev_state = http.get(f"/api/events/{event_id}", headers=org_headers).json()["event"]
        assert ev_state["available_seats"] == 0
        assert ev_state["active_holds"] == 1
        assert ev_state["confirmed_bookings"] == 0
        assert ev_state["reconciled"] is True

    conn = get_connection(db_file)
    try:
        active_sum = conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) AS s FROM holds WHERE event_id = ? AND status = 'ACTIVE';",
            (event_id,),
        ).fetchone()["s"]
        assert active_sum == 1
    finally:
        conn.close()


def test_g1_g5_concurrent_multiseat_rush_and_reconciliation(live_server):
    base_url, db_file = live_server
    capacity = 10
    workers = 35
    with httpx.Client(base_url=base_url, timeout=10.0) as http:
        org = http.post("/api/auth/signup", json={"username": "org_multi", "password": "password123"})
        org_headers = {"Authorization": f"Bearer {org.json()['access_token']}"}
        ev = http.post(
            "/api/events",
            json={"name": "Popular Workshop", "capacity": capacity},
            headers=org_headers,
        ).json()["event"]
        event_id = ev["id"]

        user_tokens = []
        for i in range(workers):
            u = http.post("/api/auth/signup", json={"username": f"multi_{i}", "password": "password123"})
            user_tokens.append(u.json()["access_token"])

    barrier = threading.Barrier(workers)

    def rush_and_maybe_confirm(idx: int) -> tuple[int, int]:
        qty = (idx % 3) + 1  # 1, 2, or 3 seats
        hdrs = {"Authorization": f"Bearer {user_tokens[idx]}"}
        with httpx.Client(base_url=base_url, timeout=10.0) as c:
            barrier.wait(timeout=10.0)
            r = c.post(
                f"/api/events/{event_id}/holds",
                json={"quantity": qty, "ttl_seconds": 120},
                headers=hdrs,
            )
            if r.status_code != 201:
                return (r.status_code, 0)
            hold_id = r.json()["hold"]["id"]
            # Even indices confirm, odd indices keep as active holds
            if idx % 2 == 0:
                cr = c.post(
                    f"/api/holds/{hold_id}/confirm",
                    headers={**hdrs, "Idempotency-Key": f"key-{idx}"},
                )
                assert cr.status_code == 201
            return (201, qty)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(rush_and_maybe_confirm, range(workers)))

    total_claimed = sum(qty for code, qty in results if code == 201)
    assert 1 <= total_claimed <= capacity

    with httpx.Client(base_url=base_url, timeout=10.0) as http:
        ev_state = http.get(f"/api/events/{event_id}", headers=org_headers).json()["event"]
        assert ev_state["active_holds"] + ev_state["confirmed_bookings"] == total_claimed
        assert ev_state["active_holds"] + ev_state["confirmed_bookings"] <= capacity
        assert ev_state["available_seats"] == capacity - total_claimed
        assert ev_state["reconciled"] is True

    conn = get_connection(db_file)
    try:
        row = conn.execute("SELECT available_seats, capacity FROM events WHERE id = ?;", (event_id,)).fetchone()
        assert row["available_seats"] == capacity - total_claimed
    finally:
        conn.close()


def test_g2_lazy_expiry_releases_seats_without_sweeper(tmp_path: Path):
    # Set sweeper interval very high so this specifically proves lazy expiry-on-read/write!
    db_file = str(tmp_path / "lazy_expiry.db")
    cfg = Settings(
        db_path=db_file,
        secret_key="lazy-secret",
        sweeper_interval_seconds=3600.0,
    )
    app = create_app(cfg)
    with TestClient(app) as c:
        alice = _signup(c, "alice")
        bob = _signup(c, "bob")

        ev = c.post("/api/events", json={"name": "Bus Trip", "capacity": 5}, headers=alice).json()["event"]
        event_id = ev["id"]

        hold = c.post(
            f"/api/events/{event_id}/holds",
            json={"quantity": 5, "ttl_seconds": 1},
            headers=alice,
        )
        assert hold.status_code == 201
        hold_id = hold.json()["hold"]["id"]

        # Bob is blocked while hold is live
        blocked = c.post(
            f"/api/events/{event_id}/holds",
            json={"quantity": 1, "ttl_seconds": 60},
            headers=bob,
        )
        assert blocked.status_code == 409

        time.sleep(1.15)

        # Read lazily expires the hold and shows 5 available
        ev_after = c.get(f"/api/events/{event_id}", headers=bob).json()["event"]
        assert ev_after["available_seats"] == 5
        assert ev_after["active_holds"] == 0
        assert ev_after["reconciled"] is True

        # Alice can no longer confirm the expired hold
        late_confirm = c.post(
            f"/api/holds/{hold_id}/confirm",
            headers={**alice, "Idempotency-Key": "late-key"},
        )
        assert late_confirm.status_code == 409

        # Bob can now claim all 5 seats
        bob_hold = c.post(
            f"/api/events/{event_id}/holds",
            json={"quantity": 5, "ttl_seconds": 60},
            headers=bob,
        )
        assert bob_hold.status_code == 201


def test_g2_background_sweeper_releases_expired_holds(client: TestClient):
    alice = _signup(client, "sweeper_alice")
    ev = client.post("/api/events", json={"name": "Sweeper Show", "capacity": 4}, headers=alice).json()["event"]
    event_id = ev["id"]

    hold = client.post(
        f"/api/events/{event_id}/holds",
        json={"quantity": 3, "ttl_seconds": 1},
        headers=alice,
    )
    assert hold.status_code == 201
    hold_id = hold.json()["hold"]["id"]

    # Wait for TTL + background sweeper (interval 0.2s) without making any HTTP calls
    time.sleep(1.5)

    conn = get_connection(client.db_path)  # type: ignore[attr-defined]
    try:
        h_row = conn.execute("SELECT status FROM holds WHERE id = ?;", (hold_id,)).fetchone()
        e_row = conn.execute("SELECT available_seats FROM events WHERE id = ?;", (event_id,)).fetchone()
        assert h_row["status"] == "EXPIRED"
        assert e_row["available_seats"] == 4
    finally:
        conn.close()


def test_g3_confirm_idempotency_sequential_and_concurrent(live_server):
    base_url, db_file = live_server
    with httpx.Client(base_url=base_url, timeout=10.0) as http:
        u = http.post("/api/auth/signup", json={"username": "idem_user", "password": "password123"})
        hdrs = {"Authorization": f"Bearer {u.json()['access_token']}"}
        ev = http.post("/api/events", json={"name": "Idem Concert", "capacity": 5}, headers=hdrs).json()["event"]
        h1 = http.post(
            f"/api/events/{ev['id']}/holds",
            json={"quantity": 2, "ttl_seconds": 120},
            headers=hdrs,
        ).json()["hold"]
        h2 = http.post(
            f"/api/events/{ev['id']}/holds",
            json={"quantity": 1, "ttl_seconds": 120},
            headers=hdrs,
        ).json()["hold"]

    # Concurrent storm of 10 identical confirm retries on h1
    barrier = threading.Barrier(10)

    def send_confirm(_i: int) -> tuple[int, str]:
        with httpx.Client(base_url=base_url, timeout=10.0) as c:
            barrier.wait(timeout=10.0)
            r = c.post(
                f"/api/holds/{h1['id']}/confirm",
                headers={**hdrs, "Idempotency-Key": "same-key-123"},
            )
            return (r.status_code, r.json()["booking"]["id"])

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(send_confirm, range(10)))

    booking_ids = {bid for _code, bid in responses}
    assert len(booking_ids) == 1
    assert all(code == 201 for code, _bid in responses)

    with httpx.Client(base_url=base_url, timeout=10.0) as http:
        # Sequential retry returns the same booking
        retry = http.post(
            f"/api/holds/{h1['id']}/confirm",
            headers={**hdrs, "Idempotency-Key": "same-key-123"},
        )
        assert retry.status_code == 201
        assert retry.json()["booking"]["id"] == next(iter(booking_ids))

        # Different idempotency key on the same already-confirmed hold is rejected
        diff_key = http.post(
            f"/api/holds/{h1['id']}/confirm",
            headers={**hdrs, "Idempotency-Key": "other-key-456"},
        )
        assert diff_key.status_code == 409

        # Reusing the same idempotency key on a DIFFERENT hold is rejected
        wrong_hold = http.post(
            f"/api/holds/{h2['id']}/confirm",
            headers={**hdrs, "Idempotency-Key": "same-key-123"},
        )
        assert wrong_hold.status_code == 409

    conn = get_connection(db_file)
    try:
        count = conn.execute("SELECT COUNT(*) AS c FROM bookings WHERE hold_id = ?;", (h1["id"],)).fetchone()["c"]
        assert count == 1
    finally:
        conn.close()


def test_g4_owners_only_enforced_server_side(client: TestClient):
    alice = _signup(client, "owner_alice")
    bob = _signup(client, "intruder_bob")

    ev = client.post("/api/events", json={"name": "VIP Show", "capacity": 6}, headers=alice).json()["event"]
    h = client.post(
        f"/api/events/{ev['id']}/holds",
        json={"quantity": 2, "ttl_seconds": 120},
        headers=alice,
    ).json()["hold"]

    # Bob cannot confirm or cancel Alice's hold
    assert client.post(
        f"/api/holds/{h['id']}/confirm",
        headers={**bob, "Idempotency-Key": "bob-steal"},
    ).status_code == 403
    assert client.post(f"/api/holds/{h['id']}/cancel", headers=bob).status_code == 403
    assert client.delete(f"/api/holds/{h['id']}", headers=bob).status_code == 403

    # Alice confirms her hold into a booking
    b = client.post(
        f"/api/holds/{h['id']}/confirm",
        headers={**alice, "Idempotency-Key": "alice-confirm"},
    ).json()["booking"]

    # Bob cannot cancel Alice's booking
    assert client.post(f"/api/bookings/{b['id']}/cancel", headers=bob).status_code == 403
    assert client.delete(f"/api/bookings/{b['id']}", headers=bob).status_code == 403

    # My bookings isolation
    bob_mine = client.get("/api/my/bookings", headers=bob).json()
    assert bob_mine["holds"] == []
    assert bob_mine["bookings"] == []

    alice_mine = client.get("/api/my/bookings", headers=alice).json()
    assert len(alice_mine["holds"]) == 1
    assert len(alice_mine["bookings"]) == 1
    assert alice_mine["bookings"][0]["id"] == b["id"]


def test_g5_full_lifecycle_reconciliation_and_no_double_release(client: TestClient):
    alice = _signup(client, "recon_alice")
    bob = _signup(client, "recon_bob")

    ev = client.post("/api/events", json={"name": "Ferry Crossing", "capacity": 8}, headers=alice).json()["event"]
    eid = ev["id"]

    def check_books(expected_avail: int, expected_holds: int, expected_bookings: int) -> None:
        state = client.get(f"/api/events/{eid}", headers=alice).json()["event"]
        assert state["available_seats"] == expected_avail
        assert state["active_holds"] == expected_holds
        assert state["confirmed_bookings"] == expected_bookings
        assert state["reconciled"] is True

        rec = client.get("/api/reconcile", headers=alice).json()
        assert rec["all_reconciled"] is True

    check_books(8, 0, 0)

    h1 = client.post(f"/api/events/{eid}/holds", json={"quantity": 3, "ttl_seconds": 120}, headers=alice).json()["hold"]
    check_books(5, 3, 0)

    h2 = client.post(f"/api/events/{eid}/holds", json={"quantity": 2, "ttl_seconds": 120}, headers=bob).json()["hold"]
    check_books(3, 5, 0)

    b1 = client.post(
        f"/api/holds/{h1['id']}/confirm",
        headers={**alice, "Idempotency-Key": "k-1"},
    ).json()["booking"]
    check_books(3, 2, 3)

    # Cancel hold h2 (and verify double-cancel does not double-credit seats)
    assert client.post(f"/api/holds/{h2['id']}/cancel", headers=bob).status_code == 200
    check_books(5, 0, 3)
    assert client.post(f"/api/holds/{h2['id']}/cancel", headers=bob).status_code == 409
    check_books(5, 0, 3)

    # Cancel confirmed booking b1 (and verify double-cancel does not double-credit seats)
    assert client.post(f"/api/bookings/{b1['id']}/cancel", headers=alice).status_code == 200
    check_books(8, 0, 0)
    assert client.post(f"/api/bookings/{b1['id']}/cancel", headers=alice).status_code == 409
    check_books(8, 0, 0)
