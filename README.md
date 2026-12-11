# Inventory Reservation API

Stock reservations with TTL expiry that **never oversell under
concurrency**. FastAPI + SQLAlchemy, PostgreSQL in Docker Compose,
SQLite for tests and local runs without Docker.

A reservation holds stock for a bounded time (TTL), then is either
confirmed (stock leaves the shelf), released (hold returned), or
expired by a sweep (hold returned). Every stock change is recorded in
an append-only ledger in the same transaction.

## Why this is interesting: the concurrency design

The naive implementation — read available stock in Python, check it,
then write — oversells the moment two requests race for the last unit.
This project avoids check-then-act everywhere it matters:

| Race | Guard |
| --- | --- |
| Two reservations for the last units | Single atomic conditional `UPDATE ... SET stock_reserved = stock_reserved + :qty WHERE stock_on_hand - stock_reserved >= :qty`. Rowcount 0 means insufficient stock. The database decides. |
| Duplicate creation (same `Idempotency-Key`) | The key is claimed atomically (`INSERT ... ON CONFLICT DO NOTHING` into `idempotency_claims`) as the first write, before stock is evaluated. A concurrent duplicate waits on the claim until the winner commits or rolls back, then resolves by SHA-256 fingerprint: same payload replays the original (200) — even when the winner took the last units — different payload is 409 `idempotency_conflict`. Serializing on the key (not the product row) makes this hold across SKUs too. |
| Confirm vs release vs expire | Conditional transition `UPDATE ... WHERE status = 'ACTIVE'`. Exactly one wins; the loser gets 409 `invalid_state`. |
| Concurrent expiry sweeps | Each expiry is the same conditional transition, so stock is released at most once. Sweep is idempotent. |
| Counter invariants | DB `CHECK` constraints: `0 <= stock_reserved <= stock_on_hand`, positive quantities, non-negative ledger balances. |

On PostgreSQL, product rows are additionally locked with
`SELECT ... FOR UPDATE` when read for a mutation.

Tests include real thread races (10 threads, 5 units, exactly 5 win),
duplicate-key races for the exact last units (loser replays, never
`insufficient_stock`), cross-SKU key races, stale-session transition
races, and concurrent expiry sweeps. A PostgreSQL integration
suite (gated by `TEST_DATABASE_URL`) runs the same races against real
row locks in CI.

## Domain model

- **Product** — SKU, `stock_on_hand`, `stock_reserved`;
  `stock_available = stock_on_hand - stock_reserved` (derived, never stored).
- **Reservation** — quantity, TTL (`expires_at`), status machine
  `ACTIVE -> CONFIRMED | RELEASED | EXPIRED`, idempotency key + fingerprint.
- **StockMovement** — append-only ledger: type
  (`RESTOCK/RESERVE/CONFIRM/RELEASE/EXPIRE`), signed deltas, and the
  balances after each change. Summing deltas per product reproduces the
  counters; a test asserts the full balance chain. Append-only is
  enforced by the database, not just the app: `BEFORE UPDATE OR DELETE`
  triggers reject mutation on both PostgreSQL (plpgsql, migration
  0002) and SQLite (`RAISE(ABORT)`, migration 0002 and the `create_all`
  path). Tests attempt UPDATE/DELETE (ORM and raw SQL) and assert
  rejection. Triggers do not stop a privileged user from `TRUNCATE`,
  dropping the trigger, or inserting forged rows — that is a
  permissions boundary, documented as such.

Confirming an already-expired reservation expires it (releasing the
hold) and returns 409 `reservation_expired` instead of settling stale
stock.

## API

All errors use one format: `{"error": {"code": "...", "message": "..."}}`
(validation errors add `details`). Lists are paginated
(`limit` 1–200, default 50; `offset`) with deterministic ordering.

| Endpoint | Description |
| --- | --- |
| `GET /health` | Public healthcheck |
| `POST /products` | Create product/SKU with optional initial stock (201; duplicate SKU 409) |
| `GET /products?search=` | List/search products |
| `GET /products/{sku}` | Product with on-hand/reserved/available |
| `POST /products/{sku}/restock` | Add stock (ledger `RESTOCK`) |
| `GET /products/{sku}/movements` | Stock ledger for the SKU |
| `POST /reservations` | Create reservation; requires `Idempotency-Key` header (201 created, 200 replay, 409 conflict/insufficient) |
| `GET /reservations?status=&sku=` | List reservations |
| `GET /reservations/{id}` | One reservation |
| `POST /reservations/{id}/confirm` | Settle: on-hand and reserved decrease |
| `POST /reservations/{id}/release` | Return the hold to available |
| `POST /maintenance/expire-reservations` | Sweep expired ACTIVE reservations (call from cron) |

Example:

```bash
curl -X POST localhost:8000/products \
  -H 'Content-Type: application/json' \
  -d '{"sku": "SKU-1", "name": "Widget", "initial_stock": 10}'

curl -X POST localhost:8000/reservations \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: order-123-attempt-1' \
  -d '{"sku": "SKU-1", "quantity": 2, "ttl_seconds": 900,
       "customer_reference": "order-123"}'
# -> 201 ACTIVE; retrying with the same key+payload -> 200, same id
```

## Run it

With Docker (PostgreSQL, API key enabled):

```bash
docker compose up --build
# API on http://localhost:8000, header X-API-Key: demo-local-api-key
```

Without Docker (SQLite, auth disabled unless `API_KEY` is set):

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m scripts.seed_demo        # fictional demo data, re-runnable
uvicorn app.main:app --reload
```

Tests and lint:

```bash
pip install -r requirements-dev.txt
python -m pytest -q                 # SQLite suite
ruff check app tests scripts migrations
ruff format --check app tests scripts migrations
```

Schema: PostgreSQL evolves through Alembic (`alembic upgrade head`;
the app runs it on startup against PostgreSQL). SQLite local/test runs
use `create_all` for convenience; the migration is verified against
SQLite locally and PostgreSQL in CI (upgrade/check/downgrade/upgrade).

CI (`.github/workflows/ci.yml`): Ruff lint+format, SQLite tests,
migration cycle, PostgreSQL integration (migrations + gated race
tests), Docker image build.

## Decisions and limitations

- **Auth is portfolio-grade**: one shared `API_KEY` from the environment
  (`X-API-Key`), disabled when unset for the local quickstart. Not a
  substitute for real identity/authorization.
- **Expiry is sweep-driven**, not a background thread: call
  `POST /maintenance/expire-reservations` from cron/scheduler. Between
  sweeps an expired reservation still shows `ACTIVE`, but confirming it
  expires it instead of settling. A production system might add a
  worker; the conditional-transition design already makes that safe.
- **Single stock pool per SKU** — no warehouses/locations, no partial
  confirmation, no backorders. Those are modeling extensions, not
  concurrency changes.
- **Counters + ledger, not event sourcing**: counters are the read
  model, the ledger is the audit trail written in the same transaction.
- Demo credentials in `docker-compose.yml` are for local use only.
  All data in seed/tests is fictional.
