"""Transactional booking domain logic enforcing G1-G5 at the database layer."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from app.db import immediate_transaction
from app.security import hash_password, verify_password


class BookingError(Exception):
    """Base domain error mapped to an HTTP status code."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class ValidationError(BookingError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=422)


class UnauthorizedError(BookingError):
    def __init__(self, message: str = "Authentication required") -> None:
        super().__init__(message, status_code=401)


class ForbiddenError(BookingError):
    def __init__(self, message: str = "You do not have permission to access this resource") -> None:
        super().__init__(message, status_code=403)


class NotFoundError(BookingError):
    def __init__(self, message: str = "Resource not found") -> None:
        super().__init__(message, status_code=404)


class ConflictError(BookingError):
    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=409)


def utc_now_ms() -> int:
    return time.time_ns() // 1_000_000


def ms_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat()


def get_or_create_secret_key(conn: sqlite3.Connection) -> str:
    """Load or atomically initialize a persistent signing secret in app_meta."""
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'secret_key';").fetchone()
    if row is not None:
        return str(row["value"])

    with immediate_transaction(conn):
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'secret_key';").fetchone()
        if row is not None:
            return str(row["value"])
        secret = secrets.token_hex(32)
        conn.execute(
            "INSERT INTO app_meta (key, value) VALUES ('secret_key', ?);",
            (secret,),
        )
        return secret


def _expire_overdue_holds_in_tx(
    conn: sqlite3.Connection,
    now_ms: int,
    event_id: str | None = None,
) -> int:
    """
    Atomically expire active holds whose TTL has elapsed and return seats to events.
    Must be called inside an active BEGIN IMMEDIATE transaction.
    """
    if event_id is not None:
        rows = conn.execute(
            """
            UPDATE holds
            SET status = 'EXPIRED', updated_at_ms = ?
            WHERE event_id = ? AND status = 'ACTIVE' AND expires_at_ms <= ?
            RETURNING quantity;
            """,
            (now_ms, event_id, now_ms),
        ).fetchall()
        released = sum(int(r["quantity"]) for r in rows)
        if released > 0:
            conn.execute(
                "UPDATE events SET available_seats = available_seats + ? WHERE id = ?;",
                (released, event_id),
            )
        return len(rows)

    rows = conn.execute(
        """
        UPDATE holds
        SET status = 'EXPIRED', updated_at_ms = ?
        WHERE status = 'ACTIVE' AND expires_at_ms <= ?
        RETURNING event_id, quantity;
        """,
        (now_ms, now_ms),
    ).fetchall()
    if not rows:
        return 0

    by_event: dict[str, int] = defaultdict(int)
    for row in rows:
        by_event[str(row["event_id"])] += int(row["quantity"])

    for eid, qty in by_event.items():
        conn.execute(
            "UPDATE events SET available_seats = available_seats + ? WHERE id = ?;",
            (qty, eid),
        )
    return len(rows)


def sweep_expired_holds(
    conn: sqlite3.Connection,
    now_ms: int | None = None,
    event_id: str | None = None,
) -> int:
    """Run expiry sweep in an immediate transaction if any active hold has expired."""
    current_ms = utc_now_ms() if now_ms is None else now_ms
    if event_id is not None:
        has_expired = conn.execute(
            "SELECT 1 FROM holds WHERE event_id = ? AND status = 'ACTIVE' AND expires_at_ms <= ? LIMIT 1;",
            (event_id, current_ms),
        ).fetchone()
    else:
        has_expired = conn.execute(
            "SELECT 1 FROM holds WHERE status = 'ACTIVE' AND expires_at_ms <= ? LIMIT 1;",
            (current_ms,),
        ).fetchone()

    if has_expired is None:
        return 0

    with immediate_transaction(conn):
        return _expire_overdue_holds_in_tx(conn, current_ms, event_id=event_id)


def signup_user(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    now_ms: int | None = None,
) -> dict[str, Any]:
    clean_username = username.strip()
    if len(clean_username) < 2 or len(clean_username) > 64:
        raise ValidationError("Username must be between 2 and 64 characters")
    if len(password) < 6 or len(password) > 128:
        raise ValidationError("Password must be between 6 and 128 characters")

    current_ms = utc_now_ms() if now_ms is None else now_ms
    user_id = str(uuid.uuid4())
    pw_hash = hash_password(password)

    with immediate_transaction(conn):
        try:
            conn.execute(
                """
                INSERT INTO users (id, username, password_hash, created_at_ms)
                VALUES (?, ?, ?, ?);
                """,
                (user_id, clean_username, pw_hash, current_ms),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Username '{clean_username}' is already taken") from exc

    return {
        "id": user_id,
        "username": clean_username,
        "created_at": ms_to_iso(current_ms),
    }


def authenticate_user(conn: sqlite3.Connection, username: str, password: str) -> dict[str, Any]:
    clean_username = username.strip()
    row = conn.execute(
        "SELECT id, username, password_hash, created_at_ms FROM users WHERE username = ?;",
        (clean_username,),
    ).fetchone()
    if row is None or not verify_password(password, str(row["password_hash"])):
        raise UnauthorizedError("Invalid username or password")

    return {
        "id": str(row["id"]),
        "username": str(row["username"]),
        "created_at": ms_to_iso(int(row["created_at_ms"])),
    }


def get_user_by_id(conn: sqlite3.Connection, user_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, username, created_at_ms FROM users WHERE id = ?;",
        (user_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": str(row["id"]),
        "username": str(row["username"]),
        "created_at": ms_to_iso(int(row["created_at_ms"])),
    }


def _format_event_row(row: sqlite3.Row) -> dict[str, Any]:
    capacity = int(row["capacity"])
    available_seats = int(row["available_seats"])
    active_holds = int(row["active_holds"])
    confirmed_bookings = int(row["confirmed_bookings"])
    return {
        "id": str(row["id"]),
        "organiser_id": str(row["organiser_id"]),
        "organiser_username": str(row["organiser_username"]),
        "name": str(row["name"]),
        "description": str(row["description"]),
        "capacity": capacity,
        "available_seats": available_seats,
        "active_holds": active_holds,
        "confirmed_bookings": confirmed_bookings,
        "reconciled": available_seats == (capacity - active_holds - confirmed_bookings),
        "created_at": ms_to_iso(int(row["created_at_ms"])),
    }


def create_event(
    conn: sqlite3.Connection,
    organiser_id: str,
    name: str,
    capacity: int,
    description: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name or len(clean_name) > 120:
        raise ValidationError("Event name must be between 1 and 120 characters")
    if capacity < 1 or capacity > 1_000_000:
        raise ValidationError("Event capacity must be between 1 and 1,000,000")

    current_ms = utc_now_ms() if now_ms is None else now_ms
    event_id = str(uuid.uuid4())
    clean_desc = description.strip()

    with immediate_transaction(conn):
        conn.execute(
            """
            INSERT INTO events (id, organiser_id, name, description, capacity, available_seats, created_at_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (event_id, organiser_id, clean_name, clean_desc, capacity, capacity, current_ms),
        )

    return get_event(conn, event_id, now_ms=current_ms)


def list_events(conn: sqlite3.Connection, now_ms: int | None = None) -> list[dict[str, Any]]:
    current_ms = utc_now_ms() if now_ms is None else now_ms
    sweep_expired_holds(conn, now_ms=current_ms)

    rows = conn.execute(
        """
        SELECT
            e.id,
            e.organiser_id,
            u.username AS organiser_username,
            e.name,
            e.description,
            e.capacity,
            e.available_seats,
            e.created_at_ms,
            COALESCE((
                SELECT SUM(h.quantity)
                FROM holds h
                WHERE h.event_id = e.id AND h.status = 'ACTIVE' AND h.expires_at_ms > ?
            ), 0) AS active_holds,
            COALESCE((
                SELECT SUM(b.quantity)
                FROM bookings b
                WHERE b.event_id = e.id AND b.status = 'CONFIRMED'
            ), 0) AS confirmed_bookings
        FROM events e
        JOIN users u ON u.id = e.organiser_id
        ORDER BY e.created_at_ms DESC, e.id ASC;
        """,
        (current_ms,),
    ).fetchall()
    return [_format_event_row(r) for r in rows]


def get_event(conn: sqlite3.Connection, event_id: str, now_ms: int | None = None) -> dict[str, Any]:
    current_ms = utc_now_ms() if now_ms is None else now_ms
    sweep_expired_holds(conn, now_ms=current_ms, event_id=event_id)

    row = conn.execute(
        """
        SELECT
            e.id,
            e.organiser_id,
            u.username AS organiser_username,
            e.name,
            e.description,
            e.capacity,
            e.available_seats,
            e.created_at_ms,
            COALESCE((
                SELECT SUM(h.quantity)
                FROM holds h
                WHERE h.event_id = e.id AND h.status = 'ACTIVE' AND h.expires_at_ms > ?
            ), 0) AS active_holds,
            COALESCE((
                SELECT SUM(b.quantity)
                FROM bookings b
                WHERE b.event_id = e.id AND b.status = 'CONFIRMED'
            ), 0) AS confirmed_bookings
        FROM events e
        JOIN users u ON u.id = e.organiser_id
        WHERE e.id = ?;
        """,
        (current_ms, event_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("Event not found")
    return _format_event_row(row)


def _format_hold_row(row: sqlite3.Row, current_ms: int) -> dict[str, Any]:
    expires_at_ms = int(row["expires_at_ms"])
    status = str(row["status"])
    remaining_seconds = max(0, (expires_at_ms - current_ms + 999) // 1000) if status == "ACTIVE" else 0
    return {
        "id": str(row["id"]),
        "event_id": str(row["event_id"]),
        "event_name": str(row["event_name"]) if "event_name" in row.keys() else None,
        "user_id": str(row["user_id"]),
        "quantity": int(row["quantity"]),
        "status": status,
        "expires_at": ms_to_iso(expires_at_ms),
        "expires_at_ms": expires_at_ms,
        "remaining_seconds": remaining_seconds,
        "created_at": ms_to_iso(int(row["created_at_ms"])),
        "updated_at": ms_to_iso(int(row["updated_at_ms"])),
    }


def _format_booking_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "hold_id": str(row["hold_id"]),
        "event_id": str(row["event_id"]),
        "event_name": str(row["event_name"]) if "event_name" in row.keys() else None,
        "user_id": str(row["user_id"]),
        "quantity": int(row["quantity"]),
        "status": str(row["status"]),
        "idempotency_key": str(row["idempotency_key"]),
        "created_at": ms_to_iso(int(row["created_at_ms"])),
        "cancelled_at": ms_to_iso(int(row["cancelled_at_ms"])) if row["cancelled_at_ms"] is not None else None,
    }


def place_hold(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    user_id: str,
    quantity: int,
    ttl_seconds: int,
    min_ttl_seconds: int = 1,
    max_ttl_seconds: int = 900,
    now_ms: int | None = None,
) -> dict[str, Any]:
    if quantity < 1:
        raise ValidationError("Hold quantity must be at least 1")
    if ttl_seconds < min_ttl_seconds or ttl_seconds > max_ttl_seconds:
        raise ValidationError(
            f"Hold TTL must be between {min_ttl_seconds} and {max_ttl_seconds} seconds"
        )

    current_ms = utc_now_ms() if now_ms is None else now_ms
    expires_at_ms = current_ms + ttl_seconds * 1000
    hold_id = str(uuid.uuid4())

    with immediate_transaction(conn):
        event_row = conn.execute(
            "SELECT id, name, capacity FROM events WHERE id = ?;",
            (event_id,),
        ).fetchone()
        if event_row is None:
            raise NotFoundError("Event not found")

        # Lazy expiry inside the same write lock before claiming capacity (G2).
        _expire_overdue_holds_in_tx(conn, current_ms, event_id=event_id)

        # Atomic conditional update enforced by SQLite (G1).
        cursor = conn.execute(
            """
            UPDATE events
            SET available_seats = available_seats - ?
            WHERE id = ? AND available_seats >= ?;
            """,
            (quantity, event_id, quantity),
        )
        if cursor.rowcount != 1:
            avail_row = conn.execute(
                "SELECT available_seats FROM events WHERE id = ?;",
                (event_id,),
            ).fetchone()
            avail = int(avail_row["available_seats"]) if avail_row is not None else 0
            raise ConflictError(
                f"Not enough seats available: requested {quantity}, available {avail}"
            )

        conn.execute(
            """
            INSERT INTO holds (id, event_id, user_id, quantity, status, expires_at_ms, created_at_ms, updated_at_ms)
            VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?);
            """,
            (hold_id, event_id, user_id, quantity, expires_at_ms, current_ms, current_ms),
        )

    return {
        "id": hold_id,
        "event_id": event_id,
        "event_name": str(event_row["name"]),
        "user_id": user_id,
        "quantity": quantity,
        "status": "ACTIVE",
        "ttl_seconds": ttl_seconds,
        "expires_at": ms_to_iso(expires_at_ms),
        "expires_at_ms": expires_at_ms,
        "remaining_seconds": ttl_seconds,
        "created_at": ms_to_iso(current_ms),
        "updated_at": ms_to_iso(current_ms),
    }


def confirm_hold(
    conn: sqlite3.Connection,
    *,
    hold_id: str,
    user_id: str,
    idempotency_key: str,
    now_ms: int | None = None,
) -> tuple[int, dict[str, Any]]:
    clean_key = idempotency_key.strip()
    if not clean_key or len(clean_key) > 255:
        raise ValidationError("Idempotency-Key must be a non-empty string up to 255 characters")

    current_ms = utc_now_ms() if now_ms is None else now_ms

    with immediate_transaction(conn):
        # G3: Check idempotency record first inside the transaction.
        idem = conn.execute(
            """
            SELECT hold_id, status_code, response_json
            FROM idempotency_records
            WHERE user_id = ? AND idempotency_key = ?;
            """,
            (user_id, clean_key),
        ).fetchone()
        if idem is not None:
            if str(idem["hold_id"]) != hold_id:
                raise ConflictError(
                    "Idempotency key has already been used for a different hold"
                )
            return int(idem["status_code"]), json.loads(str(idem["response_json"]))

        hold_row = conn.execute(
            """
            SELECT h.*, e.name AS event_name
            FROM holds h
            JOIN events e ON e.id = h.event_id
            WHERE h.id = ?;
            """,
            (hold_id,),
        ).fetchone()
        if hold_row is None:
            raise NotFoundError("Hold not found")

        # G4: Server-side owner check.
        if str(hold_row["user_id"]) != user_id:
            raise ForbiddenError("You can only confirm your own holds")

        event_id = str(hold_row["event_id"])
        # Expire overdue holds for this event; if this hold just expired, commit expiry before raising.
        _expire_overdue_holds_in_tx(conn, current_ms, event_id=event_id)

        refreshed = conn.execute(
            "SELECT status FROM holds WHERE id = ?;",
            (hold_id,),
        ).fetchone()
        status = str(refreshed["status"]) if refreshed is not None else "EXPIRED"

        if status == "EXPIRED":
            # Persist the expiry transition (do NOT roll back seat release), then return 409 after commit.
            expired_payload = {"__expired": True}
            return 409, expired_payload
        if status == "CANCELLED":
            raise ConflictError("Hold was cancelled and cannot be confirmed")
        if status == "CONFIRMED":
            raise ConflictError("Hold has already been confirmed with a different idempotency key")

        cursor = conn.execute(
            """
            UPDATE holds
            SET status = 'CONFIRMED', updated_at_ms = ?
            WHERE id = ? AND user_id = ? AND status = 'ACTIVE' AND expires_at_ms > ?;
            """,
            (current_ms, hold_id, user_id, current_ms),
        )
        if cursor.rowcount != 1:
            raise ConflictError("Hold is no longer active")

        booking_id = str(uuid.uuid4())
        quantity = int(hold_row["quantity"])
        conn.execute(
            """
            INSERT INTO bookings (id, hold_id, event_id, user_id, quantity, status, idempotency_key, created_at_ms)
            VALUES (?, ?, ?, ?, ?, 'CONFIRMED', ?, ?);
            """,
            (booking_id, hold_id, event_id, user_id, quantity, clean_key, current_ms),
        )

        booking_payload: dict[str, Any] = {
            "id": booking_id,
            "hold_id": hold_id,
            "event_id": event_id,
            "event_name": str(hold_row["event_name"]),
            "user_id": user_id,
            "quantity": quantity,
            "status": "CONFIRMED",
            "idempotency_key": clean_key,
            "created_at": ms_to_iso(current_ms),
            "cancelled_at": None,
        }

        conn.execute(
            """
            INSERT INTO idempotency_records (user_id, idempotency_key, hold_id, status_code, response_json, created_at_ms)
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            (
                user_id,
                clean_key,
                hold_id,
                201,
                json.dumps(booking_payload, separators=(",", ":")),
                current_ms,
            ),
        )
        return 201, booking_payload


def confirm_hold_or_raise(
    conn: sqlite3.Connection,
    *,
    hold_id: str,
    user_id: str,
    idempotency_key: str,
    now_ms: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Wrapper around confirm_hold that raises ConflictError after committing lazy expiry."""
    status_code, payload = confirm_hold(
        conn,
        hold_id=hold_id,
        user_id=user_id,
        idempotency_key=idempotency_key,
        now_ms=now_ms,
    )
    if payload.get("__expired"):
        raise ConflictError("Hold has expired and its seats have been released")
    return status_code, payload


def cancel_hold(
    conn: sqlite3.Connection,
    *,
    hold_id: str,
    user_id: str,
    now_ms: int | None = None,
) -> dict[str, Any]:
    current_ms = utc_now_ms() if now_ms is None else now_ms
    expired_on_check = False

    with immediate_transaction(conn):
        hold_row = conn.execute(
            """
            SELECT h.*, e.name AS event_name
            FROM holds h
            JOIN events e ON e.id = h.event_id
            WHERE h.id = ?;
            """,
            (hold_id,),
        ).fetchone()
        if hold_row is None:
            raise NotFoundError("Hold not found")

        # G4: Server-side owner check.
        if str(hold_row["user_id"]) != user_id:
            raise ForbiddenError("You can only cancel your own holds")

        event_id = str(hold_row["event_id"])
        _expire_overdue_holds_in_tx(conn, current_ms, event_id=event_id)

        refreshed = conn.execute(
            """
            SELECT h.*, e.name AS event_name
            FROM holds h
            JOIN events e ON e.id = h.event_id
            WHERE h.id = ?;
            """,
            (hold_id,),
        ).fetchone()
        status = str(refreshed["status"]) if refreshed is not None else "EXPIRED"

        if status == "EXPIRED":
            expired_on_check = True
        elif status == "CANCELLED":
            raise ConflictError("Hold is already cancelled")
        elif status == "CONFIRMED":
            raise ConflictError("Hold is already confirmed into a booking; cancel the booking instead")
        else:
            cursor = conn.execute(
                """
                UPDATE holds
                SET status = 'CANCELLED', updated_at_ms = ?
                WHERE id = ? AND user_id = ? AND status = 'ACTIVE';
                """,
                (current_ms, hold_id, user_id),
            )
            if cursor.rowcount != 1:
                raise ConflictError("Hold could not be cancelled")

            conn.execute(
                "UPDATE events SET available_seats = available_seats + ? WHERE id = ?;",
                (int(refreshed["quantity"]), event_id),
            )
            updated_row = conn.execute(
                """
                SELECT h.*, e.name AS event_name
                FROM holds h
                JOIN events e ON e.id = h.event_id
                WHERE h.id = ?;
                """,
                (hold_id,),
            ).fetchone()
            return _format_hold_row(updated_row, current_ms)

    if expired_on_check:
        raise ConflictError("Hold has already expired and its seats were released")
    raise ConflictError("Hold could not be cancelled")


def cancel_booking(
    conn: sqlite3.Connection,
    *,
    booking_id: str,
    user_id: str,
    now_ms: int | None = None,
) -> dict[str, Any]:
    current_ms = utc_now_ms() if now_ms is None else now_ms

    with immediate_transaction(conn):
        booking_row = conn.execute(
            """
            SELECT b.*, e.name AS event_name
            FROM bookings b
            JOIN events e ON e.id = b.event_id
            WHERE b.id = ?;
            """,
            (booking_id,),
        ).fetchone()
        if booking_row is None:
            raise NotFoundError("Booking not found")

        # G4: Server-side owner check.
        if str(booking_row["user_id"]) != user_id:
            raise ForbiddenError("You can only cancel your own bookings")

        if str(booking_row["status"]) == "CANCELLED":
            raise ConflictError("Booking is already cancelled")

        cursor = conn.execute(
            """
            UPDATE bookings
            SET status = 'CANCELLED', cancelled_at_ms = ?
            WHERE id = ? AND user_id = ? AND status = 'CONFIRMED';
            """,
            (current_ms, booking_id, user_id),
        )
        if cursor.rowcount != 1:
            raise ConflictError("Booking could not be cancelled")

        conn.execute(
            "UPDATE events SET available_seats = available_seats + ? WHERE id = ?;",
            (int(booking_row["quantity"]), str(booking_row["event_id"])),
        )

        updated = conn.execute(
            """
            SELECT b.*, e.name AS event_name
            FROM bookings b
            JOIN events e ON e.id = b.event_id
            WHERE b.id = ?;
            """,
            (booking_id,),
        ).fetchone()
        return _format_booking_row(updated)


def get_my_bookings(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    now_ms: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    current_ms = utc_now_ms() if now_ms is None else now_ms
    sweep_expired_holds(conn, now_ms=current_ms)

    hold_rows = conn.execute(
        """
        SELECT h.*, e.name AS event_name
        FROM holds h
        JOIN events e ON e.id = h.event_id
        WHERE h.user_id = ?
        ORDER BY h.created_at_ms DESC;
        """,
        (user_id,),
    ).fetchall()

    booking_rows = conn.execute(
        """
        SELECT b.*, e.name AS event_name
        FROM bookings b
        JOIN events e ON e.id = b.event_id
        WHERE b.user_id = ?
        ORDER BY b.created_at_ms DESC;
        """,
        (user_id,),
    ).fetchall()

    return {
        "holds": [_format_hold_row(r, current_ms) for r in hold_rows],
        "bookings": [_format_booking_row(r) for r in booking_rows],
    }


def reconcile_all_events(conn: sqlite3.Connection, now_ms: int | None = None) -> list[dict[str, Any]]:
    """Verify G5 accounting identity across every event in the database."""
    events = list_events(conn, now_ms=now_ms)
    return [
        {
            "event_id": ev["id"],
            "name": ev["name"],
            "capacity": ev["capacity"],
            "available_seats": ev["available_seats"],
            "active_holds": ev["active_holds"],
            "confirmed_bookings": ev["confirmed_bookings"],
            "reconciled": ev["reconciled"],
        }
        for ev in events
    ]
