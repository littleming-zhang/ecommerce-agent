"""认证服务：凭据验证、会话签发与撤销。不依赖 HTTP 或 Agent。"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from backend import db
from backend.auth_store import AuthStore

SESSION_SECONDS = 8 * 3600
# OWASP scrypt 的 16 MiB / p=5 档位；算法和参数写入编码，便于以后升级。
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 5


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt),
        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=64 * 1024 * 1024).hex()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt}${digest}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = encoded.split('$')
        if algorithm != 'scrypt':
            return False
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt),
            n=int(n), r=int(r), p=int(p), maxmem=64 * 1024 * 1024).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class CurrentUser:
    account_id: str
    username: str
    display_name: str
    role: str
    user_id: str | None

    def public_dict(self) -> dict:
        return {"username": self.username, "display_name": self.display_name,
                "role": self.role, "user_id": self.user_id}


class LoginError(ValueError):
    pass


class LoginRateLimited(LoginError):
    pass


class AuthService:
    def __init__(self, path: Path, *, session_seconds: float = SESSION_SECONDS, clock=time.time) -> None:
        self.store = AuthStore(path)
        self.session_seconds = session_seconds
        self.clock = clock
        self._attempts: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._dummy_hash = hash_password(secrets.token_urlsafe(24))

    @staticmethod
    def _identity(account: dict) -> CurrentUser:
        return CurrentUser(account['account_id'], account['username'], account['display_name'],
                           account['role'], account['buyer_user_id'])

    def create_account(self, username: str, password: str, display_name: str,
                       role: str, user_id: str | None = None) -> None:
        if not username.strip() or not 10 <= len(password) <= 128:
            raise ValueError('账号不能为空，密码长度须为 10–128 个字符')
        self.store.add_account(dict(account_id=uuid.uuid4().hex, username=username.strip(),
            password_hash=hash_password(password), display_name=display_name,
            role=role, buyer_user_id=user_id))

    def login(self, username: str, password: str, *, remote_addr: str = '') -> tuple[CurrentUser, str]:
        if not isinstance(username, str) or not isinstance(password, str) or len(username) > 100 or len(password) > 128:
            raise LoginError('账号或密码不正确')
        now = self.clock()
        # 单进程首版的有界入口限速；在昂贵的密码计算之前登记，避免并发绕过。
        keys = (f'ip:{remote_addr}', f'account:{username.strip().casefold()}')
        with self._lock:
            self._attempts = {k: [t for t in v if t > now - 60] for k, v in self._attempts.items() if v and v[-1] > now - 60}
            if any(len(self._attempts.get(k, [])) >= limit for k, limit in zip(keys, (20, 5))):
                raise LoginRateLimited('尝试过于频繁，请一分钟后再试')
            if len(self._attempts) > 4096:
                raise LoginRateLimited('登录服务繁忙，请稍后重试')
            for key in keys:
                self._attempts.setdefault(key, []).append(now)
        account = self.store.account(username.strip())
        valid = verify_password(password, account['password_hash'] if account else self._dummy_hash)
        if not valid or not account or not account['is_active']:
            raise LoginError('账号或密码不正确')
        token = secrets.token_urlsafe(32)
        self.store.create_session(token_digest(token), account['account_id'], now, now + self.session_seconds)
        return self._identity(account), token

    def current_user(self, token: str) -> CurrentUser | None:
        if not token or len(token) > 128:
            return None
        account = self.store.session_account(token_digest(token), self.clock())
        return self._identity(account) if account else None

    def logout(self, token: str) -> None:
        if token:
            self.store.revoke(token_digest(token), self.clock())

    def bootstrap(self, business_path: Path) -> Path | None:
        """仅补缺失的演示账号；随机初始密码只写入被 Git 忽略的本地文件。"""
        with db.get_connection(business_path) as conn:
            buyers = [dict(r) for r in conn.execute('SELECT user_id,name FROM users ORDER BY user_id')]
        seeds = [(b['user_id'], b['name'], 'buyer', b['user_id']) for b in buyers]
        seeds.append(('merchant', '极客数码商家', 'merchant', None))
        missing = [row for row in seeds if not self.store.account(row[0])]
        if not missing:
            return None
        output = self.store.path.with_suffix('.accounts.txt')
        # 先创建凭据文件，写失败时不生成用户无法找回初始密码的账号。
        with output.open('a', encoding='utf-8') as handle:
            for username, name, role, uid in missing:
                password = secrets.token_urlsafe(16)
                handle.write(f'{username}\t{password}\t{role}\n')
                handle.flush()
                self.create_account(username, password, name, role, uid)
        return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='初始化本地客服演示登录账号')
    parser.add_argument('--db', type=Path, default=db.DEFAULT_DB_PATH)
    args = parser.parse_args()
    db.init_db(args.db)
    path = AuthService(args.db.with_suffix('.auth.db')).bootstrap(args.db)
    print(f'初始账号已写入：{path}' if path else '账号已存在，保留原密码。')
