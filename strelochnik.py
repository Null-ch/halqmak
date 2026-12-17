"""Export the Hysteria2 and VLESS Reality connections from an Xray subscription."""
import ipaddress
import json
import os
import re
from urllib.parse import quote, urldefrag, urlencode, urljoin, urlsplit, urlunsplit

import requests


class ExportError(ValueError):
    pass


def subscription_parts(value):
    """Validate a personal HTTPS link. Return its canonical base and short UUID."""
    try:
        url = urlsplit(value.strip())
        host = url.hostname
        port = url.port
    except (AttributeError, ValueError):
        raise ExportError("Некорректная ссылка подписки.") from None
    if (url.scheme != "https" or not host or url.username is not None
            or url.password is not None or "\\" in url.netloc or url.query or url.fragment):
        raise ExportError("Пришлите персональную HTTPS-ссылку на подписку.")
    path = url.path.rstrip("/").removesuffix("/json").rstrip("/")
    token = path.rsplit("/", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token):
        raise ExportError("В ссылке нет идентификатора подписки.")
    authority = f"[{host}]" if ":" in host else host
    if port not in (443, None):
        authority += f":{port}"
    return urlunsplit(("https", authority, path, "", "")), token


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ExportError("Панель вернула профиль с незаполненными параметрами.")
    return value


def _link(out, endpoint, user, label):
    stream = out["streamSettings"]
    host = _text(endpoint["address"])
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
            raise ExportError("Некорректный адрес сервера.") from None
    else:
        if addr.is_unspecified or addr.is_loopback:
            raise ExportError("Панель вернула служебную заглушку вместо VPN-ключей.")
        if addr.version == 6:
            host = f"[{host}]"
    port = int(endpoint["port"])
    if not 1 < port <= 65535:
        raise ExportError("Панель вернула недействительный порт сервера.")
    if out["protocol"] == "hysteria":
        settings = stream["hysteriaSettings"]
        tls = stream["tlsSettings"]
        if (stream.get("security") != "tls" or stream.get("network") != "hysteria"
                or int(out["settings"].get("version", 2)) != 2 or int(settings.get("version", 2)) != 2
                or tls.get("allowInsecure") or settings.get("obfs")):
            raise ExportError("Этот вариант Hysteria не поддерживается.")
        scheme, auth = "hysteria2", _text(settings["auth"])
        query = {"sni": _text(tls["serverName"]), "alpn": ",".join(tls.get("alpn") or ["h3"])}
        transport_label = "Hysteria2"
    else:
        reality = stream.get("realitySettings") or {}
        network = stream.get("network", "tcp")
        network = "tcp" if network == "raw" else network
        if stream.get("security") != "reality" or network not in ("tcp", "grpc", "xhttp"):
            raise ExportError("Этот транспорт VLESS не поддерживается экспортом для Стрелочника.")
        if (reality.get("mldsa65Verify") or stream.get("grpcSettings", {}).get("authority")
                or (network == "tcp" and (stream.get("tcpSettings") or stream.get("rawSettings") or {})
                    .get("header", {}).get("type", "none") != "none")):
            raise ExportError("В профиле Reality есть дополнительные параметры, которые не поддерживает импорт.")
        scheme, auth = "vless", _text(user["id"])
        query = {"type": network, "security": "reality", "encryption": user.get("encryption") or "none",
                 "sni": _text(reality["serverName"]), "fp": reality.get("fingerprint") or "chrome",
                 "pbk": _text(reality.get("publicKey") or reality.get("password")),
                 "sid": reality.get("shortId") or ""}
        if reality.get("spiderX"):
            query["spx"] = reality["spiderX"]
        if user.get("flow"):
            query["flow"] = user["flow"]
        if network == "grpc":
            grpc = stream.get("grpcSettings") or {}
            query.update(serviceName=grpc.get("serviceName", ""), mode="multi" if grpc.get("multiMode") else "gun")
        elif network == "xhttp":
            xhttp = stream.get("xhttpSettings") or stream.get("splithttpSettings") or {}
            if xhttp.get("extra"):
                raise ExportError("Этот профиль XHTTP использует дополнительные настройки.")
            query.update(path=xhttp.get("path") or "/", mode=xhttp.get("mode") or "auto")
            if xhttp.get("host"):
                query["host"] = xhttp["host"]
        transport_label = {"tcp": "TCP Reality", "grpc": "gRPC Reality", "xhttp": "XHTTP Reality"}[network]
    title = f"{label} {transport_label}"
    params = urlencode(query, quote_via=quote)
    return f"{scheme}://{quote(auth, safe='')}@{host}:{port}?{params}#{quote(title, safe='')}"


def server_names():
    try:
        aliases = json.loads(os.getenv("STRELOCHNIK_SERVER_NAMES") or "{}")
    except ValueError:
        aliases = None
    if not isinstance(aliases, dict) or not all(isinstance(v, str) and v.strip() for v in aliases.values()):
        raise ExportError("Проверьте STRELOCHNIK_SERVER_NAMES в конфигурации бота.")
    return aliases


def export_keys(document, aliases=None):
    if isinstance(document, dict):
        document = document.get("value", [document])
    if not isinstance(document, list):
        raise ExportError("Панель не вернула список профилей Xray.")
    servers = aliases or {}
    lines = {}
    try:
        for config in document:
            for out in config["outbounds"]:
                protocol = out["protocol"]
                if protocol in {"freedom", "blackhole", "dns", "loopback"}:
                    continue
                if protocol not in {"vless", "hysteria"}:
                    raise ExportError("В подписке есть неподдерживаемый тип подключения.")
                settings = out["settings"]
                for ep in settings.get("vnext") or settings.get("servers") or [settings]:
                    host = _text(ep["address"])
                    label = servers.get(host, host)
                    for user in ep.get("users") or [ep]:
                        uri = _link(out, ep, user, label)
                        order = {"hysteria": 0, "tcp": 1, "raw": 1, "xhttp": 2, "grpc": 3}
                        lines[uri] = (label, order[out["streamSettings"].get("network", "tcp")])
    except ExportError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ExportError("Некорректная конфигурация Xray. Проверьте профили в панели.") from None
    if not lines:
        raise ExportError("В подписке нет ключей Hysteria2 или VLESS Reality.")
    return ("\r\n".join(sorted(lines, key=lines.get)) + "\r\n").encode("utf-8")


def _https_origin(url):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or "\\" in parts.netloc):
        raise ValueError("Invalid HTTPS origin")
    return parts.hostname, 443 if parts.port is None else parts.port


def _subscription_json(url, *, direct=False):
    allowed = {_https_origin(url)}
    extra = os.getenv("STRELOCHNIK_REDIRECT_ORIGIN", "").strip()
    if extra and not direct:
        try:
            parts = urlsplit(extra)
            if parts.path not in ("", "/") or parts.query or parts.fragment:
                raise ValueError("Expected an origin")
            allowed.add(_https_origin(extra))
        except ValueError:
            raise ExportError("Проверьте HTTPS-домен в STRELOCHNIK_REDIRECT_ORIGIN.") from None

    headers = {"User-Agent": "Strelochnik/0.5", "Accept": "application/json"}
    visited = set()
    for _ in range(6):  # Initial request and up to five redirects.
        if url in visited:
            raise ExportError("Сервис подписок возвращает циклическое перенаправление.")
        visited.add(url)
        try:
            with requests.get(url, headers=headers, allow_redirects=False, timeout=15, stream=True) as response:
                if response.status_code not in (301, 302, 303, 307, 308):
                    if not 200 <= response.status_code < 300:
                        raise ExportError(f"Сервис подписок вернул HTTP {response.status_code}.")
                    try:
                        return response.json()
                    except ValueError:
                        raise ExportError("Конечный адрес подписки не вернул Xray JSON.") from None
                if direct:
                    raise ExportError(f"Прямой запрос к панели вернул HTTP {response.status_code}.")
                location = response.headers.get("Location", "").strip()
                if not location:
                    raise ExportError("Сервис подписок вернул перенаправление без адреса.")
                try:
                    url = urldefrag(urljoin(url, location)).url
                    origin = _https_origin(url)
                except ValueError:
                    raise ExportError("Сервис подписок вернул некорректный адрес перенаправления.") from None
                if origin not in allowed:
                    raise ExportError("Подписка перенаправляет на другой домен или порт. "
                                      "Проверьте STRELOCHNIK_REDIRECT_ORIGIN в настройках бота.")
        except requests.RequestException:
            raise ExportError("Не удалось соединиться с сервисом подписок или прочитать ответ.") from None
    raise ExportError("Сервис подписок вернул больше пяти перенаправлений.")


def fetch_txt(user):
    direct = os.getenv("STRELOCHNIK_SOURCE", "subscription").strip().lower() == "panel"
    if direct:
        short_id = user.get("shortUuid")
        if not isinstance(short_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", short_id):
            raise ExportError("Панель не вернула корректный идентификатор подписки.")
        panel = os.getenv("REM_BASE_URL", "").rstrip("/")
        try:
            _https_origin(panel)
            parts = urlsplit(panel)
            if parts.query or parts.fragment or not parts.path.endswith("/api"):
                raise ValueError
        except ValueError:
            raise ExportError("Проверьте адрес API панели в REM_BASE_URL.") from None
        base = f"{panel}/sub/{short_id}"
    else:
        base, _ = subscription_parts(user.get("subscriptionUrl", ""))
    try:
        result = _subscription_json(base + "/json", direct=direct)
    except ExportError as error:
        raise ExportError(f"Не удалось получить Xray JSON по подписке. {error}") from None
    return export_keys(result, server_names())
