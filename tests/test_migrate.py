"""migrate.py 的端到端校验。

覆盖四类场景：
  1. 从 v0（无 schema_version 表、文件不存在）执行到 CURRENT_SCHEMA_VERSION；
  2. 重复调用幂等：第二次不应再跑任何脚本、版本号不变；
  3. 任意 .sql 执行失败 → MigrationError（不静默跳过）+ 事务回滚；
  4. schema_version 落盘：version 行存在、applied_at 是合法 ISO 8601 UTC。
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterator

import pytest

from icu_polypharmacy_timeline import migrate as mig


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def fresh_db(tmp_path: Path) -> Path:
    """空 SQLite DB 路径；文件由 migrate() 自身创建。"""
    return tmp_path / "icu.sqlite3"


@pytest.fixture()
def override_migrations_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """隔离的 migrations/ 目录；测试可向其中放任意脚本。

    真实项目里的 ``migrations/`` 不被覆盖：测试结束后 ``monkeypatch`` 自动撤销环境变量。
    """
    md = tmp_path / "migrations"
    md.mkdir()
    monkeypatch.setenv("IPM_MIGRATIONS_DIR", str(md))
    return md


def _write_minimal_0001(md: Path) -> None:
    """最小可用的 0001 脚本：1 张表 + 1 条记录可写。

    不复刻完整业务 schema——本测试只关心 migrate.py 的版本/事务/失败语义。
    """
    (md / "0001_init.sql").write_text(
        """
        CREATE TABLE IF NOT EXISTS ping (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            marker TEXT NOT NULL
        );
        """,
        encoding="utf-8",
    )


def _write_broken_sql(md: Path) -> None:
    """含语法错误的 0001 脚本，用于触发 MigrationError。"""
    (md / "0001_init.sql").write_text(
        "CREATE TABLE broken (this is not valid sql;",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1) 从 v0 升级到 CURRENT_SCHEMA_VERSION
# ---------------------------------------------------------------------------


def test_migrate_from_v0_succeeds(fresh_db: Path, override_migrations_dir: Path) -> None:
    """空 DB（无 schema_version 表）+ 完整 0001+0002 脚本 → 升级到 v2。"""
    _write_minimal_0001(override_migrations_dir)
    (override_migrations_dir / "0002_extra_index.sql").write_text(
        "CREATE INDEX IF NOT EXISTS idx_ping_marker ON ping(marker);",
        encoding="utf-8",
    )

    # 期望：migrate() 内部根据文件名 0001/0002 升序应用，并把 version 写为 2
    # (CURRENT_SCHEMA_VERSION 默认为 2)
    end_version = mig.migrate(fresh_db, target_version=2)
    assert end_version == 2, f"期望升级到 2，实际 {end_version}"

    conn = sqlite3.connect(str(fresh_db))
    try:
        # schema_version 表存在且为 2
        row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        assert row is not None
        assert int(row[0]) == 2

        # 应用了 0001：ping 表可写
        conn.execute("INSERT INTO ping (marker) VALUES ('ok')")
        # 应用了 0002：idx_ping_marker 索引存在
        idx_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_ping_marker'"
        ).fetchall()
        assert idx_rows, "0002 的索引未生效"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2) 重复调用幂等
# ---------------------------------------------------------------------------


def test_migrate_idempotent(fresh_db: Path, override_migrations_dir: Path) -> None:
    """第二次 migrate() 不应再触发任何脚本、version 仍为 2。"""
    _write_minimal_0001(override_migrations_dir)
    (override_migrations_dir / "0002_extra_index.sql").write_text(
        "CREATE INDEX IF NOT EXISTS idx_ping_marker ON ping(marker);",
        encoding="utf-8",
    )

    first = mig.migrate(fresh_db, target_version=2)
    second = mig.migrate(fresh_db, target_version=2)
    assert first == 2 and second == 2

    # 落 applied_at：第二次不应破坏第一行（INSERT OR REPLACE 仅写一次）
    conn = sqlite3.connect(str(fresh_db))
    try:
        rows = conn.execute("SELECT version, applied_at FROM schema_version").fetchall()
        assert len(rows) == 1, f"schema_version 应只有 1 行，实际 {len(rows)}"
        version, applied_at = rows[0]
        assert int(version) == 2
        # 必须是 ISO 8601 UTC（Z 结尾）
        assert applied_at.endswith("Z")
        datetime.strptime(applied_at, "%Y-%m-%dT%H:%M:%SZ")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3) 失败 → MigrationError（事务回滚、不静默）
# ---------------------------------------------------------------------------


def test_migration_failure_raises_migration_error(
    fresh_db: Path, override_migrations_dir: Path
) -> None:
    """0001 脚本语法错 → 抛 MigrationError + version 不前进。"""
    _write_broken_sql(override_migrations_dir)

    with pytest.raises(mig.MigrationError) as exc_info:
        mig.migrate(fresh_db, target_version=2)
    # 错误信息应含文件名前缀，便于排查
    assert "0001_init.sql" in str(exc_info.value), str(exc_info.value)

    # schema_version 应仍为 0（事务回滚 + 我们没写入）
    conn = sqlite3.connect(str(fresh_db))
    try:
        row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        # 注意：init_schema_version 自身会确保 schema_version 表存在，
        # 但 version 行不会被写（_record_version 仅在 v>0 时写）。
        assert row is None, f"失败时不应有 version 行，实际 {row}"
    finally:
        conn.close()


def test_migration_partial_failure_rolls_back(
    fresh_db: Path, override_migrations_dir: Path
) -> None:
    """0001 成功 → 0002 失败：version 不应前进到 1（事务回滚到 0）。"""
    _write_minimal_0001(override_migrations_dir)
    (override_migrations_dir / "0002_broken.sql").write_text(
        "CREATE TABLE oops (this is also bad sql",
        encoding="utf-8",
    )

    with pytest.raises(mig.MigrationError):
        mig.migrate(fresh_db, target_version=2)

    # 失败后整段回滚——schema_version 应仍无 version 行
    conn = sqlite3.connect(str(fresh_db))
    try:
        row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        assert row is None, f"部分失败后不应记录 version，实际 {row}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4) schema_version 落盘
# ---------------------------------------------------------------------------


def test_schema_version_persists(
    fresh_db: Path, override_migrations_dir: Path
) -> None:
    """迁移后 schema_version 表有合法 version + applied_at。"""
    _write_minimal_0001(override_migrations_dir)
    (override_migrations_dir / "0002_extra_index.sql").write_text(
        "CREATE INDEX IF NOT EXISTS idx_ping_marker ON ping(marker);",
        encoding="utf-8",
    )

    mig.migrate(fresh_db, target_version=2)

    conn = sqlite3.connect(str(fresh_db))
    try:
        # schema_version 表结构
        cols = conn.execute("PRAGMA table_info(schema_version)").fetchall()
        col_names = {row[1] for row in cols}
        assert "version" in col_names
        assert "applied_at" in col_names

        rows = conn.execute(
            "SELECT version, applied_at FROM schema_version"
        ).fetchall()
        assert len(rows) == 1
        version, applied_at = rows[0]
        assert int(version) == 2

        # applied_at 是合法 ISO 8601 Z 结尾
        assert applied_at.endswith("Z"), applied_at
        parsed = datetime.strptime(applied_at, "%Y-%m-%dT%H:%M:%SZ")
        # 与当前 UTC 时间差应 < 5 分钟（避免时钟漂移或随机时间）
        now = datetime.utcnow()
        assert abs((now - parsed).total_seconds()) < 300, (
            f"applied_at {applied_at} 与 now {now.isoformat()}Z 差距过大"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 附加：拒绝降级
# ---------------------------------------------------------------------------


def test_migrate_rejects_downgrade(
    fresh_db: Path, override_migrations_dir: Path
) -> None:
    """DB schema_version 已 2，target_version=1 → MigrationError。"""
    _write_minimal_0001(override_migrations_dir)
    (override_migrations_dir / "0002_extra_index.sql").write_text(
        "CREATE INDEX IF NOT EXISTS idx_ping_marker ON ping(marker);",
        encoding="utf-8",
    )

    mig.migrate(fresh_db, target_version=2)
    with pytest.raises(mig.MigrationError) as exc_info:
        mig.migrate(fresh_db, target_version=1)
    assert "降级" in str(exc_info.value) or "高于" in str(exc_info.value), (
        str(exc_info.value)
    )
