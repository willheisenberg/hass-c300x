"""Gateway credentials from the Eliot cloud, without Home Assistant (shared with the Kodi add-on)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .const import (
    CONF_CA,
    CONF_CERT,
    CONF_GATEWAY_ID,
    CONF_KEY,
    CONF_OPEN_PASSWORD,
    CONF_PLANT_ID,
    CONF_SIP_ACCOUNT,
    CONF_SIP_PASSWORD,
)
from .eliot import EliotClient, EliotError, generate_key_and_csr

CONF_HOST = "host"  # same value as homeassistant.const.CONF_HOST


async def fetch_credentials(
    client: EliotClient,
    plant_id: str,
    device_id: str,
    run_blocking: Callable[..., Awaitable[Any]],
    prefer_account: str | None = None,
) -> dict[str, Any]:
    """PswOpen, cloud-known address, SIP account and a freshly signed client certificate.

    The SIP account is this device's own (``-<device_id>@``), never a phone's: a new certificate
    for a phone's account could replace the one of the phone. ``prefer_account`` keeps the account
    already in use. ``run_blocking(func, *args)`` runs the key generation off the event loop.
    Raises EliotError (EliotAuthError if the login is no longer valid).
    """
    try:
        gateway_id = await client.gateway_id(plant_id)
        gateway = await client.gateway(plant_id, gateway_id)
        accounts = await client.sip_accounts(plant_id, gateway_id)
        names = list(accounts)
        account = next(
            (a for a in names if a == prefer_account),
            next((a for a in names if f"-{device_id}@" in a), None),
        )
        if account is None:
            account = await client.create_sip_account(gateway_id, client.email, device_id)
            # The cloud generates the digest password: list the accounts again to get it
            accounts = await client.sip_accounts(plant_id, gateway_id)
        key_pem, csr_pem = await run_blocking(generate_key_and_csr, account)
        cert_pem, ca_pem = await client.sign_certificate(account, csr_pem)
        open_password = gateway["PswOpen"]
    except KeyError as err:
        raise EliotError(f"Unexpected cloud answer: missing {err}") from err
    return {
        CONF_PLANT_ID: plant_id,
        CONF_GATEWAY_ID: gateway_id,
        CONF_HOST: gateway.get("IpAddress") or "",
        CONF_OPEN_PASSWORD: open_password,
        CONF_SIP_ACCOUNT: account,
        CONF_SIP_PASSWORD: accounts.get(account, ""),
        CONF_CERT: cert_pem,
        CONF_KEY: key_pem,
        CONF_CA: ca_pem,
    }
