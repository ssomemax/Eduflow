"""Configuration checks shared by the API and CLI."""

from typing import Protocol


class _RoleCredential(Protocol):
    @property
    def token(self) -> str: ...


def role_credentials_are_distinct(*roles: _RoleCredential | None) -> bool:
    tokens = [role.token for role in roles if role is not None]
    return len(tokens) == len(set(tokens))
