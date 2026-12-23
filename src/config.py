import base64
import binascii
import json
import secrets
from datetime import timedelta
from enum import StrEnum, auto
from functools import lru_cache
from urllib.parse import quote_plus

from pydantic import AnyHttpUrl, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ENV(StrEnum):
    DEVELOPMENT = auto()
    STAGING = auto()
    PRODUCTION = auto()


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", case_sensitive=False, env_file_encoding="utf-8", extra="ignore"
    )

    postgres_user: str = Field(default=...)
    postgres_host: str = Field(default=...)
    postgres_db: str = Field(default=...)
    postgres_password: str = Field(default=...)
    frontend_url: str = Field(default=...)
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    max_overflow: int = Field(default=10)
    pool_size: int = Field(default=5)

    env: ENV = Field(default=ENV.DEVELOPMENT)
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8000, le=65535, ge=1)
    reload: bool = Field(default=False)

    @property
    def uri(self) -> str:
        return f"postgresql+psycopg://{self.postgres_user}:{quote_plus(self.postgres_password)}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"


class SentryConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", case_sensitive=False, env_file_encoding="utf-8", extra="ignore"
    )

    env: ENV = Field(default=ENV.DEVELOPMENT)
    sentry_dsn: str | None = Field(default=None)
    sentry_release: str | None = Field(default=None)

    @property
    def traces_sample_rate(self) -> float:
        return 1.0 if self.env == ENV.DEVELOPMENT else 0.1


class AuthServiceConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        env_file_encoding="utf-8",
        extra="ignore",
    )
    token_ttl: timedelta = Field(default=...)
    fake_password: str = Field(default_factory=lambda: secrets.token_hex(16))


class EmailServiceConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", case_sensitive=False, env_file_encoding="utf-8", extra="ignore"
    )
    resend_api_key: str = Field(default=...)
    sender_email: str = Field(default=...)


class DeviceAuthConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    device_auth_max_attempts: int = Field(default=3)
    device_auth_base_uri: AnyHttpUrl = Field(default=...)
    device_auth_interval: int = Field(default=5)


class WebSessionConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    cookie_name: str = Field(default="__Host-dutyy-session")
    idle_ttl: timedelta = Field(default_factory=lambda: timedelta(minutes=30))
    absolute_ttl: timedelta = Field(default_factory=lambda: timedelta(days=7))
    touch_interval: timedelta = Field(default_factory=lambda: timedelta(minutes=5))
    secure: bool = Field(default=True)

    @model_validator(mode="after")
    def _host_prefix_requires_secure(self) -> "WebSessionConfig":
        if self.cookie_name.startswith("__Host-") and not self.secure:
            raise ValueError("cookies with the __Host- prefix require secure=True")
        return self


class OutboxEncryptionConfig(BaseSettings):
    """Loaded only when outbox encryption is explicitly requested."""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
        frozen=True,
    )

    outbox_active_key_version: str = Field(min_length=1)
    # Keep the entire JSON document secret, including in model_dump/json output.
    outbox_encryption_keys: SecretStr = Field(repr=False)

    def decoded_keys(self) -> dict[str, bytes]:
        """Return key material for the cipher only; never log this result."""

        def unique_object(pairs):
            result = {}
            for version, value in pairs:
                if version in result:
                    raise ValueError
                result[version] = value
            return result

        try:
            encoded = json.loads(
                self.outbox_encryption_keys.get_secret_value(),
                object_pairs_hook=unique_object,
            )
            if not isinstance(encoded, dict) or not encoded:
                raise ValueError
            keys = {}
            for version, value in encoded.items():
                if not version or not isinstance(value, str):
                    raise ValueError
                key = base64.b64decode(value, validate=True)
                if len(key) != 32:
                    raise ValueError
                keys[version] = key
            return keys
        except ValueError, TypeError, binascii.Error:
            raise ValueError(
                "Outbox keyring must contain base64-encoded 32-byte keys"
            ) from None

    @model_validator(mode="after")
    def _validate_keyring(self) -> "OutboxEncryptionConfig":
        if self.outbox_active_key_version not in self.decoded_keys():
            raise ValueError("Outbox active key version is absent from the keyring")
        return self


@lru_cache
def get_config() -> Config:
    return Config()


@lru_cache
def get_sentry_config() -> SentryConfig:
    return SentryConfig()


@lru_cache
def get_auth_service_config() -> AuthServiceConfig:
    return AuthServiceConfig()


@lru_cache
def get_email_service_config() -> EmailServiceConfig:
    return EmailServiceConfig()


@lru_cache
def get_device_auth_config() -> DeviceAuthConfig:
    return DeviceAuthConfig()


@lru_cache
def get_web_session_config() -> WebSessionConfig:
    return WebSessionConfig()


@lru_cache
def get_outbox_encryption_config() -> OutboxEncryptionConfig:
    return OutboxEncryptionConfig()
