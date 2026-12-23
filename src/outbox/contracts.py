"""Allowlisted, versioned wire contracts, independent of event persistence.

Handler names and event names are persisted identifiers: changing one requires
an explicit migration/compatibility decision, not just a Python rename.
Serialized bytes contain secrets and must only be persisted after encryption.
"""

import json
from dataclasses import dataclass, fields
from types import MappingProxyType

from pydantic import TypeAdapter, ValidationError

from src.domain import events
from src.domain.user import UserStatus

ISSUE_PASSWORD_TOKEN = "auth.issue_password_token"
SEND_WELCOME_EMAIL = "email.send_welcome"
SEND_PASSWORD_RESET_EMAIL = "email.send_password_reset"


class EventContractError(ValueError):
    """A safe-to-log contract failure; messages never contain payload values."""


class UnknownEventType(EventContractError):
    pass


class UnsupportedSchemaVersion(EventContractError):
    pass


class ProhibitedEventType(EventContractError):
    pass


class InvalidEventPayload(EventContractError):
    pass


@dataclass(frozen=True)
class EventContract:
    name: str
    event_class: type[events.Event]
    handler_names: tuple[str, ...] = ()
    schema_version: int = 1

    @property
    def has_subscribers(self) -> bool:
        """False means deliberately skip persistence and count a skip metric.

        Unknown/prohibited events are errors, never treated as unsubscribed.
        The persistence layer will own emitting the metric.
        """
        return bool(self.handler_names)


CONTRACTS = (
    EventContract("dutyy_completed", events.DutyyCompleted),
    EventContract("project_completed", events.ProjectCompleted),
    EventContract("dutyy_added", events.DutyyAdded),
    EventContract("dutyy_removed", events.DutyyRemoved),
    EventContract("ownership_transferred", events.OwnershipTransferred),
    EventContract("user_created", events.UserCreated, (ISSUE_PASSWORD_TOKEN,)),
    EventContract("user_password_reset", events.UserPasswordReset),
    EventContract("user_status_changed", events.UserStatusChanged),
    EventContract(
        "password_token_created", events.PasswordTokenCreated, (SEND_WELCOME_EMAIL,)
    ),
    EventContract(
        "password_reset_requested",
        events.PasswordResetRequested,
        (SEND_PASSWORD_RESET_EMAIL,),
    ),
)

_BY_NAME = MappingProxyType({contract.name: contract for contract in CONTRACTS})
_BY_CLASS = MappingProxyType({contract.event_class: contract for contract in CONTRACTS})

# Dataclasses retain forward references declared under TYPE_CHECKING.
_ADAPTERS = {}
for _contract in CONTRACTS:
    _adapter = TypeAdapter(_contract.event_class)
    _adapter.rebuild(_types_namespace={"UserStatus": UserStatus})
    _ADAPTERS[_contract.name] = _adapter


def contract_for(event_class: type[events.Event]) -> EventContract:
    if issubclass(event_class, events.PasswordHashCreated):
        raise ProhibitedEventType("Plaintext-password events cannot be persisted")
    try:
        return _BY_CLASS[event_class]
    except KeyError:
        raise UnknownEventType("Event class is not allowlisted") from None


def contract_named(name: str, schema_version: int) -> EventContract:
    if name == "password_hash_created":
        raise ProhibitedEventType("Plaintext-password events cannot be persisted")
    try:
        contract = _BY_NAME[name]
    except KeyError:
        raise UnknownEventType("Event name is not allowlisted") from None
    if type(schema_version) is not int or schema_version != contract.schema_version:
        raise UnsupportedSchemaVersion("Event schema version is unsupported")
    return contract


def serialize_event(event: events.Event) -> bytes:
    """Return validated JSON bytes; do not log or persist these unencrypted."""
    contract = contract_for(type(event))
    adapter = _ADAPTERS[contract.name]
    try:
        payload = adapter.dump_json(event, warnings="error")
    except ValueError, TypeError:
        raise InvalidEventPayload("Event payload cannot be serialized") from None
    # Validate on write as well: dataclass constructors do not enforce types.
    deserialize_event(contract.name, contract.schema_version, payload)
    return payload


def deserialize_event(name: str, schema_version: int, payload: bytes) -> events.Event:
    contract = contract_named(name, schema_version)
    try:
        data = json.loads(payload)
        # Reject missing fields (including default-generated event IDs/timestamps)
        # and extra fields rather than silently synthesizing or discarding data.
        if not isinstance(data, dict) or set(data) != {
            field.name for field in fields(contract.event_class)
        }:
            raise InvalidEventPayload("Event payload fields do not match schema")
        return _ADAPTERS[name].validate_json(payload, strict=True)
    except ValueError, TypeError, ValidationError:
        raise InvalidEventPayload("Event payload does not match schema") from None
