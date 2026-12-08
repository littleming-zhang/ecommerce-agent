"""账号与登录会话仓储。独立数据库使演示业务重置不影响登录身份。"""

from __future__ import annotations

from pathlib import Path
from backend import db


class AuthStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        with db.get_connection(path) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    display_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('buyer','merchant')),
                    buyer_user_id TEXT UNIQUE,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    CHECK((role='buyer' AND buyer_user_id IS NOT NULL)
                       OR (role='merchant' AND buyer_user_id IS NULL))
                );
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES accounts(account_id),
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_auth_session_expiry ON auth_sessions(expires_at);
            """)

    def account(self, username: str) -> dict | None:
        with db.get_connection(self.path) as conn:
            row = conn.execute("SELECT * FROM accounts WHERE username=? COLLATE NOCASE", (username,)).fetchone()
            return dict(row) if row else None

    def add_account(self, account: dict) -> None:
        with db.get_connection(self.path) as conn:
            conn.execute("""INSERT INTO accounts
                (account_id,username,display_name,password_hash,role,buyer_user_id)
                VALUES (:account_id,:username,:display_name,:password_hash,:role,:buyer_user_id)""", account)

    def create_session(self, token_hash: str, account_id: str, now: float, expires: float) -> None:
        with db.get_connection(self.path) as conn:
            conn.execute("DELETE FROM auth_sessions WHERE expires_at<=? OR revoked_at IS NOT NULL", (now,))
            conn.execute("INSERT INTO auth_sessions VALUES (?,?,?,?,NULL)", (token_hash, account_id, now, expires))

    def session_account(self, token_hash: str, now: float) -> dict | None:
        with db.get_connection(self.path) as conn:
            row = conn.execute("""SELECT a.* FROM auth_sessions s JOIN accounts a USING(account_id)
                WHERE s.token_hash=? AND s.revoked_at IS NULL AND s.expires_at>? AND a.is_active=1""",
                (token_hash, now)).fetchone()
            return dict(row) if row else None

    def revoke(self, token_hash: str, now: float) -> None:
        with db.get_connection(self.path) as conn:
            conn.execute("UPDATE auth_sessions SET revoked_at=? WHERE token_hash=?", (now, token_hash))
