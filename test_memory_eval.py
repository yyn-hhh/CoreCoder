"""长期记忆系统专项评测。

使用真实 MySQL 和本地 Qdrant，但用确定性替身替代大模型嵌入与冲突判定，
因此运行过程不会访问任何外部模型服务。
"""

import traceback

from dotenv import load_dotenv

from corecoder.tools.memory_db import MySQLMemoryDB
from corecoder.tools.memory_tool import MemoryManager

load_dotenv()

TEST_USER = "test_user_eval"
PROJECT_A = "project_A"
PROJECT_B = "project_B"
_VECTOR_SIZE = 1024


def _axis_vector(axis: int) -> list[float]:
    """构造 1024 维单位向量，模拟可重复的 BGE-M3 嵌入结果。"""
    vector = [0.0] * _VECTOR_SIZE
    vector[axis] = 1.0
    return vector


def _fake_embed(text: str) -> list[float]:
    """按测试语义返回稳定向量，不调用真实嵌入模型。"""
    if "除以零" in text or "除零" in text:
        return _axis_vector(0)
    if "网络请求" in text or "网络" in text:
        return _axis_vector(1)
    return _axis_vector(2)


def _fake_conflict_checks(
    new_contents: list[str],
    old_contents: list[dict],
) -> list[dict]:
    """为评测提供确定性的批量冲突判定，替代真实 LLM。"""
    results = []
    for new_content in new_contents:
        decision = {
            "new_content": new_content,
            "status": "UNRELATED",
            "conflict_id": "",
        }
        for old_memory in old_contents:
            old_content = str(old_memory.get("content", ""))
            old_id = str(old_memory.get("id", ""))
            if new_content == old_content:
                decision = {
                    "new_content": new_content,
                    "status": "DUPLICATE",
                    "conflict_id": old_id,
                }
                break
            if "偏好用中文" in new_content and "偏好用英文" in old_content:
                decision = {
                    "new_content": new_content,
                    "status": "CONFLICT",
                    "conflict_id": old_id,
                }
                break
        results.append(decision)
    return results


def _install_offline_stubs(manager: MemoryManager):
    """安装离线嵌入和冲突判定替身，确保测试不会调用真实大模型。"""
    manager._embed = _fake_embed
    manager._check_memory_conflicts = _fake_conflict_checks


def _cleanup_test_data(db: MySQLMemoryDB, manager: MemoryManager):
    """清理测试用户残留的 MySQL 和 Qdrant 数据。"""
    with db.connection.cursor() as cur:
        cur.execute(
            "DELETE FROM user_preferences WHERE user_id=%s",
            (TEST_USER,),
        )

    if not getattr(manager, "_available", False):
        return

    offset = None
    while True:
        points, next_offset = manager.qdrant.scroll(
            collection_name="long_term_memory",
            limit=100,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        point_ids = [
            point.id
            for point in points
            if (point.payload or {}).get("user_id") == TEST_USER
        ]
        if point_ids:
            manager.qdrant.delete(
                collection_name="long_term_memory",
                points_selector=point_ids,
            )
        if next_offset is None:
            break
        offset = next_offset


def _run_case(name: str, test_fn) -> bool:
    """执行单个用例并打印结果，异常不会中断后续用例。"""
    try:
        test_fn()
        print(f"✅ [通过] {name}")
        return True
    except Exception:
        print(f"❌ [失败] {name}")
        traceback.print_exc()
        return False


def main():
    db = None
    manager_a = None
    manager_b = None
    passed = 0
    failed = 0

    try:
        db = MySQLMemoryDB()
        manager_a = MemoryManager(
            api_key="offline-eval",
            base_url="http://unused",
            user_id=TEST_USER,
            project_id=PROJECT_A,
        )
        manager_b = MemoryManager(
            api_key="offline-eval",
            base_url="http://unused",
            user_id=TEST_USER,
            project_id=PROJECT_B,
        )

        _install_offline_stubs(manager_a)
        _install_offline_stubs(manager_b)
        _cleanup_test_data(db, manager_a)

        def case_project_isolation():
            assert manager_a.save_memory(
                {
                    "memory_type": "semantic",
                    "content": "EVAL_TEST_A 只在项目 A 可见",
                    "confidence": 0.99,
                }
            )

            recalled = manager_b.recall_memory(
                TEST_USER,
                "EVAL_TEST_A 项目记忆",
                PROJECT_B,
            )
            assert "EVAL_TEST_A" not in recalled

            summary = manager_b.get_memory_summary(TEST_USER, PROJECT_B)
            assert "EVAL_TEST_A" not in summary

        def case_conflict_soft_delete():
            assert manager_a.save_memory(
                {
                    "memory_type": "procedural",
                    "content": "偏好用英文",
                    "confidence": 0.99,
                }
            )

            english_rows = [
                row
                for row in db.get_active_preferences(TEST_USER)
                if row["memory_type"] == "procedural"
                and row["content"] == "偏好用英文"
            ]
            assert len(english_rows) == 1
            old_id = english_rows[0]["id"]

            assert manager_a.save_memory(
                {
                    "memory_type": "procedural",
                    "content": "偏好用中文",
                    "confidence": 0.99,
                }
            )

            active_procedural = [
                row
                for row in db.get_active_preferences(TEST_USER)
                if row["memory_type"] == "procedural"
            ]
            assert len(active_procedural) == 1
            assert active_procedural[0]["content"] == "偏好用中文"

            old_record = db.get_preference_by_id(old_id)
            assert old_record is not None
            assert old_record["status"] == "inactive"

        def case_episodic_recall_threshold():
            assert manager_a.save_memory(
                {
                    "memory_type": "episodic",
                    "content": "上次因为除以零报错了",
                    "confidence": 0.99,
                }
            )

            related = manager_a.recall_memory(
                TEST_USER,
                "测试除以零的代码",
                PROJECT_A,
            )
            assert "除以零" in related

            unrelated = manager_a.recall_memory(
                TEST_USER,
                "完全无关的网络请求代码",
                PROJECT_A,
            )
            assert "除以零" not in unrelated

        cases = [
            ("跨项目物理隔离（防污染）", case_project_isolation),
            ("记忆冲突与软删除覆盖（防精神分裂）", case_conflict_soft_delete),
            ("情节记忆召回与阈值过滤（防噪音）", case_episodic_recall_threshold),
        ]
        for name, test_fn in cases:
            if _run_case(name, test_fn):
                passed += 1
            else:
                failed += 1

        print(f"[Memory Eval] 总体用例: {len(cases)}, 通过: {passed}, 失败: {failed}")
        if failed:
            raise SystemExit(1)
    finally:
        if db is not None and manager_a is not None:
            try:
                _cleanup_test_data(db, manager_a)
            finally:
                manager_a.close()
        if manager_b is not None:
            manager_b.close()
        if db is not None:
            db.close()


if __name__ == "__main__":
    main()
