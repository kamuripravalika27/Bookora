# Bookora --- Limited-Capacity Event Booking System

Bookora is a web-based event booking application built with **Python,
FastAPI, and SQLite**. Users can create events, view seat availability,
temporarily hold seats, confirm bookings, and manage their reservations.
The backend is designed to protect limited seat inventory during
concurrent booking requests and release seats when temporary holds
expire.

## Features

-   User sign-up, login, logout, and profile retrieval.
-   Create events with a name, description, and fixed seat capacity.
-   Browse events and view capacity, active holds, confirmed bookings,
    and available seats.
-   Temporarily hold one or more seats (default hold duration: 2
    minutes).
-   Confirm holds into bookings.
-   Idempotent confirmation: retries with the same key return the stored
    booking result.
-   Cancel your own active holds and confirmed bookings.
-   View your own holds and bookings.
-   Automatically expire holds through a background sweeper and lazy
    expiry checks.
-   Reconcile event inventory.
-   Browser interface and interactive API documentation.

## Technology Stack

  Technology              Purpose
  ----------------------- --------------------------------
  Python                  Main programming language
  FastAPI                 Backend framework and REST API
  SQLite                  Database
  SQLite WAL mode         Database journaling mode
  Pydantic                Request validation
  Uvicorn                 ASGI server
  Pytest                  Automated testing
  HTML, CSS, JavaScript   Web interface

Passwords are hashed using Python's `scrypt` key-derivation function.
Access tokens are signed with HMAC-SHA256. The API accepts bearer tokens
and also uses an HTTP-only authentication cookie.

## Project Structure

``` text
Bookora/
├── app/
│   ├── main.py          # FastAPI application and routes
│   ├── config.py        # Application settings
│   ├── db.py            # SQLite schema, connections, transactions
│   ├── security.py      # Password hashing and token helpers
│   └── service.py       # Booking, hold, expiry, inventory logic
├── static/              # Web interface and static assets
├── tests/               # Automated tests
├── .github/workflows/   # GitHub Actions workflows
├── requirements.txt     # Python dependencies
├── Bookora_SamplePage.png
└── README.md
```

## Getting Started

### Prerequisites

-   Python 3.10 or newer
-   Git

### 1. Clone the repository

``` bash
git clone https://github.com/kamuripravalika27/Bookora.git
cd Bookora
```

### 2. Create a virtual environment

**Windows (PowerShell):**

``` powershell
py -m venv .venv
```

**macOS / Linux:**

``` bash
python3 -m venv .venv
```

### 3. Install dependencies

**Windows (PowerShell):**

``` powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**macOS / Linux** (activate the environment first):

``` bash
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 4. Run the application

**Windows (PowerShell):**

``` powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

**macOS / Linux** (with the virtual environment activated):

``` bash
python -m uvicorn app.main:app --reload
```

The SQLite database is initialized automatically at startup. By default,
the database file is `booking.db`.

### 5. Open the application

-   Web application: http://127.0.0.1:8000
-   Interactive API documentation: http://127.0.0.1:8000/docs
-   Health check: http://127.0.0.1:8000/api/health

Stop the server with `Ctrl + C`.

## Running Tests

Run from the project root.

**Windows (PowerShell):**

``` powershell
.\.venv\Scripts\python.exe -m pytest -v
```

**macOS / Linux** (with the virtual environment activated):

``` bash
python -m pytest -v
```

## API Endpoints

All API routes use the `/api` prefix. Sign-up and login return an access
token and set an HTTP-only `booking_token` cookie. API clients can send
the token as:

``` http
Authorization: Bearer YOUR_ACCESS_TOKEN
```

  -------------------------------------------------------------------------------------
  Method                  Endpoint                              Description
  ----------------------- ------------------------------------- -----------------------
  `GET`                   `/api/health`                         API health check

  `POST`                  `/api/auth/signup`                    Create an account

  `POST`                  `/api/auth/login`                     Log in

  `POST`                  `/api/auth/logout`                    Log out and clear the
                                                                cookie

  `GET`                   `/api/auth/me`                        Get the current user

  `POST`                  `/api/events`                         Create an event

  `GET`                   `/api/events`                         List events and
                                                                availability

  `GET`                   `/api/events/{event_id}`              Get event details

  `POST`                  `/api/events/{event_id}/holds`        Hold seats temporarily

  `POST`                  `/api/holds/{hold_id}/confirm`        Confirm a hold

  `DELETE`                `/api/holds/{hold_id}`                Cancel a hold

  `POST`                  `/api/holds/{hold_id}/cancel`         Cancel a hold
                                                                (alternative route)

  `DELETE`                `/api/bookings/{booking_id}`          Cancel a booking

  `POST`                  `/api/bookings/{booking_id}/cancel`   Cancel a booking
                                                                (alternative route)

  `GET`                   `/api/my/bookings`                    List the current user's
                                                                holds and bookings

  `GET`                   `/api/reconcile`                      Check event inventory
                                                                reconciliation
  -------------------------------------------------------------------------------------

### Example request bodies

**Sign up / log in**

``` json
{
  "username": "sampleuser",
  "password": "samplepassword"
}
```

**Create an event**

``` json
{
  "name": "Community Tech Workshop",
  "description": "A hands-on technology workshop.",
  "capacity": 100
}
```

**Hold seats**

``` json
{
  "quantity": 2,
  "ttl_seconds": 120
}
```

`ttl_seconds` is optional. The default is 120 seconds, and the
application enforces configured minimum and maximum values.

**Confirm a hold**

Send an idempotency key in the request header:

``` http
Idempotency-Key: confirm-hold-unique-key-001
```

Alternatively, send it in the JSON body:

``` json
{
  "idempotency_key": "confirm-hold-unique-key-001"
}
```

Reuse the same key when retrying the same confirmation.

## Booking Integrity and Concurrency Guarantees

Bookora is designed around five guarantees:

### G1 --- No overselling

Seat reservations run inside SQLite `BEGIN IMMEDIATE` write
transactions. A conditional database update deducts seats only when
enough remain:

``` sql
UPDATE events
SET available_seats = available_seats - ?
WHERE id = ? AND available_seats >= ?;
```

The database also checks that `available_seats` remains between zero and
the event capacity. This protects the final seats from competing booking
requests.

### G2 --- Automatic hold expiry

A background sweeper checks for expired holds. Lazy expiry also runs
during relevant read and write operations. The hold status change and
return of seats to availability happen transactionally.

### G3 --- Idempotent confirmation

Confirmation requires an idempotency key. The database stores the
confirmation response and enforces uniqueness for each user/key pair.
Each hold can produce only one booking. Retrying with the same key
returns the saved result.

### G4 --- Ownership checks

The backend verifies the authenticated user's ID before confirming or
cancelling a hold or cancelling a booking. Ownership is checked
server-side, not merely hidden in the interface.

### G5 --- Inventory reconciliation

The expected availability is:

``` text
available_seats = capacity - active_holds - confirmed_bookings
```

The event list, event detail, and reconciliation endpoint provide
inventory information for checking this relationship.

## Configuration

These environment variables are optional:

  -------------------------------------------------------------------------------
  Variable                                          Default Description
  ---------------------------- ---------------------------- ---------------------
  `BOOKING_DB_PATH`                            `booking.db` SQLite database file
                                                            path

  `BOOKING_SECRET_KEY`          Generated and stored by the Signing key for
                                             app if omitted access tokens

  `DEFAULT_HOLD_TTL_SECONDS`                          `120` Default hold duration

  `MIN_HOLD_TTL_SECONDS`                                `1` Minimum hold duration

  `MAX_HOLD_TTL_SECONDS`                              `900` Maximum hold duration

  `SWEEPER_INTERVAL_SECONDS`                          `1.0` Background expiry
                                                            check interval

  `TOKEN_TTL_SECONDS`                              `604800` Token lifetime in
                                                            seconds (7 days)
  -------------------------------------------------------------------------------

For deployment, provide a strong `BOOKING_SECRET_KEY` through the
hosting environment. Do not commit secrets or local database files to
Git.

## Notes

-   The database is created and initialized automatically when the
    application starts.
-   The default hold duration is 120 seconds (2 minutes).
-   Visit `/docs` for interactive API schemas and endpoint details.
-   Run the automated tests before submitting changes.
-   Before production deployment, review HTTPS, secret management,
    backups, monitoring, and whether SQLite is suitable for the expected
    workload.

## Author

**Bookora Project**\
GitHub: https://github.com/kamuripravalika27/Bookora
