from __future__ import annotations

import time
from datetime import datetime, UTC

from client.selenium_direct import InstagramDirectClient
from client.driver_factory import create_driver
from db.contact_repository import ContactRepository
from db.message_repository import MessageRepository
from db.contact_memory_repository import ContactMemoryRepository
from db.contact_state_service import ContactStateService
from core.llm_client import LLMClient

class MyGramBot:
    """
    Основной бот, который:
      - отслеживает новые сообщения в Instagram Direct,
      - получает состояние контакта,
      - генерирует ответ с помощью LLM,
      - отправляет ответ через Selenium,
      - сохраняет память.
    """

    def __init__(self):
        # Selenium
        driver = create_driver(headless=False)
        self.direct = InstagramDirectClient(driver=driver)

        # DB
        contact_repo = ContactRepository()
        message_repo = MessageRepository()
        memory_repo = ContactMemoryRepository()

        # State service
        self.state_service = ContactStateService(
            contact_repo,
            message_repo,
            memory_repo,
            history_limit=40,  # недавний контекст
            full_history_limit=300,  # максимум для глобального понимания
        )

        # LLM
        self.llm = LLMClient(model="gpt-4.1-mini")

        # Параметры "ритма" опроса
        self.sleep_when_idle = 1.2   # когда новых сообщений нет
        self.sleep_when_busy = 0.2   # когда только что что‑то обрабатывали

    def run(self):
        print("[BOT] Запуск бота...")

        # Флаг, были ли новые сообщения в этой итерации
        had_new_messages = False

        # Открываем Direct
        self.direct.open_direct()

        # Основной цикл
        while True:
            new_messages = self.direct.poll_new_messages()

            # если в этом цикле есть новые сообщения — позже уснём поменьше
            if new_messages:
                had_new_messages = True

            print(f"[BOT] poll_new_messages вернул {len(new_messages)} новых сообщений")

            for username, preview in new_messages:
                print(f"[BOT] Обрабатываю сообщение: username={username!r}, preview={preview!r}")

                # 1. Берём текст последнего исходящего сообщения бота из БД
                last_out_text = self.state_service.get_last_outgoing_text(username)
                print(f"[BOT] last_out_text для {username!r}: {last_out_text!r}")

                # ------------------------------------------------------
                # ВЕТКА А: мы УЖЕ когда-то отвечали этому пользователю
                # ------------------------------------------------------
                if last_out_text:
                    burst = self.direct.fetch_new_incoming_burst(
                        username,
                        last_out_text=last_out_text,
                        max_scrolls=3,
                    )

                    if burst:
                        # сохраняем каждое входящее сообщение по отдельности
                        for msg in burst:
                            self.state_service.save_message(username, "in", msg.text.strip())

                        # собираем одно большое сообщение для ИИ
                        incoming_text = "\n".join(
                            m.text.strip() for m in burst if m.text and m.text.strip()
                        )
                        print(
                            f"[BOT] Burst для {username!r}: {len(burst)} сообщений, "
                            f"объединённый текст: {incoming_text!r}"
                        )
                    else:
                        # Ничего нового после нашего последнего ответа не нашли
                        print(
                            f"[BOT] Для {username!r} burst пустой после last_out_text — "
                            f"считаем, что новых сообщений нет"
                        )
                        continue  # переходим к следующему пользователю

                # ------------------------------------------------------
                # ВЕТКА B: мы ЕЩЁ НИКОГДА не отвечали этому пользователю
                # (нет исходящих сообщений бота в БД)
                # ------------------------------------------------------
                else:
                    print(
                        f"[BOT] Для {username!r} нет last_out_text — первый ответ этому пользователю. "
                        f"Делаем один тяжёлый fetch_messages() для инициализации."
                    )
                    messages = self.direct.fetch_messages(username, limit=15)

                    if messages:
                        # Берём последнее сообщение в чате
                        incoming_text = messages[-1].text.strip()
                        print(
                            f"[BOT] Первое сообщение для {username!r} (init): {incoming_text!r}"
                        )
                        # сохраняем как одиночное входящее
                        if incoming_text:
                            self.state_service.save_message(username, "in", incoming_text)
                    else:
                        # На всякий случай fallback к preview
                        incoming_text = (preview or "").strip()
                        print(
                            f"[BOT] init fallback по preview для {username!r}: {incoming_text!r}"
                        )
                        if incoming_text:
                            self.state_service.save_message(username, "in", incoming_text)

                    if not incoming_text:
                        print(
                            f"[BOT] У {username!r} после init нет осмысленного текста — пропускаю."
                        )
                        continue

                # 2. загружаем состояние контакта (память + история)
                state = self.state_service.get_contact_state(username)

                # 3. генерируем ответ через LLM
                try:
                    reply = self.llm.generate_reply(state, incoming_text)
                except Exception as e:
                    print(f"[LLM] Ошибка при генерации ответа: {e}")
                    reply = f"Привет, {username}!"

                print(f"[BOT] Ответ: {reply}")

                # 4. отправляем сообщение
                self.direct.open_chat_by_username(username)
                # отправка нескольких сообщений по очереди (каждая реплика — отдельное сообщение)
                parts = [p.strip() for p in reply.split("\n\n") if p.strip()]
                # если по какой-то причине частей нет — сохраняем и отправляем исходный текст как одно сообщение
                if not parts and reply.strip():
                    parts = [reply.strip()]

                for part in parts:
                    self.direct.send_message(part)
                    # логируем каждую отдельную отправленную реплику
                    self.state_service.save_message(username, "out", part)
                    time.sleep(0.3)

                # 6. обновляем память контакта
                try:
                    new_memory = self.llm.update_memory(state, incoming_text, reply)
                    if new_memory and new_memory.get("summary") is not None:
                        self.state_service.update_contact_memory(
                            username,
                            new_memory["summary"],
                            new_memory.get("json"),
                        )
                except Exception as e:
                    print(f"[LLM] Ошибка при обновлении памяти: {e}")

            # Динамическая пауза:
            #  - если в предыдущем цикле мы что-то обрабатывали — спим меньше,
            #  - если чат пустой — можно спать чуть дольше, чтобы не крутить CPU.
            if had_new_messages:
                delay = self.sleep_when_busy
            else:
                delay = self.sleep_when_idle

            time.sleep(delay)

            # сбрасываем флаг на следующую итерацию
            had_new_messages = False


if __name__ == "__main__":
    bot = MyGramBot()
    bot.run()
