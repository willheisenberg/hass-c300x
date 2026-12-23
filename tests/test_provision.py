"""HA-free provisioning and the pluggable image decoder (used by the Kodi add-on)."""
from __future__ import annotations

import ssl
from typing import Any

from custom_components.doorentry import provision
from custom_components.doorentry.gateway import DoorGateway


class FakeEliot:
    email = "me@example.com"

    def __init__(self, accounts: dict[str, str]) -> None:
        self.accounts = dict(accounts)
        self.created: list[tuple[str, str, str]] = []
        self.signed: list[str] = []

    async def gateway_id(self, plant_id: str) -> str:
        return "GW1"

    async def gateway(self, plant_id: str, gateway_id: str) -> dict[str, Any]:
        return {"PswOpen": "12345", "IpAddress": "192.168.1.50"}

    async def sip_accounts(self, plant_id: str, gateway_id: str) -> dict[str, str]:
        return dict(self.accounts)

    async def create_sip_account(self, gateway_id: str, email: str, device_id: str) -> str:
        self.created.append((gateway_id, email, device_id))
        name = f"me-{device_id}@GW1.bs.iotleg.com"
        self.accounts[name] = "digest"
        return name

    async def sign_certificate(self, sip_account: str, csr_pem: str) -> tuple[str, str]:
        self.signed.append(sip_account)
        return "CERT", "CA"


async def _run(func, *args):
    return func(*args)


def _keys(account: str) -> tuple[str, str]:
    return "KEY", "CSR"


async def test_provision_picks_own_device_account(monkeypatch) -> None:
    monkeypatch.setattr(provision, "generate_key_and_csr", _keys)
    client = FakeEliot({
        "me-HOMEASSISTANT@GW1.bs.iotleg.com": "a",
        "me-KODI@GW1.bs.iotleg.com": "k",
        "me-PHONE1@GW1.bs.iotleg.com": "p",
    })
    data = await provision.fetch_credentials(client, "P1", "KODI", _run)
    assert data["sip_account"] == "me-KODI@GW1.bs.iotleg.com"
    assert data["sip_password"] == "k"
    assert client.created == []
    assert data["host"] == "192.168.1.50"
    assert (data["certificate"], data["private_key"], data["ca_chain"]) == ("CERT", "KEY", "CA")


async def test_provision_creates_account_when_none(monkeypatch) -> None:
    monkeypatch.setattr(provision, "generate_key_and_csr", _keys)
    client = FakeEliot({"me-PHONE1@GW1.bs.iotleg.com": "p"})
    data = await provision.fetch_credentials(client, "P1", "KODI", _run)
    assert client.created == [("GW1", "me@example.com", "KODI")]
    assert data["sip_account"] == "me-KODI@GW1.bs.iotleg.com"
    assert data["sip_password"] == "digest"
    assert client.signed == ["me-KODI@GW1.bs.iotleg.com"]


async def test_provision_keeps_preferred_account(monkeypatch) -> None:
    monkeypatch.setattr(provision, "generate_key_and_csr", _keys)
    client = FakeEliot({"me-KODI@GW1.bs.iotleg.com": "k", "old-KODI@GW1.bs.iotleg.com": "o"})
    data = await provision.fetch_credentials(client, "P1", "KODI", _run, prefer_account="old-KODI@GW1.bs.iotleg.com")
    assert data["sip_account"] == "old-KODI@GW1.bs.iotleg.com"


def test_gateway_uses_decoder_factory() -> None:
    made = []

    def factory():
        made.append(object())
        return made[-1]

    gw = DoorGateway("192.168.1.50", "GW1", "acc", ssl.create_default_context(), "12345", "210",
                     ffmpeg=None, decoder_factory=factory)
    assert gw.make_decoder() is made[0]


def test_gateway_default_decoder_is_ffmpeg() -> None:
    gw = DoorGateway("192.168.1.50", "GW1", "acc", ssl.create_default_context(), "12345", "210", ffmpeg="/bin/ffmpeg")
    decoder = gw.make_decoder()
    assert type(decoder).__name__ == "JpegDecoder"
    assert decoder._ffmpeg == "/bin/ffmpeg"
