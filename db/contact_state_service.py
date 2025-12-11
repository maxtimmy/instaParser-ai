from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Dict, Any
from datetime import datetime, UTC
import json

from db.contact_repository import ContactRepository
from db.message_repository import MessageRepository
from db.contact_memory_repository import ContactMemoryRepository, ContactMemory


@dataclass
class ContactState:
    username: str
    memory_summary: Optional[str]
    memory_json: Optional[Dict[str, Any]]
    last_messages: List[Any]
    # полная история (может быть None, чтобы не ломать конструктор)
    full_history: Optional[List[Any]] = None


class ContactStateService:
    """
    Сервис, объединяющий контакты, историю сообщений и память контактов.
    Работает как единая точка для получения состояния контакта и обновления данных.
    """

    def __init__(
        self,
        contact_repo: ContactRepository,
        message_repo: MessageRepository,
        memory_repo: ContactMemoryRepository,
        history_limit: int = 20,
        full_history_limit: int = 300,
    ):
        self.contact_repo = contact_repo
        self.message_repo = message_repo
        self.memory_repo = memory_repo
        self.history_limit = history_limit
        self.full_history_limit = full_history_limit

    def get_last_outgoing_text(self, username: str) -> Optional[str]:
        return self.message_repo.get_last_outgoing_text(username)


    def get_contact_state(self, username: str) -> ContactState:
        """
        Возвращает состояние контакта:
        - гарантирует наличие контакта в таблице contacts,
        - достаёт summary/JSON память,
        - достаёт последние N сообщений и (опционально) полную историю.
        """
        self.contact_repo.ensure_exists(username)

        memory: Optional[ContactMemory] = self.memory_repo.get_by_username(username)
        summary = memory.summary if memory else None
        json_data = memory.json_data if memory else None

        # полная история из БД
        full_history = self.message_repo.get_full_history(username)

        # последние N сообщений — просто хвост полной истории
        if full_history:
            last_messages = full_history[-self.history_limit :]
        else:
            last_messages = []

        return ContactState(
            username=username,
            memory_summary=summary,
            memory_json=json_data,
            last_messages=last_messages,
            full_history=full_history,
        )

    def get_last_outgoing(self, username: str) -> Optional[str]:
        row = self.message_repo.get_last_outgoing(username)
        if not row:
            return None
        return {
            "id": row["id"],
            "text": row["text"],
            "created_at_utc": row["created_at_utc"]
        }


    def save_message(self, username: str, direction: str, text: str) -> None:
        """
        Сохраняет входящее или исходящее сообщение.
        """
        created_at = datetime.now(UTC).isoformat()
        self.message_repo.insert(username, direction, text, created_at)

    def update_contact_memory(
        self,
        username: str,
        summary: Optional[str],
        json_data: Optional[Any],
    ) -> None:
        """
        Обновляет память контакта (summary + JSON).
        json_data может быть dict / list / str / None.
        В БД всегда кладём строку JSON или NULL.
        """
        updated_at = datetime.now(UTC).isoformat()

        json_str: Optional[str] = None
        if json_data is not None:
            if isinstance(json_data, (dict, list)):
                # сериализуем в JSON
                json_str = json.dumps(json_data, ensure_ascii=False)
            else:
                # на всякий случай приводим к строке
                json_str = str(json_data)

        self.memory_repo.upsert(username, summary, json_str, updated_at)