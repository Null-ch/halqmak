import io
import json
import os
import sqlite3
import unittest
import zipfile
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, unquote, urlsplit

import requests

from api import ApiError
from bot import Bot
from panel import Panel
from strelochnik import ExportError, export_keys, fetch_txt, subscription_parts


def account(n, limit):
    return {"id": n, "shortUuid": f"short_{n}", "status": "ACTIVE", "username": f"usa_{n}",
            "hwidDeviceLimit": limit, "subscriptionUrl": f"https://subs.example/share/short_{n}"}


def config():
    return [{"outbounds": [
        {"protocol": "blackhole"},
        {"protocol": "hysteria", "settings": {"address": "vpn.example", "port": 443},
         "streamSettings": {"security": "tls", "network": "hysteria", "hysteriaSettings": {"auth": "test/?&+"},
                            "tlsSettings": {"serverName": "demo.example", "alpn": ["h3"]}}},
        {"protocol": "vless", "settings": {"vnext": [
            {"address": "vpn.example", "port": 8443, "users": [{"id": "test-vless"}]}]},
         "streamSettings": {"network": "xhttp", "security": "reality",
                            "realitySettings": {"password": "test-public-key", "serverName": "demo.example"},
                            "xhttpSettings": {"path": "/test?q=a&b", "mode": "auto"}}},
    ]}]


class ConverterTests(unittest.TestCase):
    def test_roundtrip(self):
        lines = export_keys(config()).decode().splitlines()
        hy, vl = map(urlsplit, lines)
        self.assertEqual(unquote(hy.username), "test/?&+")
        self.assertEqual(vl.username, "test-vless")
        self.assertEqual(parse_qs(vl.query)["path"], ["/test?q=a&b"])

    def test_stub_and_unsupported_fail_whole_account(self):
        cfg = config()
        cfg[0]["outbounds"][2]["settings"]["vnext"][0]["address"] = "0.0.0.0"
        with self.assertRaises(ExportError):
            export_keys(cfg)
        cfg[0]["outbounds"][2]["protocol"] = "unsupported"
        with self.assertRaises(ExportError):
            export_keys(cfg)

    def test_canonical_url(self):
        self.assertEqual(subscription_parts("https://SUBS.example:443/share/abc/json/"),
                         ("https://subs.example/share/abc", "abc"))
        for url in ["http://subs.example/aa", "https://u@subs.example/aa", "https://subs.example/aa?token=x"]:
            with self.assertRaises(ExportError):
                subscription_parts(url)


class SubscriptionRedirectTests(unittest.TestCase):
    def setUp(self):
        self.user = account(7, 0)
        self.url = self.user["subscriptionUrl"] + "/json"
        self.get = self.enterContext(patch("strelochnik.requests.get"))
        self.enterContext(patch.dict(os.environ, {"STRELOCHNIK_REDIRECT_ORIGIN": "", "STRELOCHNIK_SOURCE": "subscription"}))

    def response(self, status, location=None, body=b""):
        response = requests.Response()
        response.status_code = status
        response.raw = io.BytesIO(body)
        if location:
            response.headers["Location"] = location
        return response

    def test_panel_source(self):
        os.environ.update(STRELOCHNIK_SOURCE="panel", REM_BASE_URL="https://panel.example/api/")
        self.get.return_value = self.response(200, body=json.dumps(config()).encode())
        self.assertEqual(fetch_txt(self.user), export_keys(config()))
        self.get.assert_called_once_with("https://panel.example/api/sub/short_7/json",
            headers={"Accept": "application/json", "User-Agent": "Strelochnik/0.5"},
            allow_redirects=False, stream=True, timeout=15)

    def test_panel_rejects_redirect_and_invalid_id(self):
        os.environ.update(STRELOCHNIK_SOURCE="panel", REM_BASE_URL="https://panel.example/api",
                          STRELOCHNIK_REDIRECT_ORIGIN="https://new.example")
        for target in ["/other", "https://new.example/json"]:
            self.get.return_value = self.response(301, target)
            with self.assertRaisesRegex(ExportError, "301"):
                fetch_txt(self.user)
        with self.assertRaises(ExportError):
            fetch_txt(dict(self.user, shortUuid="../path"))
        self.assertEqual(self.get.call_count, 2)

    def test_domain_migration_and_trailing_slash(self):
        os.environ["STRELOCHNIK_REDIRECT_ORIGIN"] = "https://new.example:443"
        new = "https://new.example/share/short_7/json"
        self.get.side_effect = [self.response(301, new), self.response(308, "json/"),
                                self.response(200, body=json.dumps(config()).encode())]
        self.assertEqual(fetch_txt(self.user), export_keys(config()))
        self.assertEqual([call.args[0] for call in self.get.call_args_list], [self.url, new, new + "/"])
        for call in self.get.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertEqual(call.kwargs["headers"], {"Accept": "application/json", "User-Agent": "Strelochnik/0.5"})

    def test_untrusted_or_invalid_redirect(self):
        for url in ("http://subs.example/share/short_7/json", "//foreign.example/path",
                    "https://subs.example:444/path", "https://user@subs.example/path"):
            with self.subTest(url=url):
                self.get.reset_mock()
                self.get.return_value = self.response(302, url)
                with self.assertRaises(ExportError):
                    fetch_txt(self.user)
                self.get.assert_called_once()

    def test_missing_location_or_loop(self):
        for location in (None, "/share/short_7/json#fragment"):
            with self.subTest(location=location):
                self.get.reset_mock()
                self.get.return_value = self.response(301, location)
                with self.assertRaises(ExportError):
                    fetch_txt(self.user)
                self.get.assert_called_once()

    def test_hop_limit(self):
        self.get.side_effect = [self.response(307, f"/next/{i}") for i in range(6)]
        with self.assertRaisesRegex(ExportError, "пяти"):
            fetch_txt(self.user)
        self.assertEqual(self.get.call_count, 6)

    def test_html_landing_page(self):
        self.get.side_effect = [self.response(303, "/landing"), self.response(200, body=b"<html/>")]
        with self.assertRaisesRegex(ExportError, "Конечный адрес"):
            fetch_txt(self.user)


class BotTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.api = Mock()
        self.api.call.return_value = {"ok": True, "result": {}}
        self.panel = Mock()
        self.bot = Bot(self.api, self.panel, {15}, 100, self.db)
        self.fetch = self.enterContext(patch("bot.fetch_txt", side_effect=lambda u: f"key-{u['id']}\r\n".encode()))

    def send(self, value=None, callback=None, sender=15):
        msg = {"chat": {"id": sender, "type": "private"}, "from": {"id": sender}, "message_id": 110}
        if callback:
            self.bot.dispatch({"callback_query": {"from": {"id": sender}, "data": callback,
                                                  "id": "test", "message": msg}})
        else:
            self.bot.dispatch({"message": {**msg, "text": value}})

    def documents(self):
        return [c.kwargs["files"]["document"] for c in self.api.call.call_args_list if c.args[1] == "/sendDocument"]

    def test_export_by_link_ready(self):
        user = account(7, 0)
        self.panel.user_by_short_id.return_value = user
        self.send("TXT для Стрелочника")
        self.send(user["subscriptionUrl"])
        self.assertEqual(self.documents(), [("strelochnik-7.txt", b"key-7\r\n", "text/plain")])
        self.panel.disable_hwid.assert_not_called()

    def test_batch_and_confirm_once(self):
        ready, protected = account(1, 0), account(2, None)
        self.panel.user_by_short_id.side_effect = [ready, protected]
        self.panel.user.side_effect = [ready, protected]
        self.panel.disable_hwid.return_value = account(2, 0)
        self.send("TXT для Стрелочника")
        self.send("\n".join(u["subscriptionUrl"] for u in (ready, protected)))
        self.panel.disable_hwid.assert_not_called()
        self.assertFalse(self.documents())
        action = "stapply:" + self.bot.actions[15][0]
        self.send(callback=action)
        self.send(callback=action)
        self.panel.disable_hwid.assert_called_once_with(2)
        docs = self.documents()
        self.assertEqual(len(docs), 1)
        with zipfile.ZipFile(io.BytesIO(docs[0][1])) as z:
            self.assertEqual(z.namelist(), ["strelochnik-1.txt", "strelochnik-2.txt"])
            self.assertEqual(z.read(z.namelist()[1]), b"key-2\r\n")

    def test_unrelated_url_or_group_cannot_export(self):
        self.panel.user_by_short_id.return_value = account(2, 0)
        self.send("TXT для Стрелочника")
        self.send("https://another.example/short_2")
        self.fetch.assert_not_called()
        self.send("TXT для Стрелочника", sender=50)
        self.send(callback="txt:2:0", sender=50)
        self.bot.dispatch({"message": {"chat": {"id": -20, "type": "group"}, "from": {"id": 15},
                                       "text": "TXT для Стрелочника"}})
        self.panel.user.assert_not_called()
        self.panel.disable_hwid.assert_not_called()
        self.assertNotIn(-20, self.bot.inputs)
        self.assertNotIn(50, self.bot.inputs)

    def test_cancel_or_changed_subscription(self):
        u = account(9, 3)
        self.panel.user.return_value = u
        self.send(callback="txt:9:0")
        cb = "stapply:" + self.bot.actions[15][0]
        self.send(callback="cancel")
        self.send(callback=cb)
        self.send(callback="txt:9:0")
        cb = "stapply:" + self.bot.actions[15][0]
        self.panel.user.return_value = {**u, "shortUuid": "replaced"}
        self.send(callback=cb)
        self.panel.disable_hwid.assert_not_called()
        self.fetch.assert_not_called()

    def test_failed_patch_cannot_send_keys(self):
        self.panel.user.return_value = account(9, 3)
        self.panel.disable_hwid.return_value = account(9, 3)
        self.send(callback="txt:9:0")
        self.send(callback="stapply:" + self.bot.actions[15][0])
        self.fetch.assert_not_called()

    def test_create_and_download_through_menu(self):
        self.panel.squads.return_value = [{"uuid": "s1", "name": "USA"}]
        self.panel.expiry = "2099-01-01"
        self.panel.create.return_value = account(15, 0)
        self.panel.devices.return_value = []
        self.send("Создать одну")
        self.send(callback="squad:" + self.bot.squad_choices[15][0] + ":0")
        self.send(callback="stcreate:" + self.bot.confirmations[15][0])
        self.assertTrue(self.panel.create.call_args.kwargs["strelochnik"])
        self.assertEqual(self.documents()[0][0], "strelochnik-15.txt")

    def test_export_partial_batch(self):
        self.fetch.side_effect = [ExportError("Заглушка"), b"good"]
        self.bot.send_txt(15, [account(1, 0), account(2, 0)])
        docs = self.documents()
        with zipfile.ZipFile(io.BytesIO(docs[0][1])) as z:
            self.assertEqual(z.namelist(), ["strelochnik-2.txt"])
        upload = next(c for c in self.api.call.call_args_list if c.args[1] == "/sendDocument")
        self.assertIn("1 из 2", upload.kwargs["data"]["caption"])
        self.assertIn("usa_1", self.api.call.call_args.kwargs["json"]["text"])

    def test_panel_creation_payload(self):
        p = Panel(Mock(), "2099-01-01")
        p.rename_to_id = Mock()
        for special in (True, False):
            p.create("sample", "squad", "USA", strelochnik=special)
            body = p.api.call.call_args.kwargs["json"]
            if special:
                self.assertEqual(body["hwidDeviceLimit"], 0)
            else:
                self.assertNotIn("hwidDeviceLimit", body)

    def test_patch_timeout_reconciled(self):
        p = Panel(Mock(), "2099-01-01")
        p.api.call.side_effect = [ApiError("panel"), {"response": account(3, 0)}]
        self.assertEqual(p.disable_hwid(3), account(3, 0))
        patch_call, read = p.api.call.call_args_list
        self.assertEqual(patch_call.kwargs["json"], {"id": 3, "hwidDeviceLimit": 0})
        self.assertEqual(read.args, ("GET", "/users/3"))
