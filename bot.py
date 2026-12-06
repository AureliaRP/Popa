import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from store import ROOT, Store
from telegram_api import DeliveryUnknown, Telegram, TelegramError, channel_url, post_parts, text_message, valid_url

STATES = {"draft": "Черновик", "approved": "Подтвержден", "archived": "В архиве",
          "uncertain": "Проверь канал", "sending": "Отправляется", "sent": "Опубликован"}
FIELDS = {"hook": "Вопрос", "story": "История", "tags": "Хештеги", "photo": "Картинка"}
OPTIONS = {
    "times": ("Время", "Время через пробел, например 15:00 20:00"),
    "days": ("Дни", "Номера дней недели через пробел, от 1 (Пн) до 7 (Вс)"),
    "zone": ("Часовой пояс", "Например, Europe/Moscow"),
    "lead": ("Напоминание", "За сколько минут напоминать? От 0 до 180"),
    "grace": ("Опоздание", "Сколько минут можно опоздать после перезапуска? От 1 до 60"),
    "link": ("Ссылка", "Ссылка для слова AURELIA в формате https://t.me/имя"),
    "prompt": ("Вопрос", "Вопрос к подписчикам или /clear"),
    "comments": ("Подпись", "Строка под вопросом или /clear"),
}
STATE_FILTERS = {"active": ("draft", "approved"), "archived": ("archived",), "sent": ("sent",)}


def button(label, data):
    return {"text": label, "callback_data": data}


def slot_times(now, settings):
    zone = ZoneInfo(settings["zone"])
    today = now.astimezone(zone).date()
    for delta in (-1, 0, 1):
        day = today + timedelta(days=delta)
        if day.weekday() not in settings["days"]:
            continue
        for clock in settings["times"]:
            naive = datetime.fromisoformat(f"{day}T{clock}")
            utc = naive.replace(tzinfo=zone).astimezone(timezone.utc)
            if utc.astimezone(zone).replace(tzinfo=None) == naive:
                yield utc


def setting_value(key, text):
    error = ValueError(OPTIONS[key][1])
    if key == "times":
        times = sorted(set(re.split(r"[\s,]+", text)))
        if not 1 <= len(times) <= 8 or any(not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t) for t in times):
            raise error
        return times
    if key == "days":
        days = re.split(r"[\s,]+", text)
        if any(not re.fullmatch(r"[1-7]", day) for day in days):
            raise error
        return sorted({int(day) - 1 for day in days})
    if key == "zone":
        try:
            ZoneInfo(text)
        except (ValueError, ZoneInfoNotFoundError):
            raise error from None
        return text
    if key in {"lead", "grace"}:
        lower, upper = (0, 180) if key == "lead" else (1, 60)
        if not re.fullmatch(r"[0-9]{1,3}", text) or not lower <= int(text) <= upper:
            raise error
        return int(text)
    if key == "link":
        if not channel_url(text):
            raise error
        return text
    if len(text) > 160:
        raise ValueError("Максимум 160 символов")
    return "" if text == "/clear" else text


def validate_field(field, value):
    if field == "hook" and (not value or "\n" in value or len(value) > 240):
        raise ValueError("Вопрос должен занимать одну строку до 240 символов")
    if field == "story" and not value:
        raise ValueError("История пустая")
    if field == "tags" and (len(value) > 240 or any(not re.fullmatch(r"#[\w]+", tag) for tag in value.split())):
        raise ValueError("Хештеги через пробел или /clear")
    if field == "photo" and value and not valid_url(value):
        raise ValueError("Пришли фото, HTTPS-ссылку на него или /clear")


class Bot:
    def __init__(self, api, store, owner, channel):
        self.api = api
        self.store = store
        self.owner = owner
        self.channel = channel

    def send(self, text, rows=None):
        return self.api.call("sendMessage", **text_message(self.owner, text, rows))

    def notify(self, text, rows=None):
        if not self.store.get("started"):
            return False
        try:
            self.send(text, rows)
        except (TelegramError, DeliveryUnknown):
            print("Личное уведомление не доставлено", flush=True)
            return False
        return True

    def menu(self):
        settings = self.store.settings()
        counts = self.store.counts()
        status = "работает" if settings["enabled"] else "на паузе"
        approval = "включено" if settings["confirm"] else "выключено"
        times = ", ".join(settings["times"])
        rows = [
            [button("Очередь", "list:active:0"), button("Новый пост", "new")],
            [button("Настройки", "settings"), button("Архив", "list:archived:0"),
             button("Опубликовано", "list:sent:0")],
        ]
        pending = self.store.pending()
        if pending:
            rows.insert(0, [button("Проверить отправку", f"resolve:{pending['id']}")])
        self.send(f"Автопостинг {status}\n{times} · {settings['zone']}\nПодтверждение {approval}\n"
                  f"Подтверждено {counts.get('approved', 0)} · Черновики {counts.get('draft', 0)}\n"
                  f"Опубликовано {counts.get('sent', 0)}", rows)

    def settings(self):
        s = self.store.settings()
        days = ", ".join(("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")[i] for i in s["days"])
        rows = [
            [button("Пауза" if s["enabled"] else "Возобновить", "toggle:enabled")],
            [button("Подтверждение ✓" if s["confirm"] else "Подтверждение ✗", "toggle:confirm")],
            [button("Цитата сворачивается" if s["collapse"] else "Цитата открыта", "toggle:collapse")],
        ]
        keys = list(OPTIONS)
        for offset in range(0, len(keys), 3):
            rows.append([button(OPTIONS[k][0], f"set:{k}") for k in keys[offset:offset + 3]])
        rows.append([button("В меню", "menu")])
        self.send(f"{', '.join(s['times'])} · {s['zone']}\n{days}\nНапоминание · {s['lead']} мин\n"
                  f"Опоздание · {s['grace']} мин\nКанал · {self.channel}\nСсылка AURELIA · {s['link']}", rows)

    def queue(self, category, page):
        records = self.store.queued(STATE_FILTERS[category], limit=9, offset=8 * page)
        rows = [[button(f"{p['id']} · {p['hook'][:43]} {'✓' if p['state'] == 'approved' else ''}", f"post:{p['id']}")]
                for p in records[:8]]
        arrows = []
        if page:
            arrows.append(button("←", f"list:{category}:{page - 1}"))
        if len(records) > 8:
            arrows.append(button("→", f"list:{category}:{page + 1}"))
        if arrows:
            rows.append(arrows)
        rows.append([button("В меню", "menu")])
        self.send(f"Посты · страница {page + 1}" if records else "Здесь пока пусто", rows)

    def get_post(self, post_id, revision=None):
        post = self.store.find(post_id)
        if post is None or (revision is not None and post["revision"] != revision):
            raise ValueError("Карточка устарела. Открой пост в очереди")
        return post

    def card(self, post_id):
        p = self.get_post(post_id)
        ref = f"{post_id}:{p['revision']}"
        rows = [[button("Предпросмотр", f"preview:{post_id}")]]
        if p["state"] in {"draft", "approved"}:
            vote = button("Подтвердить", f"approve:{ref}") if p["state"] == "draft" else button("Снять подтверждение", f"draft:{ref}")
            rows += [
                [vote, button("Опубликовать сейчас", f"manual:{ref}")],
                [button("В начало", f"first:{ref}"), button("В конец", f"last:{ref}"), button("В архив", f"archive:{ref}")],
                [button(FIELDS[k], f"edit:{ref}:{k}") for k in FIELDS],
            ]
        elif p["state"] == "archived":
            rows.append([button("Вернуть в очередь", f"draft:{ref}")])
        rows.append([button("Очередь", "list:active:0"), button("В меню", "menu")])
        photo = "есть" if p["photo"] else "нет"
        source = f"\nИсточник · {p['source']}" if p["source"] else ""
        self.send(f"#{post_id} · {STATES[p['state']]}\n\n{p['hook']}\n\nКартинка · {photo}{source}", rows)

    def preview(self, post_id):
        p = self.get_post(post_id)
        buttons = [[button("К посту", f"post:{post_id}")]]
        for method, params in post_parts(p, self.store.settings(), self.owner, buttons):
            self.api.call(method, **params)

    def ask(self, state, prompt):
        self.store.save("input", state)
        self.send(prompt + "\n\n/cancel — выйти")

    def change_post(self, post, action):
        post_id = post["id"]
        with self.store.transaction():
            if action in {"first", "last"}:
                self.store.db.execute("UPDATE posts SET position=?,revision=revision+1 WHERE id=?",
                                      (self.store.position(action == "first"), post_id))
            else:
                state = {"approve": "approved", "draft": "draft", "archive": "archived"}[action]
                self.store.db.execute("UPDATE posts SET state=?,revision=revision+1 WHERE id=?", (state, post_id))
        self.card(post_id)

    def edit_input(self, message):
        target = self.store.get("input")
        if not target:
            self.menu()
            return
        text = message.get("text", "").strip()
        stage, *args = target
        if stage == "setting":
            self.store.change_setting(args[0], setting_value(args[0], text))
            self.store.save("input", None)
            self.settings()
            return
        if stage == "new":
            post, field = args
            if field == "tags" and text == "/clear":
                text = ""
            validate_field(field, text)
            post[field] = " ".join(text.split()) if field == "tags" else text
            if field == "story":
                post_parts(post | {"tags": ""}, self.store.settings(), self.owner)
            if field != "tags":
                next_field = {"hook": "story", "story": "tags"}[field]
                prompt = "Пришли текст истории" if next_field == "story" else "Пришли хештеги или /clear"
                self.ask(["new", post, next_field], prompt)
                return
            with self.store.transaction():
                post_parts(post, self.store.settings(), self.owner)
                post_id = self.store.insert(post)
                self.store.set("input", None)
            self.card(post_id)
            return
        post_id, revision, field = args
        post = self.get_post(post_id, revision)
        if post["state"] not in {"draft", "approved"}:
            raise ValueError("Пост уже вышел из очереди")
        if field == "photo" and message.get("photo"):
            value = message["photo"][-1]["file_id"]
        else:
            if field == "photo" and not text:
                raise ValueError("Пришли фото, HTTPS-ссылку или /clear")
            value = "" if text == "/clear" and field in {"photo", "tags"} else text
            validate_field(field, value)
        if field == "tags":
            value = " ".join(value.split())
        with self.store.transaction():
            post_parts(dict(post) | {field: value}, self.store.settings(), self.owner)
            self.store.db.execute(
                f"UPDATE posts SET {field}=?,revision=revision+1,state='draft' WHERE id=?",
                (value, post_id),
            )
            self.store.set("input", None)
        self.card(post_id)

    def check_delivery(self, delivery):
        text = f"Пост #{delivery['post_id']} · {delivery['chat']}\nПроверь, появился ли пост в канале"
        if delivery["photo_id"]:
            text += f"\nID фото · {delivery['photo_id']}\nЕсли вышло только фото, убери его перед возвратом в очередь"
        ref = delivery["id"]
        return text, [[button("Пост в канале", f"delivered:{ref}"), button("Вернуть в очередь", f"retry:{ref}")]]

    def publish(self, post, settings, slot=None):
        with self.store.transaction():
            if self.store.pending():
                raise ValueError("Сначала проверь предыдущую отправку")
            if slot is not None and self.store.has_slot(slot):
                return
            fresh = self.get_post(post["id"], post["revision"])
            allowed = {"approved"} if slot and settings["confirm"] else {"draft", "approved"}
            if fresh["state"] not in allowed:
                raise ValueError("Пост уже вышел из очереди")
            parts = post_parts(fresh, settings, self.channel)
            delivery_id = self.store.claim(fresh, self.channel, slot)

        message_id = None
        try:
            for index, (method, params) in enumerate(parts):
                if message_id is not None:
                    params["reply_parameters"] = {"message_id": message_id}
                message_id = self.api.call(method, **params)["message_id"]
                if index == 0 and len(parts) == 2:
                    with self.store.db:
                        self.store.db.execute("UPDATE deliveries SET photo_id=? WHERE id=?", (message_id, delivery_id))
        except (TelegramError, DeliveryUnknown) as error:
            delivery = self.store.delivery(delivery_id)
            status = "unknown" if isinstance(error, DeliveryUnknown) or delivery["photo_id"] else "failed"
            with self.store.transaction():
                self.store.complete(delivery, status, error=str(error))
            if status == "unknown":
                self.notify(*self.check_delivery(self.store.delivery(delivery_id)))
            else:
                self.notify(f"Пост #{fresh['id']} не отправлен. {error}", [[button("Открыть пост", f"post:{fresh['id']}")]])
            return

        with self.store.transaction():
            self.store.complete(self.store.delivery(delivery_id), "sent", message_id=message_id)
        link = f"https://t.me/{self.channel[1:]}/{message_id}" if self.channel.startswith("@") else ""
        self.notify(f"Пост #{fresh['id']} опубликован" + (f"\n{link}" if link else ""))

    def tick(self, now):
        settings = self.store.settings()
        if not settings["enabled"] or self.store.pending():
            return
        states = ("approved",) if settings["confirm"] else ("draft", "approved")
        for moment in slot_times(now, settings):
            key = moment.isoformat(timespec="minutes")
            late = (now - moment).total_seconds() / 60
            if self.store.has_slot(key):
                continue
            if -settings["lead"] <= late < 0 and not self.store.db.execute(
                "SELECT 1 FROM reminders WHERE slot=?", (key,)
            ).fetchone():
                candidate = self.store.queued(states) or self.store.queued(("draft",))
                if candidate:
                    post = candidate[0]
                    local_time = moment.astimezone(ZoneInfo(settings["zone"])).strftime("%H:%M")
                    text = f"В {local_time} по расписанию\n\n{post['hook']}\n{STATES[post['state']]}"
                    if self.notify(text, [[button("Открыть пост", f"post:{post['id']}")]]):
                        with self.store.db:
                            self.store.db.execute("INSERT OR IGNORE INTO reminders VALUES (?)", (key,))
            if 0 <= late <= settings["grace"]:
                candidate = self.store.queued(states)
                if candidate:
                    self.publish(candidate[0], settings, key)
                    if self.store.pending():
                        return
                else:
                    with self.store.transaction():
                        self.store.remember_slot(key, "empty")
                    text = "Слот пропущен. Нет подтвержденных постов" if settings["confirm"] else "Слот пропущен. Очередь пуста"
                    self.notify(text, [[button("Открыть очередь", "list:active:0")]])

    def callback(self, data):
        action, *args = data.split(":")
        if action in {"menu", "settings"}:
            self.store.save("input", None)
            (self.menu if action == "menu" else self.settings)()
        elif action == "list":
            self.queue(args[0], int(args[1]))
        elif action == "post":
            self.card(int(args[0]))
        elif action == "preview":
            self.preview(int(args[0]))
        elif action == "new":
            self.ask(["new", {"photo": "", "source": ""}, "hook"], "Пришли вопрос для рубрики")
        elif action == "set":
            self.ask(["setting", args[0]], OPTIONS[args[0]][1])
        elif action == "toggle":
            key = args[0]
            current = self.store.settings()[key]
            if key == "confirm" and current:
                self.send("Разрешить публикацию черновиков по расписанию?", [
                    [button("Да, выключить подтверждение", "auto"), button("Отмена", "settings")],
                ])
                return
            self.store.change_setting(key, not current)
            self.settings()
        elif action == "auto":
            self.store.change_setting("confirm", False)
            self.settings()
        elif action in {"resolve", "retry", "delivered", "return"}:
            delivery = self.store.delivery(int(args[0]))
            if delivery is None or delivery["status"] != "unknown":
                raise ValueError("Эта отправка уже закрыта")
            if action == "resolve":
                self.send(*self.check_delivery(delivery))
            elif action == "retry":
                self.send("Вернуть пост в очередь? Бот снова сможет его опубликовать", [
                    [button("Да, вернуть", f"return:{delivery['id']}"), button("Отмена", "menu")],
                ])
            else:
                with self.store.transaction():
                    status = "sent" if action == "delivered" else "failed"
                    self.store.complete(delivery, status)
                self.menu()
        else:
            post_id, revision = (int(value) for value in args[:2])
            post = self.get_post(post_id, revision)
            if post["state"] not in {"draft", "approved"} and not (action == "draft" and post["state"] == "archived"):
                raise ValueError("Пост уже вышел из очереди")
            if action == "edit":
                field = args[2]
                prompt = "Пришли фото, HTTPS-ссылку на него или /clear" if field == "photo" else f"Новое значение · {FIELDS[field]}"
                self.ask(["edit", post_id, revision, field], prompt)
            elif action == "manual":
                self.send(f"Опубликовать сейчас в {self.channel}?\n\n{post['hook']}", [
                    [button("Да, опубликовать", f"publish:{post_id}:{revision}"), button("Отмена", f"post:{post_id}")],
                ])
            elif action == "publish":
                self.publish(post, self.store.settings())
            else:
                self.change_post(post, action)

    def update(self, update):
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        actor = callback.get("from", {}) if callback else message.get("from", {})
        chat = message.get("chat", {})
        if actor.get("id") != self.owner or chat.get("type") != "private" or chat.get("id") != self.owner:
            return
        self.store.save("started", True)
        if callback:
            try:
                self.api.call("answerCallbackQuery", callback_query_id=callback["id"])
            except (TelegramError, DeliveryUnknown):
                pass
            self.callback(callback.get("data", "menu"))
            return
        text = message.get("text", "").strip()
        command = text.split(maxsplit=1)[0].split("@")[0] if text else ""
        if command in {"/start", "/menu", "/cancel"}:
            self.store.save("input", None)
            self.menu()
        elif command == "/settings":
            self.settings()
        elif command == "/queue":
            self.queue("active", 0)
        elif command == "/new":
            self.callback("new")
        else:
            self.edit_input(message)

    def run(self):
        with self.store.transaction():
            pending = self.store.pending()
            if pending and pending["status"] == "sending":
                self.store.complete(pending, "unknown", error="Перезапуск во время отправки")
        if pending:
            self.notify(*self.check_delivery(self.store.delivery(pending["id"])))
        while True:
            try:
                self.tick(datetime.now(timezone.utc))
                options = {"timeout": 5, "allowed_updates": ["message", "callback_query"]}
                offset = self.store.get("offset")
                if offset is not None:
                    options["offset"] = offset
                for update in self.api.call("getUpdates", **options):
                    try:
                        self.update(update)
                    except (ValueError, TelegramError, DeliveryUnknown) as error:
                        self.notify(str(error))
                    self.store.save("offset", update["update_id"] + 1)
            except (TelegramError, DeliveryUnknown) as error:
                print(f"Связь с Telegram · {error}", flush=True)
                time.sleep(5)


def main():
    owner = os.environ.get("OWNER_ID", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    channel = os.environ.get("TELEGRAM_CHANNEL", "@AureliaAOH2")
    if not re.fullmatch(r"[1-9][0-9]{0,15}", owner):
        raise SystemExit("Укажи OWNER_ID")
    if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}|-100[0-9]+", channel):
        raise SystemExit("Укажи TELEGRAM_CHANNEL как @имя или -100…")
    db_path = Path(os.environ.get("BOT_DB_PATH", str(ROOT / "state" / "bot.sqlite3"))).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path) + ".lock", timeout=0) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            raise SystemExit("С этой базой уже запущен другой экземпляр бота") from None
        api = Telegram(token)
        store = Store(db_path)
        store.seed()
        print("Бот запущен", flush=True)
        Bot(api, store, int(owner), channel).run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
