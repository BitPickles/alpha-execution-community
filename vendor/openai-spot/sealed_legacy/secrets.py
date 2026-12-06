"""Read runtime credentials without putting them in config files or argv.

Production credential storage is deliberately narrow: on macOS this module
only reads Generic Password items from the login Keychain via Apple's
``security`` tool.  It does not implement a command-line write path because a
password passed to ``security add-generic-password -w ...`` would be visible in
the process argument list.  Create and update the items in Keychain Access.
"""

from __future__ import annotations

import os
import platform
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any


KEYCHAIN_SERVICE = "openai-arb"
SECRET_ACCOUNTS = frozenset(
    {
        "BITGET_API_KEY",
        "BITGET_API_SECRET",
        "BITGET_API_PASSPHRASE",
        "GATE_API_KEY",
        "GATE_API_SECRET",
        "TELEGRAM_BOT_TOKEN",
    }
)
TRADING_SECRET_ACCOUNTS = (
    "BITGET_API_KEY",
    "BITGET_API_SECRET",
    "BITGET_API_PASSPHRASE",
    "GATE_API_KEY",
    "GATE_API_SECRET",
)


class SecretStoreError(RuntimeError):
    """A credential could not be read without weakening the storage policy."""


Runner = Callable[..., Any]


@dataclass(frozen=True)
class MacOSKeychain:
    """Read allow-listed secrets from a macOS Generic Password item.

    ``allow_env_fallback`` exists for explicit development/test use only.  It
    defaults to false and production deployments should leave it false.
    """

    service: str = KEYCHAIN_SERVICE
    allow_env_fallback: bool = False
    platform_name: str | None = None
    runner: Runner = subprocess.run
    environ: Mapping[str, str] | None = None

    def get(self, account: str) -> str:
        if account not in SECRET_ACCOUNTS:
            raise SecretStoreError("Secret account is not allow-listed")

        system = (self.platform_name or platform.system()).lower()
        if system == "darwin":
            secret = self._read_keychain(account)
            if secret is not None:
                return secret

        if self.allow_env_fallback:
            value = (self.environ if self.environ is not None else os.environ).get(account)
            if value:
                return value

        if system != "darwin":
            raise SecretStoreError(
                "macOS Keychain is required; environment fallback is disabled"
            )
        raise SecretStoreError(f"Credential is unavailable for {account}")

    def get_many(self, accounts: Iterable[str]) -> dict[str, str]:
        return {account: self.get(account) for account in accounts}

    def _read_keychain(self, account: str) -> str | None:
        # No credential value appears in argv.  Do not add a CLI write method.
        argv = [
            "/usr/bin/security",
            "find-generic-password",
            "-a",
            account,
            "-s",
            self.service,
            "-w",
        ]
        try:
            result = self.runner(
                argv,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if getattr(result, "returncode", 1) != 0:
            # stderr is intentionally ignored: credential tools and wrappers
            # must never be allowed to smuggle sensitive text into logs.
            return None
        value = str(getattr(result, "stdout", "")).rstrip("\r\n")
        return value or None


def load_secret(
    account: str,
    *,
    allow_env_fallback: bool = False,
    store: MacOSKeychain | None = None,
) -> str:
    """Load one credential using the production-safe defaults."""

    source = store or MacOSKeychain(allow_env_fallback=allow_env_fallback)
    return source.get(account)


def load_trading_credentials(
    *,
    allow_env_fallback: bool = False,
    store: MacOSKeychain | None = None,
) -> dict[str, str]:
    source = store or MacOSKeychain(allow_env_fallback=allow_env_fallback)
    return source.get_many(TRADING_SECRET_ACCOUNTS)


def load_telegram_token(
    *,
    allow_env_fallback: bool = False,
    store: MacOSKeychain | None = None,
) -> str:
    source = store or MacOSKeychain(allow_env_fallback=allow_env_fallback)
    return source.get("TELEGRAM_BOT_TOKEN")


__all__ = [
    "KEYCHAIN_SERVICE",
    "SECRET_ACCOUNTS",
    "TRADING_SECRET_ACCOUNTS",
    "MacOSKeychain",
    "SecretStoreError",
    "load_secret",
    "load_trading_credentials",
    "load_telegram_token",
]
