"""텍스트 입력 기반 세션(타자연습·필사·내용추가)의 중복 실행 방지와 `탈출` 연동."""

import asyncio
from dataclasses import dataclass


@dataclass
class _SessionEntry:
    group: str
    escape_event: asyncio.Event | None


class SessionManager:
    """유저별 활성 텍스트 입력 세션을 중앙에서 관리한다."""

    def __init__(self) -> None:
        self._sessions: dict[str, _SessionEntry] = {}

    def has_active(self, user_id: str, group: str | None = None) -> bool:
        entry = self._sessions.get(str(user_id))
        if entry is None:
            return False
        if group is not None:
            return entry.group == group
        return True

    def start(
        self,
        user_id: str,
        group: str = "text",
        *,
        escapable: bool = True,
    ) -> asyncio.Event | None:
        uid = str(user_id)
        event = asyncio.Event() if escapable else None
        self._sessions[uid] = _SessionEntry(group=group, escape_event=event)
        return event

    def finish(
        self,
        user_id: str,
        *,
        group: str | None = None,
        event: asyncio.Event | None = None,
    ) -> None:
        uid = str(user_id)
        entry = self._sessions.get(uid)
        if entry is None:
            return
        if group is not None and entry.group != group:
            return
        if event is not None and entry.escape_event is not event:
            return
        self._sessions.pop(uid, None)

    def request_escape(self, user_id: str) -> bool:
        entry = self._sessions.get(str(user_id))
        if entry is None or entry.escape_event is None or entry.escape_event.is_set():
            return False
        entry.escape_event.set()
        return True


text_sessions = SessionManager()
