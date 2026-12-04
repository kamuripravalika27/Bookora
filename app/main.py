"""FastAPI application, HTTP routes, authentication, and background expiry sweeper."""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Iterator

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.db import get_connection, init_db
from app.security import create_access_token, decode_access_token
from app.service import (
    BookingError,
    UnauthorizedError,
    authenticate_user,
    cancel_booking,
    cancel_hold,
    confirm_hold_or_raise,
    create_event,
    get_event,
    get_my_bookings,
    get_or_create_secret_key,
    get_user_by_id,
    list_events,
    place_hold,
    reconcile_all_events,
    signup_user,
    sweep_expired_holds,
)

logger = logging.getLogger("booking_backend")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class AuthRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)


class CreateEventRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    capacity: int = Field(..., ge=1, le=1_000_000)
    description: str = Field(default="", max_length=1000)


class CreateHoldRequest(BaseModel):
    quantity: int = Field(..., ge=1, le=1_000_000)
    ttl_seconds: int | None = Field(default=None, ge=1, le=900)


class ConfirmHoldRequest(BaseModel):
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=255)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(cfg.db_path)
        conn = get_connection(cfg.db_path)
        try:
            app.state.secret_key = cfg.secret_key or get_or_create_secret_key(conn)
        finally:
            conn.close()

        stop_event = threading.Event()

        def sweeper_loop() -> None:
            while not stop_event.wait(cfg.sweeper_interval_seconds):
                s_conn = None
                try:
                    s_conn = get_connection(cfg.db_path)
                    sweep_expired_holds(s_conn)
                except Exception:
                    logger.exception("Background hold sweeper iteration failed")
                finally:
                    if s_conn is not None:
                        s_conn.close()

        sweeper_thread = threading.Thread(
            target=sweeper_loop,
            name="hold-expiry-sweeper",
            daemon=True,
        )
        sweeper_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            sweeper_thread.join(timeout=2.0)

    app = FastAPI(
        title="Bookora — Limited-Capacity Event Booking Backend",
        version="1.0.0",
        description="Transactional event seat booking service with DB-enforced concurrency guarantees.",
        lifespan=lifespan,
    )
    app.state.settings = cfg

    @app.exception_handler(BookingError)
    async def booking_error_handler(_request: Request, exc: BookingError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    def get_db() -> Iterator[sqlite3.Connection]:
        conn = get_connection(cfg.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def get_current_user(
        request: Request,
        authorization: str | None = Header(default=None),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        token: str | None = None
        if authorization:
            parts = authorization.split(" ", 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                token = parts[1].strip()
        if not token:
            token = request.cookies.get("booking_token")
        if not token:
            raise UnauthorizedError("Missing authentication token")

        payload = decode_access_token(token, request.app.state.secret_key)
        if payload is None:
            raise UnauthorizedError("Invalid or expired authentication token")

        user = get_user_by_id(conn, str(payload["sub"]))
        if user is None:
            raise UnauthorizedError("Account no longer exists")
        return user

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/auth/signup", status_code=201)
    def auth_signup(
        body: AuthRequest,
        request: Request,
        response: Response,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        user = signup_user(conn, body.username, body.password)
        token = create_access_token(
            user_id=user["id"],
            username=user["username"],
            secret_key=request.app.state.secret_key,
            ttl_seconds=cfg.token_ttl_seconds,
        )
        response.set_cookie(
            key="booking_token",
            value=token,
            httponly=True,
            samesite="lax",
            max_age=cfg.token_ttl_seconds,
        )
        return {"user": user, "access_token": token, "token_type": "bearer"}

    @app.post("/api/auth/login")
    def auth_login(
        body: AuthRequest,
        request: Request,
        response: Response,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        user = authenticate_user(conn, body.username, body.password)
        token = create_access_token(
            user_id=user["id"],
            username=user["username"],
            secret_key=request.app.state.secret_key,
            ttl_seconds=cfg.token_ttl_seconds,
        )
        response.set_cookie(
            key="booking_token",
            value=token,
            httponly=True,
            samesite="lax",
            max_age=cfg.token_ttl_seconds,
        )
        return {"user": user, "access_token": token, "token_type": "bearer"}

    @app.post("/api/auth/logout")
    def auth_logout(response: Response) -> dict[str, str]:
        response.delete_cookie("booking_token")
        return {"status": "logged_out"}

    @app.get("/api/auth/me")
    def auth_me(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        return {"user": current_user}

    @app.get("/api/events")
    def api_list_events(
        _current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        return {"events": list_events(conn)}

    @app.post("/api/events", status_code=201)
    def api_create_event(
        body: CreateEventRequest,
        current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        event = create_event(
            conn,
            organiser_id=current_user["id"],
            name=body.name,
            capacity=body.capacity,
            description=body.description,
        )
        return {"event": event}

    @app.get("/api/events/{event_id}")
    def api_get_event(
        event_id: str,
        _current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        return {"event": get_event(conn, event_id)}

    @app.post("/api/events/{event_id}/holds", status_code=201)
    def api_place_hold(
        event_id: str,
        body: CreateHoldRequest,
        current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        ttl = cfg.default_hold_ttl_seconds if body.ttl_seconds is None else body.ttl_seconds
        hold = place_hold(
            conn,
            event_id=event_id,
            user_id=current_user["id"],
            quantity=body.quantity,
            ttl_seconds=ttl,
            min_ttl_seconds=cfg.min_hold_ttl_seconds,
            max_ttl_seconds=cfg.max_hold_ttl_seconds,
        )
        return {"hold": hold}

    @app.post("/api/holds/{hold_id}/confirm")
    def api_confirm_hold(
        hold_id: str,
        body: ConfirmHoldRequest | None = None,
        idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
        current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> JSONResponse:
        body_key = body.idempotency_key if body is not None else None
        if idempotency_key_header and body_key and idempotency_key_header.strip() != body_key.strip():
            raise HTTPException(
                status_code=400,
                detail="Conflicting idempotency keys in header and request body",
            )
        key = idempotency_key_header or body_key
        if not key or not key.strip():
            raise HTTPException(
                status_code=400,
                detail="Idempotency-Key header (or idempotency_key body field) is required",
            )

        status_code, booking = confirm_hold_or_raise(
            conn,
            hold_id=hold_id,
            user_id=current_user["id"],
            idempotency_key=key,
        )
        return JSONResponse(status_code=status_code, content={"booking": booking})

    @app.post("/api/holds/{hold_id}/cancel")
    @app.delete("/api/holds/{hold_id}")
    def api_cancel_hold(
        hold_id: str,
        current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        hold = cancel_hold(conn, hold_id=hold_id, user_id=current_user["id"])
        return {"hold": hold}

    @app.post("/api/bookings/{booking_id}/cancel")
    @app.delete("/api/bookings/{booking_id}")
    def api_cancel_booking(
        booking_id: str,
        current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        booking = cancel_booking(conn, booking_id=booking_id, user_id=current_user["id"])
        return {"booking": booking}

    @app.get("/api/my/bookings")
    def api_my_bookings(
        current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        return get_my_bookings(conn, user_id=current_user["id"])

    @app.get("/api/reconcile")
    def api_reconcile(
        _current_user: dict[str, Any] = Depends(get_current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        rows = reconcile_all_events(conn)
        return {
            "events": rows,
            "all_reconciled": all(r["reconciled"] for r in rows),
        }

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_index() -> FileResponse:
            return FileResponse(str(STATIC_DIR / "index.html"))

    return app


app = create_app()
