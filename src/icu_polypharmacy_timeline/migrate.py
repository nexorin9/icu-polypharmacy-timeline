"""SQLite schema migration utilities.

提供 ``init_schema_version`` 与 ``migrate`` 两类能力：

- ``init_schema_version(db_path)`` —— 确保 ``schema_version`` 表存在并返回当前版本。
  首次启动（v0）的数据库中该表不存在；本函数幂等创建，**不会**触发任何业务表初始化。
- ``migrate(db_path, target_version)`` —— 扫描 ``migrations/*.sql`` 升序执行；
  每个 .sql 文件按完整事务应用；任一脚本抛错即回滚并抛 :class:`MigrationError`，
  **不静默跳过**。target_version 不允许负数；DB 已有版本严格大于 target_version
  时也抛 :class:`MigrationError`（避免静默降级）。

schema_version 表结构（单行 ``PRIMARY KEY``，version 整数 + 写入时间）：

    CREATE TABLE schema_version (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    );

业务表（4 张）+ audit_log + 索引 + 触发器均在 ``migrations/0001_init.sql`` 内创建；
后续变更（如 0002_add_event_order.sql）独立成文、不修改历史脚本，保证升级路径可重现。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class MigrationError(RuntimeError):
    """schema 迁移失败。

    不被任何调用方吞掉；web 启动 / CLI 入口应当把它当作 fatal 处理。
    """


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# 与 migrations/ 目录一一对应；本轮代码基线 schema 版本 = 2
CURRENT_SCHEMA_VERSION: int = 2

# schema_version 表 DDL；不依赖 migrations/ 内的脚本——它必须先于迁移存在，
# 否则无法记录"已应用到的版本号"。
_SCHEMA_VERSION_DDL: str = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
"""


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """UTC ISO 8601，秒级精度，结尾 'Z' 显式标注。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _migrations_dir() -> Path:
    """定位 migrations/ 目录，**优先**以当前包所在文件为锚点。

    支持两种调用形态：
    - ``import icu_polypharmacy_timeline.migrate`` ： ``__file__`` 指向包内文件。
    - ``python -m icu_polypharmacy_timeline.migrate``：同上。
    - 测试在临时目录运行：允许通过环境变量 ``IPM_MIGRATIONS_DIR`` 覆盖。
    """
    override = os.environ.get("IPM_MIGRATIONS_DIR")
    if override:
        return Path(override).resolve()
    here = Path(__file__).resolve().parent
    # src/icu_polypharmacy_timeline/migrate.py → ../../../migrations
    candidate = here.parent.parent.parent / "migrations"
    return candidate.resolve()


def _list_migration_files(migrations_dir: Path) -> List[Path]:
    """返回 migrations_dir 下所有 *.sql 升序排列的列表。

    命名约束：``NNNN_*.sql``，N 为十进制数字；非 *.sql 文件与隐藏文件被忽略。
    """
    if not migrations_dir.is_dir():
        raise MigrationError(f"migrations 目录不存在: {migrations_dir}")
    files = sorted(
        p for p in migrations_dir.iterdir()
        if p.is_file() and p.suffix == ".sql" and not p.name.startswith(".")
    )
    return files


def _file_version_from_name(path: Path) -> int:
    """从文件名提取版本号（NNNN_*.sql → NNNN）。解析失败抛 MigrationError。"""
    stem = path.stem  # 0001_init
    head = stem.split("_", 1)[0]
    if not head.isdigit():
        raise MigrationError(
            f"迁移文件名 {path.name!r} 不符合 NNNN_*.sql 规范；无法提取版本号"
        )
    return int(head)


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------


def init_schema_version(db_path: str | os.PathLike[str]) -> int:
    """确保 ``schema_version`` 表存在，返回当前版本。

    业务表（4 张）+ audit_log + 索引 + 触发器**不**在本函数中创建——
    那是 ``migrate()`` 的职责。本函数只保证 "version 容器" 就绪，
    供 ``migrate()`` 在 BEGIN 前查询当前版本。

    Returns:
        int: 数据库当前 ``schema_version``；首次启动（v0）返回 ``0``。
    """
    db_path_str = str(db_path)
    # ensure parent dir exists (silent mkdir; web 启动时常 db_path 是相对路径)
    parent = Path(db_path_str).parent
    if str(parent) and not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path_str)
    try:
        conn.executescript(_SCHEMA_VERSION_DDL)
        conn.commit()
        # 取最大 version（多行可能由历史 bug 残留；MAX 是最保守的选择）
        row = conn.execute(
            "SELECT MAX(version) FROM schema_version"
        ).fetchone()
        if row is None or row[0] is None:
            return 0
        return int(row[0])
    finally:
        conn.close()


def _record_version(conn: sqlite3.Connection, version: int) -> None:
    """将 version 写入 schema_version；保持**单行**不变量。

    策略：先 DELETE 全表，再 INSERT 单行。比 ``INSERT OR REPLACE`` 可靠
    （SQLite 中 INTEGER PRIMARY KEY 与 ROWID 别名在并发事务里偶尔有边角行为）。

    Args:
        version: 0 表示 "未升级"；本函数不写 0 行（保持 schema_version 表为空）。
    """
    if version <= 0:
        return
    conn.execute("DELETE FROM schema_version")
    conn.execute(
        "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
        (version, _now_iso()),
    )


def migrate(
    db_path: str | os.PathLike[str],
    target_version: Optional[int] = None,
) -> int:
    """按顺序执行 migrations/*.sql 把数据库升级到 ``target_version``。

    流程：
        1. ``init_schema_version(db_path)`` 保证 version 容器就绪；
        2. 列出 ``migrations/`` 下 ``NNNN_*.sql`` 并升序排序；
        3. 跳过所有 ``file_version <= current_version`` 的脚本；
        4. 对 ``current_version < file_version <= target_version`` 的脚本：
           在一个显式事务里 ``executescript``，失败立即 rollback 并抛 :class:`MigrationError`；
           成功后 ``INSERT OR REPLACE schema_version``。
        5. 返回升级后的版本号。

    Args:
        db_path: SQLite 文件路径；首次启动允许文件不存在（自动创建）。
        target_version: 目标版本；``None`` 时按 :data:`CURRENT_SCHEMA_VERSION` 处理。
                        **不允许**负数；**不允许**小于 current_version（防降级）。

    Returns:
        int: 升级完成后的 schema_version。

    Raises:
        MigrationError: 任何阶段失败、文件命名不规范、目标版本越界。
    """
    if target_version is None:
        target_version = CURRENT_SCHEMA_VERSION
    if target_version < 0:
        raise MigrationError(f"target_version 不可为负: {target_version}")

    db_path_str = str(db_path)
    current_version = init_schema_version(db_path_str)

    if current_version > target_version:
        raise MigrationError(
            f"DB schema_version={current_version} 已高于 target_version={target_version}，"
            f"拒绝降级"
        )

    if current_version == target_version:
        logger.info(
            "migrate: DB schema_version=%d 已为目标版本，跳过迁移", current_version
        )
        return current_version

    migrations_dir = _migrations_dir()
    files = _list_migration_files(migrations_dir)
    if not files:
        raise MigrationError(
            f"migrations 目录 {migrations_dir} 下未发现任何 .sql 脚本"
        )

    # 待执行：version in (current, target_version]
    pending: List[tuple[int, Path]] = []
    for p in files:
        v = _file_version_from_name(p)
        if current_version < v <= target_version:
            pending.append((v, p))

    if not pending:
        # 没有 0001 等基础脚本（但 current_version==0）属于异常
        if current_version == 0:
            raise MigrationError(
                f"DB schema_version=0 但 migrations/ 下没有可执行的基础脚本 "
                f"(<={target_version})"
            )
        # current_version > 0 但新代码没有更高脚本：留作幂等返回
        logger.info(
            "migrate: 目标版本 %d 不需要新脚本（DB 已 %d）", target_version, current_version
        )
        return current_version

    conn = sqlite3.connect(db_path_str)
    # 保持默认 isolation_level（deferred 事务）；
    # executescript 在此模式下不会提交 BEGIN 的事务，可以把多个脚本包在单事务内。
    try:
        # **全有或全无**：把所有待执行脚本包在一个事务里。
        # 任意一个失败 → ROLLBACK → DB 回到 current_version → 不会"半升级"。
        applied_max = current_version
        conn.execute("BEGIN")
        for v, path in pending:
            logger.info("migrate: 应用 %s (version=%d)", path.name, v)
            sql_text = path.read_text(encoding="utf-8")
            try:
                conn.executescript(sql_text)
            except sqlite3.Error as exc:
                # 失败立即 ROLLBACK（不是部分提交），不静默
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise MigrationError(
                    f"迁移 {path.name} 失败: {type(exc).__name__}: {exc}"
                ) from exc
            applied_max = v

        # 所有脚本都跑完后再写 version，保证单行不变量
        try:
            _record_version(conn, applied_max)
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise MigrationError(
                f"写入 schema_version 失败: {type(exc).__name__}: {exc}"
            ) from exc

        logger.info(
            "migrate: 完成 current=%d -> %d (applied_max=%d)",
            current_version,
            target_version,
            applied_max,
        )
        return applied_max
    finally:
        conn.close()


__all__ = [
    "MigrationError",
    "CURRENT_SCHEMA_VERSION",
    "init_schema_version",
    "migrate",
]
