import logging
from datetime import datetime, timezone

from api import ApiError


LOG = logging.getLogger("halqmak")


class Panel:
    def __init__(self, api, expiry):
        self.api = api
        self.expiry = expiry

    def call(self, method, path, **kwargs):
        result = self.api.call(method, path, **kwargs)
        return result.get("response", result)

    def squads(self):
        return self.call("GET", "/internal-squads")["internalSquads"]

    def create(self, username, squad, squad_name, *, strelochnik=False):
        try:
            user = self.call("POST", "/users", json={
                "username": username,
                "status": "ACTIVE",
                "expireAt": self.expiry,
                "trafficLimitBytes": 0,
                "trafficLimitStrategy": "NO_RESET",
                "activeInternalSquads": [squad],
                **({"hwidDeviceLimit": 0} if strelochnik else {}),
                "tag": squad_name.upper(),
            })
        except ApiError as error:
            if error.status is not None and error.status < 500 and error.status != 409:
                raise
            # A timeout can occur after the panel has committed the account.
            try:
                user = self.call("GET", f"/users/by-username/{username}")
            except ApiError:
                raise error from None
            if user.get("username") != username:
                raise error
        return self.rename_to_id(user, squad_name.lower())

    def rename_to_id(self, user, prefix):
        user_id = user.get("id")
        if type(user_id) is not int or user_id <= 0:
            LOG.warning("Panel did not return a numeric ID for %s", user["username"])
            return user
        username = f"{prefix}_{user_id}"
        try:
            updated = self.call("PATCH", "/users", json={"id": user_id, "username": username})
        except ApiError as error:
            LOG.warning("Could not confirm rename for ID %s (%s)", user_id, error)
            try:
                updated = self.call("GET", f"/users/{user_id}")
            except ApiError:
                return user
        if updated.get("id") == user_id:
            return {**user, **updated}
        return user

    def users(self, active_only=True, squad=None):
        start = 0
        now = datetime.now(timezone.utc)
        while True:
            page = self.call("GET", "/users", params={"start": start, "size": 250})
            users = page["users"]
            for user in users:
                if squad is not None and not any(
                    entry.get("uuid") == squad for entry in user.get("activeInternalSquads") or []
                ):
                    continue
                if active_only:
                    expires = datetime.fromisoformat(user["expireAt"].replace("Z", "+00:00"))
                    if user.get("status") != "ACTIVE" or expires <= now:
                        continue
                yield user
            start += len(users)
            if not users or start >= page["total"]:
                return

    def user(self, user_id):
        try:
            user = self.call("GET", f"/users/{user_id}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return user if user.get("id") == user_id else None

    def user_by_short_id(self, short_id):
        try:
            user = self.call("GET", f"/users/by-short-uuid/{short_id}")
        except ApiError as error:
            if error.status == 404:
                return None
            raise
        return user if user.get("shortUuid") == short_id else None

    def disable_hwid(self, user_id):
        # PATCH is scoped to one user. Re-read even on a timeout after commit.
        try:
            self.call("PATCH", "/users", json={"id": user_id, "hwidDeviceLimit": 0})
        except ApiError as error:
            if error.status is not None and error.status < 500:
                raise
        return self.user(user_id)

    def devices(self, user_id):
        try:
            result = self.call("GET", f"/hwid/devices/{user_id}")
        except ApiError as error:
            LOG.warning("HWID list unavailable (%s)", error)
            return None
        return result.get("devices")

    def used_users(self, users):
        remaining = {user["id"] for user in users}
        used = set()
        start = 0
        while remaining:
            try:
                page = self.call("GET", "/hwid/devices", params={"start": start, "size": 250})
            except ApiError as error:
                if error.status not in {403, 404, 405}:
                    raise
                # Older panels or scoped tokens may only support lookup by user.
                for user_id in remaining:
                    devices = self.devices(user_id)
                    if devices is None:
                        raise error
                    if devices:
                        used.add(user_id)
                break
            devices = page["devices"]
            for device in devices:
                user_id = device["userId"]
                if user_id in remaining:
                    used.add(user_id)
                    remaining.remove(user_id)
            start += len(devices)
            if not devices or start >= page["total"]:
                break
        return [user for user in users if user["id"] in used]

    def external_squad(self, uuid):
        try:
            return self.call("GET", f"/external-squads/{uuid}").get("name") or uuid
        except ApiError:
            return uuid

    def change(self, user_id, action):
        user = self.user(user_id)
        if user is None:
            return None
        if action == "disable":
            if user.get("status") != "DISABLED":
                self.call("POST", f"/users/{user_id}/actions/disable")
        elif action == "enable":
            if user.get("status") == "DISABLED":
                self.call("POST", f"/users/{user_id}/actions/enable")
        elif action == "delete":
            result = self.call("DELETE", f"/users/{user_id}")
            if result.get("isDeleted") is False:
                raise ApiError("Remnawave")
        else:
            raise ValueError("Unsupported account action")
        return user
