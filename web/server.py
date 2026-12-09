"""客服 HTTP 网关：鉴权、接口编排与 SSE 转发。"""
from __future__ import annotations
import argparse
import json
import logging
import os
import signal
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from agent import handoff, memory, vision
from agent.disclosure import public_payload
from agent.checkpoint import CheckpointError, RunBusyError, RequestConflictError
from agent.llm import create_llm_client
from agent.loop import TurnCancelledError
from backend import db, merchant_data
from backend.auth import AuthService, LoginError, LoginRateLimited
from application.chat import ChatService, ServiceDrainingError, _canonical_session_id, DEFAULT_HISTORY_PAGE_SIZE, MAX_MESSAGE_LENGTH
from web.auth import AuthBoundary, AccessDenied, read_token, csrf_token, session_cookie
from web.queued_chat import QueuedChat
from web.http_limits import LimitedHTTPServer
from execution.config import QueueConfig
from execution.service import QueueService, QueueUnavailable
from execution.store import QueueFullError

STATIC_DIR = Path(__file__).resolve().parent / 'static'
MAX_BODY_BYTES = 16 * 1024
MAX_UPLOAD_BODY_BYTES = 6 * 1024 * 1024
MAX_MERCHANT_UPLOAD_BODY_BYTES = 12 * 1024 * 1024


def create_server(service: ChatService, host: str = "127.0.0.1", port: int = 8000,
                  *, auth_service: AuthService | None = None, queue_service: QueueService | None = None,
                  max_http_requests: int = 128) -> ThreadingHTTPServer:
    auth_service = auth_service or AuthService(service.db_path.with_suffix('.auth.db'))
    credentials = auth_service.bootstrap(service.db_path)
    if credentials:
        logging.info('首次登录账号已写入本地文件：%s', credentials)
    queued = QueuedChat(queue_service) if queue_service else None
    if queue_service:
        if service._recovery_thread is not None:
            raise ValueError('RQ 模式的恢复必须交给任务调度，不能同时启动进程内恢复线程')
        service.user_lock_factory = queue_service.user_locks
        service.reload_context = True
        service._user_locks.clear()
        service._contexts.clear()
        queue_service.start()
    access = AuthBoundary(auth_service)
    secure_cookie = os.getenv('AUTH_COOKIE_SECURE', '').lower() in ('1', 'true', 'yes')
    class Handler(BaseHTTPRequestHandler):
        def _submit_task(self, user_id, payload):
            with service.track_request():
                return queued.submit(user_id, payload)

        def _merchant_target(self, value: str = '') -> str:
            target = value or 'U001'
            if not isinstance(target, str) or db.get_user(target, service.db_path) is None:
                raise ValueError('请选择有效的买家')
            return target

        def _redirect(self, target: str) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header('Location', target)
            self.send_header('Content-Length', '0')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'",
            )
            if getattr(self, '_response_cookie', None):
                self.send_header('Set-Cookie', self._response_cookie)
            if status == 429 or getattr(self, '_retry_after', None):
                self.send_header('Retry-After', str(getattr(self, '_retry_after', 60)))
            self.end_headers()
            self.wfile.write(body)

        def _discard_body(self) -> None:
            # Windows 上拒绝 POST 前读完已发送的小请求体，避免关连接时触发 RST。
            if self.command != 'POST' or getattr(self, '_body_consumed', False):
                return
            try:
                remaining = int(self.headers.get('Content-Length', '0'))
                if not 0 < remaining <= MAX_UPLOAD_BODY_BYTES:
                    return
                self.connection.settimeout(2)
                while remaining:
                    block = self.rfile.read(min(remaining, 65536))
                    if not block:
                        break
                    remaining -= len(block)
                self._body_consumed = True
            except (ValueError, OSError):
                pass

        def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            if status >= 400:
                self._discard_body()
            if not urlsplit(self.path).path.startswith("/api/merchant/"):
                payload = public_payload(payload)
            self._send(
                status,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
            )

        def _read_json(self, max_bytes: int = MAX_BODY_BYTES) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("请求长度无效") from exc
            if length <= 0 or length > max_bytes:
                raise ValueError("请求内容为空或过长")
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                raise ValueError("请使用 JSON 格式提交")
            try:
                raw_body = self.rfile.read(length)
                self._body_consumed = True
                payload = json.loads(raw_body)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("JSON 格式无效") from exc
            if not isinstance(payload, dict):
                raise ValueError("请求内容必须是 JSON 对象")
            return payload

        def do_GET(self) -> None:
            try:
                self._get()
            except AccessDenied as exc:
                self._json(HTTPStatus(exc.status), {'error': str(exc)})
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {'error': str(exc)})
            except Exception:
                logging.exception('HTTP 查询入口暂不可用')
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {'error': '服务暂时不可用，请稍后重试'})

        def _get(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path

            if path == '/api/auth/me':
                actor = access.current_user(self.headers)
                self._json(HTTPStatus.OK, {'user': actor.public_dict(), 'csrf_token': csrf_token(read_token(self.headers))})
                return
            if path == '/api/health':
                healthy, data = service.health_status()
                healthy = healthy and (queue_service is None or queue_service.ready())
                self._json(HTTPStatus.OK if healthy else HTTPStatus.SERVICE_UNAVAILABLE,
                           {'ok': healthy, 'draining': data['draining']})
                return
            if path.startswith('/api/'):
                actor = access.current_user(self.headers) if path.startswith('/api/uploads/') else access.current_user(
                    self.headers, 'merchant' if path.startswith('/api/merchant/') else 'buyer')
                user_id = actor.user_id if actor.role == 'buyer' else self._merchant_target(
                    parse_qs(parsed.query).get('user_id', [''])[0])


            if path == "/api/session":
                self._json(HTTPStatus.OK, service.public_state(user_id))
                return

            if path == "/api/merchant/catalog-template":
                template = (",".join(merchant_data.PRODUCT_COLUMNS) + "\n"
                    "SKU-001,示例充电器,充电配件,199.00,20,1,0,365,USB-C 65W\n")
                self._send(HTTPStatus.OK, ("\ufeff" + template).encode("utf-8"), "text/csv; charset=utf-8")
                return

            if path.startswith('/api/tasks/') and queued:
                task_id = path.split('/')[3]
                task = queue_service.store.get(task_id, user_id)
                self._json(HTTPStatus.OK if task else HTTPStatus.NOT_FOUND,
                           queued.status(task) if task else {'error': '未找到当前账号下的任务'})
                return

            if path == "/api/runs/status":
                try:
                    request_id = parse_qs(parsed.query).get("request_id", [""])[0]
                    task = queue_service.store.by_request(user_id, request_id) if queue_service else None
                    if task:
                        self._json(HTTPStatus.OK, queued.status(task))
                        return
                    run_id = service._request_run_id(user_id, request_id)
                    run = service.checkpoints.load(run_id, user_id, _canonical_session_id(user_id))
                    self._json(HTTPStatus.OK, {"stage": run["stage"], "delivered": bool(run["delivered"]),
                        "reply": run["payload"].get("final_reply", "")})
                except (ValueError, CheckpointError):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "未找到当前账号下的请求"})
                return

            if path == "/api/history":
                qs = parse_qs(parsed.query)
                before_id: int | None = None
                limit = DEFAULT_HISTORY_PAGE_SIZE
                try:
                    if "before_id" in qs and qs["before_id"][0].strip():
                        before_id = int(qs["before_id"][0])
                    if "limit" in qs and qs["limit"][0].strip():
                        limit = int(qs["limit"][0])
                except ValueError:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "分页参数无效"})
                    return
                page = service.get_history_page(user_id, before_id=before_id, limit=limit)
                self._json(HTTPStatus.OK, page)
                return

            if path == "/api/events":
                qs = parse_qs(parsed.query)
                after_id: int | None = None
                try:
                    if "after_id" in qs and qs["after_id"][0].strip():
                        after_id = int(qs["after_id"][0])
                except ValueError:
                    after_id = None
                pushed = service.sync_events(user_id)
                page = memory.get_chat_history(
                    user_id, limit=DEFAULT_HISTORY_PAGE_SIZE, db_path=service.db_path
                )
                new_msgs = (
                    memory.get_chat_messages_after(
                        user_id, after_id=after_id, db_path=service.db_path
                    )
                    if after_id is not None
                    else []
                )
                self._json(
                    HTTPStatus.OK,
                    {
                        "events": pushed,
                        "new_messages": new_msgs,
                        "messages": page["messages"],
                        "handoff": handoff.get_handoff_state(user_id, db_path=service.db_path),
                    },
                    )
                return

            if path == "/api/merchant/state":
                self._json(HTTPStatus.OK, service.merchant_state(user_id=user_id))
                return

            if path.startswith("/api/uploads/"):
                fname = path[len("/api/uploads/") :]
                if not vision.SAFE_UPLOAD_FILENAME_RE.match(fname):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "图片凭证不存在"})
                    return
                if actor.role == 'buyer' and vision.evidence_owner(fname, service.db_path) != actor.user_id:
                    self._json(HTTPStatus.NOT_FOUND, {'error': '图片凭证不存在'})
                    return
                fpath = service.db_path.parent / "uploads" / fname
                if not fpath.is_file():
                    self._json(HTTPStatus.NOT_FOUND, {"error": "图片凭证不存在"})
                    return
                ext = fname.rsplit(".", 1)[-1].lower()
                mime_map = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
                self._send(HTTPStatus.OK, fpath.read_bytes(), mime_map.get(ext, "application/octet-stream"))
                return

            if path == '/':
                actor = auth_service.current_user(read_token(self.headers))
                self._redirect('/login' if actor is None else ('/chat' if actor.role == 'buyer' else '/merchant'))
                return
            page_roles = {'/chat': 'buyer', '/merchant': 'merchant'}
            if path in page_roles:
                try:
                    access.current_user(self.headers, page_roles[path])
                except AccessDenied as exc:
                    if exc.status == 401:
                        self._redirect('/login')
                    else:
                        self._json(HTTPStatus.FORBIDDEN, {'error': str(exc)})
                    return
            assets = {
                '/login': ('login.html', 'text/html; charset=utf-8'),
                '/chat': ('index.html', 'text/html; charset=utf-8'),
                '/merchant': ('merchant.html', 'text/html; charset=utf-8'),
                '/styles.css': ('styles.css', 'text/css; charset=utf-8'),
                '/auth.css': ('auth.css', 'text/css; charset=utf-8'),
                '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                '/merchant.js': ('merchant.js', 'text/javascript; charset=utf-8'),
                '/api.js': ('api.js', 'text/javascript; charset=utf-8'),
                '/login.js': ('login.js', 'text/javascript; charset=utf-8'),
            }
            if path not in assets:
                self._json(HTTPStatus.NOT_FOUND, {"error": "页面不存在"})
                return
            filename, content_type = assets[path]
            self._send(HTTPStatus.OK, (STATIC_DIR / filename).read_bytes(), content_type)

        def _handle_chat_stream(self, user_id: str) -> None:
            healthy, _ = service.health_status()
            if not healthy:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "服务正在短暂维护重启，请几秒后重试。"},
                    )
                return

            try:
                payload = self._read_json()
                message = payload.get("message")
                supersede = bool(payload.get("supersede", False))
                if not isinstance(message, str) or not message.strip():
                    raise ValueError("请输入消息")
                if len(message.strip()) > MAX_MESSAGE_LENGTH:
                    raise ValueError(f"消息不能超过 {MAX_MESSAGE_LENGTH} 个字符")
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            task = self._submit_task(user_id, payload) if queued else None
            self.connection.settimeout(5)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            def _send_sse(event_name: str, data: dict[str, Any]) -> None:
                data = public_payload(data)
                frame = f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                try:
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    # 浏览器离开不取消已接受的业务执行，最终结果仍保存并可在重连后读取。
                    return False
                return True

            if task:
                for name, data in queue_service.watch(task['task_id'], user_id):
                    if not _send_sse(name, data):
                        break
                return

            try:
                done_payload = service.chat_stream(
                    user_id, message, _send_sse, supersede=supersede, request_id=payload.get("request_id")
                )
                _send_sse("done", done_payload)
            except TurnCancelledError:
                try:
                    _send_sse("cancelled", {"reason": "superseded"})
                except Exception:
                    pass
            except ServiceDrainingError as exc:
                try:
                    _send_sse("error", {"error": str(exc), "draining": True})
                except Exception:
                    pass
            except Exception:
                logging.exception("流式聊天处理失败")
                try:
                    _send_sse("error", {"error": "模型服务暂时不可用，请稍后重试。"})
                except Exception:
                    pass

        def do_POST(self) -> None:
            try:
                self._post()
            except AccessDenied as exc:
                self._json(HTTPStatus(exc.status), {'error': str(exc)})
            except LoginRateLimited as exc:
                self._json(HTTPStatus.TOO_MANY_REQUESTS, {'error': str(exc)})
            except LoginError as exc:
                self._json(HTTPStatus.UNAUTHORIZED, {'error': str(exc)})
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {'error': str(exc)})
            except (RunBusyError, RequestConflictError) as exc:
                self._json(HTTPStatus.CONFLICT, {'error': str(exc)})
            except QueueFullError as exc:
                self._retry_after = 2
                self._json(HTTPStatus.TOO_MANY_REQUESTS if exc.per_user else HTTPStatus.SERVICE_UNAVAILABLE,
                           {'error': str(exc)})
            except QueueUnavailable as exc:
                self._retry_after = 2
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {'error': str(exc)})
            except Exception:
                logging.exception('HTTP 写入入口暂不可用')
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {'error': '服务暂时不可用，请稍后重试'})

        def _post(self) -> None:
            path = urlsplit(self.path).path
            if path == '/api/auth/login':
                access.check_origin(self.headers)
                payload = self._read_json()
                actor, token = auth_service.login(payload.get('username'), payload.get('password'),
                    remote_addr=self.client_address[0])
                auth_service.logout(read_token(self.headers))
                self._response_cookie = session_cookie(token, secure=secure_cookie)
                self._json(HTTPStatus.OK, {'user': actor.public_dict(), 'csrf_token': csrf_token(token),
                    'redirect_to': '/chat' if actor.role == 'buyer' else '/merchant'})
                return
            if path == '/api/auth/logout':
                access.current_user(self.headers)
                access.check_write(self.headers)
                auth_service.logout(read_token(self.headers))
                self._response_cookie = session_cookie('', secure=secure_cookie, clear=True)
                self._json(HTTPStatus.OK, {'ok': True})
                return
            actor = access.current_user(self.headers, 'merchant' if path.startswith('/api/merchant/') else 'buyer')
            access.check_write(self.headers)
            user_id = actor.user_id
            if path == '/api/chat/stream':
                self._handle_chat_stream(user_id)
                return

            allowed_post = (
                "/api/chat",
                "/api/chat/tasks",
                "/api/upload/evidence",
                "/api/orders/confirm",
                "/api/feedback",
                "/api/merchant/feedback",
                "/api/merchant/config",
                "/api/merchant/import/catalog",
                "/api/merchant/import/pdf",
                "/api/merchant/approvals/resolve",
                "/api/merchant/profile-cron/run",
                "/api/merchant/evolution/draft",
                "/api/merchant/evolution/create",
                "/api/merchant/evolution/publish",
                "/api/merchant/evolution/status",
                "/api/merchant/evolution/export-eval",
                "/api/merchant/handoff/takeover",
                "/api/merchant/handoff/reply",
                "/api/merchant/handoff/release",
                "/api/merchant/reset",
            )
            if path not in allowed_post:
                self._json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return

            try:
                if actor.role == 'merchant':
                    user_id = self._merchant_target()
                if path == "/api/merchant/reset":
                    result = queue_service.reset_business(service.reset_demo) if queue_service else service.reset_demo()
                elif path == "/api/merchant/profile-cron/run":
                    result = service.run_profile_cron_now(user_id=user_id)
                else:
                    payload = self._read_json(
                        max_bytes=(MAX_UPLOAD_BODY_BYTES if path == "/api/upload/evidence"
                                   else MAX_MERCHANT_UPLOAD_BODY_BYTES if path.startswith("/api/merchant/import/")
                                   else MAX_BODY_BYTES)
                    )
                    if actor.role == 'merchant':
                        user_id = self._merchant_target(payload.get('user_id', ''))
                    if path == '/api/merchant/feedback':
                        result = service.submit_feedback(user_id, payload)
                    elif path == '/api/chat/tasks':
                        if queued is None:
                            raise QueueUnavailable('请启用 RQ 任务执行模式')
                        task = self._submit_task(user_id, payload)
                        self._json(HTTPStatus.ACCEPTED, queued.status(task))
                        return
                    elif path == "/api/chat":
                        message = payload.get("message")
                        if not isinstance(message, str):
                            raise ValueError("请输入消息")
                        if queued:
                            task = self._submit_task(user_id, payload)
                            result = queue_service.wait(task['task_id'], user_id)
                        else:
                            result = service.chat(user_id, message, request_id=payload.get("request_id"))
                    elif path == "/api/upload/evidence":
                        result = service.upload_evidence(user_id, payload)
                    elif path == "/api/orders/confirm":
                        draft_id = payload.get("draft_id")
                        approve_flag = payload.get("approve", True)
                        addr = str(payload.get("shipping_address", ""))
                        if not isinstance(draft_id, str) or not isinstance(approve_flag, bool):
                            raise ValueError("缺少有效的 draft_id 或 approve 参数")
                        result = service.confirm_order(user_id, draft_id, approve_flag, addr)
                    elif path == "/api/feedback":
                        result = service.submit_feedback(user_id, payload)
                    elif path == "/api/merchant/config":
                        result = service.update_merchant_config(payload)
                    elif path == "/api/merchant/import/catalog":
                        result = service.import_catalog_csv(payload)
                    elif path == "/api/merchant/import/pdf":
                        result = service.import_policy_pdf(payload)
                    elif path == "/api/merchant/evolution/draft":
                        result = service.draft_evolution_lesson(user_id, payload)
                    elif path == "/api/merchant/evolution/create":
                        result = service.create_evolution_lesson(user_id, payload)
                    elif path == "/api/merchant/evolution/publish":
                        result = service.publish_evolution_lesson(user_id, payload)
                    elif path == "/api/merchant/evolution/status":
                        result = service.set_evolution_lesson_status(user_id, payload)
                    elif path == "/api/merchant/evolution/export-eval":
                        result = service.export_evolution_eval(user_id, payload)
                    elif path == "/api/merchant/handoff/takeover":
                        result = service.takeover_handoff(user_id, payload)
                    elif path == "/api/merchant/handoff/reply":
                        result = service.reply_as_human_agent(user_id, payload)
                    elif path == "/api/merchant/handoff/release":
                        result = service.release_handoff(user_id, payload)
                    else:
                        approval_id = payload.get("approval_id")
                        approve_flag = payload.get("approve")
                        note = str(payload.get("decision_note", ""))
                        if not isinstance(approval_id, str) or not isinstance(approve_flag, bool):
                            raise ValueError("缺少有效的 approval_id 或 approve 参数")
                        result = service.resolve_merchant_approval(
                            approval_id, approve_flag, note, str(payload.get("internal_note", "")))
            except (QueueFullError, QueueUnavailable):
                raise
            except ServiceDrainingError as exc:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
                return
            except (RunBusyError, RequestConflictError) as exc:
                self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except CheckpointError as exc:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
                return
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except Exception:
                logging.exception("接口请求处理失败: %s", path)
                self._json(HTTPStatus.BAD_GATEWAY, {"error": "服务暂时不可用，请稍后重试。"})
                return
            if actor.role == 'merchant' and 'merchant' in result:
                result['merchant'] = service.merchant_state(user_id)
            self._json(HTTPStatus.OK, result)

        def log_message(self, format: str, *args: Any) -> None:
            logging.info("%s %s", self.address_string(), format % args)

    return LimitedHTTPServer((host, port), Handler, max_requests=max_http_requests)


def main() -> None:
    parser = argparse.ArgumentParser(description="启动极客数码双视角客服控制台")
    parser.add_argument("--port", type=int, default=8000, help="本地端口，默认 8000")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址；容器使用 0.0.0.0")
    args = parser.parse_args()
    client, model = create_llm_client()
    execution_mode = os.getenv('AGENT_EXECUTION_MODE', 'rq').lower()
    if execution_mode not in ('rq', 'inline'):
        parser.error('AGENT_EXECUTION_MODE 只支持 rq 或 inline')
    use_rq = execution_mode == 'rq'
    db.init_db()
    task_service = QueueService(db.DEFAULT_DB_PATH) if use_rq else None
    service = ChatService(
        client,
        model,
        start_profile_cron=True,
        enable_graceful_degradation=True,
        recover_on_start=not use_rq,
    )
    server = create_server(service, host=args.host, port=args.port, queue_service=task_service,
                           max_http_requests=int(os.getenv("HTTP_MAX_REQUESTS", "128")))

    shutdown_started = threading.Event()

    def _graceful_shutdown(_signum: int, _frame: Any) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        print("\n收到停机信号：进入优雅排空模式，等待在途请求落盘后安全关闭...")
        service.begin_drain()

        def _stopper() -> None:
            service.wait_for_drain(timeout=10.0)
            server.shutdown()

        threading.Thread(target=_stopper, daemon=True, name="graceful-shutdown").start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _graceful_shutdown)
            except Exception:
                pass

    print(f"极客数码双视角客服控制台已启动：http://127.0.0.1:{server.server_port}")
    print('聊天执行模式：Redis + RQ（请单独启动 Worker）' if use_rq else '聊天执行模式：进程内同步')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")
    finally:
        service.close()
        if task_service:
            task_service.close()
        server.server_close()


if __name__ == "__main__":
    main()
