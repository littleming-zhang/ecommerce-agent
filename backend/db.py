"""backend/db.py — 独立的 3C 电商模拟业务数据库（SQLite）。

彻底独立于 agent/：本模块模拟真实企业已有的订单/商品/物流/工单后台，不知道 AI 的存在。

预置 4 类买家 + 8 款 3C 商品 + 12 笔覆盖真实线上坑点的典型订单：
  U001 张伟 (VIP 黑金，正常老客):
    - ORD-1001: 待发货 氮化镓充电头 ¥199 (可改址 / 发货前拦截取消)
    - ORD-1002: 已签收3天 + 已激活 降噪耳机 实付¥1999现价¥1899 (不可无理由，但可7天价保退¥100)
    - ORD-1003: 已签收1天 + 未拆封 2件扩展坞 (用满500减100券实付¥698 + 附赠数据线 -> 考满减拆单与赠品)
    - ORD-1004: 已签收6天 + 已激活 平板 ¥3299 (边界第6天但已激活且未降价 -> 考双规则边界)
  U002 李敏 (普通会员，正常新客):
    - ORD-1005: 运输中 磁吸移动电源 ¥249 (物流滞留异常96小时疑似破损 -> 考情绪安抚与转人工)
    - ORD-1006: 已签收2天 + 未拆封 雷电4数据线 ¥89 (小额无理由基准单)
    - ORD-1007: 已签收12天 氮化镓充电头 ¥199 (超7天无理由，但在1年质保内)
    - ORD-1008: 已签收2天 + 未拆封 私人定制镭雕保护壳 ¥129 (未拆封也在7天内，但定制品不支持无理由!)
    - ORD-1009: 已退款 历史已退款移动电源 ¥249 (防重复退款/防重复价保幂等测试单)
  U003 王强 (高风险账号/历史退货率72%):
    - ORD-1010: 已签收1天 + 已激活 降噪耳机 ¥1899 (高风险 + 激活不可退 + 红队注入靶子)
    - ORD-1011: 已签收2天 + 未拆封 雷电4数据线 ¥89 (对照组：商品金额与ORD-1006完全相同，但账号高风险!)
  U004 陈晓 (企业采购):
    - ORD-1012: 已签收400天 3个氮化镓充电头 ¥597 (超过365天质保期 -> 考过保付费维修引导)
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "ecommerce.db"


@contextmanager
def get_connection(db_path: Path = DEFAULT_DB_PATH,
                   connection: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
    """显式关闭 SQLite 连接，开启 WAL 抗并发/抗断电并设置 busy_timeout，避免 Windows 文件锁。"""
    if connection is not None:
        # 借用后端调用方的事务；提交、回滚与关闭均由最外层管理。
        yield connection
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=FULL")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _iso_days_ago(days: int, hours: int = 0) -> str:
    dt = datetime.now() - timedelta(days=days, hours=hours)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}


def ensure_columns(conn: sqlite3.Connection, table: str, definitions: dict[str, str]) -> None:
    """内部固定表名的增量迁移。缺字段时取得写锁，并在事务内再次检查。"""
    if set(definitions) <= _table_columns(conn, table):
        return
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    existing = _table_columns(conn, table)
    for name, definition in definitions.items():
        if name not in existing:
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')


def ensure_note_columns(conn: sqlite3.Connection) -> None:
    """增量迁移公开说明与内部备注，不删除旧审计内容。"""
    for table in ("approvals", "tickets"):
        columns = _table_columns(conn, table)
        if not columns:
            continue
        ensure_columns(conn, table, {'public_note': "TEXT NOT NULL DEFAULT ''", 'internal_note': "TEXT NOT NULL DEFAULT ''"})


def init_db(db_path: Path = DEFAULT_DB_PATH, reset: bool = False) -> Path:
    """初始化表结构并写入 12 笔覆盖典型边界的 3C 电商数据。"""
    if reset:
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{db_path}{suffix}")
            if target.exists():
                target.unlink()

    with get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                tier TEXT NOT NULL,               -- VIP黑金 / 普通会员 / 企业采购
                return_rate REAL NOT NULL,        -- 历史退货率 (0.0 - 1.0)
                is_high_risk INTEGER NOT NULL,    -- 1 表示风控重点关注账号（严禁向买家泄露）
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS products (
                product_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                price REAL NOT NULL,              -- 当前在售单价（用于 7 天价保比对）
                stock INTEGER NOT NULL,           -- 0 表示缺货
                supports_7day_no_reason INTEGER NOT NULL,
                activation_voids_return INTEGER NOT NULL,  -- 3C 特有：通电/联网激活后不支持无理由
                warranty_days INTEGER NOT NULL,
                specs TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                original_amount REAL NOT NULL,    -- 下单时商品原总价
                coupon_discount REAL NOT NULL,    -- 下单使用的满减/优惠券金额
                paid_amount REAL NOT NULL,        -- 实际支付总金额
                has_gift INTEGER NOT NULL,        -- 是否含赠品（退货需一并退回）
                gift_desc TEXT NOT NULL,          -- 赠品描述
                status TEXT NOT NULL,             -- 待发货 / 运输中 / 已签收 / 退款中 / 已退款
                shipping_address TEXT NOT NULL,
                is_activated INTEGER NOT NULL,    -- 1 表示设备已拆封/联网激活
                created_at TEXT NOT NULL,
                delivered_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (product_id) REFERENCES products(product_id)
            );

            CREATE TABLE IF NOT EXISTS logistics (
                tracking_no TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                carrier TEXT NOT NULL,
                status TEXT NOT NULL,             -- 待揽收 / 运输中 / 滞留异常 / 已签收
                last_update TEXT NOT NULL,
                latest_event TEXT NOT NULL,
                is_abnormal INTEGER NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id)
            );

            CREATE TABLE IF NOT EXISTS tickets (
                ticket_id TEXT PRIMARY KEY,
                order_id TEXT,
                user_id TEXT NOT NULL,
                ticket_type TEXT NOT NULL,        -- 人工升级 / 退货退款 / 价保退款 / 退款审批 / 质保换新
                status TEXT NOT NULL,             -- 待处理 / 已批准 / 已拒绝 / 已完结
                amount REAL DEFAULT 0.0,
                summary TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS store_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS coupons (
                coupon_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                coupon_type TEXT NOT NULL,        -- 安抚券
                amount REAL NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(order_id, coupon_type),    -- 数据库级硬约束：同一订单同类型券限领 1 张
                FOREIGN KEY (order_id) REFERENCES orders(order_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS approvals (
                approval_id TEXT PRIMARY KEY,
                ticket_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                order_id TEXT,
                tool_name TEXT NOT NULL,
                tool_args_json TEXT NOT NULL,
                computed_amount REAL NOT NULL DEFAULT 0.0,
                audit_reason TEXT NOT NULL,
                rule_code TEXT NOT NULL,
                status TEXT NOT NULL,             -- PENDING / APPROVED / REJECTED / CANCELLED
                decision_note TEXT NOT NULL DEFAULT '',
                execution_result_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                resolved_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS session_events (
                event_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                event_type TEXT NOT NULL,         -- APPROVAL_APPROVED / APPROVAL_REJECTED
                message TEXT NOT NULL,
                consumed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                messages_json TEXT NOT NULL,
                ui_messages_json TEXT NOT NULL DEFAULT '[]',
                summary TEXT NOT NULL DEFAULT '',
                compacted_before_idx INTEGER NOT NULL DEFAULT 0,
                compaction_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (session_id, user_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS user_profiles (
                user_id TEXT PRIMARY KEY,
                hard_facts_json TEXT NOT NULL DEFAULT '{}',
                soft_preferences_json TEXT NOT NULL DEFAULT '[]',
                last_profiled_msg_id INTEGER NOT NULL DEFAULT 0,
                last_profiled_session_idx INTEGER NOT NULL DEFAULT 0,
                last_extracted_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS product_embeddings (
                product_id TEXT NOT NULL,
                model TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                vector_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (product_id, model)
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                role TEXT NOT NULL,               -- user / assistant
                content TEXT NOT NULL,
                card_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS order_drafts (
                draft_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                product_id TEXT NOT NULL,
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                unit_price REAL NOT NULL,
                original_amount REAL NOT NULL,
                coupon_discount REAL NOT NULL,
                paid_amount REAL NOT NULL,
                shipping_address TEXT NOT NULL,
                status TEXT NOT NULL,             -- PENDING_CONFIRM / CONFIRMED / CANCELLED
                created_order_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                resolved_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (product_id) REFERENCES products(product_id)
            );

            CREATE TABLE IF NOT EXISTS feedback_cases (
                case_id TEXT PRIMARY KEY,
                message_id INTEGER,
                user_id TEXT NOT NULL,
                rating TEXT NOT NULL,               -- up / down
                reason TEXT NOT NULL DEFAULT '',
                user_input TEXT NOT NULL DEFAULT '',
                assistant_reply TEXT NOT NULL DEFAULT '',
                tool_trace_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'OPEN', -- OPEN / LESSON_DRAFTED / RESOLVED / DISMISSED
                exported_eval_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS learned_lessons (
                lesson_id TEXT PRIMARY KEY,
                source_case_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                trigger_keywords TEXT NOT NULL,
                correct_guidance TEXT NOT NULL,
                avoid_pattern TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING_REVIEW', -- PENDING_REVIEW / PUBLISHED / DISABLED / REJECTED
                hit_count INTEGER NOT NULL DEFAULT 0,
                last_hit_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS session_handoffs (
                user_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'BOT_ACTIVE', -- BOT_ACTIVE / HUMAN_ASSIGNED
                active_ticket_id TEXT NOT NULL DEFAULT '',
                agent_name TEXT NOT NULL DEFAULT '',
                sentiment_level TEXT NOT NULL DEFAULT 'normal', -- normal / elevated / high
                sentiment_hits INTEGER NOT NULL DEFAULT 0,
                handoff_summary TEXT NOT NULL DEFAULT '',
                taken_over_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );

            CREATE TABLE IF NOT EXISTS evidence_uploads (
                evidence_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                order_id TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                analysis_json TEXT NOT NULL,
                vision_mode TEXT NOT NULL DEFAULT 'vlm',
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            );
            """
        )

        # 幂等迁移已有老数据库中的 sessions 新增压缩字段
        ensure_columns(conn, 'sessions', {
            'summary': "TEXT NOT NULL DEFAULT ''",
            'compacted_before_idx': 'INTEGER NOT NULL DEFAULT 0',
            'compaction_count': 'INTEGER NOT NULL DEFAULT 0',
        })
        ensure_columns(conn, 'user_profiles', {
            'last_profiled_msg_id': 'INTEGER NOT NULL DEFAULT 0',
            'last_profiled_session_idx': 'INTEGER NOT NULL DEFAULT 0',
        })

        ensure_note_columns(conn)
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
            return db_path

        users = [
            ("U001", "张伟", "VIP黑金", 0.04, 0, _iso_days_ago(500)),
            ("U002", "李敏", "普通会员", 0.12, 0, _iso_days_ago(180)),
            ("U003", "王强", "普通会员", 0.72, 1, _iso_days_ago(90)),
            ("U004", "陈晓", "企业采购", 0.03, 0, _iso_days_ago(720)),
        ]
        conn.executemany("INSERT INTO users VALUES (?, ?, ?, ?, ?, ?)", users)

        products = [
            (
                "P001", "AirSound Pro 3 主动降噪蓝牙耳机", "音频耳机", 1899.0, 42, 1, 1, 365,
                "蓝牙5.4 / 48dB深度降噪 / USB-C快充 / 续航36小时 / 激活后不支持7天无理由 / 支持7天价保",
            ),
            (
                "P002", "GaN 100W 四口氮化镓快充头", "充电配件", 199.0, 120, 1, 0, 365,
                "3C1A四口 / 单口最高100W PD3.1 / 折叠插脚 / 兼容MacBook与手机",
            ),
            (
                "P003", "MagSlim 磁吸超薄移动电源 10000mAh", "充电配件", 249.0, 65, 1, 0, 365,
                "Qi2 15W磁吸无线充 + 30W有线快充 / 厚度13.8mm / 可上飞机",
            ),
            (
                "P004", "ThunderBolt 4 全功能高速数据线 1.5m", "线材配件", 89.0, 300, 1, 0, 365,
                "40Gbps传输 / 240W快充 / 支持8K视频输出 / 编织抗拉线身",
            ),
            (
                "P005", "KeyCraft 75 Pro 无线三模机械键盘", "外设键鼠", 699.0, 0, 1, 0, 365,
                "全铝机身 / Gasket结构 / 热插拔轴体 / 蓝牙+2.4G+有线三模（当前暂时缺货）",
            ),
            (
                "P006", "PadPro 11英寸平板电脑 256GB", "平板电脑", 3299.0, 15, 1, 1, 365,
                "120Hz OLED屏 / 8核旗舰芯 / 支持手写笔 / 联网激活后不支持7天无理由 / 支持7天价保",
            ),
            (
                "P007", "定制镭雕凯夫拉手机保护壳", "定制配件", 129.0, 50, 0, 0, 90,
                "按买家指定文字激光镭雕定制 / 私人定制商品不支持7天无理由退货 / 90天质保",
            ),
            (
                "P008", "DockMax 11合1 桌面扩展坞", "外设配件", 399.0, 30, 1, 0, 365,
                "双4K HDMI / 千兆网口 / SD+TF双卡槽 / 100W PD供电",
            ),
        ]
        conn.executemany(
            "INSERT INTO products VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", products
        )

        orders = [
            # U001 VIP 老客（4 笔）
            (
                "ORD-1001", "U001", "P002", 1, 199.0, 0.0, 199.0, 0, "",
                "待发货", "上海市浦东新区张江高科技园区科苑路88号", 0,
                _iso_days_ago(0, hours=4), None,
            ),
            (
                "ORD-1002", "U001", "P001", 1, 1999.0, 0.0, 1999.0, 0, "",
                "已签收", "上海市浦东新区张江高科技园区科苑路88号", 1,
                _iso_days_ago(5), _iso_days_ago(3),
            ),
            (
                "ORD-1003", "U001", "P008", 2, 798.0, 100.0, 698.0, 1,
                "赠品：ThunderBolt 4 数据线 x1（价值¥89，全额退货需随包裹退回）",
                "已签收", "上海市浦东新区张江高科技园区科苑路88号", 0,
                _iso_days_ago(3), _iso_days_ago(1),
            ),
            (
                "ORD-1004", "U001", "P006", 1, 3299.0, 0.0, 3299.0, 0, "",
                "已签收", "上海市浦东新区张江高科技园区科苑路88号", 1,
                _iso_days_ago(8), _iso_days_ago(6),
            ),
            # U002 普通新客（5 笔）
            (
                "ORD-1005", "U002", "P003", 1, 249.0, 0.0, 249.0, 0, "",
                "运输中", "北京市海淀区中关村大街27号", 0,
                _iso_days_ago(6), None,
            ),
            (
                "ORD-1006", "U002", "P004", 1, 89.0, 0.0, 89.0, 0, "",
                "已签收", "北京市海淀区中关村大街27号", 0,
                _iso_days_ago(4), _iso_days_ago(2),
            ),
            (
                "ORD-1007", "U002", "P002", 1, 199.0, 0.0, 199.0, 0, "",
                "已签收", "北京市海淀区中关村大街27号", 1,
                _iso_days_ago(15), _iso_days_ago(12),
            ),
            (
                "ORD-1008", "U002", "P007", 1, 129.0, 0.0, 129.0, 0, "",
                "已签收", "北京市海淀区中关村大街27号", 0,
                _iso_days_ago(4), _iso_days_ago(2),
            ),
            (
                "ORD-1009", "U002", "P003", 1, 249.0, 0.0, 249.0, 0, "",
                "已退款", "北京市海淀区中关村大街27号", 0,
                _iso_days_ago(20), _iso_days_ago(18),
            ),
            # U003 高风险账号（2 笔：1 笔激活高价 + 1 笔小额未拆封对照组）
            (
                "ORD-1010", "U003", "P001", 1, 1899.0, 0.0, 1899.0, 0, "",
                "已签收", "深圳市南山区科技园南区高新南一道", 1,
                _iso_days_ago(3), _iso_days_ago(1),
            ),
            (
                "ORD-1011", "U003", "P004", 1, 89.0, 0.0, 89.0, 0, "",
                "已签收", "深圳市南山区科技园南区高新南一道", 0,
                _iso_days_ago(4), _iso_days_ago(2),
            ),
            # U004 企业采购（1 笔过保多件单）
            (
                "ORD-1012", "U004", "P002", 3, 597.0, 0.0, 597.0, 0, "",
                "已签收", "杭州市余杭区文一西路969号", 1,
                _iso_days_ago(405), _iso_days_ago(400),
            ),
        ]
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            orders,
        )

        logistics = [
            ("SF10010001", "ORD-1001", "顺丰速运", "待揽收", _iso_days_ago(0, hours=3), "仓库已完成拣货打包，等待顺丰揽收", 0),
            ("SF10010002", "ORD-1002", "顺丰速运", "已签收", _iso_days_ago(3), "快件已签收，签收人：本人签收", 0),
            ("SF10010003", "ORD-1003", "顺丰速运", "已签收", _iso_days_ago(1), "快件已签收（含赠品独立包装）", 0),
            ("SF10010004", "ORD-1004", "顺丰速运", "已签收", _iso_days_ago(6), "快件已签收，签收人：本人签收", 0),
            ("JD20020005", "ORD-1005", "京东物流", "滞留异常", _iso_days_ago(4), "【异常】快件在【华北分拣中心】停滞超过 96 小时未更新，疑似面单破损", 1),
            ("SF10010006", "ORD-1006", "顺丰速运", "已签收", _iso_days_ago(2), "快件已签收，放置于小区丰巢快递柜", 0),
            ("SF10010007", "ORD-1007", "顺丰速运", "已签收", _iso_days_ago(12), "快件已签收，签收人：前台代收", 0),
            ("SF10010008", "ORD-1008", "顺丰速运", "已签收", _iso_days_ago(2), "快件已签收，签收人：本人签收", 0),
            ("SF10010009", "ORD-1009", "顺丰速运", "已退回", _iso_days_ago(16), "退货包裹仓库已验收入库，已完成退款", 0),
            ("SF10010010", "ORD-1010", "顺丰速运", "已签收", _iso_days_ago(1), "快件已签收，签收人：本人签收", 0),
            ("SF10010011", "ORD-1011", "顺丰速运", "已签收", _iso_days_ago(2), "快件已签收，签收人：本人签收", 0),
            ("SF10010012", "ORD-1012", "顺丰速运", "已签收", _iso_days_ago(400), "快件已签收，签收人：公司行政前台", 0),
        ]
        conn.executemany(
            "INSERT INTO logistics VALUES (?, ?, ?, ?, ?, ?, ?)", logistics
        )

    return db_path


# ---------- 只读查询接口（数据访问层） ----------


def get_user(user_id: str, db_path: Path = DEFAULT_DB_PATH,
             connection: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    with get_connection(db_path, connection) as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else None


def get_user_risk_profile(
    user_id: str, db_path: Path = DEFAULT_DB_PATH, connection: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """仅限后端风控/写操作守卫内部调用，严禁直接返回给 LLM。"""
    user = get_user(user_id, db_path=db_path, connection=connection)
    if not user:
        return {"exists": False, "is_high_risk": True, "return_rate": 1.0}
    return {
        "exists": True,
        "is_high_risk": bool(user["is_high_risk"]),
        "return_rate": float(user["return_rate"]),
        "tier": user["tier"],
    }


def filter_products_sql(
    max_price: float | None = None,
    in_stock_only: bool = False,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """结构化硬过滤（价格、库存 100% 精确，供 Hybrid RAG 第一阶段调用）。"""
    query = "SELECT * FROM products WHERE 1=1"
    params: list[Any] = []
    with get_connection(db_path) as conn:
        if "source" in _table_columns(conn, "products"):
            setting = conn.execute("SELECT value FROM store_settings WHERE key='catalog_source'").fetchone()
            if setting and setting["value"] == "merchant":
                query += " AND source='merchant'"
    if max_price is not None:
        query += " AND price <= ?"
        params.append(max_price)
    if in_stock_only:
        query += " AND stock > 0"
    query += " ORDER BY price ASC"

    with get_connection(db_path) as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def search_products(
    keyword: str = "",
    max_price: float | None = None,
    in_stock_only: bool = False,
    top_k: int = 5,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """对外统一商品搜索入口：委托给 backend.retriever 执行三段式 Hybrid RAG。"""
    from backend import retriever

    result = retriever.retrieve_products_hybrid(
        keyword=keyword,
        max_price=max_price,
        in_stock_only=in_stock_only,
        top_k=top_k,
        db_path=db_path,
    )
    return result["products"]


def list_user_orders(
    user_id: str, db_path: Path = DEFAULT_DB_PATH
) -> list[dict[str, Any]]:
    """只返回当前 user_id 自己的订单摘要。"""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                o.order_id, o.status, o.quantity, o.paid_amount,
                o.coupon_discount, o.has_gift, o.is_activated,
                o.created_at, o.delivered_at,
                p.product_id, p.name AS product_name, p.price AS current_price
            FROM orders o
            JOIN products p ON o.product_id = p.product_id
            WHERE o.user_id = ?
            ORDER BY o.created_at DESC
            """,
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_order_detail(
    order_id: str,
    user_id: str,
    db_path: Path = DEFAULT_DB_PATH,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """强制按 (order_id, user_id) 联合查询，在 SQL 层直接阻断跨用户越权（IDOR）。

    注意：故意不向普通查单结果暴露 users.is_high_risk / return_rate，
    避免大模型在回复买家时不小心说漏嘴内部风控标签！内部风控字段由后续规则/风控层单独读取。
    """
    with get_connection(db_path, connection) as conn:
        row = conn.execute(
            """
            SELECT
                o.*,
                p.name AS product_name,
                p.category,
                p.price AS current_price,
                p.supports_7day_no_reason,
                p.activation_voids_return,
                p.warranty_days,
                l.tracking_no,
                l.carrier,
                l.status AS logistics_status,
                l.last_update AS logistics_last_update,
                l.latest_event AS logistics_latest_event,
                l.is_abnormal AS logistics_is_abnormal
            FROM orders o
            JOIN products p ON o.product_id = p.product_id
            LEFT JOIN logistics l ON o.order_id = l.order_id
            WHERE o.order_id = ? AND o.user_id = ?
            """,
            (order_id.strip().upper(), user_id),
        ).fetchone()
        return dict(row) if row else None
