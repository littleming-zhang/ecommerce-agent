"""仅用于录制的离线模型替身；真实 HTTP/鉴权/规则/审批/导入，临时业务库。"""
import argparse
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from application.chat import ChatService
from backend.auth import AuthService
from web.server import create_server


class DemoModel:
    def __init__(self):
        self.chat = NS(completions=self)

    def create(self, **request):
        last = request['messages'][-1]
        name, args = None, {}
        if last['role'] == 'tool':
            result = json.loads(last['content']).get('data', {})
            text = result.get('message') or '已核验。' + '；'.join(p.get('name', '') for p in result.get('products', []))
            if result.get('results'):
                text = result['results'][0]['citation'] + '：' + result['results'][0]['text'][:160]
        elif '下单' in last['content']:
            name, args = 'prepare_order_draft', {'product_id': 'P004', 'quantity': 1}
        elif 'ORD-1003' in last['content']:
            name, args = 'execute_refund', {'order_id': 'ORD-1003', 'refund_type': 'return_refund', 'return_quantity': 1}
        elif '说明书' in last['content']:
            name, args = 'search_knowledge_base', {'query': 'GaN 100W 接口 USB-C 说明书', 'product_id': 'SKU-DEMO'}
        else:
            name, args = 'search_products', {'keyword': 'Nova', 'in_stock_only': True}
        if name:
            text = ''
        calls = [NS(id='demo-tool', function=NS(name=name, arguments=json.dumps(args)))] if name else []
        if request.get('stream'):
            chunk_calls = [NS(index=0, id=c.id, function=c.function) for c in calls]
            return iter([NS(choices=[NS(delta=NS(content=text, tool_calls=chunk_calls))])])
        return NS(choices=[NS(message=NS(content=text, tool_calls=calls))])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=18005)
    args = parser.parse_args()
    os.environ['EMBEDDING_OFFLINE_ONLY'] = '1'
    os.environ['VISION_OFFLINE_ONLY'] = '1'
    os.environ['COMMERCE_MCP_URL'] = ''
    with tempfile.TemporaryDirectory(prefix='ecommerce-recording-') as temp:
        path = Path(temp) / 'demo.db'
        service = ChatService(DemoModel(), 'offline-recording-fixture', db_path=path)
        auth = AuthService(Path(temp) / 'auth.db')
        auth.create_account('U001', 'Demo-only-2026', '张伟', 'buyer', 'U001')
        auth.create_account('merchant', 'Demo-only-2026', '商家', 'merchant')
        server = create_server(service, port=args.port, auth_service=auth)
        print(f'Recording fixture ready on 127.0.0.1:{args.port}', flush=True)
        try:
            server.serve_forever()
        finally:
            server.server_close()
            service.close()


if __name__ == '__main__':
    main()
