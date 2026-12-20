"""MySQL 长期记忆存储层：结构化偏好写入 user_preferences 表。"""

import os
import uuid

import pymysql
from dotenv import load_dotenv
from pymysql.cursors import DictCursor

load_dotenv()

_MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
_MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
_MYSQL_USER = os.getenv("MYSQL_USER", "root")
_MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
_MYSQL_DB = os.getenv("MYSQL_DB", "corecoder")
_MYSQL_CHARSET = os.getenv("MYSQL_CHARSET", "utf8mb4")

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS user_preferences (
    id VARCHAR(64) PRIMARY KEY,
    user_id VARCHAR(128) NOT NULL,
    category VARCHAR(128) NOT NULL,
    content TEXT NOT NULL,
    memory_type VARCHAR(32) NOT NULL DEFAULT 'semantic',
    project_id VARCHAR(128) NOT NULL DEFAULT 'global',
    status VARCHAR(32) NOT NULL DEFAULT 'active',
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_ADD_MEMORY_TYPE_SQL = """
ALTER TABLE user_preferences
ADD COLUMN memory_type VARCHAR(32) NOT NULL DEFAULT 'semantic' AFTER category
"""

_ADD_PROJECT_ID_SQL = """
ALTER TABLE user_preferences
ADD COLUMN project_id VARCHAR(128) NOT NULL DEFAULT 'global' AFTER memory_type
"""

_VALID_MEMORY_TYPES = {"semantic", "procedural"}


class MySQLMemoryDB:
    """结构化用户偏好存储，按 user_id 物理隔离。"""

    def __init__(self):
        self.connection = pymysql.connect(
            host=_MYSQL_HOST,
            port=_MYSQL_PORT,
            user=_MYSQL_USER,
            password=_MYSQL_PASSWORD,
            database=_MYSQL_DB,
            charset=_MYSQL_CHARSET,
            cursorclass=DictCursor,
            autocommit=True,
        )
        self._ensure_schema()

    def _ensure_schema(self):
        """建表，并为第一阶段已创建的表补齐 memory_type 字段。"""
        with self.connection.cursor() as cur:
            cur.execute(_CREATE_TABLE_SQL)
            cur.execute("SHOW COLUMNS FROM user_preferences LIKE 'memory_type'")
            if cur.fetchone() is None:
                cur.execute(_ADD_MEMORY_TYPE_SQL)
            cur.execute("SHOW COLUMNS FROM user_preferences LIKE 'project_id'")
            if cur.fetchone() is None:
                cur.execute(_ADD_PROJECT_ID_SQL)

    def save_preference(
        self,
        user_id: str,
        category: str,
        content: str,
        memory_type: str = "semantic",
        project_id: str = "global",
    ) -> str:
        """插入一条 active 的结构化记忆，返回新记录 ID。"""
        if memory_type not in _VALID_MEMORY_TYPES:
            raise ValueError(f"不支持的 memory_type: {memory_type}")
        preference_id = uuid.uuid4().hex
        with self.connection.cursor() as cur:
            cur.execute(
                "INSERT INTO user_preferences "
                "(id, user_id, category, content, memory_type, project_id, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'active')",
                (
                    preference_id,
                    user_id,
                    category,
                    content,
                    memory_type,
                    project_id or "global",
                ),
            )
        return preference_id

    def get_active_preferences(self, user_id: str) -> list[dict]:
        """查询该用户所有 status='active' 的偏好。"""
        with self.connection.cursor() as cur:
            cur.execute(
                "SELECT id, user_id, category, content, memory_type, project_id, "
                "status, updated_at "
                "FROM user_preferences "
                "WHERE user_id=%s AND status='active' "
                "ORDER BY updated_at DESC",
                (user_id,),
            )
            return cur.fetchall()

    def get_preference_by_id(self, preference_id: str) -> dict | None:
        """按 ID 查询单条结构化记忆，供删除前做归属校验。"""
        with self.connection.cursor() as cur:
            cur.execute(
                "SELECT id, user_id, category, content, memory_type, project_id, "
                "status, updated_at "
                "FROM user_preferences WHERE id=%s",
                (preference_id,),
            )
            return cur.fetchone()

    def save_preferences(self, user_id: str, memories: list[dict]) -> list[str]:
        """批量插入结构化记忆，并返回新记录 ID 列表。"""
        if not memories:
            return []

        rows = []
        new_ids = []
        for memory in memories:
            memory_type = str(memory.get("memory_type", "")).strip().lower()
            category = str(memory.get("category") or memory_type).strip()
            content = str(memory.get("content", "")).strip()
            project_id = str(memory.get("project_id") or "global").strip()
            if memory_type not in _VALID_MEMORY_TYPES:
                raise ValueError(f"不支持的 memory_type: {memory_type}")
            if not content:
                raise ValueError("合并后的记忆内容不能为空")

            preference_id = uuid.uuid4().hex
            new_ids.append(preference_id)
            rows.append(
                (
                    preference_id,
                    user_id,
                    category,
                    content,
                    memory_type,
                    project_id or "global",
                )
            )

        with self.connection.cursor() as cur:
            cur.executemany(
                "INSERT INTO user_preferences "
                "(id, user_id, category, content, memory_type, project_id, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'active')",
                rows,
            )
        return new_ids

    def deactivate_preference(self, preference_id: str) -> bool:
        """将指定记录 status 改为 inactive，返回是否影响行数。"""
        with self.connection.cursor() as cur:
            affected = cur.execute(
                "UPDATE user_preferences SET status='inactive', updated_at=NOW() "
                "WHERE id=%s",
                (preference_id,),
            )
            return affected > 0

    def close(self):
        """关闭 MySQL 连接。"""
        try:
            self.connection.close()
        except Exception:
            pass
