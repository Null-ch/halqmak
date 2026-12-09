from urllib.parse import urlsplit

import requests


class ApiError(Exception):
    def __init__(self, service, status=None):
        self.status = status
        super().__init__(f"{service}: {status or 'ошибка соединения или ответа'}")


class Api:
    def __init__(self, name, base, token=None):
        if urlsplit(base).scheme != "https" or not urlsplit(base).hostname:
            raise ValueError(f"{name}: требуется URL HTTPS")
        self.name = name
        self.base = base.rstrip("/")
        self.session = requests.Session()
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    def call(self, method, path, *, timeout=15, **kwargs):
        try:
            response = self.session.request(
                method, self.base + path, timeout=timeout, allow_redirects=False, **kwargs
            )
            if not 200 <= response.status_code < 300:
                raise ApiError(self.name, response.status_code)
            if response.status_code == 204:
                return {}
            return response.json()
        except (requests.RequestException, ValueError):
            raise ApiError(self.name) from None
