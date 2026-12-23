from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum, auto
from typing import TYPE_CHECKING
from uuid import UUID

from pwdlib import PasswordHash

from src.config import AuthServiceConfig, WebSessionConfig
from src.db.uow import AbstractUnitOfWork
from src.domain.events import (
    PasswordResetRequested,
    PasswordTokenCreated,
    UserCreated,
)
from src.domain.exceptions import DomainValidationError
from src.domain.session import SessionPolicy, WebSession
from src.domain.token import PasswordSetToken
from src.domain.user import User, UserStatus, UserSummary
from src.logger import get_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.bus.bus import EventBus

logger = get_logger(__name__)


class CredentialMethod(StrEnum):
    API = auto()
    SESSION = auto()


@dataclass(frozen=True)
class AuthContext:
    user: UserSummary
    method: CredentialMethod
    credential_id: UUID


@dataclass(frozen=True)
class BrowserLogin:
    raw_token: str
    session: WebSession
    user_summary: UserSummary


@dataclass(frozen=True)
class SessionState:
    user_summary: UserSummary
    idle_expires_at: datetime
    absolute_expires_at: datetime
    csrf_token: str
    session_id: UUID


class AuthenticationFailed(Exception):
    def __init__(self, user_id: UUID):
        self.user_id = user_id
        super().__init__(f"user with id {user_id} has no password saved")


_REG_PATTERNS: dict[str, re.Pattern[str]] = {
    "upper": re.compile(r"[A-Z]"),
    "lower": re.compile(r"[a-z]"),
    "symbol": re.compile(r"[^A-Z0-9a-z]"),
    "number": re.compile(r"[0-9]"),
}


def validate_password(password: str) -> None:
    missing: list[str] = []
    if len(password) < 12:
        missing.append("short password")
    if len(password) > 128:
        missing.append("long password")
    for name, pattern in _REG_PATTERNS.items():
        if pattern.search(password) is None:
            missing.append(name)

    if missing:
        raise DomainValidationError("Password", [f"missing: {' '.join(missing)}"])


class AuthService:
    def __init__(
        self,
        uow_factory: Callable[
            [async_sessionmaker[AsyncSession], EventBus], AbstractUnitOfWork
        ],
        auth_service_config: AuthServiceConfig,
        web_session_config: WebSessionConfig,
    ) -> None:
        self._uow_factory: Callable[[], AbstractUnitOfWork] = uow_factory
        self._hasher: PasswordHash = PasswordHash.recommended()
        self.token_ttl: timedelta = auth_service_config.token_ttl
        self.fake_password: str = auth_service_config.fake_password
        self.fake_password_hash: str = self._hasher.hash(self.fake_password)
        self.policy: SessionPolicy = SessionPolicy(
            idle_ttl=web_session_config.idle_ttl,
            absolute_ttl=web_session_config.absolute_ttl,
            touch_interval=web_session_config.touch_interval,
        )

    async def set_password(self, raw_token: str, new_password: str) -> None:
        validate_password(new_password)
        token_hash: str = hashlib.sha256(raw_token.encode()).hexdigest()
        async with self._uow_factory() as uow:
            token: PasswordSetToken | None = await uow.token.get_by_hash(
                token_hash=token_hash
            )
            if token is None:
                logger.error(event="no_password_set_token_found")
                raise DomainValidationError(
                    entity="PasswordSetToken", errors=["PasswordSetToken not found"]
                )

            user: User | None = await uow.user.get_by_id(token.user_id)
            if user is None:
                logger.error(event="user_not_found", user_id=str(token.user_id))
                raise DomainValidationError(
                    "User", errors=[f"user with id {token.user_id} not found"]
                )

            token.consume()

            hashed_password: str = await asyncio.to_thread(
                self._hasher.hash, new_password
            )

            user.update_password_hash(hashed_password)

            await uow.user.update(user)
            await uow.token.update(token)
            await uow.commit()
            logger.info(event="user_password_hash_set", user_id=str(user.id))

    async def verify_hash(self, password: str, hashed_password: str) -> bool:
        return await asyncio.to_thread(self._hasher.verify, password, hashed_password)

    async def handle_user_created(self, event: UserCreated) -> None:
        async with self._uow_factory() as uow:
            user: User | None = await uow.user.get_by_id(event.user_id)

            if user is None:
                return

            raw_token, token = PasswordSetToken.issue(
                user_id=user.id, ttl=self.token_ttl
            )
            await uow.token.add(token)
            user.events.append(
                PasswordTokenCreated(
                    user_id=user.id,
                    first_name=user.first_name,
                    user_email=user.email,
                    raw_token=raw_token,
                    token_id=token.id,
                )
            )
            logger.info(event="user_password_hash_created", user_id=str(user.id))
            await uow.user.update(user)
            await uow.commit()

    async def handle_password_reset(self, user_email: str) -> None:
        async with self._uow_factory() as uow:
            user: User | None = await uow.user.get_active_user_by_email(
                email=user_email
            )

            if user is None:
                return

            existing_tokens: list[
                PasswordSetToken
            ] = await uow.token.get_active_by_user_id(user_id=user.id)

            # invalidate existing_tokens
            for token in existing_tokens:
                token.consume()
                await uow.token.update(token)

            raw_token, token = PasswordSetToken.issue(
                user_id=user.id, ttl=self.token_ttl
            )

            await uow.token.add(token)

            user.events.append(
                PasswordResetRequested(
                    user_id=user.id,
                    user_email=user.email,
                    first_name=user.first_name,
                    raw_token=raw_token,
                    token_id=token.id,
                )
            )
            logger.info(event="user_password_reset_token_created", user_id=str(user.id))
            await uow.user.update(user)
            await uow.commit()

    async def _authenticate_user(self, user_email: str, password: str) -> User | None:
        async with self._uow_factory() as uow:
            user: User | None = await uow.user.get_active_user_by_email(
                email=user_email
            )

            if user is None:
                logger.warning(event="user_not_found", user_email=user_email)
                await self.verify_hash(self.fake_password, self.fake_password_hash)
                return None

            is_verified: bool = (
                await self.verify_hash(
                    password=password, hashed_password=user.password_hash
                )
                if user.password_hash
                else False
            )

            if not is_verified:
                logger.warning(event="password_incorrect", user_email=user_email)
                return None

            logger.info(
                event="user_authentication_success",
                user_id=str(user.id),
                user_email=user.email,
            )
            return user

    async def login(self, user_email: str, password: str) -> BrowserLogin | None:
        user: User | None = await self._authenticate_user(
            user_email=user_email, password=password
        )

        if user is None:
            return None

        raw, session = WebSession.issue(user_id=user.id, policy=self.policy)
        async with self._uow_factory() as uow:
            await uow.web_session.add(session)
            await uow.commit()

        return BrowserLogin(raw, session, user_summary=user.to_summary())

    async def logout(self, raw_token: str) -> None:
        token_hash: str = WebSession.hash_token(raw_token)
        async with self._uow_factory() as uow:
            session: WebSession | None = await uow.web_session.get_by_token_hash(
                token_hash=token_hash
            )

            if session is None or not session.is_active():
                return

            await uow.web_session.revoke(
                user_id=session.user_id, token_hash=session.token_hash
            )

            await uow.commit()

            return

    async def get_session_user(self, raw_token: str) -> SessionState | None:
        token_hash: str = WebSession.hash_token(raw_token)
        async with self._uow_factory() as uow:
            session: WebSession | None = await uow.web_session.get_by_token_hash(
                token_hash=token_hash
            )
            if session is None or not session.is_active():
                return None

            user: User | None = await uow.user.get_by_id(user_id=session.user_id)

            if user is None or user.status != UserStatus.ACTIVE:
                return None

            if session.should_touch(self.policy):
                locked_session = await uow.web_session.get_token_hash_for_update(
                    token_hash=token_hash
                )

                if locked_session is None or not locked_session.is_active():
                    return None

                previous_last_seen = session.last_seen_at
                session.touch(self.policy)

                if locked_session.last_seen_at != previous_last_seen:
                    await uow.web_session.update(locked_session)
                    await uow.commit()

                session = locked_session
        return SessionState(
            user_summary=user.to_summary(),
            idle_expires_at=session.idle_expires_at,
            absolute_expires_at=session.absolute_expires_at,
            csrf_token=session.csrf_token,
            session_id=session.id,
        )
