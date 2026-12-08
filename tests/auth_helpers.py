"""HTTP 回归测试通过真实登录取得 Cookie/CSRF，不提供认证绕过开关。"""
import http.cookiejar
import json
from urllib.request import HTTPCookieProcessor, Request, build_opener

from backend.auth import AuthService, hash_password

TEST_PASSWORD = 'Only-for-offline-tests-2026'
_PASSWORD_HASH = hash_password(TEST_PASSWORD)


def make_auth_service(business_path):
    auth = AuthService(business_path.with_suffix('.auth.db'))
    for username in ('U001', 'U002', 'U003', 'U004', 'merchant'):
        merchant = username == 'merchant'
        auth.store.add_account(dict(account_id=username, username=username, display_name=username,
            password_hash=_PASSWORD_HASH, role='merchant' if merchant else 'buyer',
            buyer_user_id=None if merchant else username))
    return auth


def login_browser(base_url, username='U001', browser=None):
    browser = browser or build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
    request = Request(base_url+'/api/auth/login',
        data=json.dumps({'username': username, 'password': TEST_PASSWORD}).encode(),
        headers={'Content-Type': 'application/json'})
    with browser.open(request, timeout=10) as response:
        browser.csrf_token = json.load(response)['csrf_token']
    return browser
