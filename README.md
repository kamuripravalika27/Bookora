# Bookora — Limited-Capacity Event Booking Backend

A transactional event booking service and web UI built with **FastAPI** and **SQLite (WAL mode)** that enforces seat inventory guarantees at the database layer.

## Guarantees Implemented

- **G1 — No oversell, ever**: All seat reservations execute inside `BEGIN IMMEDIATE` transactions with an atomic conditional update (`UPDATE events SET available_seats = available_seats - ? WHERE id = ? AND available_seats >= ?`) and SQLite `CHECK (available_seats >= 0 AND available_seats <= capacity)` constraints.
- **G2 — Holds release themselves**: Unconfirmed holds expire automatically via **both** a background sweeper thread (1s interval) and lazy expiry inside read and write transactions, immediately returning seats to `available_seats`.
- **G3 — Idempotent confirm**: Confirming a hold requires an `Idempotency-Key` (header or body). Stored results in `idempotency_records` plus `UNIQUE (user_id, idempotency_key)` and `UNIQUE (hold_id)` constraints ensure retries always return the original booking without duplicating it.
- **G4 — Owners only**: Every hold confirmation/cancellation and booking cancellation checks `resource.user_id == current_user.id` server-side (`403 Forbidden` on mismatch).
- **G5 — Books reconcile**: Every state transition preserves `available_seats == capacity - active_holds - confirmed_bookings`. `/api/events`, `/api/events/{id}`, and `/api/reconcile` report live reconciliation status.

## Running Locally

```powershell
# Activate / use the project virtual environment
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000` in your browser for the interactive UI, or `http://127.0.0.1:8000/docs` for the OpenAPI docs.

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
