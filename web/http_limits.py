"""在创建 HTTP 处理线程前限制连接数，避免排队请求生成无限线程。"""
import socket
import threading
import time
from http.server import ThreadingHTTPServer


class LimitedHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, address, handler, *, max_requests=128):
        if max_requests < 1:
            raise ValueError('HTTP 最大在途请求数必须为正数')
        self.slots = threading.BoundedSemaphore(max_requests)
        super().__init__(address, handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            body = '{"error":"服务繁忙，请稍后重试"}'.encode()
            try:
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n'
                                b'Connection: close\r\nRetry-After: 2\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body)
                request.shutdown(socket.SHUT_WR)
                self._drain_rejected(request)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            request.settimeout(10)
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    @staticmethod
    def _drain_rejected(request):
        """拒绝发生在 Handler 读取请求前，短暂消耗已发数据以避免 Windows RST。"""
        deadline = time.monotonic()+.05
        header = bytearray()
        received, target = 0, None
        while time.monotonic() < deadline:
            request.settimeout(max(.001, deadline-time.monotonic()))
            try:
                chunk = request.recv(65536 if target is not None else 16384)
            except OSError:
                return
            if not chunk:
                return
            received += len(chunk)
            if target is None:
                header.extend(chunk)
                end = header.find(b'\r\n\r\n')
                if end < 0:
                    if len(header) >= 16384:
                        return
                    continue
                length = 0
                for line in header[:end].split(b'\r\n'):
                    if line.lower().startswith(b'content-length:'):
                        try:
                            length = int(line.split(b':', 1)[1].strip())
                        except ValueError:
                            return
                target = end+4+max(0, min(length, 6*1024*1024))
            if received >= target:
                return

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()
