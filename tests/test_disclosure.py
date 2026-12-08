"""商家信息边界：真实沙盒业务、旧消息恢复、模型请求和 HTTP/SSE 出口。"""
from __future__ import annotations

import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
from urllib.request import Request, urlopen

from agent import approval, handoff, memory
from agent.checkpoint import CheckpointStore
from agent.disclosure import public_messages, public_tool_result, sanitize_text
from agent.loop import run_agent_turn, run_agent_turn_stream, TurnCancelledError
from agent.prompts import ConversationContext
from agent.runtime import snapshot_context
from agent.tools import ToolContext, execute_tool
from backend import actions, config, db, finance
from backend.kb_retriever import search_knowledge_base
from web.server import ChatService, create_server
from auth_helpers import make_auth_service, login_browser


class Client:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []
        self.chat = NS(completions=self)

    def create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        response = self.responses.pop(0)
        if kwargs.get('stream'):
            return response
        return NS(choices=[NS(message=NS(content=response, tool_calls=[]))])


def chunk(text):
    return NS(choices=[NS(delta=NS(content=text, tool_calls=[]))], usage=None)


class TestDisclosure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'test.db'
        self.env = patch.dict('os.environ', {'EMBEDDING_OFFLINE_ONLY': '1'})
        self.env.start()
        db.init_db(self.path)
        self.ctx = ToolContext('U001', 'test', self.path)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_product_projection_is_idempotent_and_does_not_mutate_source(self):
        raw = {'ok': True, 'data': {'products': [{'product_id': 'P002', 'name': '100W充电头',
            'price': 199, 'stock': 120, 'purchase_price': 37, 'unknown_private_field': 'private'}]}}
        original = copy.deepcopy(raw)
        visible = public_tool_result('search_products', raw)
        self.assertEqual(visible, public_tool_result('search_products', visible))
        self.assertEqual(raw, original)
        self.assertEqual(visible['data']['products'][0]['availability'], 'IN_STOCK')
        self.assertNotIn('stock', json.dumps(visible))
        self.assertNotIn('private', json.dumps(visible))
        self.assertEqual(visible['data']['products'][0]['price'], 199)

    def test_search_and_draft_keep_real_stock_only_in_backend(self):
        found = execute_tool('search_products', '{"keyword":"GaN 100W"}', self.ctx)
        self.assertNotIn('stock', json.dumps(found))
        draft = execute_tool('prepare_order_draft', '{"product_id":"P002","quantity":1}', self.ctx)
        self.assertNotIn('stock_remaining', draft['data']['order_card'])
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute("SELECT stock FROM products WHERE product_id='P002'").fetchone()[0], 120)
            conn.execute("UPDATE products SET stock=2 WHERE product_id='P002'")
        shortage = execute_tool('prepare_order_draft', '{"product_id":"P002","quantity":3}', self.ctx)
        self.assertEqual(shortage['data']['decision_code'], 'INSUFFICIENT_STOCK')
        self.assertNotIn('available_stock', shortage['data'])
        self.assertNotIn('2 件', shortage['data']['message'])

    def test_pending_risk_code_is_private_but_audit_keeps_reason(self):
        config.update_policy_config(self.path, auto_refund_limit=100)
        result = execute_tool('execute_refund', '{"order_id":"ORD-1011","refund_type":"return_refund"}',
                              ToolContext('U003', 'risk', self.path))
        self.assertEqual(result['data']['status'], 'PENDING_APPROVAL')
        self.assertNotIn('rule_code', result['data'])
        self.assertNotIn('HIGH_RISK', json.dumps(result))
        item = approval.list_approvals(db_path=self.path)[0]
        self.assertEqual(item['rule_code'], 'HIGH_RISK_USER_MANUAL_REVIEW')
        self.assertIn('退货率', item['audit_reason'])

    def test_original_financial_receipt_replays_with_current_projection(self):
        config.update_policy_config(self.path, auto_refund_limit=500)
        arguments = {'order_id': 'ORD-1001', 'refund_type': 'return_refund'}
        original = finance.submit('U001', 'execute_refund', arguments, request_key='same', db_path=self.path)
        original['internal_note'] = 'PRIVATE_PAYMENT_NOTE'
        with db.get_connection(self.path) as conn:
            conn.execute('UPDATE financial_requests SET result_json=? WHERE request_key=?', (json.dumps(original), 'same'))
        ctx = ToolContext('U001', 'test', self.path, request_key='same')
        first = execute_tool('execute_refund', json.dumps(arguments), ctx)
        second = execute_tool('execute_refund', json.dumps(arguments), ctx)
        self.assertTrue(first['data']['executed'])
        self.assertEqual(first['data']['ticket_id'], second['data']['ticket_id'])
        self.assertNotIn('PRIVATE_PAYMENT_NOTE', json.dumps(second))
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM financial_ledger').fetchone()[0], 1)

    def test_approval_public_and_internal_notes_commit_with_receipt(self):
        result = execute_tool('execute_refund', '{"order_id":"ORD-1001","refund_type":"return_refund"}', self.ctx)
        aid = result['data']['approval_id']
        secret = 'PRIVATE_APPROVAL_NOTE，内部补贴成本上限37元'
        resolved = approval.resolve_approval(aid, True, '已核验通过', self.path, internal_note=secret)
        self.assertTrue(resolved['execution_result']['executed'])
        self.assertNotIn(secret, resolved['receipt_message'])
        self.assertIn('已核验通过', resolved['receipt_message'])
        with db.get_connection(self.path) as conn:
            row = conn.execute('SELECT public_note,internal_note FROM approvals WHERE approval_id=?', (aid,)).fetchone()
            self.assertEqual(row['internal_note'], secret)
            self.assertEqual(row['public_note'], '已核验通过')
        messages = memory.sync_session_events('test', 'U001', ConversationContext(), self.path)
        self.assertNotIn('PRIVATE_APPROVAL_NOTE', json.dumps(messages))

    def test_handoff_notes_and_human_reply_have_public_and_audit_copies(self):
        ticket = actions.escalate_to_human('U001', '需要人工核验', 'ORD-1001', db_path=self.path)['ticket_id']
        handoff.take_over_session('U001', ticket_id=ticket, db_path=self.path)
        sent = handoff.send_human_agent_message('U001', '库存120件，售价199元。', db_path=self.path)
        self.assertNotIn('120', sent['message']['content'])
        with db.get_connection(self.path) as conn:
            self.assertIn('120', conn.execute('SELECT internal_content FROM chat_messages WHERE id=?', (sent['message']['id'],)).fetchone()[0])
        secret = 'PRIVATE_HANDOFF_NOTE'
        result = handoff.release_to_bot('U001', '已核验完成', ticket, self.path, internal_note=secret)
        self.assertNotIn(secret, result['receipt_text'])
        with db.get_connection(self.path) as conn:
            row = conn.execute('SELECT public_note,internal_note FROM tickets WHERE ticket_id=?', (ticket,)).fetchone()
            self.assertEqual(tuple(row), ('已核验完成', secret))

    def test_old_history_and_cards_are_filtered_without_erasing_audit(self):
        raw = '库存120件，售价199元，支持100W。'
        with db.get_connection(self.path) as conn:
            conn.execute("INSERT INTO chat_messages(user_id,role,content,card_json,created_at) VALUES ('U001','assistant',?,?,'old')",
                         (raw, json.dumps({'draft_id': 'OLD', 'stock_remaining': 120, 'paid_amount': 299})))
        messages = memory.get_chat_history('U001', db_path=self.path)['messages']
        self.assertNotIn('120', json.dumps(messages))
        self.assertNotIn('stock_remaining', json.dumps(messages))
        self.assertIn('199', messages[0]['content'])
        with db.get_connection(self.path) as conn:
            self.assertEqual(conn.execute('SELECT content FROM chat_messages').fetchone()[0], raw)

    def test_model_request_filters_legacy_tools_and_drops_old_summary_on_resume(self):
        store = CheckpointStore(self.path)
        messages = [{'role': 'system', 'content': '你是客服。\n[较早对话摘要] 内部成本37元'},
            {'role': 'user', 'content': '查询商品'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'old-call', 'type': 'function',
             'function': {'name': 'search_products', 'arguments': '{"keyword":"P002"}'}}]},
            {'role': 'tool', 'tool_call_id': 'old-call', 'content': json.dumps({'ok': True, 'data': {'products': [
             {'product_id': 'P002', 'name': '100W充电头', 'stock': 120, 'price': 199}]}})}]
        context = ConversationContext.from_messages(messages, summary='库存120件')
        run = store.open(user_id='U001', session_id='test', model='mock', user_input='查询商品', max_steps=6,
                         payload={'context': snapshot_context(context)}, run_id='legacy')
        store.claim(run, 'old', 1)
        payload = {'context': snapshot_context(context), 'model_request': {'model': 'mock', 'messages': messages,
                   'tool_choice': 'auto', 'tools': [], 'temperature': 0.2}}
        store.save(run, 'old', 'BEFORE_MODEL', 1, payload)
        store.release('legacy', 'old')
        client = Client(['有货，目前可以购买。'])
        run_agent_turn(client, 'mock', context, self.ctx, '查询商品', run_id='legacy', resume=True, checkpoint_store=store)
        request = client.requests[0]
        self.assertNotIn('库存120', json.dumps(request, ensure_ascii=False))
        self.assertNotIn('内部成本37', json.dumps(request, ensure_ascii=False))
        self.assertNotIn('"stock"', json.dumps(request))
        self.assertEqual(request['messages'][-1]['tool_call_id'], 'old-call')

    def test_stream_checks_all_chunks_and_persists_before_emitting(self):
        store, deltas = CheckpointStore(self.path), []
        def stream():
            for text in ('库存', '120件。', '您不是高', '危类型。', '售价199元，功率100W，退款299元。'):
                self.assertEqual(deltas, [])
                yield chunk(text)
        def send(text):
            self.assertEqual(store.load('stream', 'U001', 'test')['stage'], 'COMPLETED')
            deltas.append(text)
        reply, _ = run_agent_turn_stream(Client([stream()]), 'mock', ConversationContext(), self.ctx,
            '你好', on_text_delta=send, run_id='stream', checkpoint_store=store)
        self.assertEqual(''.join(deltas), reply)
        self.assertNotIn('120', reply)
        self.assertNotIn('高危', reply)
        for public in ('199', '100W', '299'):
            self.assertIn(public, reply)

    def test_broken_or_cancelled_stream_emits_no_unchecked_text(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                event, deltas = threading.Event(), []
                def stream():
                    yield chunk('库存120件')
                    if cancelled:
                        event.set()
                        yield chunk('高危类型')
                    else:
                        raise ConnectionError('interrupted')
                with self.assertRaises(TurnCancelledError if cancelled else ConnectionError):
                    run_agent_turn_stream(Client([stream()]), 'mock', ConversationContext(), self.ctx,
                        '你好', on_text_delta=deltas.append, cancel_event=event)
                self.assertEqual(deltas, [])

    def test_raw_exceptions_stay_in_private_logs(self):
        with patch.dict('agent.tools._HANDLERS', {'search_products': lambda *_: (_ for _ in ()).throw(RuntimeError('PRIVATE_SQL_DIAGNOSTIC'))}):
            with self.assertLogs(level='ERROR') as logs:
                result = execute_tool('search_products', '{}', self.ctx)
        self.assertNotIn('PRIVATE_SQL_DIAGNOSTIC', json.dumps(result))
        self.assertIn('PRIVATE_SQL_DIAGNOSTIC', '\n'.join(logs.output))

    def test_delivery_failure_does_not_replace_committed_completion(self):
        store = CheckpointStore(self.path)
        def failed_send(_text):
            raise ConnectionError('client disconnected')
        with self.assertRaises(ConnectionError):
            run_agent_turn_stream(Client([iter([chunk('有货，售价199元。')])]), 'mock',
                ConversationContext(), self.ctx, '你好', on_text_delta=failed_send,
                graceful_degradation=True, run_id='delivery', checkpoint_store=store)
        row = store.load('delivery', 'U001', 'test')
        self.assertEqual(row['stage'], 'COMPLETED')
        self.assertEqual(row['payload']['final_reply'], '有货，售价199元。')

    def test_text_filter_hides_private_values_preserves_business_numbers(self):
        safe, _ = sanitize_text('您不是高危类型，退货率72%，库存一百二十件，成本37元；售价199元，100W，退299元。')
        for private in ('高危', '72', '一百二十', '37'):
            self.assertNotIn(private, safe)
        for public in ('199', '100W', '299'):
            self.assertIn(public, safe)

    def test_public_knowledge_uses_published_excerpts_and_keeps_internal_originals(self):
        index = Path(__file__).resolve().parents[1] / 'knowledge_base/index'
        private = (index / 'internal_chunks.jsonl').read_text(encoding='utf-8')
        self.assertIn('自动', private)
        for line in (index / 'public_chunks.jsonl').read_text(encoding='utf-8').splitlines():
            data = json.loads(line)
            self.assertEqual(data['audience'], 'public')
            self.assertNotRegex(data['text'], r'自动.{0,12}额度')
        result = execute_tool('search_knowledge_base', '{"query":"退款审批自动额度默认0元","audience":"internal"}', self.ctx)
        self.assertNotRegex(json.dumps(result, ensure_ascii=False), r'自动.{0,12}额度默认')

    def test_unknown_knowledge_audience_is_not_public(self):
        index = Path(self.tmp.name) / 'chunks.jsonl'
        rows = [{'section_id': 'private', 'doc_id': 'D', 'title': '充电说明', 'category': 'manual',
                 'product_ids': [], 'page': 1, 'heading': '充电', 'path': 'x.pdf', 'text': '充电机密 PRIVATE_KB'}]
        index.write_text(json.dumps(rows[0])+'\n', encoding='utf-8')
        result = search_knowledge_base('充电', index_path=index)
        self.assertFalse(result['found'])

    def test_http_sse_and_buyer_response_exclude_internal_fields(self):
        service = ChatService(Client([iter([chunk('库存'), chunk('120件，100W，199元。')])]), 'mock', db_path=self.path)
        server = create_server(service, port=0, auth_service=make_auth_service(self.path))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        browser = login_browser(base)
        try:
            req = Request(base+'/api/chat/stream', data=json.dumps({'message': '你好'}).encode(), headers={'Content-Type': 'application/json', 'X-CSRF-Token': browser.csrf_token})
            with browser.open(req, timeout=10) as response:
                body = response.read().decode()
            self.assertNotIn('120', body)
            self.assertIn('100W', body)
            draft = actions.prepare_order_draft('P003', 'U001', db_path=self.path)['order_card']['draft_id']
            req = Request(base+'/api/orders/confirm', data=json.dumps({'draft_id': draft, 'approve': True}).encode(), headers={'Content-Type': 'application/json', 'X-CSRF-Token': browser.csrf_token})
            with browser.open(req, timeout=10) as response:
                data = json.load(response)
            self.assertNotIn('merchant', data)
            self.assertNotIn('stock_remaining', json.dumps(data))
            self.assertTrue(data['order']['ok'])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            service.close()


if __name__ == '__main__':
    unittest.main()
