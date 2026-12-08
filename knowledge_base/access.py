"""知识资料受众标记与索引分存；未知权限默认不能用于买家检索。"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

_INTERNAL = re.compile(r'自动.{0,12}额度|放行额度|is_high_risk|return_rate|高风险|羊毛党|退货率|成本价|进货价|毛利|内部补贴', re.I)


def audience_for_text(text: str) -> str:
    return 'internal' if _INTERNAL.search(text) else 'public'


def write_access_indexes(index_path: Path) -> dict[str, int]:
    """只添加受众元数据；原文和向量不变时可更新向量索引的来源哈希。"""
    original = index_path.read_bytes()
    chunks = [json.loads(line) for line in original.decode('utf-8').splitlines() if line.strip()]
    for chunk in chunks:
        chunk['audience'] = audience_for_text(chunk['text'])
        if chunk['audience'] == 'internal':
            sentences = re.split(r'(?<=[。！？])', chunk['text'].replace('\n', ' '))
            chunk['public_text'] = ''.join(s for s in sentences if not _INTERNAL.search(s)).strip()
    encoded = ''.join(json.dumps(c, ensure_ascii=False) + '\n' for c in chunks).encode('utf-8')
    index_path.write_bytes(encoded)
    counts = {}
    for audience in ('public', 'internal'):
        selected = [c for c in chunks if c['audience'] == audience]
        if audience == 'public':
            selected += [{**c, 'text': c['public_text'], 'audience': 'public', 'published_excerpt': True}
                         for c in chunks if c['audience'] == 'internal' and c.get('public_text')]
        counts[audience] = len(selected)
        index_path.with_name(f'{audience}_chunks.jsonl').write_text(
            ''.join(json.dumps(c, ensure_ascii=False) + '\n' for c in selected), encoding='utf-8', newline='\n')
    vector_path = index_path.with_name('embeddings.json')
    if vector_path.exists():
        vectors = json.loads(vector_path.read_text(encoding='utf-8'))
        if vectors.get('source_sha256') == hashlib.sha256(original).hexdigest():
            vectors['source_sha256'] = hashlib.sha256(encoded).hexdigest()
            vector_path.write_text(json.dumps(vectors, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
    return counts
