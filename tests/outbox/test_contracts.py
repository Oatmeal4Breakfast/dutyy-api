import json
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from src.bootstrap import register_event_handlers
from src.domain import events
from src.domain.user import UserStatus
from src.outbox.contracts import (
    CONTRACTS,
    ISSUE_PASSWORD_TOKEN,
    SEND_PASSWORD_RESET_EMAIL,
    SEND_WELCOME_EMAIL,
    InvalidEventPayload,
    ProhibitedEventType,
    UnknownEventType,
    UnsupportedSchemaVersion,
    contract_for,
    contract_named,
    deserialize_event,
    serialize_event,
)

NOW = datetime(2026, 12, 23, 12, 34, 56, 123456, tzinfo=UTC)
EVENT_ID = uuid4()


def make_event(contract):
    values = {
        "event_id": EVENT_ID,
        "time_stamp": NOW,
        "duty_id": uuid4(),
        "dutyy_id": uuid4(),
        "project_id": uuid4(),
        "new_owner": uuid4(),
        "user_id": uuid4(),
        "token_id": uuid4(),
        "created_date": NOW,
        "completed_date": NOW,
        "modified_date": NOW,
        "reqested_date": NOW,
        "email": "person@example.com",
        "user_email": "person@example.com",
        "full_name": "Example Person",
        "first_name": "Example",
        "new_status": UserStatus.BLOCKED,
        "raw_token": "sensitive-token",
    }
    return contract.event_class(
        **{field.name: values[field.name] for field in fields(contract.event_class)}
    )


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda contract: contract.name)
def test_round_trip_preserves_types_and_identity(contract):
    event = make_event(contract)
    payload = serialize_event(event)

    restored = deserialize_event(contract.name, contract.schema_version, payload)

    assert restored == event
    assert type(restored) is contract.event_class
    assert isinstance(restored.event_id, UUID)
    assert restored.event_id == EVENT_ID
    assert restored.time_stamp == NOW
    assert restored.time_stamp.tzinfo is not None
    if isinstance(restored, events.UserStatusChanged):
        assert restored.new_status is UserStatus.BLOCKED
    if isinstance(
        restored, (events.PasswordTokenCreated, events.PasswordResetRequested)
    ):
        assert isinstance(restored.token_id, UUID)
        assert restored.token_id == event.token_id


def test_registry_names_and_event_classes_are_unique():
    assert len({contract.name for contract in CONTRACTS}) == len(CONTRACTS)
    assert len({contract.event_class for contract in CONTRACTS}) == len(CONTRACTS)


def test_registry_covers_existing_events_except_prohibited_password_event():
    assert {contract.event_class for contract in CONTRACTS} == (
        {
            event_class
            for event_class in events.Event.__subclasses__()
            if event_class.__module__ == events.__name__
        }
        - {events.PasswordHashCreated}
    )


def test_subscription_identifiers_are_explicit():
    assert {
        contract.name: contract.handler_names
        for contract in CONTRACTS
        if contract.has_subscribers
    } == {
        "user_created": (ISSUE_PASSWORD_TOKEN,),
        "password_token_created": (SEND_WELCOME_EMAIL,),
        "password_reset_requested": (SEND_PASSWORD_RESET_EMAIL,),
    }


def test_known_unsubscribed_event_is_distinct_from_unknown_event():
    contract = contract_for(events.DutyyCompleted)
    assert contract.handler_names == ()
    assert not contract.has_subscribers
    assert contract_named(contract.name, 1) is contract

    @dataclass(frozen=True)
    class Unregistered(events.Event):
        pass

    with pytest.raises(UnknownEventType):
        serialize_event(Unregistered())
    with pytest.raises(UnknownEventType):
        deserialize_event("unregistered", 1, b"{}")


def test_plaintext_password_event_is_prohibited_on_write_and_read():
    event = events.PasswordHashCreated(uuid4(), "a@example.com", "A", "secret")
    with pytest.raises(ProhibitedEventType):
        serialize_event(event)
    with pytest.raises(ProhibitedEventType):
        deserialize_event("password_hash_created", 1, b"{}")


@pytest.mark.parametrize("version", [0, 2, True, "1", None])
def test_unsupported_schema_version_is_rejected(version):
    with pytest.raises(UnsupportedSchemaVersion):
        deserialize_event("user_created", version, b"{}")


@pytest.mark.parametrize(
    "mutation", ["missing_id", "missing_time", "extra", "bad_uuid"]
)
def test_invalid_schema_does_not_synthesize_or_discard_fields(mutation):
    contract = contract_for(events.UserCreated)
    data = json.loads(serialize_event(make_event(contract)))
    if mutation == "missing_id":
        del data["event_id"]
    elif mutation == "missing_time":
        del data["time_stamp"]
    elif mutation == "extra":
        data["unexpected"] = "secret"
    else:
        data["user_id"] = "secret-invalid-uuid"
    with pytest.raises(InvalidEventPayload) as error:
        deserialize_event(contract.name, 1, json.dumps(data).encode())
    assert "secret" not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize("payload", [b"not-json", b"[]", b"null", b"\xff"])
def test_malformed_payload_is_rejected(payload):
    with pytest.raises(InvalidEventPayload):
        deserialize_event("user_created", 1, payload)


def test_invalid_dataclass_fields_are_rejected_on_write():
    event = events.UserCreated("not-a-uuid", "a@example.com", "A", NOW)
    with pytest.raises(InvalidEventPayload):
        serialize_event(event)


def test_bootstrap_preserves_existing_runtime_subscriptions():
    bus = Mock()
    auth_service = Mock(handle_user_created=AsyncMock())
    email_service = Mock(
        handle_user_created=AsyncMock(),
        handle_password_reset_requested=AsyncMock(),
    )
    register_event_handlers(bus, auth_service=auth_service, email_service=email_service)
    assert bus.subscribe.call_count == 3
    bus.subscribe.assert_any_call(events.UserCreated, auth_service.handle_user_created)
    bus.subscribe.assert_any_call(
        events.PasswordTokenCreated, email_service.handle_user_created
    )
    bus.subscribe.assert_any_call(
        events.PasswordResetRequested, email_service.handle_password_reset_requested
    )
