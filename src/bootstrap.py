from __future__ import annotations

from typing import TYPE_CHECKING

from src.outbox.contracts import (
    CONTRACTS,
    ISSUE_PASSWORD_TOKEN,
    SEND_PASSWORD_RESET_EMAIL,
    SEND_WELCOME_EMAIL,
)

if TYPE_CHECKING:
    from src.bus.bus import EventBus
    from src.service.auth_service import AuthService
    from src.service.email_service import EmailService


def register_event_handlers(
    bus: EventBus,
    *,
    auth_service: AuthService,
    email_service: EmailService,
) -> None:
    """Central composition root for the event graph.

    Every event -> handler subscription lives here so the full graph is
    readable in one place. Add new subscriptions below as handlers land.
    """
    handlers = {
        ISSUE_PASSWORD_TOKEN: auth_service.handle_user_created,
        SEND_WELCOME_EMAIL: email_service.handle_user_created,
        SEND_PASSWORD_RESET_EMAIL: email_service.handle_password_reset_requested,
    }
    for contract in CONTRACTS:
        for handler_name in contract.handler_names:
            bus.subscribe(contract.event_class, handlers[handler_name])
