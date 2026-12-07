"""Redis 会话管理：把 Agent 对话上下文从单机内存剥离到 Redis。"""

import json
import os

from dotenv import load_dotenv
from redis import Redis
from redis.exceptions import RedisError

load_dotenv()

_REDIS_URL = os.getenv("REDIS_URL")
_REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
_REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
_REDIS_DB = int(os.getenv("REDIS_DB", "1"))
_REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None
_REDIS_TTL_SECONDS = int(os.getenv("REDIS_TTL_SECONDS", "86400"))
_SESSION_KEY_PREFIX = "corecoder:session:"


class SessionManager:
    """按 session_id 在 Redis 中保存/读取对话上下文。"""

    def __init__(self, user_id: str = "default_user"):
        self.user_id = user_id if user_id else "default_user"
        # 本地模式：未配置 REDIS_HOST 时仅使用内存上下文 + 磁盘 save_session
        self.is_redis_mode = bool(os.getenv("REDIS_HOST"))
        if _REDIS_URL:
            self.client = Redis.from_url(_REDIS_URL, decode_responses=True)
        else:
            self.client = Redis(
                host=_REDIS_HOST,
                port=_REDIS_PORT,
                db=_REDIS_DB,
                password=_REDIS_PASSWORD,
                decode_responses=True,
            )

    def _key(self, session_id: str) -> str:
        # 多租户隔离：Key 必须包含 user_id，避免 session_id 冲突导致越权访问
        return f"{_SESSION_KEY_PREFIX}{self.user_id}:{session_id}"

    def save_messages(self, session_id: str, messages: list):
        """将上下文序列化为 JSON 存入 Redis，并设置 TTL 过期时间。"""
        if not session_id:
            return
        payload = json.dumps(messages, ensure_ascii=False)
        self.client.set(self._key(session_id), payload, ex=_REDIS_TTL_SECONDS)

    def load_messages(self, session_id: str) -> list:
        """按 session_id 读取历史上下文；不存在或损坏时返回空列表。"""
        if not session_id:
            return []
        raw = self.client.get(self._key(session_id))
        if raw is None:
            return []
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except (json.JSONDecodeError, TypeError):
            print(f"[SessionManager] 会话 {session_id} 数据损坏，返回空上下文")
            return []

    def delete_session(self, session_id: str):
        """删除指定会话，用于 /reset 或任务结束后清理。"""
        if session_id:
            self.client.delete(self._key(session_id))

    def close(self):
        try:
            self.client.close()
        except RedisError as e:
            print(f"[SessionManager] 关闭 Redis 连接失败: {e}")
