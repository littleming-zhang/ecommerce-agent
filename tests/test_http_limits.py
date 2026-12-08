"""HTTP 入口过载时不创建额外线程，完成后归还容量。"""
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from urllib.request import urlopen
from urllib.error import HTTPError
from web.http_limits import LimitedHTTPServer


class TestHTTPAdmission(unittest.TestCase):
    def test_overload_returns_503_and_capacity_is_released(self):
        entered, release = threading.Event(), threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/hold':
                    entered.set()
                    release.wait(3)
                self.send_response(200)
                self.send_header('Content-Length','2')
                self.end_headers()
                self.wfile.write(b'ok')
            def log_message(self, *_):
                pass
        server = LimitedHTTPServer(('127.0.0.1',0), Handler, max_requests=1)
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        def hold():
            with urlopen(url+'/hold', timeout=5) as response:
                response.read()
        active = threading.Thread(target=hold)
        active.start()
        try:
            self.assertTrue(entered.wait(2))
            with self.assertRaises(HTTPError) as error:
                urlopen(url,timeout=3)
            self.assertEqual(error.exception.code,503)
            self.assertEqual(error.exception.headers['Retry-After'],'2')
            release.set()
            active.join(timeout=3)
            deadline = time.monotonic()+1
            while time.monotonic() < deadline:
                try:
                    with urlopen(url,timeout=3) as response:
                        self.assertEqual(response.status,200)
                    break
                except HTTPError as busy:
                    self.assertEqual(busy.code,503)
                    busy.close()
                    time.sleep(.01)
            else:
                self.fail('原请求完成后没有归还 HTTP 容量')
        finally:
            release.set()
            active.join(timeout=3)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
