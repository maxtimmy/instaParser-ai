from __future__ import annotations

from typing import Iterable, List, Optional
from datetime import datetime, timezone
import sqlite3

from db.connection import get_connection
from core.models import MessageSnapshot


class MessageRepository:
    """
    Работа с таблицей messages.
    """

    def __init__(self) -> None:
        pass

    def _connect(self):
        """
        Возвращаем contextmanager get_connection(), чтобы его можно было использовать в with.
        """
        return get_connection()

    # ---------- схема ----------
    def init_schema(self) -> None:
        """
        Создаёт таблицу messages, если её ещё нет.
        """
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    contact_username TEXT NOT NULL,
                    direction TEXT NOT NULL,        -- 'in' or 'out'
                    text TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            conn.commit()

    # ---------- одиночные вставки ----------
    def insert(self, contact_username: str, direction: str, text: str, created_at_utc: str) -> None:
        """
        Вставляет одно сообщение в таблицу messages.

        :param contact_username: username собеседника (из Instagram)
        :param direction: 'in' (входящее) или 'out' (исходящее от нас)
        :param text: текст сообщения
        :param created_at_utc: ISO-строка времени создания (UTC)
        """
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO messages (contact_username, direction, text, created_at_utc)
                VALUES (?, ?, ?, ?)
                """,
                (contact_username, direction, text, created_at_utc),
            )
            conn.commit()

    def get_last_for_contact(self, contact_username: str) -> Optional[sqlite3.Row]:
        """
        Возвращает последнюю запись для контакта (любое направление).
        """
        with get_connection() as conn:
            cur = conn.execute(
                """
                SELECT id, contact_username, direction, text, created_at_utc
                FROM messages
                WHERE contact_username = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (contact_username,),
            )
            return cur.fetchone()

    def get_last_messages(self, contact_username: str, limit: int) -> List[sqlite3.Row]:
        """
        Возвращает последние limit сообщений для указанного контакта,
        отсортированные от самых новых к более старым.
        """
        with get_connection() as conn:
            cur = conn.execute(
                """
                SELECT id, contact_username, direction, text, created_at_utc
                FROM messages
                WHERE contact_username = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (contact_username, limit),
            )
            return cur.fetchall()

    def get_last_outgoing_text(self, contact_username: str) -> Optional[str]:
        """
        Возвращает текст последнего исходящего сообщения (direction='out')
        для указанного контакта, либо None, если таких сообщений нет.
        """
        with get_connection() as conn:
            cur = conn.execute(
                """
                SELECT text
                FROM messages
                WHERE contact_username = ?
                  AND direction = 'out'
                ORDER BY id DESC
                LIMIT 1
                """,
                (contact_username,),
            )
            row = cur.fetchone()
            return row["text"] if row else None

    # ---------- пакетные вставки из MessageSnapshot ----------
    def bulk_insert(self, messages: Iterable[MessageSnapshot]) -> int:
        """
        Сохраняет пачку сообщений из снапшотов. Возвращает количество вставленных строк.

        MessageSnapshot:
        - m.sender: 'self' или 'peer'
        - m.timestamp_utc / m.scraped_at_utc: datetime | None
        """
        msgs: List[MessageSnapshot] = list(messages)
        if not msgs:
            return 0

        def _direction_from_sender(sender: str) -> str:
            return "out" if sender == "self" else "in"

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO messages (
                    contact_username,
                    direction,
                    text,
                    created_at_utc
                )
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        m.contact_username,
                        _direction_from_sender(m.sender),
                        m.text,
                        (
                            (m.timestamp_utc or m.scraped_at_utc or datetime.now(timezone.utc))
                            .isoformat()
                        ),
                    )
                    for m in msgs
                ],
            )
            conn.commit()

        return len(msgs)


    def get_last_outgoing(self, contact_username: str) -> Optional[sqlite3.Row]:
        with get_connection() as conn:
            cur = conn.execute("""
                SELECT id, text, created_at_utc
                FROM messages
                WHERE contact_username = ?
                  AND direction='out'
                ORDER BY id DESC
                LIMIT 1
            """, (contact_username,))
            return cur.fetchone()

        # ---------- НОВОЕ: вся история и последний исходящий ----------

    def get_full_history(self, contact_username: str, limit: Optional[int] = None) -> List[sqlite3.Row]:
        """
        Вся переписка контакта (от старых к новым).
        Если limit задан — берём не больше limit последних сообщений.
        """
        with get_connection() as conn:
            if limit is None:
                cur = conn.execute(
                    """
                    SELECT id, contact_username, direction, text, created_at_utc
                    FROM messages
                    WHERE contact_username = ?
                    ORDER BY id ASC
                    """,
                    (contact_username,),
                )
            else:
                # берём последние limit, но возвращаем в порядке ASC
                cur = conn.execute(
                    """
                    SELECT id, contact_username, direction, text, created_at_utc
                    FROM (
                        SELECT *
                        FROM messages
                        WHERE contact_username = ?
                        ORDER BY id DESC
                        LIMIT ?
                    ) AS t
                    ORDER BY id ASC
                    """,
                    (contact_username, limit),
                )
            return cur.fetchall()


        # ---------- НОВОЕ: очистка старых сообщений ----------

    def delete_old_messages_keep_last(self, contact_username: str, keep_last_n: int) -> int:
        """
        Удаляет все старые сообщения контакта, кроме последних keep_last_n.
        Возвращает количество удалённых строк.
        """
        with get_connection() as conn:
            # собираем id последних N сообщений
            cur = conn.execute(
                """
                SELECT id
                FROM messages
                WHERE contact_username = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (contact_username, keep_last_n),
            )
            ids = [row["id"] for row in cur.fetchall()]

            if not ids:
                # у контакта вообще нет сообщений — чистить нечего
                return 0

            placeholders = ",".join("?" for _ in ids)
            params = [contact_username] + ids

            res = conn.execute(
                f"""
                   DELETE FROM messages
                   WHERE contact_username = ?
                     AND id NOT IN ({placeholders})
                   """,
                params,
            )
            conn.commit()
            return res.rowcount
    def get_full_history(self, contact_username: str) -> List[sqlite3.Row]:
        """
        Возвращает всю историю сообщений с контактом
        (от самых старых к самым новым).
        """
        with get_connection() as conn:
            cur = conn.execute(
                """
                SELECT id, contact_username, direction, text, created_at_utc
                FROM messages
                WHERE contact_username = ?
                ORDER BY id ASC
                """,
                (contact_username,),
            )
            return cur.fetchall()

    def save_message(self, snapshot: MessageSnapshot) -> None:
        """
        Совместимость для вызовов вида save_message(...).
        Сохраняет одно сообщение через bulk_insert.
        """
        self.bulk_insert([snapshot])