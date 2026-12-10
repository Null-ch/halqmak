import csv
import io
import logging
import os
import secrets
import sqlite3
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from api import Api, ApiError
from panel import Panel
from presentation import button, subscription, table_button, traffic, utc_date
from squads import squad_options
from strelochnik import ExportError, fetch_txt, subscription_parts


PAGE_SIZE = 8
STATUSES = {"ACTIVE": "Активна", "DISABLED": "Отключена", "LIMITED": "Лимит исчерпан", "EXPIRED": "Истекла"}
ACCOUNT_ACTIONS = {"disable": "деактивировать", "enable": "активировать", "delete": "удалить"}
MENU_KEYS = (
    (("Создать одну", "count:1"), ("Своё количество", "custom")),
    (("TXT для Стрелочника", "txtlink"),),
    (("Готовые", "active"), ("Все", "all"), ("Используемые", "used")),
)
MENU_ACTIONS = {label: action for row in MENU_KEYS for label, action in row}
MENU_ACTIONS["Активные"] = "active"
LIST_TITLES = {
    "active": "Готовые подписки",
    "all": "Все подписки",
    "used": "Используемые подписки",
}
ISSUE_FILTERS = {"all": "Все", "issued": "Выданные", "unissued": "Невыданные"}
LOG = logging.getLogger("halqmak")


class Bot:
    def __init__(self, telegram, panel, admins, max_batch, db):
        self.telegram = telegram
        self.panel = panel
        self.admins = admins
        self.max_batch = max_batch
        self.db = db
        self.db.execute("CREATE TABLE IF NOT EXISTS issued_subscriptions (user_id INTEGER PRIMARY KEY)")
        self.db.execute("CREATE TABLE IF NOT EXISTS bot_migrations (name TEXT PRIMARY KEY)")
        self.confirmations = {}
        self.squad_choices = {}
        self.inputs = {}
        self.actions = {}
        self.views = {}

    def mark_existing_subscriptions_issued(self):
        migration = ("mark_existing_subscriptions_issued",)
        if self.db.execute("SELECT 1 FROM bot_migrations WHERE name = ?", migration).fetchone():
            return

        # Fetch the complete snapshot before writing, so a failed panel page leaves no partial import.
        existing = [(user["id"],) for user in self.panel.users(active_only=False)]
        if any(type(user_id) is not int or user_id <= 0 for (user_id,) in existing):
            raise ValueError("Панель вернула некорректный ID подписки.")
        with self.db:
            marker = self.db.execute("INSERT OR IGNORE INTO bot_migrations VALUES (?)", migration)
            if not marker.rowcount:
                return
            result = self.db.executemany("INSERT OR IGNORE INTO issued_subscriptions VALUES (?)", existing)
        LOG.info("Marked %d existing subscriptions as issued", result.rowcount)

    def call(self, method, request_timeout=15, **payload):
        data = self.telegram.call("POST", "/" + method, json=payload, timeout=request_timeout)
        if not data["ok"]:
            raise ApiError("Telegram", data.get("error_code"))
        return data["result"]

    def screen(self, chat, text, rows=(), message=None):
        payload = {
            "chat_id": chat,
            "text": text,
            "reply_markup": {"inline_keyboard": list(rows)},
            "link_preview_options": {"is_disabled": True},
        }
        if message is not None:
            return self.call("editMessageText", message_id=message, **payload)
        return self.call("sendMessage", **payload)

    def table(self, chat, title, headers, data, rows, message=None, *,
              details=(), extra_tables=(), fallback_row_names=False):
        tables = (("", headers, data), *extra_tables)
        blocks = [{"type": "heading", "text": title, "size": 3}]
        blocks.extend({"type": "paragraph", "text": detail} for detail in details)
        for caption, columns, entries in tables:
            if caption:
                blocks.append({"type": "heading", "text": caption, "size": 4})
            cells = [[{"text": text, "is_header": True, "align": "left"} for text in columns]]
            cells.extend([{"text": value if isinstance(value, (dict, list)) else str(value),
                           "align": "left", "valign": "middle"}
                          for value in row] for row in entries)
            blocks.append({"type": "table", "cells": cells, "is_compact": True})
        content = {"blocks": blocks}
        payload = {"chat_id": chat, "rich_message": content, "reply_markup": {"inline_keyboard": rows}}
        try:
            if message is not None:
                return self.call("editMessageText", message_id=message, **payload)
            return self.call("sendRichMessage", **payload)
        except ApiError as error:
            if error.status not in {400, 404}:
                raise
        lines, fallback_rows = [title, *details, ""], []
        for row in (row for _, _, entries in tables for row in entries):
            labels, buttons = [], []
            for value in row:
                for part in value if isinstance(value, list) else [value]:
                    if isinstance(part, dict):
                        fallback = {**part["button"]}
                        if fallback.get("style") == "link":
                            del fallback["style"]
                        buttons.append(fallback)
                    elif str(part).strip() and part != "—":
                        labels.append(str(part).strip())
            if fallback_row_names and isinstance(row[0], dict):
                labels.insert(0, row[0]["button"]["text"])
            if labels:
                lines.append(" · ".join(labels))
            if buttons:
                fallback_rows.append(buttons)
        return self.screen(chat, "\n".join(lines)[:3900], fallback_rows + rows, message)

    def menu(self, chat):
        self.inputs.pop(chat, None)
        self.actions.pop(chat, None)
        self.confirmations.pop(chat, None)
        self.squad_choices.pop(chat, None)
        return self.call("sendMessage", chat_id=chat, text="Управление подписками",
                         reply_markup={
                             "keyboard": [[{"text": label} for label, _ in row] for row in MENU_KEYS],
                             "resize_keyboard": True,
                             "is_persistent": True,
                         })

    def choose_squad(self, chat, action, message=None):
        self.inputs.pop(chat, None)
        self.actions.pop(chat, None)
        self.confirmations.pop(chat, None)
        self.squad_choices.pop(chat, None)
        options = squad_options(self.panel.squads())
        if not options:
            return self.screen(chat, "В панели нет ни Flow, ни USA.", message=message)
        code = secrets.token_hex(8)
        self.squad_choices[chat] = (code, action, options)
        return self.squad_page(chat, code, 0, message)

    def squad_page(self, chat, code, page, message):
        pending = self.squad_choices.get(chat)
        if pending is None or pending[0] != code:
            return self.screen(chat, "Выбор сквада устарел. Откройте его заново.", message=message)
        _, action, options = pending
        start = page * PAGE_SIZE
        if not 0 <= start < len(options):
            return
        rows = [[button(name, f"squad:{code}:{index}")]
                for index, (_, name) in enumerate(options[start:start + PAGE_SIZE], start)]
        navigation = []
        if page:
            navigation.append(button("←", f"squads:{code}:{page - 1}"))
        if start + PAGE_SIZE < len(options):
            navigation.append(button("→", f"squads:{code}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([button("Отмена", f"squadcancel:{code}")])
        title = LIST_TITLES.get(action, "Создание подписок")
        return self.screen(chat, f"{title}\nВыберите внутренний сквад.", rows, message)

    def select_squad(self, chat, code, index, message):
        pending = self.squad_choices.get(chat)
        if pending is None or pending[0] != code:
            return self.screen(chat, "Выбор сквада устарел. Откройте его заново.", message=message)
        _, action, options = pending
        if not 0 <= index < len(options):
            return
        del self.squad_choices[chat]
        squad, name = options[index]
        if action == "custom":
            self.inputs[chat] = (squad, name)
            return self.screen(chat, f"Сквад: {name}\nСколько записей создать? Отправьте число от 1 до {self.max_batch}.",
                               [[button("Отмена", "cancel")]], message)
        if action == "count:1":
            return self.confirm(chat, 1, squad, name, message)
        self.screen(chat, "Загружаю подписки…", message=message)
        users = list(self.panel.users(active_only=action == "active", squad=squad))
        if action == "used":
            try:
                users = self.panel.used_users(users)
            except (ApiError, KeyError) as error:
                LOG.warning("Could not filter subscriptions by HWID (%s)", error)
                return self.screen(chat, "Не удалось получить данные об устройствах из панели.",
                                   [[button("Повторить выбор", "used")]], message)
        return self.results(chat, f"{LIST_TITLES[action]}: {len(users)}", users, message,
                            details=(f"Сквад: {name}",), known_used=action == "used")

    def confirm(self, chat, count, squad, name, message=None):
        self.inputs.pop(chat, None)
        self.actions.pop(chat, None)
        code = secrets.token_hex(8)
        self.confirmations[chat] = (code, count, squad, name)
        self.screen(chat, f"Создать учётные записи: {count}\nСквад: {name}\nСрок в панели: до {self.panel.expiry[:10]}", [
            [button("Создать", f"create:{code}", "success")],
            [button("Создать для Стрелочника (без HWID)", f"stcreate:{code}")],
            [button("Отмена", "cancel")],
        ], message)

    def issue_button(self, user_id, page, issued, code=""):
        if code:
            label = "✕" if issued else "✓"
        else:
            label = "Отменить выдачу" if issued else "Выдана"
        action = f"issue:{int(not issued)}:{user_id}:{page}:{code}"
        return table_button(label, callback_data=action)

    def set_issued(self, user_id, issued):
        with self.db:
            if issued:
                self.db.execute("INSERT OR IGNORE INTO issued_subscriptions VALUES (?)", (user_id,))
            else:
                self.db.execute("DELETE FROM issued_subscriptions WHERE user_id = ?", (user_id,))

    def filtered_users(self, users, issue_filter):
        issued_ids = {row[0] for row in self.db.execute("SELECT user_id FROM issued_subscriptions")}
        if issue_filter != "all":
            users = [user for user in users if (user.get("id") in issued_ids) == (issue_filter == "issued")]
        return users, issued_ids

    def device_status(self, user_id, usage):
        if not user_id:
            return "Н/Д"
        if user_id not in usage:
            devices = self.panel.devices(user_id)
            usage[user_id] = "Есть" if devices else "Нет" if devices == [] else "Н/Д"
        return usage[user_id]

    def show(self, chat, code, index, message=None, *, issue_filter=None):
        current = self.views.get(chat)
        if current is None or code != current[0]:
            return self.screen(chat, "Список устарел. Откройте его заново.", message=message)
        _, title, all_users, details, usage, selected = current
        if issue_filter is not None:
            selected = issue_filter
            self.views[chat] = (*current[:5], selected)
        users, issued_ids = self.filtered_users(all_users, selected)
        pages = max(1, (len(users) + PAGE_SIZE - 1) // PAGE_SIZE)
        if index < 0:
            return
        index = min(index, pages - 1)
        rows = [[button(f"✓ {label}" if key == selected else label, f"issuedfilter:{code}:{key}")
                 for key, label in ISSUE_FILTERS.items()]]
        if selected != "all":
            details = (*details, f"По фильтру: {len(users)}")
        entries = users[index * PAGE_SIZE:(index + 1) * PAGE_SIZE]
        data = []
        for user in entries:
            url = subscription(user)
            user_id = user.get("id")
            name = user["username"]
            usage_label = self.device_status(user_id, usage)
            issue = "—"
            if user_id:
                name = table_button(name, callback_data=f"card:{user_id}:{index}", style="link")
                issued = user_id in issued_ids
                issue = ["Выдано" if issued else "Не выдано", self.issue_button(user_id, index, issued, code)]
            link = "—"
            if url and len(url) <= 256:
                link = table_button("📄", copy_text={"text": url})
            elif url:
                link = table_button("↗", url=url)
            data.append([name, usage_label, link, issue])
        navigation = []
        if index:
            navigation.append(button("←", f"page:{code}:{index - 1}"))
        if index + 1 < pages:
            navigation.append(button("→", f"page:{code}:{index + 1}"))
        if navigation:
            rows.append(navigation)
        if users:
            rows.append([button("Скачать CSV", f"csv:{code}")])
        if pages > 1:
            details = (*details, f"Страница {index + 1} из {pages}")
        if not entries:
            return self.screen(chat, "\n".join((title, *details)), rows, message)
        return self.table(chat, title, ("Подписка", "ID", "Ссылка", "Выдача"), data, rows, message,
                          details=details, fallback_row_names=True)

    def issue_from_list(self, chat, code, page, user_id, issued, message):
        current = self.views.get(chat)
        if current is None or current[0] != code:
            return self.screen(chat, "Список устарел. Откройте его заново.", message=message)
        if page < 0 or not any(user.get("id") == user_id for user in current[2]):
            return
        if self.panel.user(user_id) is None:
            return self.screen(chat, "Подписка недоступна.", message=message)
        self.set_issued(user_id, issued)
        return self.show(chat, code, page, message)

    def results(self, chat, title, users, message=None, *, details=(), known_used=False):
        code = secrets.token_hex(6)
        usage = {user["id"]: "Есть" for user in users} if known_used else {}
        self.views[chat] = (code, title, users, details, usage, "all")
        self.show(chat, code, 0, message)

    def export(self, chat, code):
        current = self.views.get(chat)
        if current is None or current[0] != code:
            return self.screen(chat, "Список устарел. Откройте его заново.")
        users, issued_ids = self.filtered_users(current[2], current[5])
        if not users:
            return self.screen(chat, "По выбранному фильтру нет подписок.")
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter=";")
        writer.writerow(["Подписка", "Ссылка", "ID", "Выдача"])
        for user in users:
            user_id = user.get("id")
            writer.writerow([
                user["username"], subscription(user), self.device_status(user_id, current[4]),
                "Выдано" if user_id in issued_ids else "Не выдано",
            ])
        self.telegram.call("POST", "/sendDocument",
                           data={"chat_id": str(chat)},
                           files={"document": ("subscriptions.csv", buffer.getvalue().encode("utf-8-sig"), "text/csv")})

    def back_to_list(self, chat, page):
        current = self.views.get(chat)
        if current:
            return button("← К списку", f"page:{current[0]}:{page}")
        return button("Все подписки", "all")

    def card(self, chat, user_id, page, message, *, issued=None, details=()):
        self.squad_choices.pop(chat, None)
        self.inputs.pop(chat, None)
        self.confirmations.pop(chat, None)
        self.actions.pop(chat, None)
        user = self.panel.user(user_id)
        if user is None:
            return self.screen(chat, "\n".join((*details, "Подписка недоступна.")),
                               [[self.back_to_list(chat, page)]], message)
        if issued is not None:
            self.set_issued(user_id, issued)
        is_issued = self.db.execute(
            "SELECT 1 FROM issued_subscriptions WHERE user_id = ?", (user_id,)
        ).fetchone() is not None
        issue = self.issue_button(user_id, page, is_issued)
        usage = user.get("userTraffic") or user
        devices = self.panel.devices(user_id)
        squads = ", ".join(squad["name"] for squad in user.get("activeInternalSquads", []))
        limit = user.get("trafficLimitBytes")
        data = [
            ("ID", user_id),
            ("Статус", STATUSES.get(user.get("status"), "—")),
            ("Выдача", "Выдана" if is_issued else "Не выдана"),
            ("Создана", utc_date(user.get("createdAt"))),
            ("Действует до", utc_date(user.get("expireAt"))),
            ("Первое подключение", utc_date(usage.get("firstConnectedAt"))),
            ("Последнее подключение", utc_date(usage.get("onlineAt"))),
            ("Трафик за период", f'{traffic(usage.get("usedTrafficBytes"))} / {traffic(limit) if limit != 0 else "без лимита"}'),
            ("Трафик за всё время", traffic(usage.get("lifetimeUsedTrafficBytes"))),
            ("Внутренние сквады", squads[:600] or "—"),
        ]
        if uuid := user.get("externalSquadUuid"):
            data.append(("Внешний сквад", self.panel.external_squad(uuid)))
        url = subscription(user)
        if url:
            data.append(("Подписка", table_button("Открыть", url=url)))
        controls = [issue]
        if url and len(url) <= 256:
            controls.insert(0, table_button("Копировать", copy_text={"text": url}))
        data.append(("", controls))
        extra_tables = []
        if devices:
            device_rows = [
                (
                    str(device.get("deviceModel") or "—")[:100],
                    "\n".join(str(device[field])[:100] for field in ("platform", "osVersion")
                              if device.get(field)) or "—",
                )
                for device in devices[:100]
            ]
            caption = f"Зарегистрированные устройства · {len(devices)}"
            if len(devices) > len(device_rows):
                caption += f" · показано {len(device_rows)}"
            extra_tables.append((caption, ("Модель", "Платформа / ОС"), device_rows))
        else:
            data.append(("Зарегистрированные устройства", "Нет устройств" if devices == [] else "Данные недоступны"))
        rows = []
        if url and user.get("status") == "ACTIVE":
            rows.append([button("TXT для Стрелочника", f"txt:{user_id}:{page}")])
        status_action = "enable" if user.get("status") == "DISABLED" else "disable"
        rows.append([button(ACCOUNT_ACTIONS[status_action].capitalize(),
                            f"action:{status_action}:{user_id}:{page}")])
        rows.append([button("Удалить", f"action:delete:{user_id}:{page}", "danger")])
        rows.append([self.back_to_list(chat, page)])
        return self.table(chat, user["username"], ("Поле", "Значение"), data, rows, message,
                          details=details, extra_tables=extra_tables)

    def confirm_action(self, chat, action, user_id, page, message):
        self.squad_choices.pop(chat, None)
        self.inputs.pop(chat, None)
        self.confirmations.pop(chat, None)
        self.actions.pop(chat, None)
        user = self.panel.user(user_id)
        if user is None:
            return self.screen(chat, "Подписка недоступна.",
                               [[self.back_to_list(chat, page)]], message)
        token = secrets.token_hex(8)
        self.actions[chat] = (token, action, user_id, page, False)
        verb = ACCOUNT_ACTIONS[action].capitalize()
        return self.screen(chat, f"{verb} подписку {user['username']} (ID {user_id})?", [
            [button("Продолжить", f"verify:{token}"),
             button("Отмена", f"card:{user_id}:{page}")],
        ], message)

    def verify_action(self, chat, token, message):
        pending = self.actions.get(chat)
        if pending is None or pending[0] != token or pending[1] not in ACCOUNT_ACTIONS or pending[4]:
            return self.screen(chat, "Подтверждение устарело.", message=message)
        del self.actions[chat]
        _, action, user_id, page, _ = pending
        user = self.panel.user(user_id)
        if user is None:
            return self.screen(chat, "Подписка недоступна.",
                               [[self.back_to_list(chat, page)]], message)
        final_token = secrets.token_hex(8)
        self.actions[chat] = (final_token, action, user_id, page, True)
        verb = ACCOUNT_ACTIONS[action]
        text = f"Вы точно хотите {verb} подписку {user['username']} (ID {user_id})?"
        if action == "delete":
            text += "\nУдаление нельзя отменить."
        return self.screen(chat, text, [
            [button(f"Да, {verb}", f"apply:{final_token}", "success" if action == "enable" else "danger"),
             button("Отмена", f"card:{user_id}:{page}")],
        ], message)

    def apply_action(self, chat, token, message):
        pending = self.actions.get(chat)
        if pending is None or pending[0] != token or pending[1] not in ACCOUNT_ACTIONS or not pending[4]:
            return self.screen(chat, "Подтверждение устарело.", message=message)
        del self.actions[chat]
        _, action, user_id, page, _ = pending
        try:
            user = self.panel.change(user_id, action)
        except ApiError as error:
            LOG.warning("Account action %s failed for ID %s (%s)", action, user_id, error)
            return self.card(chat, user_id, page, message,
                             details=("Панель не подтвердила операцию.",))
        # Other administrators may have the same subscription in their cached lists.
        self.views.clear()
        if user is None:
            text = "Подписка недоступна."
        elif action == "delete":
            self.set_issued(user_id, False)
            text = f"Подписка {user['username']} удалена."
        else:
            return self.card(chat, user_id, page, message)
        return self.screen(chat, text, [[self.back_to_list(chat, page)]], message)

    def receive_txt_links(self, chat, value):
        links = [line.strip() for line in value.splitlines() if line.strip()]
        if not 1 <= len(links) <= self.max_batch:
            return self.screen(chat, f"Пришлите от 1 до {self.max_batch} ссылок, каждую с новой строки.")
        users = []
        seen = set()
        try:
            for index, link in enumerate(links, 1):
                base, short_id = subscription_parts(link)
                if short_id in seen:
                    raise ExportError("Эта подписка указана дважды.")
                user = self.panel.user_by_short_id(short_id)
                if user is None or base != subscription_parts(subscription(user))[0]:
                    raise ExportError("Ссылка не совпадает с подпиской в нашей панели.")
                seen.add(short_id)
                users.append(user)
        except (ApiError, ExportError) as error:
            return self.screen(chat, f"Строка {index}. {error}", [[button("Отмена", "cancel")]])
        self.inputs.pop(chat, None)
        return self.prepare_txt(chat, users)

    def prepare_txt(self, chat, users, page=0, message=None):
        self.actions.pop(chat, None)
        if not users or any(not user or user.get("status") != "ACTIVE" for user in users):
            return self.screen(chat, "Для выгрузки нужны активные подписки.", message=message)
        try:
            for user in users:
                subscription_parts(subscription(user))
        except ExportError as error:
            return self.screen(chat, f"{user['username']} · {error}", message=message)
        changes = [user["username"] for user in users if user.get("hwidDeviceLimit") != 0]
        if changes:
            token = secrets.token_hex(8)
            targets = [(u["id"], u["shortUuid"], u.get("hwidDeviceLimit") != 0) for u in users]
            self.actions[chat] = (token, "txt", targets, page, False)
            names = ", ".join(changes[:8])
            if len(changes) > 8:
                names += f" и ещё {len(changes) - 8}"
            cancel = f"card:{users[0]['id']}:{page}" if len(users) == 1 else "cancel"
            return self.screen(chat, f"Отключить проверку HWID для {names} и получить TXT?",
                               [[button("Отключить HWID и получить TXT", f"stapply:{token}")],
                                [button("Отмена", cancel)]], message)
        return self.send_txt(chat, users)

    def send_txt(self, chat, users, *, preparation_errors=()):
        total = len(users) + len(preparation_errors)
        files, failures = [], list(preparation_errors)
        for user in users:
            try:
                content = fetch_txt(user)
            except ExportError as error:
                failures.append(f"{user['username']} · {error}")
                continue
            files.append((f"strelochnik-{user['id']}.txt", content))
        if files:
            if total == 1:
                name, data = files[0]
                document = (name, data, "text/plain")
                caption = f"Стрелочник · {users[0]['username']} · ключей: {len(data.splitlines())}"
            else:
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                    for name, data in files:
                        archive.writestr(name, data)
                document = ("strelochnik.zip", buffer.getvalue(), "application/zip")
                caption = f"TXT для Стрелочника · готово {len(files)} из {total}. В имени файла указан ID подписки."
            self.telegram.call("POST", "/sendDocument", data={"chat_id": str(chat), "caption": caption},
                               files={"document": document})
        if failures:
            self.screen(chat, ("Не удалось собрать TXT:\n" + "\n".join(failures))[:3900])

    def apply_txt(self, chat, token, message):
        pending = self.actions.get(chat)
        if not pending or pending[0] != token or pending[1] != "txt":
            return self.screen(chat, "Подтверждение устарело.", message=message)
        del self.actions[chat]
        _, _, targets, _, _ = pending
        users = []
        for user_id, short_id, allow_change in targets:
            user = self.panel.user(user_id)
            if (not user or user.get("shortUuid") != short_id or user.get("status") != "ACTIVE"
                    or (not allow_change and user.get("hwidDeviceLimit") != 0)):
                return self.screen(chat, "Подписки изменились. Начните выгрузку заново.", message=message)
            users.append(user)
        updated, failures = [], []
        for user in users:
            if user.get("hwidDeviceLimit") != 0:
                try:
                    result = self.panel.disable_hwid(user["id"])
                except ApiError:
                    result = None
                if (not result or result.get("hwidDeviceLimit") != 0 or result.get("status") != "ACTIVE"
                        or result.get("shortUuid") != user["shortUuid"]):
                    failures.append(f"{user['username']} · панель не подтвердила отключение HWID.")
                    continue
                user = result
            updated.append(user)
        return self.send_txt(chat, updated, preparation_errors=failures)

    def create(self, chat, code, message, *, strelochnik=False):
        pending = self.confirmations.get(chat)
        if pending is None or pending[0] != code:
            return self.screen(chat, "Подтверждение устарело.", message=message)
        del self.confirmations[chat]
        _, count, squad, name = pending
        self.screen(chat, f"Создаю учётные записи: 0 из {count}", message=message)
        users, failures = [], []
        last_update = time.monotonic()
        for index in range(1, count + 1):
            username = f"{name.lower()}_{code}_{index:03d}"
            try:
                users.append(self.panel.create(username, squad, name, strelochnik=strelochnik))
            except ApiError as error:
                failures.append(username)
                LOG.warning("Creation failed for %s (%s)", username, error)
                if error.status in {401, 403, 429}:
                    break
            if index < count and time.monotonic() - last_update >= 3:
                last_update = time.monotonic()
                try:
                    self.screen(chat, f"Обработано: {index} из {count}", message=message)
                except ApiError:
                    pass
        title = f"Создано подписок: {len(users)}"
        details = []
        if failures:
            details.append(f"Панель не подтвердила: {len(failures)}")
        skipped = count - len(users) - len(failures)
        if skipped:
            details.append(f"Пропущено: {skipped}")
        missing = sum(not subscription(user) for user in users)
        if missing:
            details.append(f"Без ссылки в ответе панели: {missing}")
        self.results(chat, title, users, message, details=details)
        if strelochnik and users:
            self.prepare_txt(chat, users)

    def dispatch(self, update):
        callback = update.get("callback_query")
        message = (callback or update).get("message") or {}
        sender = (callback or message).get("from", {}).get("id")
        chat = message.get("chat", {}).get("id")
        allowed = sender in self.admins and chat == sender and message["chat"]["type"] == "private"
        if callback:
            answer = {"callback_query_id": callback["id"]}
            if not allowed:
                answer.update(text="Доступ закрыт.", show_alert=True)
            try:
                self.call("answerCallbackQuery", **answer)
            except ApiError as error:
                if error.status != 400:
                    raise
        if not allowed:
            return
        if callback:
            action = callback.get("data", "")
            message_id = message["message_id"]
        else:
            value = message.get("text", "").strip()
            command = value.split(maxsplit=1)[0].split("@")[0] if value else ""
            if command in {"/start", "/menu", "/cancel"}:
                return self.menu(chat)
            action = MENU_ACTIONS.get(value)
            message_id = None
            if action is None and self.inputs.get(chat) == "txt":
                return self.receive_txt_links(chat, value)
            if action is None and chat in self.inputs:
                if value.isascii() and value.isdecimal() and len(value) <= 3:
                    count = int(value)
                    if 1 <= count <= self.max_batch:
                        return self.confirm(chat, count, *self.inputs[chat])
                return self.screen(chat, f"Введите целое число от 1 до {self.max_batch}.",
                                   [[button("Отмена", "cancel")]])
            if action is None:
                return
        if action == "menu":
            return self.menu(chat)
        if action == "txtlink":
            self.actions.pop(chat, None)
            self.confirmations.pop(chat, None)
            self.squad_choices.pop(chat, None)
            self.inputs[chat] = "txt"
            return self.screen(chat, "Пришлите одну или несколько персональных ссылок, каждую с новой строки.",
                               [[button("Отмена", "cancel")]], message_id)
        if action.startswith("txt:"):
            _, user_id, page = action.split(":")
            return self.prepare_txt(chat, [self.panel.user(int(user_id))], int(page), message_id)
        if action.startswith("stapply:"):
            return self.apply_txt(chat, action.split(":")[1], message_id)
        if action == "cancel":
            self.inputs.pop(chat, None)
            self.confirmations.pop(chat, None)
            self.actions.pop(chat, None)
            return self.screen(chat, "Операция отменена.", message=message_id)
        if action in {"custom", "count:1"} or action in LIST_TITLES:
            return self.choose_squad(chat, action, message_id)
        if action.startswith("squads:"):
            _, code, page = action.split(":")
            return self.squad_page(chat, code, int(page), message_id)
        if action.startswith("squad:"):
            _, code, index = action.split(":")
            return self.select_squad(chat, code, int(index), message_id)
        if action.startswith("squadcancel:"):
            pending = self.squad_choices.get(chat)
            if pending and pending[0] == action.split(":")[1]:
                del self.squad_choices[chat]
                return self.screen(chat, "Выбор отменён.", message=message_id)
            return
        if action.startswith("stcreate:"):
            return self.create(chat, action.split(":")[1], message_id, strelochnik=True)
        if action.startswith("create:"):
            return self.create(chat, action.split(":")[1], message_id)
        if action.startswith("page:"):
            self.actions.pop(chat, None)
            _, code, index = action.split(":")
            return self.show(chat, code, int(index), message_id)
        if action.startswith("csv:"):
            return self.export(chat, action.split(":")[1])
        if action.startswith("issuedfilter:"):
            _, code, issue_filter = action.split(":")
            if issue_filter in ISSUE_FILTERS:
                self.actions.pop(chat, None)
                return self.show(chat, code, 0, message_id, issue_filter=issue_filter)
        if action.startswith("issue:"):
            _, state, user_id, page, code = action.split(":")
            if state not in {"0", "1"}:
                return
            user_id, page, issued = int(user_id), int(page), state == "1"
            if code:
                return self.issue_from_list(chat, code, page, user_id, issued, message_id)
            return self.card(chat, user_id, page, message_id, issued=issued)
        if action.startswith("card:"):
            _, user_id, page = action.split(":")
            return self.card(chat, int(user_id), int(page), message_id)
        if action.startswith("action:"):
            _, operation, user_id, page = action.split(":")
            if operation in ACCOUNT_ACTIONS:
                return self.confirm_action(chat, operation, int(user_id), int(page), message_id)
        if action.startswith("verify:"):
            return self.verify_action(chat, action.split(":")[1], message_id)
        if action.startswith("apply:"):
            return self.apply_action(chat, action.split(":")[1], message_id)

    def run(self):
        offset = 0
        delay = 1
        while True:
            try:
                updates = self.call("getUpdates", request_timeout=40, timeout=30, offset=offset,
                                    allowed_updates=["message", "callback_query"])
                delay = 1
            except ApiError as error:
                LOG.warning("Polling failed (%s)", error)
                time.sleep(delay)
                delay = min(30, delay * 2)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    self.dispatch(update)
                except (ApiError, KeyError, ValueError, TypeError, sqlite3.Error) as error:
                    LOG.warning("Update failed (%s)", error if isinstance(error, ApiError) else type(error).__name__)
                    envelope = update.get("callback_query") or update
                    chat = (envelope.get("message") or {}).get("chat", {}).get("id")
                    if chat in self.admins:
                        try:
                            self.screen(chat, "Не удалось завершить операцию. Проверьте готовые подписки.",
                                        [[button("Готовые подписки", "active")]])
                        except ApiError:
                            pass


def main():
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    admins = {int(value.strip()) for value in os.environ["TELEGRAM_ADMIN_IDS"].split(",")}
    max_batch = int(os.getenv("MAX_BATCH", "100"))
    if min(admins) <= 0 or not 20 <= max_batch <= 999:
        raise ValueError("Проверьте TELEGRAM_ADMIN_IDS и MAX_BATCH (20–999).")
    telegram_url = os.environ["TELEGRAM_API_URL"].rstrip("/")
    telegram = Api("Telegram", telegram_url + "/bot" + os.environ["TELEGRAM_BOT_TOKEN"])
    expiry = os.getenv("REM_EXPIRE_AT", "2099-01-01T00:00:00.000Z")
    if datetime.fromisoformat(expiry.replace("Z", "+00:00")) <= datetime.now(timezone.utc):
        raise ValueError("REM_EXPIRE_AT должна быть будущей датой с часовым поясом.")
    panel = Panel(Api("Remnawave", os.environ["REM_BASE_URL"], os.environ["REM_API_TOKEN"]), expiry)
    db_path = Path(os.getenv("HALQMAK_DB_PATH", ".halqmak/subscriptions.sqlite3"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    try:
        bot = Bot(telegram, panel, admins, max_batch, db)
        bot.mark_existing_subscriptions_issued()
        bot.run()
    finally:
        db.close()


if __name__ == "__main__":
    main()
