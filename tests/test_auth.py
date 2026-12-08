"""真实 HTTP 认证与越权回归；模型使用离线替身，资金和会话仍走真实后端。"""
import base64
import concurrent.futures
import http.cookiejar
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from auth_helpers import TEST_PASSWORD, login_browser, make_auth_service
from backend import actions, db
from backend.auth import AuthService, hash_password, verify_password
from web.server import ChatService, create_server


class TestPasswordStorage(unittest.TestCase):
    def test_salted_password_hash_verifies_and_rejects_wrong_or_corrupt_values(self):
        first, second = hash_password(TEST_PASSWORD), hash_password(TEST_PASSWORD)
        self.assertNotEqual(first, second)
        self.assertNotIn(TEST_PASSWORD, first)
        self.assertTrue(verify_password(TEST_PASSWORD, first))
        self.assertFalse(verify_password('incorrect', first))
        self.assertFalse(verify_password(TEST_PASSWORD, 'broken'))


class TestAuthenticationHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'business.db'
        self.model_calls = []
        def create(**kwargs):
            self.model_calls.append(kwargs)
            return NS(choices=[NS(message=NS(content='您好，已收到您的咨询。', tool_calls=[]))])
        self.service = ChatService(NS(chat=NS(completions=NS(create=create))), 'offline', db_path=self.path)
        self.auth = make_auth_service(self.path)
        self.server = create_server(self.service, port=0, auth_service=self.auth)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.anonymous = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.service.close()
        self.tmp.cleanup()

    def api(self, path, body=None, browser=None, *, csrf=True, headers=None):
        browser = browser or self.anonymous
        request_headers = {'Content-Type': 'application/json', **(headers or {})}
        if csrf and hasattr(browser, 'csrf_token'):
            request_headers['X-CSRF-Token'] = browser.csrf_token
        req = Request(self.base+path, data=json.dumps(body).encode() if body is not None else None,
                      headers=request_headers)
        try:
            response = browser.open(req, timeout=10)
        except HTTPError as exc:
            response = exc
        with response:
            content = response.read()
            value = json.loads(content) if 'application/json' in response.headers.get('Content-Type', '') else content
            return response.status, value, response.headers

    def test_anonymous_requests_never_inherit_demo_identity_including_sse(self):
        for path, body in [('/api/session', None), ('/api/history', None), ('/api/events', None),
                           ('/api/runs/status?request_id=x', None), ('/api/merchant/state', None),
                           ('/api/chat', {'message': '你好'}), ('/api/chat/stream', {'message': '你好'})]:
            with self.subTest(path=path):
                status, _, headers = self.api(path, body)
                self.assertEqual(status, 401)
                self.assertIn('application/json', headers['Content-Type'])
        self.assertEqual(self.model_calls, [])

    def test_login_sets_protected_cookie_and_me_has_only_public_identity(self):
        status, result, headers = self.api('/api/auth/login', {'username': 'U001', 'password': TEST_PASSWORD})
        self.assertEqual(status, 200)
        self.assertEqual(result['redirect_to'], '/chat')
        cookie = headers['Set-Cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        self.assertNotIn('U001', cookie)
        status, identity, _ = self.api('/api/auth/me')
        self.assertEqual(status, 200)
        self.assertEqual(identity['user']['user_id'], 'U001')
        for private in ('password_hash', 'return_rate', 'is_high_risk', 'account_id'):
            self.assertNotIn(private, json.dumps(identity))
        with db.get_connection(self.auth.store.path) as conn:
            stored = conn.execute('SELECT token_hash FROM auth_sessions').fetchone()[0]
        self.assertNotIn(stored, cookie)

    def test_wrong_password_and_unknown_account_share_error_and_throttle(self):
        first = self.api('/api/auth/login', {'username': 'U001', 'password': 'wrong'})
        second = self.api('/api/auth/login', {'username': 'missing', 'password': 'wrong'})
        self.assertEqual(first[:2], second[:2])
        self.assertEqual(first[0], 401)
        self.assertIsNone(first[2].get('Set-Cookie'))
        for _ in range(4):
            self.api('/api/auth/login', {'username': 'U001', 'password': 'wrong'})
        status, _, headers = self.api('/api/auth/login', {'username': 'U001', 'password': 'wrong'})
        self.assertEqual(status, 429)
        self.assertEqual(headers['Retry-After'], '60')

    def test_roles_enforced_on_every_merchant_endpoint_and_buyer_chat(self):
        buyer = login_browser(self.base)
        for path in ('state', 'config', 'approvals/resolve', 'handoff/takeover', 'handoff/reply',
                     'handoff/release', 'reset', 'evolution/publish', 'profile-cron/run', 'feedback'):
            status, _, _ = self.api('/api/merchant/'+path, None if path=='state' else {}, buyer)
            self.assertEqual(status, 403, path)
        self.assertEqual(self.api('/merchant', browser=buyer)[0], 403)
        merchant = login_browser(self.base, 'merchant')
        self.assertEqual(self.api('/api/merchant/state?user_id=U002', browser=merchant)[0], 200)
        self.assertEqual(self.api('/api/chat', {'message': '代替买家说话'}, merchant)[0], 403)
        self.assertEqual(self.model_calls, [])

    def test_csrf_and_origin_are_checked_before_business_execution(self):
        buyer = login_browser(self.base)
        self.assertEqual(self.api('/api/chat', {'message': '你好'}, buyer, csrf=False)[0], 403)
        self.assertEqual(self.api('/api/chat', {'message': '你好'}, buyer,
                                 headers={'Origin': 'https://other.example'})[0], 403)
        self.assertEqual(self.api('/api/auth/login', {'username': 'U001', 'password': TEST_PASSWORD},
                                 headers={'Origin': 'https://other.example'})[0], 403)
        self.assertEqual(self.api('/api/session', {'user_id': 'U002'}, buyer)[0], 404)
        self.assertEqual(self.api('/api/session', browser=buyer)[1]['user']['id'], 'U001')
        self.assertEqual(self.model_calls, [])

    def test_concurrent_buyers_keep_their_own_history_and_cannot_confirm_others_draft(self):
        first, second = login_browser(self.base), login_browser(self.base, 'U002')
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda item: self.api('/api/chat', item[1], item[0]), [
                (first, {'message': '第一位买家的咨询', 'user_id': 'U002'}),
                (second, {'message': '第二位买家的咨询', 'user_id': 'U001'})]))
        self.assertTrue(all(r[0] == 200 for r in results))
        a = self.api('/api/session', browser=first)[1]
        b = self.api('/api/session', browser=second)[1]
        self.assertNotIn('第二位买家的咨询', json.dumps(a, ensure_ascii=False))
        self.assertNotIn('第一位买家的咨询', json.dumps(b, ensure_ascii=False))
        draft = actions.prepare_order_draft('P002', 'U001', db_path=self.path)['order_card']['draft_id']
        result = self.api('/api/orders/confirm', {'draft_id': draft, 'approve': True, 'user_id': 'U001'}, second)
        self.assertEqual(result[0], 400)
        self.assertNotIn(TEST_PASSWORD, repr(self.model_calls))
        self.assertNotIn('csrf_token', repr(self.model_calls))

    def test_feedback_cannot_be_redirected_to_another_buyer(self):
        buyer = login_browser(self.base)
        self.api('/api/chat', {'message': '你好'}, buyer)
        message = self.api('/api/session', browser=buyer)[1]['messages'][-1]
        status, _, _ = self.api('/api/feedback', {'message_id': message['id'], 'rating': 'down',
            'user_id': 'U002', 'reason': '测试反馈'}, buyer)
        self.assertEqual(status, 200)
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute('SELECT user_id FROM feedback_cases').fetchone()[0], 'U001')

    def test_expiry_logout_rotation_and_restart_keep_correct_identity_and_history(self):
        buyer = login_browser(self.base)
        self.api('/api/chat', {'message': '保留我的历史'}, buyer)
        status, _, headers = self.api('/api/auth/login', {'username': 'U001', 'password': TEST_PASSWORD})
        old_token = headers['Set-Cookie'].split(';', 1)[0].split('=', 1)[1]
        restarted = AuthService(self.auth.store.path)
        self.assertEqual(restarted.current_user(old_token).user_id, 'U001')
        # 重新登录轮换凭证，旧 Cookie 不能继续认证。
        login_browser(self.base, 'U002', self.anonymous)
        self.assertIsNone(restarted.current_user(old_token))
        with patch.object(self.auth, 'clock', return_value=time.time()+9*3600):
            self.assertEqual(self.api('/api/auth/me', browser=buyer)[0], 401)
        self.assertEqual(self.api('/api/auth/logout', {}, buyer)[0], 200)
        self.assertEqual(self.api('/api/auth/me', browser=buyer)[0], 401)
        buyer = login_browser(self.base, 'U001', buyer)
        self.assertIn('保留我的历史', json.dumps(self.api('/api/session', browser=buyer)[1], ensure_ascii=False))

    def test_business_reset_preserves_accounts_and_active_logins(self):
        merchant = login_browser(self.base, 'merchant')
        buyer = login_browser(self.base)
        self.assertEqual(self.api('/api/merchant/reset', {}, merchant)[0], 200)
        self.assertEqual(self.api('/api/auth/me', browser=merchant)[1]['user']['role'], 'merchant')
        self.assertEqual(self.api('/api/session', browser=buyer)[1]['user']['id'], 'U001')

    def test_csrf_with_phone_shaped_digits_is_not_changed_by_text_disclosure(self):
        value = 'abc13812345678def'+'a'*47
        with patch('web.auth.csrf_token', return_value=value), patch('web.server.csrf_token', return_value=value):
            buyer = login_browser(self.base)
            self.assertEqual(buyer.csrf_token, value)
            self.assertEqual(self.api('/api/chat', {'message':'校验协议字段'}, buyer)[0], 200)

    def test_evidence_download_requires_owner_or_merchant(self):
        from agent import vision
        png = b'\x89PNG\r\n\x1a\n'+b'\x00\x00\x00\rIHDR'+b'\x00'*16
        record = vision.save_and_analyze_evidence(user_id='U001',
            data_url='data:image/png;base64,'+base64.b64encode(png).decode(), db_path=self.path,
            vision_client=NS(chat=NS(completions=NS(create=lambda **kwargs: NS(choices=[NS(message=NS(content='{}'))])))), vision_model='offline')
        buyer, other, merchant = login_browser(self.base), login_browser(self.base, 'U002'), login_browser(self.base, 'merchant')
        self.assertEqual(self.api(record['image_url'], browser=buyer)[1], png)
        self.assertEqual(self.api(record['image_url'], browser=other)[0], 404)
        self.assertEqual(self.api(record['image_url'], browser=merchant)[1], png)
        self.assertEqual(self.api(record['image_url'])[0], 401)


if __name__ == '__main__':
    unittest.main()
