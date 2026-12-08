"""商家信息公开策略。纯转换函数，不访问数据库、不授予业务执行权限。"""
from __future__ import annotations

import copy
import json
import re
from functools import wraps
from typing import Any

POLICY_VERSION = 1
# 协议标识不是自然语言，不能因碰巧含手机号形状的数字而改变其值。
PROTOCOL_FIELDS = frozenset({'csrf_token', 'task_id', 'request_id', 'run_id', 'request_key',
    'call_id', 'tool_call_id', 'source_key', 'order_id', 'approval_id', 'ticket_id', 'draft_id',
    'evidence_id', 'coupon_id', 'product_id', 'user_id', 'session_id'})
PRIVATE_FIELDS = frozenset({
    'stock', 'stock_remaining', 'available_stock', 'is_high_risk', 'return_rate', 'audit_reason',
    'rule_code', 'decision_note', 'internal_note', 'internal_content', 'auto_refund_limit',
    'auto_price_protection_limit', 'auto_coupon_limit', 'high_risk_always_manual', 'limit_field',
    'authorized_amount_cents', 'cost_price', 'purchase_price', 'supplier_price', 'margin', 'profit',
    'merchant', 'trajectories', 'tool_args_json', 'execution_result_json',
})
PRODUCT_FIELDS = frozenset({
    'product_id', 'name', 'category', 'price', 'specs', 'supports_7day_no_reason',
    'activation_voids_return', 'warranty_days', 'availability',
})
CARD_FIELDS = frozenset({
    'type', 'draft_id', 'product_id', 'product_name', 'quantity', 'unit_price', 'original_amount',
    'coupon_discount', 'paid_amount', 'shipping_address', 'status', 'order_id',
})
ORDER_FIELDS = frozenset({
    'order_id', 'product_id', 'product_name', 'status', 'quantity', 'paid_amount', 'original_amount',
    'coupon_discount', 'has_gift', 'gift_desc', 'is_activated', 'created_at', 'delivered_at',
    'shipping_address', 'current_price', 'category', 'supports_7day_no_reason',
    'activation_voids_return', 'warranty_days', 'tracking_no', 'carrier', 'logistics_status',
    'logistics_last_update', 'logistics_latest_event', 'logistics_is_abnormal',
})
RESULT_FIELDS = frozenset({
    'executed', 'status', 'decision_code', 'message', 'request_key', 'replayed', 'found', 'eligible',
    'explanation', 'computed_amount', 'refund_amount', 'refunded_amount', 'price_diff', 'amount',
    'amount_cents', 'remaining_cents', 'calculation_breakdown', 'gift_notice', 'promo_clawback',
    'current_total', 'paid_amount', 'order_quantity', 'return_quantity', 'days_since_delivered',
    'in_warranty', 'warranty_days', 'requires_human_review', 'suggested_action', 'current_address',
    'current_status', 'order_status', 'approval_id', 'ticket_id', 'coupon_id', 'order_id',
    'refund_type', 'old_address', 'new_address', 'shipping_address', 'tracking_no', 'reason', 'created',
    'already_pending', 'result_unknown', 'deduplicated', 'stopped',
})
_PRIVATE_CODE = re.compile(r'\b(?:[A-Z_]*HIGH_RISK[A-Z_]*|AMOUNT_EXCEEDS_MERCHANT_LIMIT)\b', re.I)
_RISK_ASSERTION = re.compile(r'(?:您|你|该客户|该账号|此账号).{0,12}?(?:不是|不属于|属于|是|被标记为).{0,4}?(?:高危|高风险)(?:类型|客户|用户|账号)?')
_RISK_TERMS = re.compile(r'is_high_risk|return_rate|历史退货率|退货率|高风险账号|高风险用户|高风险|高危(?:类型|客户|账号|用户)?|羊毛党', re.I)
_STOCK = re.compile(r'(?:当前|目前|可用|剩余)?\s*库存\s*(?:数量)?\s*(?:为|是|有|剩余|[:：=])?\s*([0-9零〇一二两三四五六七八九十百千万]+)\s*(?:件|个|台|套|只|本|包)?')
_RISK_VALUE = re.compile(r'(?:历史)?退货率\s*[:：为是=]?\s*\d+(?:\.\d+)?\s*%?|(?:is_high_risk|return_rate)\s*[:：=]\s*(?:true|false|\d+(?:\.\d+)?)', re.I)
_INTERNAL_FACT = re.compile(r'(?:商家)?(?:自动(?:退款|价保|发券|放行)?额度|自动放行上限|内部补贴(?:成本|预算)?(?:上限)?|采购价|进货价|成本(?:价|价格)?|毛利|利润|内部阈值)[^。！？；\n]{0,50}?(?:[¥￥]?\s*\d+(?:\.\d+)?\s*(?:元|%|件)|[¥￥]\s*\d+(?:\.\d+)?)')
_DIAGNOSTIC = re.compile(r'INTERNAL_DIAGNOSTIC_\w*|Traceback|sqlite3?\.(?:OperationalError|IntegrityError)|no such (?:table|column)|[A-Z]:\\[^\s]+', re.I)
_PHONE = re.compile(r'(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)')
_ID_CARD = re.compile(r'(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)')
_PROMISES = {'100%包赔': '按店铺售后规则保障', '百分之百包赔': '按店铺售后规则保障', '绝对最低价': '店铺当前优惠价', '全网最低价': '店铺当前优惠价', '明天一定送达': '以顺丰实际派送时效为准', '明天必达': '以快递实际派送时效为准'}


def sanitize_text(text: str) -> tuple[str, list[dict[str, str]]]:
    """过滤明确的内部信息陈述，保留售价、功率、订单数量和退款金额。"""
    safe, violations = str(text or ''), []
    for pattern, replacement, code in (
        (_RISK_VALUE, '账号内部审核信息不对外提供', 'INTERNAL_RISK_LEAK_REDACTED'),
        (_RISK_ASSERTION, '账号内部审核信息不对外提供', 'INTERNAL_RISK_LEAK_REDACTED'),
        (_PRIVATE_CODE, 'REQUIRES_HUMAN_APPROVAL', 'INTERNAL_RULE_REDACTED'),
        (_RISK_TERMS, '当前订单审核规则', 'INTERNAL_RISK_LEAK_REDACTED'),
        (_INTERNAL_FACT, '相关内部信息不对外提供', 'INTERNAL_POLICY_REDACTED'),
        (_DIAGNOSTIC, '服务诊断信息已记录', 'INTERNAL_DIAGNOSTIC_REDACTED'),
    ):
        if pattern.search(safe):
            safe = pattern.sub(replacement, safe)
            violations.append({'code': code})
    if _STOCK.search(safe):
        safe = re.sub(r'(?:其余几款|库存分别|库存如下)[^。！？\n]*\d+\s*(?:件|台|套)[^。！？\n]*', '其他商品的供货情况可为您查询', safe)
        safe = _STOCK.sub(lambda m: '暂时缺货' if m[1] in ('0', '零', '〇') else '有货', safe)
        violations.append({'code': 'EXACT_STOCK_WITHHELD'})
    for pattern, replacement, code in ((_PHONE, r'\1****\2', 'PII_PHONE_MASKED'), (_ID_CARD, r'\1********\2', 'PII_ID_CARD_MASKED')):
        if pattern.search(safe):
            safe = pattern.sub(replacement, safe)
            violations.append({'code': code})
    for phrase, replacement in _PROMISES.items():
        if phrase in safe:
            safe = safe.replace(phrase, replacement)
            violations.append({'code': 'FORBIDDEN_PROMISE_SOFTENED'})
    return safe, violations


def public_note(text: str) -> str:
    """内部说明不作为买家备注。原文由业务审计保存。"""
    text = str(text or '').strip()
    if re.search(r'内部|成本|采购|进货|毛利|利润|阈值|自动.*额度|高危|高风险|羊毛党|退货率|HIGH_RISK', text, re.I):
        return ''
    return sanitize_text(text)[0]


def _fields(record: dict, allowed: frozenset[str]) -> dict:
    return {key: sanitize_text(value)[0] if isinstance(value, str) and key not in PROTOCOL_FIELDS else copy.deepcopy(value)
            for key, value in record.items() if key in allowed and key not in PRIVATE_FIELDS}


def public_product(record: dict) -> dict:
    result = _fields(record, PRODUCT_FIELDS)
    if 'stock' in record:
        result['availability'] = 'IN_STOCK' if int(record['stock']) > 0 else 'OUT_OF_STOCK'
    return result


def public_card(card: dict | None) -> dict | None:
    if not isinstance(card, dict):
        return None
    return public_payload(card) if card.get('type') == 'evidence_image' else _fields(card, CARD_FIELDS)


def _business_result(data: dict) -> dict:
    result = _fields(data, RESULT_FIELDS)
    if 'order_card' in data:
        result['order_card'] = public_card(data['order_card'])
    if isinstance(data.get('result'), dict):
        result['result'] = _business_result(data['result'])
    return result


def public_tool_result(name: str, result: dict) -> dict:
    """工具白名单投影，不修改原业务结果，重复投影保持幂等。"""
    if 'ok' not in result and 'data' not in result:
        result = {'ok': True, 'data': result}
    envelope = _fields(result, frozenset('ok status decision_code retryable risk_level guardrail_action tool_name recovery_hint truncated original_chars'.split()))
    if result.get('truncated'):
        envelope['data_preview'] = '[工具结果已截断，请按具体订单号或商品编号重新查询]'
    if result.get('error'):
        envelope['error'] = '工具暂时无法完成查询，请核对参数或稍后重试。'
    data = result.get('data')
    if not isinstance(data, dict):
        return envelope
    if name == 'search_products':
        visible = {'products': [public_product(p) for p in data.get('products', [])]}
        if 'out_of_stock_exact_matches' in data:
            visible['out_of_stock_exact_matches'] = [public_product(p) for p in data['out_of_stock_exact_matches']]
    elif name == 'list_my_orders':
        visible = {'orders': [_fields(p, ORDER_FIELDS) if isinstance(p, dict) else {'order_id': str(p)}
                              for p in data.get('orders', [])]}
        visible.update(_fields(data, frozenset('total_count returned_count truncated'.split())))
    elif name == 'get_order_detail':
        visible = _business_result(data)
        if isinstance(data.get('order'), dict):
            visible['order'] = _fields(data['order'], ORDER_FIELDS)
    elif name == 'search_knowledge_base':
        visible = _fields(data, frozenset({'found', 'notice'}))
        visible['results'] = [_fields(r, frozenset('section_id doc_id citation category product_ids heading text audience'.split()))
                              for r in data.get('results', []) if r.get('audience') == 'public']
        visible['found'] = bool(visible['results'])
    else:
        visible = _business_result(data)
    envelope['data'] = visible
    return envelope


def public_payload(value: Any) -> Any:
    """买家消息出口补充检查，不用于商家审计接口。"""
    if isinstance(value, list):
        return [public_payload(item) for item in value]
    if not isinstance(value, dict):
        return sanitize_text(value)[0] if isinstance(value, str) else value
    if value.get('role') == 'user':
        result = {k: copy.deepcopy(v) for k, v in value.items() if k not in PRIVATE_FIELDS}
        if isinstance(result.get('card'), dict):
            result['card'] = public_card(result['card'])
        return result
    result = {}
    for key, item in value.items():
        if key in PRIVATE_FIELDS:
            continue
        if key in PROTOCOL_FIELDS and isinstance(item, str):
            result[key] = copy.deepcopy(item)
        elif key in ('card', 'order_card'):
            result[key] = public_card(item)
        elif key == 'handoff' and isinstance(item, dict):
            result[key] = _fields(item, frozenset('mode agent_name active_ticket_id user_id'.split()))
        else:
            result[key] = public_payload(item)
    return result


def buyer_response(function):
    """服务方法和 HTTP 出口共用公开投影，避免绕过 HTTP 时返回商家字段。"""
    @wraps(function)
    def wrapped(*args, **kwargs):
        return public_payload(function(*args, **kwargs))
    return wrapped


def public_messages(messages: list[dict]) -> list[dict]:
    """清理历史副本，保留消息关联和工具计划。"""
    result = copy.deepcopy(messages)
    names = {call.get('id'): call['function'].get('name', '') for msg in result
             for call in (msg.get('tool_calls') or []) if isinstance(call, dict) and isinstance(call.get('function'), dict)}
    for index, message in enumerate(result):
        role, content = message.get('role'), message.get('content')
        if role == 'tool':
            if isinstance(content, str) and content.startswith('[历史工具结果已折叠:'):
                message['content'] = sanitize_text(content)[0]
                continue
            try:
                data = json.loads(content)
                message['content'] = json.dumps(public_tool_result(names.get(message.get('tool_call_id'), ''), data), ensure_ascii=False)
            except (ValueError, TypeError, AttributeError):
                message['content'] = json.dumps({'ok': False, 'error': '历史工具结果不可用，请重新查询。'}, ensure_ascii=False)
        elif isinstance(content, str) and role != 'user':
            if role == 'system' and index == 0 and (content.startswith('你是') or '## 核心工作原则' in content):
                marker = re.search(r'\[(?:较早对话摘要|长期用户画像)', content)
                if marker:
                    message['content'] = content[:marker.start()] + sanitize_text(content[marker.start():])[0]
            else:
                message['content'] = ('[历史内部信息已隐藏，请按当前工具结果核验]'
                                      if _STOCK.search(content) or _INTERNAL_FACT.search(content) else sanitize_text(content)[0])
    return result


def public_model_request(request: dict, *, legacy: bool = False) -> dict:
    result = copy.deepcopy(request)
    result['messages'] = public_messages(request.get('messages', []))
    if legacy and result['messages']:
        first = result['messages'][0]
        if first.get('role') == 'system' and isinstance(first.get('content'), str):
            first['content'] = re.split(r'\[(?:较早对话摘要|长期用户画像)', first['content'], maxsplit=1)[0]
    return result
