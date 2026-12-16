from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict

import asyncio
import json
import os


CONTEXT_LIMIT = 4096
SEEN_LIMIT = 10000


def empty_state() -> Dict[str, Any]:
    return {
        "remark": "",
        "user_id": "",
        "token": "",
        "account_id": "",
        "base_url": "https://ilinkai.weixin.qq.com",
        "cursor": "",
        "contexts": OrderedDict(),
        "seen": OrderedDict(),
    }


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.state = empty_state()
        self.lock = asyncio.Lock()

    async def load(self) -> None:
        def read() -> Dict[str, Any]:
            if not self.path.exists():
                return empty_state()
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or not isinstance(value.get("contexts"), dict):
                raise ValueError("微信登录态文件格式无效")
            return {**empty_state(), **value}

        self.state = await asyncio.to_thread(read)
        self.ensure_runtime_collections()

    def ensure_runtime_collections(self) -> None:
        contexts = self.state.get("contexts")
        if not isinstance(contexts, dict):
            raise ValueError("微信登录态 contexts 无效")
        if not isinstance(contexts, OrderedDict):
            self.state["contexts"] = OrderedDict(contexts)
        seen = self.state.get("seen")
        ordered: OrderedDict[str, None] = OrderedDict()
        if isinstance(seen, OrderedDict):
            ordered = seen
        elif isinstance(seen, dict):
            for key in seen:
                ordered[str(key)] = None
                ordered.move_to_end(str(key))
        elif isinstance(seen, list):
            for key in seen:
                text = str(key)
                ordered[text] = None
                ordered.move_to_end(text)
        else:
            raise ValueError("微信登录态 seen 无效")
        while len(ordered) > SEEN_LIMIT:
            ordered.popitem(last=False)
        self.state["seen"] = ordered
        while len(self.state["contexts"]) > CONTEXT_LIMIT:
            self.state["contexts"].popitem(last=False)

    def remember_context(self, user: str, token: str) -> None:
        contexts = self.state["contexts"]
        contexts[user] = token
        contexts.move_to_end(user)
        while len(contexts) > CONTEXT_LIMIT:
            contexts.popitem(last=False)

    def has_seen(self, key: str) -> bool:
        return key in self.state["seen"]

    def mark_seen(self, key: str) -> None:
        seen = self.state["seen"]
        seen[key] = None
        seen.move_to_end(key)
        while len(seen) > SEEN_LIMIT:
            seen.popitem(last=False)

    async def save(self) -> None:
        async with self.lock:
            contexts = self.state.get("contexts")
            seen = self.state.get("seen")
            snapshot = {
                **self.state,
                "contexts": dict(contexts) if isinstance(contexts, dict) else contexts,
                "seen": dict(seen) if isinstance(seen, dict) else list(seen) if isinstance(seen, list) else seen,
            }

            def write() -> None:
                payload = json.dumps(snapshot, ensure_ascii=False)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temp = self.path.with_suffix(".tmp")
                with open(temp, "w", encoding="utf-8") as stream:
                    os.chmod(temp, 0o600)
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, self.path)

            # Finish the atomic write even if the polling task is being stopped.
            task = asyncio.create_task(asyncio.to_thread(write))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def clear(self) -> None:
        self.state = empty_state()
        await self.save()

    async def invalidate(self) -> None:
        """凭证过期保留账号归属和备注，重新扫码时禁止替换成另一个账号。"""
        previous = self.state
        self.state = empty_state()
        for key in ("account_id", "remark", "user_id"):
            self.state[key] = previous[key]
        await self.save()
