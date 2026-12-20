"""验证 MySQLMemoryDB 的连接与三个基础方法。"""

import uuid

from corecoder.tools.memory_db import MySQLMemoryDB
from dotenv import load_dotenv
load_dotenv()

def main():
    user_id = f"test_memory_{uuid.uuid4().hex[:8]}"
    try:
        db = MySQLMemoryDB()
    except Exception as exc:
        print(f"MySQL 连接失败: {exc}")
        raise SystemExit(1)

    try:
        print("MySQL 连接成功")

        id1 = db.save_preference(
            user_id,
            "framework",
            "偏好 Python 生态",
            memory_type="semantic",
            project_id="test-project",
        )
        id2 = db.save_preference(
            user_id,
            "style",
            "偏好 Google 风格 Docstring",
            memory_type="procedural",
            project_id="global",
        )
        batch_ids = db.save_preferences(
            user_id,
            [
                {
                    "memory_type": "semantic",
                    "category": "framework",
                    "content": "项目统一使用 Python 3.10",
                    "project_id": "test-project",
                },
                {
                    "memory_type": "procedural",
                    "category": "report",
                    "content": "审查报告优先列高危问题",
                    "project_id": "global",
                },
            ],
        )

        active = db.get_active_preferences(user_id)
        print(f"保存 {2 + len(batch_ids)} 条，active={len(active)}")
        assert len(active) >= 4
        assert any(row["id"] == id1 for row in active)
        assert any(row["id"] == id2 for row in active)
        assert all(any(row["id"] == batch_id for row in active) for batch_id in batch_ids)
        assert {row["memory_type"] for row in active} >= {"semantic", "procedural"}
        assert {row["project_id"] for row in active} >= {"test-project", "global"}

        ok = db.deactivate_preference(id1)
        active_after = db.get_active_preferences(user_id)
        print(f"deactivate={ok}，active 剩余={len(active_after)}")
        assert ok
        assert not any(row["id"] == id1 for row in active_after)
        assert any(row["id"] == id2 for row in active_after)

        print("✅ memory_db 三个方法验证通过")
    finally:
        with db.connection.cursor() as cur:
            cur.execute("DELETE FROM user_preferences WHERE user_id=%s", (user_id,))
        db.close()


if __name__ == "__main__":
    main()
