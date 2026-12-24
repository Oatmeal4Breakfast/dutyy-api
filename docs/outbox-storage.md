# Outbox database primitives

This phase adds schema and repositories only. It does not change the unit of
work, publish durable events, start workers, or require encryption keys at startup.

## Schema

The initial migration `f3b92d6a8e10` follows `c84f1a7d2e90` and creates the
final two-table schema, including payload lifecycle and nullable encrypted bytes.
No processing-receipt table is created.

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
Guarded purge/replay operations and retention policy arrive in Chunk B.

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
DEAD -> PENDING (future explicit replay, only with an available payload)
```

Lifecycle columns use SQLAlchemy enums with `native_enum=False`, lowercase
persisted values, and named database check constraints. ORM reads return enum
members rather than untyped strings. No Postgres native enum type is created.

This chunk establishes valid row shapes, not a cross-table purge policy or an
immutable transition history. Claims explicitly exclude purged events, even if
raw SQL left a pending delivery behind. Do not clear payloads directly in normal
application code; guarded operations will enforce that active work is retained.

The intended policy is to erase payloads after all deliveries succeed, retain
dead payloads only for a bounded recovery window, and never purge while any
delivery is pending or processing. Scheduling and enforcement are not enabled yet.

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

Acknowledgements and failures return `False` for expired, replaced, completed,
or unknown claims. This fences stale worker bookkeeping, not external effects.
Handlers must still be idempotent.

Methods use database time by default; explicit timezone-aware `now` values are
available for deterministic tests. `available_at` and `retry_at` are scheduling
timestamps. No per-aggregate event ordering is promised.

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
lifecycle combinations, enum round trips, and erasure with delivery history
retained. Isolated-schema tests exercise the initial migration with pre-existing
business data, metadata parity, and downgrade/re-upgrade for both available and
purged payloads.
