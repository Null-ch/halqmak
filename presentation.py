from datetime import datetime, timezone
from urllib.parse import urlsplit


def button(text, action, style=None):
    result = {"text": text, "callback_data": action}
    if style:
        result["style"] = style
    return result


def table_button(text, **action):
    return {"type": "button", "button": {"text": text, **action}}


def subscription(user):
    url = user.get("subscriptionUrl") or ""
    return url if urlsplit(url).scheme in {"https", "http"} and urlsplit(url).hostname else ""


def utc_date(value):
    if not value:
        return "—"
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return date.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")


def traffic(value):
    if value is None:
        return "—"
    for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
        if value < 1024 or unit == "ТиБ":
            return f"{value:.3g} {unit}"
        value /= 1024
