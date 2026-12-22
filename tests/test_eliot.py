"""Eliot cloud client."""
from __future__ import annotations

from custom_components.doorentry.eliot import EliotClient


class _Resp:
    def __init__(self, status: int, headers: dict[str, str], body: bytes = b"") -> None:
        self.status, self.headers, self._body = status, headers, body

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Session:
    """Cloud that knows the account only under project MHT (HOMETOUCH app)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, *, json=None, headers=None, timeout=None) -> _Resp:
        self.calls.append((method, url, dict(headers), json))
        if url.endswith("/sign_in"):
            if headers["prj_name"] == "MHT":
                return _Resp(200, {"auth_token": "mht"})
            return _Resp(211, {"auth_token": "useless"})
        if headers.get("prj_name") == "MHT" and headers.get("auth_token") == "mht":
            return _Resp(200, {}, b'[{"PlantId": "7", "PlantName": "Home"}]')
        return _Resp(401, {})


async def test_hometouch_account_signs_in_as_mht() -> None:
    session = _Session()
    client = EliotClient(session)
    await client.login("me@example.com", "pw")
    assert await client.plants() == {"7": "Home"}
    first, second = session.calls[0], session.calls[1]
    assert first[2]["prj_name"] == "C3X"
    assert second[2]["prj_name"] == "MHT"
    assert second[3]["appVersion"].startswith("doorentryforhometouch-android-")
