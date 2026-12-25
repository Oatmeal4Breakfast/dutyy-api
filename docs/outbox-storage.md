# Outbox database primitives

This phase adds schema, repositories, and explicit purge/replay operations. It
does not change the unit of work, publish durable events, start workers, schedule
cleanup, or require encryption keys at startup.

## Schema

The initial migration `f3b92d6a8e10` follows `c84f1a7d2e90` and creates the
final two-table schema, including payload lifecycle and nullable encrypted bytes.
No processing-receipt table is created.

Follow-up migration `a74e2c09d681` follows the existing no-op revision
`7b04612f8e3f` and adds `dead_at`, required only for dead
deliveries. Existing dead rows receive migration time because their actual
failure times are unknown; this conservatively gives them a full recovery window.
Downgrading this follow-up removes the timestamp/constraint, not delivery rows.

- `outbox_events` stores immutable metadata and an erasable encrypted payload.
- `outbox_deliveries` stores one independently retryable delivery per named
  handler, with a unique `(event_id, handler_name)` pair.

These are declarative models (`OutboxEvent` and `OutboxDelivery`) in
`src/outbox/models.py`, inheriting from the shared `Base`
and registered in `src/db/orm.py` alongside the existing mapped entities.
They remain infrastructure records rather than business entities in the domain.
Partial indexes support pending work and processing leases. Database constraints
enforce valid lifecycle values, nonnegative attempts, lease/completion consistency,
and state-dependent payload/nonce requirements. They do not decrypt ciphertext.

Deleting an entire event still cascades to its deliveries. Payload erasure must
instead update the event row, retaining event identity and delivery history.
Use the guarded purge/replay operations below rather than direct payload updates.

The migration leaves existing business data untouched. Downgrade drops both
outbox tables and all their contents, including delivery history, whether payloads
are available or already purged. It does not reconstruct erased data or restore a
receipt table. Treat downgrade as destructive to outbox data, not as a routine
operational rollback.

## Explicit lifecycles

`src/outbox/states.py` owns `PayloadState`, `DeliveryStatus`, and
`DeliveryErrorCode`, without SQLAlchemy or service dependencies.

Payload lifecycle:

```text
AVAILABLE -> PURGED
```

- `AVAILABLE`: ciphertext and nonce are required; purge timestamp must be null.
- `PURGED`: ciphertext and nonce must both be null; purge timestamp is required.
- Key version remains as non-secret metadata. Existing nonce/tag length checks
  apply whenever bytes are present.

Delivery lifecycle:

```text
PENDING -> PROCESSING -> DONE
                     -> PENDING (retry or lease recovery)
                     -> DEAD (automatic execution stopped)
DEAD -> PENDING (explicit replay, only with an available payload)
```

Lifecycle columns use SQLAlchemy enums with `native_enum=False`, lowercase
persisted values, and named database check constraints. ORM reads return enum
members rather than untyped strings. No Postgres native enum type is created.

Database constraints establish valid row shapes; repository guards enforce
cross-table purge/replay policy. Claims explicitly exclude purged events, even
if raw SQL left a pending delivery behind. Arbitrary SQL can bypass cross-table
guards, so application code must use the repository.

`dead_at` is set when automatic execution stops and cleared on replay. Failure of
replayed work sets a new `dead_at` and therefore a new recovery window.

## Transaction ownership

`OutboxRepo` never commits or rolls back. Callers must
finish short transactions and roll back on errors. Inserts contain ciphertext;
never log statement parameters or raw database exceptions.

- `add(metadata, payload, handler_names)` inserts an event and all deliveries
  using the supplied session. Duplicate IDs fail rather than overwrite data.
  Known unsubscribed events must be skipped by the future producer, not inserted
  with zero deliveries. No serialization or encryption happens in the repository.
- `claim(limit, lease_duration)` locks eligible deliveries using
  `FOR UPDATE SKIP LOCKED`, assigns fresh claim tokens, and increments attempts.
  Commit before executing handlers; claim only available execution capacity.
- `acknowledge(id, claim_token)` succeeds only for the current, unexpired claim.
- `fail(id, claim_token, error_code, retry_at=...)` reschedules eligible owned
  work; omitting `retry_at` parks it as dead. Codes come from a finite enum, not
  raw exception messages. Backoff and retry limits belong to the later worker.
- `recover_expired(limit)` returns expired leases to pending in bounded batches,
  skipping rows locked by other transactions. Run continuously; never reset all
  processing rows on startup.
- `replay(delivery_id)` requeues only a dead delivery whose payload still exists.
  It returns `False` for missing, purged, pending, processing, or successful work.
- `purge_payloads(limit, policy)` erases a bounded batch of eligible payloads and
  returns the count. It never deletes event identity or delivery history.

Acknowledgements and failures return `False` for expired, replaced, completed,
or unknown claims. This fences stale worker bookkeeping, not external effects.
Handlers must still be idempotent.

Methods use database time by default; explicit timezone-aware `now` values are
available for deterministic tests. `available_at` and `retry_at` are scheduling
timestamps. No per-aggregate event ordering is promised.

## Payload retention

`src/outbox/retention.py` defines the pure `PayloadRetentionPolicy`. A positive
`dead_retention` interval is required explicitly; there is no deployment default
or scheduler in this chunk.

An event with an available payload is eligible when:

- It has at least one delivery.
- Every delivery is terminal (`DONE` or `DEAD`).
- Every dead delivery's own recovery window has expired.

All-successful events are eligible immediately, regardless of the configured
dead retention. Expired processing leases still block purge until recovery and
subsequent processing resolve them. Events with zero deliveries are retained for
investigation, not silently treated as completed.

The recovery window is measured from each `dead_at`, never event creation,
last scheduling time, or the time an unrelated handler completed. At the exact
deadline the dead delivery becomes eligible. `key_version` and failure metadata
remain after ciphertext and nonce are cleared together and `payload_purged_at`
is set. Repeated purge calls do not change the original purge timestamp.

Example of an explicit maintenance transaction (the interval is illustrative):

```python
policy = PayloadRetentionPolicy(dead_retention=timedelta(days=7))
async with session_factory.begin() as session:
    purged = await OutboxRepo(session).purge_payloads(50, policy)
```

## Replay and concurrency

Replay preserves delivery/event IDs, handler name, attempt count, successful
siblings, and the last failure category. It clears `dead_at` and makes that same
delivery immediately available. It does not grant a new automatic retry budget;
the later worker must respect the retained attempt history.

Replay is an explicit recovery operation, not an assertion that repeating an
external action is safe. Check provider idempotency retention and whether an
earlier external action already succeeded before requesting replay.

Purge and replay both lock the parent event before changing lifecycle state.
Purge skips contended parents; replay waits and checks the current payload state.
Purge also rechecks delivery eligibility in a new statement after taking locks:

- Replay wins: the now-pending delivery prevents erasure.
- Purge commits first: replay refuses the purged event.
- Purge rolls back: replay can proceed.

Both operations require `READ COMMITTED` isolation (Postgres's default) and fail
closed for other isolation levels. This ensures the eligibility recheck can see
committed replay state rather than a stale repeatable-read snapshot. Keep these
transactions short and finish them before invoking unrelated outbox operations.
Do not add deliveries to existing events outside the producer's original atomic
insert; retroactive subscriptions are not supported.

## Delivery state replaces processing receipts

There is no separate receipt model/repository. The later database-handler
execution boundary must lock and verify delivery ownership, apply business effects,
insert follow-up events, and mark the original delivery `DONE` in **one**
transaction. A failed completion/ownership check must roll back the effects.
Delivery state by itself is not sufficient if handlers commit independently.

That execution coordination is not implemented in this chunk; no durable worker
is enabled. Retain delivery history for the supported deduplication/recovery
horizon. External email still requires provider idempotency because its send
cannot share the database transaction.

Clearing live columns does not erase existing copies in backups/WAL immediately.
Backup retention and secret management remain part of the safety boundary.

## Validation

Real-Postgres tests cover transactional inserts/rollback, uniqueness, concurrent
claims and recovery, lease expiration, stale acknowledgements, invalid payload
lifecycle combinations, enum round trips, retention boundaries, mixed handler
states, replay eligibility, erasure with history retained, transaction rollback,
and competing purge/replay transactions. Isolated-schema tests exercise the
migration chain with existing business/outbox data, conservative `dead_at` backfill,
metadata parity, and downgrade/re-upgrade.
