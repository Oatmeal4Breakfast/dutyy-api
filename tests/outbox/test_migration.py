import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text

from src.db.orm import metadata

pytestmark = pytest.mark.integration


def load_migration(filename):
    path = Path(__file__).resolve().parents[2] / "alembic/versions" / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


@pytest.mark.parametrize("purge_before_downgrade", [False, True])
@pytest.mark.parametrize("initial_status", ["pending", "dead", "done"])
async def test_migration_preserves_existing_data_and_matches_metadata(
    engine, purge_before_downgrade, initial_status
):
    migration = load_migration("f3b92d6a8e10_add_encrypted_outbox.py")
    intermediate = load_migration("7b04612f8e3f_implement_outbox_pattern.py")
    dead_tracking = load_migration("a74e2c09d681_add_outbox_dead_timestamp.py")
    assert intermediate.down_revision == migration.revision
    assert dead_tracking.down_revision == intermediate.revision
    schema = f"outbox_migration_test_{uuid4().hex}"
    names = {"outbox_events", "outbox_deliveries"}
    event_id = uuid4()
    delivery_id = uuid4()

    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            # A private transactional schema leaves existing application data
            # untouched, even if a migration assertion fails.
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            await connection.execute(text("CREATE TABLE existing_data (id integer)"))
            await connection.execute(text("INSERT INTO existing_data VALUES (42)"))

            def exercise(sync_connection):
                def include_object(obj, name, kind, reflected, compare_to):
                    return kind != "table" or name in names

                context = MigrationContext.configure(
                    sync_connection,
                    opts={"include_object": include_object},
                )
                with Operations.context(context):
                    migration.upgrade()
                    sync_connection.execute(
                        text(
                            "INSERT INTO outbox_events"
                            " (event_id,event_type,schema_version,occurred_at,"
                            "ciphertext,nonce,key_version)"
                            " VALUES (:id,'user_created',1,now(),:cipher,:nonce,'v1')"
                        ),
                        {"id": event_id, "cipher": b"x" * 16, "nonce": b"x" * 12},
                    )
                    sync_connection.execute(
                        text(
                            "INSERT INTO outbox_deliveries"
                            " (id,event_id,handler_name,available_at,"
                            "status,completed_at)"
                            " VALUES (:id,:event_id,'first',now(),:status,"
                            "CASE WHEN :is_done THEN now() ELSE NULL END)"
                        ),
                        {
                            "id": delivery_id,
                            "event_id": event_id,
                            "status": initial_status,
                            "is_done": initial_status == "done",
                        },
                    )
                    intermediate.upgrade()
                    migration_started = sync_connection.scalar(
                        text("SELECT clock_timestamp()")
                    )
                    dead_tracking.upgrade()
                    assert names <= set(inspect(sync_connection).get_table_names())
                    assert (
                        "processed_events"
                        not in inspect(sync_connection).get_table_names()
                    )
                    assert compare_metadata(context, metadata) == []
                    row = (
                        sync_connection.execute(text("SELECT * FROM outbox_events"))
                        .mappings()
                        .one()
                    )
                    assert row.event_id == event_id
                    assert row.payload_state == "available"
                    assert row.ciphertext == b"x" * 16
                    assert row.nonce == b"x" * 12
                    assert row.payload_purged_at is None
                    assert (
                        sync_connection.scalar(
                            text("SELECT status FROM outbox_deliveries")
                        )
                        == initial_status
                    )
                    dead_at = sync_connection.scalar(
                        text("SELECT dead_at FROM outbox_deliveries")
                    )
                    if initial_status == "dead":
                        assert dead_at is not None
                        assert dead_at >= migration_started
                    else:
                        assert dead_at is None
                    if purge_before_downgrade:
                        sync_connection.execute(
                            text(
                                "UPDATE outbox_deliveries"
                                " SET status='done',completed_at=now(),dead_at=NULL"
                            )
                        )
                        sync_connection.execute(
                            text(
                                "UPDATE outbox_events SET payload_state='purged',"
                                "ciphertext=NULL,nonce=NULL,payload_purged_at=now()"
                            )
                        )
                        row = (
                            sync_connection.execute(text("SELECT * FROM outbox_events"))
                            .mappings()
                            .one()
                        )
                        assert row.payload_state == "purged"
                        assert row.ciphertext is None
                        assert row.nonce is None
                        assert row.payload_purged_at is not None
                    # This initial migration's downgrade removes the entire
                    # outbox, including purged metadata and delivery history.
                    dead_tracking.downgrade()
                    intermediate.downgrade()
                    migration.downgrade()
                    assert not names & set(inspect(sync_connection).get_table_names())
                    assert (
                        "processed_events"
                        not in inspect(sync_connection).get_table_names()
                    )
                    migration.upgrade()
                    intermediate.upgrade()
                    dead_tracking.upgrade()
                    assert compare_metadata(context, metadata) == []
                    assert (
                        sync_connection.scalar(
                            text("SELECT count(*) FROM outbox_events")
                        )
                        == 0
                    )
                assert (
                    sync_connection.scalar(text("SELECT id FROM existing_data")) == 42
                )

            await connection.run_sync(exercise)
        finally:
            await transaction.rollback()
