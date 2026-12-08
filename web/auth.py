"""HTTP 认证边界：Cookie、角色与 CSRF。业务服务只接收已确认的身份。"""

from __future__ import annotations

import hashlib
import hmac
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

from backend.auth import AuthService, CurrentUser

COOKIE_NAME = 'ecommerce_session'


class AccessDenied(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


def read_token(headers) -> str:
    try:
        cookies = SimpleCookie()
        cookies.load(headers.get('Cookie', ''))
        return cookies[COOKIE_NAME].value if COOKIE_NAME in cookies else ''
    except Exception:
        return ''


def csrf_token(token: str) -> str:
    return hmac.new(token.encode(), b'ecommerce-csrf-v1', hashlib.sha256).hexdigest()


def session_cookie(token: str, *, secure: bool = False, clear: bool = False) -> str:
    value = f'{COOKIE_NAME}={token}; HttpOnly; SameSite=Strict; Path=/'
    if secure:
        value += '; Secure'
    if clear:
        value += '; Max-Age=0'
    return value


class AuthBoundary:
    def __init__(self, service: AuthService) -> None:
        self.service = service

    def current_user(self, headers, role: str | None = None) -> CurrentUser:
        user = self.service.current_user(read_token(headers))
        if user is None:
            raise AccessDenied(401, '请先登录，或登录状态已过期')
        if role is not None and user.role != role:
            raise AccessDenied(403, '当前账号无权访问此功能')
        return user

    def require_buyer(self, headers) -> CurrentUser:
        return self.current_user(headers, 'buyer')

    def require_merchant(self, headers) -> CurrentUser:
        return self.current_user(headers, 'merchant')

    @staticmethod
    def check_origin(headers) -> None:
        origin = headers.get('Origin')
        if headers.get('Sec-Fetch-Site') == 'cross-site':
            raise AccessDenied(403, '请求来源不合法')
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme not in ('http', 'https') or parsed.netloc != headers.get('Host'):
                raise AccessDenied(403, '请求来源不合法')

    def check_write(self, headers) -> None:
        self.check_origin(headers)
        supplied = headers.get('X-CSRF-Token', '')
        expected = csrf_token(read_token(headers))
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise AccessDenied(403, '页面验证已失效，请刷新后重试')
