import json
import re
from html import escape
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

HEADING = "А ВЫ ЗНАЛИ?"
QUESTION = "А О КАКОЙ СТРАНЕ РАССКАЗАТЬ ДАЛЬШЕ?"
COMMENTS = "(Пишите свои варианты в комментариях)"


class TelegramError(Exception):
    def __init__(self, code, description):
        super().__init__(description)
        self.code = code


class DeliveryUnknown(Exception):
    pass


class Telegram:
    def __init__(self, token):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("Проверь TELEGRAM_BOT_TOKEN")
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **params):
        request = Request(self.base + method, json.dumps(params).encode(), {
            "Content-Type": "application/json",
        })
        try:
            try:
                response = urlopen(request, timeout=18)
            except HTTPError as error:
                response = error
            with response:
                data = json.load(response)
                if response.status >= 500:
                    raise DeliveryUnknown("Telegram вернул ошибку сервера")
        except (URLError, OSError, ValueError):
            raise DeliveryUnknown("Telegram не подтвердил запрос") from None
        if data.get("ok"):
            return data["result"]
        raise TelegramError(data.get("error_code"), data.get("description", "Ошибка Telegram"))


def valid_url(value):
    try:
        parts = urlsplit(value)
        return (parts.scheme == "https" and bool(parts.hostname)
                and not parts.username and not parts.password
                and not any(char.isspace() for char in value))
    except ValueError:
        return False


def channel_url(value):
    return valid_url(value) and urlsplit(value).hostname == "t.me"


def units(text):
    return len(text.encode("utf-16-le")) // 2


def post_text(post, settings):
    hook, story, tags = (post[key] for key in ("hook", "story", "tags"))
    hook_markup = re.sub(r"__([^_\n]+)__", r"<u>\1</u>", escape(hook))
    hook = re.sub(r"__([^_\n]+)__", r"\1", hook)
    footer = f"{settings['prompt']}\n{settings['comments']}".strip()
    plain = "\n\n".join(filter(None, (HEADING, hook, story, footer, tags, "AURELIA")))
    tag = "blockquote expandable" if settings["collapse"] else "blockquote"
    markup = [
        f"<b>{HEADING}</b>",
        f"<b>{hook_markup}</b>",
        f"<{tag}>{escape(story)}</blockquote>",
    ]
    if footer:
        markup.append("\n".join(filter(None, (
            f"<b>{escape(settings['prompt'])}</b>" if settings["prompt"] else "",
            escape(settings["comments"]),
        ))))
    if tags:
        markup.append(escape(tags))
    markup.append(f'<a href="{escape(settings["link"], quote=True)}">AURELIA</a>')
    return plain, "\n\n".join(markup)


def text_message(chat, text, buttons=None, *, html=False, reply_to=None):
    params = {"chat_id": chat, "text": text, "link_preview_options": {"is_disabled": True}}
    if html:
        params["parse_mode"] = "HTML"
    if buttons:
        params["reply_markup"] = {"inline_keyboard": buttons}
    if reply_to is not None:
        params["reply_parameters"] = {"message_id": reply_to}
    return params


def post_parts(post, settings, chat, buttons=None):
    plain, markup = post_text(post, settings)
    if units(plain) > 4096:
        raise ValueError("Пост превышает лимит Telegram в 4 096 символов")
    photo = post["photo"]
    if not photo:
        return [("sendMessage", text_message(chat, markup, buttons, html=True))]
    params = {"chat_id": chat, "photo": photo}
    if units(plain) <= 1024:
        params.update(caption=markup, parse_mode="HTML")
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        return [("sendPhoto", params)]
    return [("sendPhoto", params), ("sendMessage", text_message(chat, markup, buttons, html=True))]
