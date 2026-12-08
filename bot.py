import json
import logging
import os
import re
import sqlite3
import time
from html import escape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


HELP = """Добавь бота в семейный чат и отправь:
/add молоко, 2 л — добавить покупку
/list — показать текущие покупки

Кто идёт в магазин, нажимает «Возьму», а затем «Куплено».
Если планы изменились, покупку можно вернуть в общий список."""

COMMANDS = [
    {"command": "add", "description": "Добавить покупку"},
    {"command": "list", "description": "Показать текущие покупки"},
    {"command": "help", "description": "Как пользоваться ботом"},
]

TRANSITIONS = {
    "take": ("open", "taken", None, "Взято в работу"),
    "release": ("taken", "open", "buyer_id", "Снова в списке"),
    "buy": ("taken", "bought", "buyer_id", "Отмечено как купленное"),
    "cancel": ("open", "cancelled", "author_id", "Покупка отменена"),
}


class TelegramError(Exception):
    def __init__(self, method, code, description, retry_after=0):
        super().__init__(f"{method}: {code} {description}")
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token):
        self.base_url = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **params):
        request = Request(
            self.base_url + method,
            data=json.dumps(params).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=40) as response:
                body = json.load(response)
        except HTTPError as error:
            try:
                body = json.load(error)
            except ValueError:
                raise TelegramError(method, error.code, "Ошибка HTTP") from None
        if not body.get("ok"):
            raise TelegramError(
                method,
                body.get("error_code", 0),
                body.get("description", "Неизвестная ошибка Telegram"),
                body.get("parameters", {}).get("retry_after", 0),
            )
        return body["result"]


def open_database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                source_message_id INTEGER NOT NULL,
                card_message_id INTEGER,
                title TEXT NOT NULL,
                author_id INTEGER NOT NULL,
                author_name TEXT NOT NULL,
                buyer_id INTEGER,
                buyer_name TEXT,
                state TEXT NOT NULL DEFAULT 'open'
                    CHECK (state IN ('open', 'taken', 'bought', 'cancelled')),
                UNIQUE (chat_id, source_message_id)
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS purchases_chat_state
            ON purchases (chat_id, state, id)
        """)
    return db


def person(user):
    return user["id"], (user.get("first_name") or "Участник")[:64]


def mention(user_id, name):
    return f'<a href="tg://user?id={user_id}">{escape(name)}</a>'


def card(item):
    author = mention(item["author_id"], item["author_name"])
    buyer = mention(item["buyer_id"], item["buyer_name"]) if item["buyer_id"] else ""
    states = {
        "open": ("⬜ Ещё никто не взял", [("Возьму", "take"), ("Отменить", "cancel")]),
        "taken": (f"🛒 Возьмёт {buyer}", [("Куплено", "buy"), ("Вернуть в список", "release")]),
        "bought": (f"✅ Куплено · {buyer}", []),
        "cancelled": ("✖ Покупка отменена", []),
    }
    status, actions = states[item["state"]]
    keyboard = [
        {"text": label, "callback_data": f"{action}:{item['id']}"}
        for label, action in actions
    ]
    return {
        "text": f"<b>{escape(item['title'])}</b>\nДобавил(а) {author}\n{status}",
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [keyboard] if keyboard else []},
    }


class ShoppingBot:
    def __init__(self, api, db, username):
        self.api = api
        self.db = db
        self.username = username.lower()

    def add(self, message, title):
        chat_id = message["chat"]["id"]
        source_id = message["message_id"]
        author_id, author_name = person(message["from"])
        with self.db:
            self.db.execute("""
                INSERT INTO purchases (chat_id, source_message_id, title, author_id, author_name)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (chat_id, source_message_id) DO NOTHING
            """, (chat_id, source_id, title, author_id, author_name))
            item = self.db.execute("""
                SELECT * FROM purchases WHERE chat_id = ? AND source_message_id = ?
            """, (chat_id, source_id)).fetchone()
        if item["card_message_id"] is None:
            thread_id = message.get("message_thread_id") if message.get("is_topic_message") else None
            sent = self.api.call("sendMessage", chat_id=chat_id, **card(item), **(
                {"message_thread_id": thread_id} if thread_id else {}
            ))
            with self.db:
                self.db.execute("UPDATE purchases SET card_message_id = ? WHERE id = ?",
                                (sent["message_id"], item["id"]))

    def show_list(self, chat_id, send):
        active = self.db.execute("""
            SELECT title, state, buyer_name FROM purchases
            WHERE chat_id = ? AND state IN ('open', 'taken')
            ORDER BY id DESC LIMIT 16
        """, (chat_id,)).fetchall()
        if not active:
            send("Список пуст. Добавь покупку командой /add.")
            return
        lines = ["Список покупок"]
        for item in active[:15]:
            if item["state"] == "taken":
                lines.append(f"🛒 {item['title']} · {item['buyer_name']}")
            else:
                lines.append(f"⬜ {item['title']}")
        if len(active) > 15:
            lines.append("Показаны 15 последних покупок.")
        send("\n".join(lines))

    def message(self, message):
        content = (message.get("text") or "").strip().split(maxsplit=1)
        if not content:
            return
        command, _, target = content[0].lower().partition("@")
        if target and target != self.username:
            return
        if command not in ("/start", "/help", "/add", "/list"):
            return
        chat = message["chat"]
        chat_id = chat["id"]
        thread = {}
        if message.get("is_topic_message") and message.get("message_thread_id"):
            thread = {"message_thread_id": message["message_thread_id"]}

        def send(text):
            self.api.call("sendMessage", chat_id=chat_id, text=text, **thread)

        if command in ("/start", "/help") or chat["type"] not in ("group", "supergroup"):
            send(HELP)
            return
        if command == "/list":
            self.show_list(chat_id, send)
            return
        if message.get("sender_chat") or not message.get("from"):
            send("Отправь команду от своего аккаунта, чтобы я знал, кто добавил покупку.")
            return
        title = " ".join(content[1].split()) if len(content) == 2 else ""
        if not 1 <= len(title) <= 120:
            send(f"Напиши название до 120 символов. Например, /add@{self.username} молоко, 2 л")
            return
        self.add(message, title)

    def change_state(self, chat_id, item_id, user, action):
        current, new_state, owner_field, _ = TRANSITIONS[action]
        actor_id, actor_name = person(user)
        buyer = (actor_id, actor_name) if action in ("take", "buy") else (None, None)
        # A single conditional UPDATE decides who wins simultaneous button presses.
        with self.db:
            return self.db.execute("""
                UPDATE purchases SET state = ?, buyer_id = ?, buyer_name = ?
                WHERE id = ? AND chat_id = ? AND state = ?
                  AND (? IS NULL OR (? = 'buyer_id' AND buyer_id = ?)
                                 OR (? = 'author_id' AND author_id = ?))
                RETURNING *
            """, (new_state, *buyer, item_id, chat_id, current,
                  owner_field, owner_field, actor_id, owner_field, actor_id)).fetchone()

    def callback(self, query):
        def answer(text):
            try:
                self.api.call("answerCallbackQuery", callback_query_id=query["id"], text=text)
            except TelegramError as error:
                if error.code != 400:
                    logging.warning("Не удалось ответить на кнопку: %s", error)

        action, _, item_id = (query.get("data") or "").partition(":")
        if not query.get("message") or action not in TRANSITIONS or not re.fullmatch(r"[0-9]{1,18}", item_id):
            answer("Эта кнопка недоступна.")
            return
        message = query["message"]
        chat_id = message["chat"]["id"]
        item = self.change_state(chat_id, int(item_id), query["from"], action)
        if item is None:
            answer("Статус изменился или у тебя нет прав на это действие.")
            return
        answer(TRANSITIONS[action][3])
        try:
            self.api.call("editMessageText", chat_id=chat_id, message_id=message["message_id"], **card(item))
        except TelegramError as error:
            if error.code != 400:
                raise
            self.api.call("sendMessage", chat_id=chat_id, **card(item))
        if action in ("take", "buy") and item["author_id"] != item["buyer_id"]:
            actor = mention(item["buyer_id"], item["buyer_name"])
            author = mention(item["author_id"], item["author_name"])
            verb = "возьмёт" if action == "take" else "купил(а)"
            self.api.call(
                "sendMessage", chat_id=chat_id, parse_mode="HTML",
                text=f"{author}, {actor} {verb} «{escape(item['title'])}».",
                reply_parameters={"message_id": message["message_id"], "allow_sending_without_reply": True},
            )

    def handle(self, update):
        if "message" in update:
            self.message(update["message"])
        if "callback_query" in update:
            self.callback(update["callback_query"])


def poll(bot):
    offset = 0
    while True:
        try:
            updates = bot.api.call("getUpdates", offset=offset, timeout=25,
                                   allowed_updates=["message", "callback_query"])
            for update in updates:
                try:
                    bot.handle(update)
                except TelegramError as error:
                    if error.code in (429, 500, 502, 503, 504):
                        raise
                    logging.warning("Telegram не обработал действие: %s", error)
                offset = update["update_id"] + 1
        except TelegramError as error:
            if error.code in (401, 409):
                raise
            logging.warning("Ошибка Telegram: %s", error)
            time.sleep(max(error.retry_after, 3))
        except (URLError, TimeoutError, ValueError):
            logging.warning("Нет ответа от Telegram. Повтор через 3 секунды.")
            time.sleep(3)


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"\d+:[\w-]+", token, re.ASCII):
        raise SystemExit("Укажи токен в переменной окружения TELEGRAM_BOT_TOKEN.")
    api = Telegram(token)
    db_path = Path(os.environ.get("SHOPPING_DB", "data/shopping.sqlite3"))
    try:
        username = api.call("getMe")["username"]
        api.call("setMyCommands", commands=COMMANDS)
        db = open_database(db_path)
        try:
            logging.info("Бот @%s запущен", username)
            poll(ShoppingBot(api, db, username))
        finally:
            db.close()
    except KeyboardInterrupt:
        logging.info("Бот остановлен")
    except TelegramError as error:
        raise SystemExit(str(error)) from None
    except (URLError, TimeoutError, ValueError):
        raise SystemExit("Не удалось подключиться к Telegram Bot API.") from None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    main()
