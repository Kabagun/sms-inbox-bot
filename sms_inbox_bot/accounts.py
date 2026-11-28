import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from .clients import ProvisionedAccount


@dataclass(frozen=True)
class Account:
    chat_id: int
    profile_id: str
    display_name: str
    request_notified: bool
    approval_notified: bool
    app_token: str | None = field(repr=False)
    service: str | None
    sender: str | None


class Accounts:
    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS accounts (
                    chat_id INTEGER PRIMARY KEY,
                    profile_id TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    request_notified INTEGER NOT NULL DEFAULT 0,
                    approval_notified INTEGER NOT NULL DEFAULT 0,
                    app_token TEXT UNIQUE,
                    service TEXT,
                    sender TEXT,
                    CHECK (
                        (app_token IS NULL AND service IS NULL AND sender IS NULL) OR
                        (app_token IS NOT NULL AND service IS NOT NULL AND sender IS NOT NULL)
                    )
                )
            """)

    def for_chat(self, chat_id: int) -> Account | None:
        row = self.db.execute("SELECT * FROM accounts WHERE chat_id = ?", (chat_id,)).fetchone()
        return Account(**row) if row else None

    def for_profile(self, profile_id: str) -> Account | None:
        row = self.db.execute(
            "SELECT * FROM accounts WHERE profile_id = ?", (profile_id,)
        ).fetchone()
        return Account(**row) if row else None

    def request(self, chat_id: int, display_name: str) -> Account:
        with self.db:
            self.db.execute(
                "INSERT INTO accounts (chat_id, profile_id, display_name) VALUES (?, ?, ?) "
                "ON CONFLICT(chat_id) DO NOTHING",
                (chat_id, uuid4().hex, display_name),
            )
        return self.for_chat(chat_id)

    def record_request_notice(self, chat_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE accounts SET request_notified = 1 WHERE chat_id = ?", (chat_id,))

    def approve(self, profile_id: str, provisioned: ProvisionedAccount) -> Account:
        with self.db:
            self.db.execute(
                "UPDATE accounts SET app_token = ?, service = ?, sender = ? "
                "WHERE profile_id = ? AND app_token IS NULL",
                (provisioned.app_token, provisioned.service, provisioned.sender, profile_id),
            )
        return self.for_profile(profile_id)

    def record_approval_notice(self, chat_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE accounts SET approval_notified = 1 WHERE chat_id = ?", (chat_id,))

    def pending(self, limit: int) -> list[Account]:
        rows = self.db.execute(
            "SELECT * FROM accounts WHERE app_token IS NULL ORDER BY chat_id LIMIT ?", (limit,)
        )
        return [Account(**row) for row in rows]

    def approved(self) -> list[Account]:
        rows = self.db.execute("SELECT * FROM accounts WHERE app_token IS NOT NULL ORDER BY chat_id")
        return [Account(**row) for row in rows]

    def close(self) -> None:
        self.db.close()
