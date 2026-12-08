"""backend/config.py — 商家动态策略配置（Fail-Closed 默认零资金权限）。

设计原则（对齐 DESIGN.md v1.1）：
- 默认所有涉及真金白银的自动执行额度均为 ¥0.00（AI 无权擅自退款/退价保/发券）；
- 商家可在运行时按信任度逐步放权（Progressive Trust），改配置即时生效，无需改代码。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
import sqlite3
import math
from typing import Any

from backend import db


@dataclass(frozen=True)
class MerchantPolicyConfig:
    auto_refund_limit: float = 0.0            # 默认 ¥0：退货退款必须人工审批
    auto_price_protection_limit: float = 0.0  # 默认 ¥0：7 天价保退差必须人工审批
    auto_coupon_limit: float = 0.0            # 默认 ¥0：发安抚券必须先由商家开启额度
    high_risk_always_manual: bool = True      # 高风险账号无视额度始终强制人工审批
    return_window_days: int = 7
    promo_threshold: float = 500.0
    promo_discount: float = 100.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_FLOAT_FIELDS = {
    "auto_refund_limit",
    "auto_price_protection_limit",
    "auto_coupon_limit",
    "promo_threshold",
    "promo_discount",
}
_INT_FIELDS = {"return_window_days"}
_BOOL_FIELDS = {"high_risk_always_manual"}
_ALLOWED_FIELDS = _FLOAT_FIELDS | _INT_FIELDS | _BOOL_FIELDS


def _ensure_settings_table(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS store_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )


def get_policy_config(db_path: Path = db.DEFAULT_DB_PATH,
                      connection: sqlite3.Connection | None = None) -> MerchantPolicyConfig:
    """读取当前商家动态策略配置；未配置项全部回退到最安全的 Fail-Closed 默认值。"""
    if connection is None:
        _ensure_settings_table(db_path)
    defaults = MerchantPolicyConfig().to_dict()

    with db.get_connection(db_path, connection) as conn:
        rows = conn.execute("SELECT key, value FROM store_settings").fetchall()

    for row in rows:
        key, raw_val = row["key"], row["value"]
        if key in _FLOAT_FIELDS:
            defaults[key] = float(raw_val)
        elif key in _INT_FIELDS:
            defaults[key] = int(raw_val)
        elif key in _BOOL_FIELDS:
            defaults[key] = raw_val.strip().lower() in ("1", "true", "yes")

    return MerchantPolicyConfig(**defaults)


def update_policy_config(
    db_path: Path = db.DEFAULT_DB_PATH,
    **updates: Any,
) -> MerchantPolicyConfig:
    """运行时动态更新商家策略配置并落库持久化。"""
    _ensure_settings_table(db_path)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    normalized: list[tuple[str, str, str]] = []
    current = get_policy_config(db_path)
    proposed_threshold = float(updates.get("promo_threshold", current.promo_threshold))
    proposed_discount = float(updates.get("promo_discount", current.promo_discount))
    if not math.isfinite(proposed_threshold) or not math.isfinite(proposed_discount) or proposed_threshold <= 0 or not 0 <= proposed_discount < proposed_threshold:
        raise ValueError("满减金额必须低于正数满减门槛")
    for key, val in updates.items():
        if key not in _ALLOWED_FIELDS:
            raise ValueError(f"不支持的策略配置项：{key}")
        if key in _FLOAT_FIELDS:
            num = float(val)
            if not math.isfinite(num) or num < 0:
                raise ValueError(f"策略额度 {key} 不能为负数：{num}")
            if key == "promo_threshold" and num <= 0:
                raise ValueError("满减门槛必须大于零")
            normalized.append((key, f"{num:.2f}", now))
        elif key in _INT_FIELDS:
            if isinstance(val, bool) or int(val) != float(val) or not 1 <= int(val) <= 365:
                raise ValueError("退货天数须为 1 至 365 的整数")
            normalized.append((key, str(int(val)), now))
        elif key in _BOOL_FIELDS:
            if not isinstance(val, bool):
                raise ValueError(f"{key} 须为布尔值")
            normalized.append((key, "true" if val else "false", now))

    with db.get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO store_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            normalized,
        )

    return get_policy_config(db_path=db_path)
