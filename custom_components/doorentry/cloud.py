"""Cloud SIP: registration on the flexisip proxy, where the doorbell call arrives (no Home Assistant imports).

The gateway never sends the ring INVITE to an account registered locally (field_tests.md § 6.2):
the app gets it through the BTicino cloud proxy (device_actions.md § 2.1, REMOTE mode).
That proxy authenticates with the client certificate *and* SIP Digest (``SipAccount``/``SipPassword``).

Verified live (2026-12-03):
- The proxy listens on ``sipserver.bs.iotleg.com:5228`` (TLS). Its certificate (CN
  ``sipserver.bs.iotleg.com``) chains to ``BsCloud Intermediate CA`` → ``Bticino root ca``, the same
  PKI as the gateway, so the CA chain from ``signcert`` verifies it.
- The doorbell INVITE comes from ``sip:MHT@<GatewayId>.bs.iotleg.com``.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import socket
import ssl
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from .sip import USER_AGENT, SipConnection, SipError, SipMessage, _tag

_LOGGER = logging.getLogger(__name__)

CLOUD_HOST = "sipserver.bs.iotleg.com"
CLOUD_PORT = 5228
CLOUD_CN = "sipserver.bs.iotleg.com"
# Callers whose INVITE is a doorbell ring (user part of the From URI, gateway domain only)
RING_CALLERS = ("MHT", "c300x")
REGISTER_EXPIRES = 600
# Re-REGISTER at least this often: also proves the connection is alive (a stalled TCP connection
# delayed a ring by 18 s in the field)
REFRESH_MAX = 120
KEEPALIVE = 25  # RFC 5626 CRLF ping, keeps NAT bindings open
REQUEST_TIMEOUT = 10
RETRY_MAX = 60  # after a network outage the doorbell must come back quickly
# RFC 3261 timers: our 200 OK is retransmitted (T1, doubling up to T2) until the ACK, for 64*T1 at most
T1 = 0.5
T2 = 4.0

_PARAM = re.compile(r'(\w[\w-]*)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))')


def parse_challenge(value: str) -> dict[str, str]:
    """Parameters of a ``WWW-Authenticate``/``Proxy-Authenticate`` Digest challenge."""
    scheme, _, params = value.strip().partition(" ")
    if scheme.lower() != "digest":
        return {}
    return {m.group(1).lower(): m.group(2) if m.group(2) is not None else m.group(3) for m in _PARAM.finditer(params)}


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


def authorization_header(
    challenge: dict[str, str],
    *,
    method: str,
    uri: str,
    username: str,
    password: str | None = None,
    ha1: str | None = None,
    cnonce: str | None = None,
    nc: int = 1,
) -> str:
    """``Authorization``/``Proxy-Authorization`` value for a Digest MD5 challenge (qop auth or none)."""
    realm, nonce = challenge["realm"], challenge["nonce"]
    if ha1 is None:
        if password is None:
            raise ValueError("password or ha1 required")
        ha1 = _md5(f"{username}:{realm}:{password}")
    ha2 = _md5(f"{method}:{uri}")
    parts = [f'username="{username}"', f'realm="{realm}"', f'nonce="{nonce}"', f'uri="{uri}"']
    qops = [q.strip() for q in challenge.get("qop", "").split(",") if q.strip()]
    if "auth" in qops:
        cnonce = cnonce or os.urandom(8).hex()
        nc_hex = f"{nc:08x}"
        response = _md5(f"{ha1}:{nonce}:{nc_hex}:{cnonce}:auth:{ha2}")
        parts += [f'response="{response}"', "qop=auth", f"nc={nc_hex}", f'cnonce="{cnonce}"']
    else:
        parts.append(f'response="{_md5(f"{ha1}:{nonce}:{ha2}")}"')
    parts.append("algorithm=MD5")
    if "opaque" in challenge:
        parts.append(f'opaque="{challenge["opaque"]}"')
    return "Digest " + ", ".join(parts)


def _uri(header: str | None) -> str:
    """``sip:user@host`` from a From/To/Contact value (display name, brackets and params removed)."""
    if not header:
        return ""
    match = re.search(r"<([^>]*)>", header)
    return (match.group(1) if match else header.split(";", 1)[0]).strip()


@dataclass
class RingCall:
    """A doorbell INVITE on our registration: ringing, then possibly answered by us."""

    call_id: str
    caller: str
    invite: SipMessage
    to_tag: str
    cseq: int = 0  # our in-dialog requests (BYE, MESSAGE)
    acked: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def sdp(self) -> str:
        return self.invite.body


class CloudConnection(SipConnection):
    """TLS connection to the cloud proxy (``ssl_context=None`` only for tests on localhost).

    With credentials it can also reach the gateway through the proxy, like the local connection
    (commands and calls), without registering: the proxy asks for Digest authentication (407) and
    relays the media.
    """

    media_relay = True

    def __init__(self, gateway_id: str, sip_account: str, ssl_context: ssl.SSLContext | None,
                 host: str = CLOUD_HOST, port: int = CLOUD_PORT, *, target_user: str = RING_CALLERS[0],
                 password: str | None = None, ha1: str | None = None) -> None:
        super().__init__(host, gateway_id, sip_account, ssl_context, target_user)
        self.port = port
        self._password, self._ha1 = password, ha1
        self._challenge: dict[str, str] | None = None
        self._nc = 0

    def contact(self) -> str:
        # RFC 5626 outbound: in-dialog requests come back over this connection (we are behind NAT)
        return f"<sip:{self.username}@{self.local_ip}:{self.local_port};transport=tls;ob>"

    def take_challenge(self, response: SipMessage) -> bool:
        if not (self._password or self._ha1) or response.status not in (401, 407):
            return False
        header = "WWW-Authenticate" if response.status == 401 else "Proxy-Authenticate"
        challenge = parse_challenge(response.header(header) or "")
        if "nonce" not in challenge:
            return False
        if self._challenge and challenge["nonce"] == self._challenge["nonce"] and "stale" not in challenge:
            return False  # our answer to this very challenge was refused: wrong credentials
        challenge["_header"] = "Authorization" if response.status == 401 else "Proxy-Authorization"
        self._challenge, self._nc = challenge, 0
        return True

    def build_request(self, method: str, uri: str, **kwargs) -> str:
        if self._challenge and method not in ("ACK", "CANCEL"):
            self._nc += 1
            auth = self._challenge["_header"] + ": " + authorization_header(
                self._challenge, method=method, uri=uri, username=self.username,
                password=self._password, ha1=None if self._password else self._ha1, nc=self._nc,
            )
            kwargs["extra"] = [*kwargs.get("extra", ()), auth]
        return super().build_request(method, uri, **kwargs)

    async def connect(self, timeout: float = 10) -> None:
        # IPv4 first: seen 2026-12-20 on a home network with IPv6, the proxy took the TLS
        # connection over IPv6 but never answered a REGISTER on it
        for family in (socket.AF_INET, socket.AF_UNSPEC):
            try:
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port, ssl=self._ssl, family=family,
                                            server_hostname=CLOUD_CN if self._ssl else None),
                    timeout,
                )
                break
            except (OSError, TimeoutError):
                if family == socket.AF_UNSPEC:
                    raise
        if self._ssl:
            peer = self._writer.get_extra_info("peercert") or {}
            cn = next((v for rdn in peer.get("subject", ()) for k, v in rdn if k == "commonName"), None)
            if cn != CLOUD_CN:
                await self.close()
                raise SipError(f"Unexpected cloud certificate CN: {cn}")
        self.local_ip, self.local_port = self._writer.get_extra_info("sockname")[:2]

    async def send_keepalive(self) -> None:
        await self.send("\r\n\r\n")


class CloudSip:
    """Keeps a registration on the cloud proxy and reports doorbell rings.

    Rings are never answered here: the INVITE gets ``180 Ringing`` (and ``183`` with our SDP for the
    video, see early.py) and stays pending until the proxy cancels it (answered elsewhere, or the ring
    times out). Callbacks run in the event loop.
    """

    def __init__(
        self,
        gateway_id: str,
        sip_account: str,
        sip_password: str | None,
        ssl_context: ssl.SSLContext | None,
        *,
        ha1: str | None = None,
        on_ring: Callable[[RingCall], None],
        on_ring_end: Callable[[str, str], None],
        on_state: Callable[[bool], None] | None = None,
        host: str = CLOUD_HOST,
        port: int = CLOUD_PORT,
        instance_id: str | None = None,
        retry_delay: float = 5,
    ) -> None:
        self.gateway_id = gateway_id
        self.domain = f"{gateway_id}.bs.iotleg.com"
        self.sip_account = sip_account
        self.username = sip_account.split("@", 1)[0]
        if not sip_password and not ha1:
            raise ValueError("sip_password or ha1 required")
        self._password = sip_password or None
        self._ha1 = None if sip_password else ha1
        self._ssl = ssl_context
        self._host, self._port = host, port
        self._instance = instance_id or str(uuid.uuid4())
        self._retry_delay = retry_delay
        self._on_ring, self._on_ring_end, self._on_state = on_ring, on_ring_end, on_state
        self._task: asyncio.Task | None = None
        self._conn: CloudConnection | None = None
        self._pending: dict[tuple[str, str], asyncio.Future[SipMessage]] = {}
        self._challenge: dict[str, str] | None = None
        self._nc = 0
        self._reg_call_id = str(uuid.uuid4())
        self._reg_tag = _tag()
        self.connected = False
        self.ringing: dict[str, RingCall] = {}
        self.calls: dict[str, RingCall] = {}  # answered by us
        self._retransmit: dict[str, asyncio.Task] = {}

    async def open_connection(self, target_user: str = RING_CALLERS[0], timeout: float = 10) -> CloudConnection:
        """A separate connection to the gateway through the proxy, for commands and calls.

        It is not registered: doorbell rings never arrive on it.
        """
        conn = CloudConnection(self.gateway_id, self.sip_account, self._ssl, self._host, self._port,
                               target_user=target_user, password=self._password, ha1=self._ha1)
        await conn.connect(timeout)
        return conn

    # -- lifecycle -------------------------------------------------------------------------------

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="doorentry cloud sip")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._close_connection()

    async def _run(self) -> None:
        delay = self._retry_delay
        while True:
            try:
                await self._session()
                delay = self._retry_delay
            except asyncio.CancelledError:
                raise
            except (SipError, OSError, ssl.SSLError, TimeoutError) as err:
                _LOGGER.warning("Cloud SIP connection lost: %s (retry in %.0f s)", err, delay)
            finally:
                await self._close_connection()
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_MAX)

    async def _session(self) -> None:
        conn = CloudConnection(self.gateway_id, self.sip_account, self._ssl, self._host, self._port)
        self._conn = conn
        await conn.connect()
        _LOGGER.debug("Cloud SIP connected %s:%s -> %s:%s", conn.local_ip, conn.local_port, self._host, self._port)
        reader = asyncio.create_task(self._read_loop(conn))
        try:
            expires = await self._register(conn)
            self._set_state(True)
            keepalive = asyncio.create_task(self._keepalive(conn))
            try:
                while True:
                    done, _ = await asyncio.wait({reader}, timeout=min(expires * 0.8, REFRESH_MAX))
                    if done:
                        reader.result()  # raises the read error
                        raise SipError("Connection closed by the proxy")
                    expires = await self._register(conn)
            finally:
                keepalive.cancel()
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, SipError, OSError):
                await reader

    async def _close_connection(self) -> None:
        conn, self._conn = self._conn, None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(SipError("Connection closed"))
        self._pending.clear()
        for call_id in [*self.ringing, *self.calls]:
            self._end_ring(call_id, "disconnected")
        if conn:
            await conn.close()
        self._set_state(False)

    def _set_state(self, up: bool) -> None:
        if up != self.connected:
            self.connected = up
            if self._on_state:
                self._on_state(up)

    async def _keepalive(self, conn: CloudConnection) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE)
            await conn.send_keepalive()

    # -- registration ----------------------------------------------------------------------------

    def _contact(self, conn: CloudConnection) -> str:
        # RFC 5626 outbound: the proxy routes the INVITE back over this connection (we are behind NAT)
        return (f"<sip:{self.username}@{conn.local_ip}:{conn.local_port};transport=tls;ob>"
                f';+sip.instance="<urn:uuid:{self._instance}>";reg-id=1')

    async def _register(self, conn: CloudConnection) -> int:
        uri = f"sip:{self.domain}"
        resp = await self._send_register(conn, uri)
        if resp.status in (401, 407):
            header = "WWW-Authenticate" if resp.status == 401 else "Proxy-Authenticate"
            self._challenge = parse_challenge(resp.header(header) or "")
            self._challenge["_header"] = "Authorization" if resp.status == 401 else "Proxy-Authorization"
            self._nc = 0
            if "nonce" not in self._challenge:
                raise SipError(f"REGISTER: unusable challenge {resp.first_line}")
            resp = await self._send_register(conn, uri)
        if not 200 <= resp.status < 300:
            self._challenge = None
            raise SipError(f"REGISTER refused: {resp.first_line}")
        return self._granted_expires(resp)

    async def _send_register(self, conn: CloudConnection, uri: str) -> SipMessage:
        extra = [
            f"Contact: {self._contact(conn)}",
            f"Expires: {REGISTER_EXPIRES}",
            "Supported: outbound, path",
        ]
        if self._challenge:
            self._nc += 1
            extra.append(self._challenge["_header"] + ": " + authorization_header(
                self._challenge, method="REGISTER", uri=uri, username=self.username,
                password=self._password, ha1=self._ha1, nc=self._nc,
            ))
        raw = conn.build_request(
            "REGISTER", uri, to=f"<sip:{self.sip_account}>", call_id=self._reg_call_id,
            from_tag=self._reg_tag, extra=extra,
        )
        return await self._transaction(conn, raw)

    def _granted_expires(self, resp: SipMessage) -> int:
        for contact in resp.all("Contact"):
            if self._instance in contact or self.username in contact:
                match = re.search(r";\s*expires=(\d+)", contact)
                if match:
                    return max(int(match.group(1)), 30)
        expires = resp.header("Expires")
        return max(int(expires), 30) if expires and expires.isdigit() else REGISTER_EXPIRES

    async def _transaction(self, conn: CloudConnection, raw: str) -> SipMessage:
        msg = SipMessage.parse(raw)
        key = (msg.header("Call-ID") or "", msg.header("CSeq") or "")
        future: asyncio.Future[SipMessage] = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        try:
            await conn.send(raw)
            return await asyncio.wait_for(future, REQUEST_TIMEOUT)
        except TimeoutError as err:
            raise SipError(f"Timeout waiting for {msg.method} response") from err
        finally:
            self._pending.pop(key, None)

    # -- incoming --------------------------------------------------------------------------------

    async def _read_loop(self, conn: CloudConnection) -> None:
        while True:
            msg = await conn.receive(None)
            if msg.is_response:
                if msg.status < 200:
                    continue
                future = self._pending.get((msg.header("Call-ID") or "", msg.header("CSeq") or ""))
                if future and not future.done():
                    future.set_result(msg)
                continue
            await self._handle_request(conn, msg)

    async def _handle_request(self, conn: CloudConnection, req: SipMessage) -> None:
        method, call_id = req.method, req.header("Call-ID") or ""
        if method == "INVITE":
            await self._handle_invite(conn, req)
        elif method == "CANCEL":
            await conn.send(self._response(req, 200, "OK"))
            call = self.ringing.get(call_id)
            if call:
                await conn.send(self._response(call.invite, 487, "Request Terminated", to_tag=call.to_tag))
                self._end_ring(call_id, "cancelled")
        elif method == "BYE":
            await conn.send(self._response(req, 200, "OK"))
            self._end_ring(call_id, "bye")
        elif method == "ACK":
            call = self.calls.get(call_id)
            if call:
                call.acked.set()
        elif method in ("OPTIONS", "MESSAGE", "NOTIFY"):
            await conn.send(self._response(req, 200, "OK"))
        else:
            await conn.send(self._response(req, 501, "Not Implemented"))

    async def _handle_invite(self, conn: CloudConnection, req: SipMessage) -> None:
        call_id = req.header("Call-ID") or ""
        known = self.ringing.get(call_id)
        if known:  # retransmission
            await conn.send(self._response(req, 180, "Ringing", to_tag=known.to_tag, contact=self._contact(conn)))
            return
        caller = _uri(req.header("From"))
        user, _, host = caller.removeprefix("sips:").removeprefix("sip:").partition("@")
        if user not in RING_CALLERS or host != self.domain:
            _LOGGER.info("Cloud SIP: rejecting INVITE from %s", caller)
            await conn.send(self._response(req, 486, "Busy Here", to_tag=_tag()))
            return
        call = RingCall(call_id, caller, req, _tag())
        self.ringing[call_id] = call
        _LOGGER.debug("Cloud SIP ring INVITE:\n%s\n\n%s", req.first_line, req.body)
        await conn.send(self._response(req, 100, "Trying"))
        await conn.send(self._response(req, 180, "Ringing", to_tag=call.to_tag, contact=self._contact(conn)))
        self._on_ring(call)

    @property
    def local_ip(self) -> str | None:
        """Our address on the connection to the proxy (for the SDP), None while disconnected."""
        return self._conn.local_ip if self._conn else None

    async def send_early_media(self, call_id: str, sdp: str) -> bool:
        """``183 Session Progress`` with our SDP on a ringing call: video while it rings.

        This never answers the call (no 200): the other devices keep ringing. False if the ring is over.
        """
        call, conn = self.ringing.get(call_id), self._conn
        if call is None or conn is None:
            return False
        await conn.send(self._response(call.invite, 183, "Session Progress", to_tag=call.to_tag,
                                       contact=self._contact(conn), sdp=sdp))
        return True

    async def answer(self, call_id: str, sdp: str) -> bool:
        """Pick up a ringing call: ``200 OK`` with our SDP, retransmitted until the ACK.

        The proxy then cancels the ring on the other devices. False if the ring is over.
        """
        call, conn = self.ringing.pop(call_id, None), self._conn
        if call is None or conn is None:
            return False
        self.calls[call_id] = call
        ok = self._response(call.invite, 200, "OK", to_tag=call.to_tag, contact=self._contact(conn), sdp=sdp)
        await conn.send(ok)
        self._retransmit[call_id] = asyncio.create_task(self._retransmit_ok(call, conn, ok))
        return True

    async def _retransmit_ok(self, call: RingCall, conn: CloudConnection, ok: str) -> None:
        interval, waited = T1, 0.0
        try:
            while waited < 64 * T1:
                try:
                    await asyncio.wait_for(call.acked.wait(), interval)
                    return
                except TimeoutError:
                    waited += interval
                    interval = min(interval * 2, T2)
                    await conn.send(ok)
            _LOGGER.warning("Cloud SIP: no ACK for the answered call %s, hanging up", call.call_id)
            await self.hangup(call.call_id)
        except SipError:
            pass
        finally:
            self._retransmit.pop(call.call_id, None)

    async def reject(self, call_id: str) -> bool:
        """Decline a ringing call (486 Busy Here, like the app). The other devices keep ringing."""
        call, conn = self.ringing.get(call_id), self._conn
        if call is None or conn is None:
            return False
        await conn.send(self._response(call.invite, 486, "Busy Here", to_tag=call.to_tag))
        self._end_ring(call_id, "rejected")
        return True

    async def hangup(self, call_id: str) -> bool:
        """End our answered call (BYE), or decline it while it still rings."""
        if call_id in self.ringing:
            return await self.reject(call_id)
        call = self.calls.get(call_id)
        if call is None:
            return False
        try:
            if self._conn:
                resp = await self._dialog_request(call, "BYE")
                if resp.status >= 300:
                    _LOGGER.debug("Cloud SIP: BYE answered %s", resp.first_line)
        except SipError as err:
            _LOGGER.debug("Cloud SIP: BYE failed: %s", err)
        self._end_ring(call_id, "hangup")
        return True

    async def message(self, call_id: str, body: str) -> SipMessage:
        """SIP MESSAGE (text/plain) inside our answered call."""
        call = self.calls.get(call_id)
        if call is None:
            raise SipError("No answered call")
        return await self._dialog_request(call, "MESSAGE", body, "text/plain")

    async def _dialog_request(self, call: RingCall, method: str, body: str = "",
                              content_type: str | None = None) -> SipMessage:
        """Request inside the dialog of a call we answered (we are the callee: From/To swapped)."""
        conn = self._conn
        if conn is None:
            raise SipError("Not connected")
        call.cseq += 1
        extra = [f"Route: {r.strip()}" for h in call.invite.all("Record-Route") for r in h.split(",")]
        extra.append(f"Contact: {self._contact(conn)}")
        if content_type:
            extra.append(f"Content-Type: {content_type}")
        raw = conn.build_request(
            method, _uri(call.invite.header("Contact")) or _uri(call.invite.header("From")),
            to=call.invite.header("From"), call_id=call.call_id, from_tag=call.to_tag, cseq=call.cseq,
            extra=extra, body=body,
        )
        return await self._transaction(conn, raw)

    def _end_ring(self, call_id: str, reason: str) -> None:
        task = self._retransmit.pop(call_id, None)
        if task and task is not asyncio.current_task():
            task.cancel()
        if self.ringing.pop(call_id, None) is not None or self.calls.pop(call_id, None) is not None:
            self._on_ring_end(call_id, reason)

    @staticmethod
    def _response(req: SipMessage, code: int, reason: str, *, to_tag: str | None = None,
                  contact: str | None = None, sdp: str = "") -> str:
        lines = [f"SIP/2.0 {code} {reason}"]
        lines += [f"Via: {v}" for v in req.all("Via")]
        if code > 100:
            # dialog-creating responses carry the Record-Route set back to the caller
            lines += [f"Record-Route: {v}" for v in req.all("Record-Route")] if code < 300 else []
        lines += [f"From: {v}" for v in req.all("From")]
        for to in req.all("To"):
            lines.append(f"To: {to};tag={to_tag}" if to_tag and ";tag=" not in to else f"To: {to}")
        lines += [f"Call-ID: {v}" for v in req.all("Call-ID")]
        lines += [f"CSeq: {v}" for v in req.all("CSeq")]
        if contact:
            lines.append(f"Contact: {contact}")
        lines.append(f"User-Agent: {USER_AGENT}")
        if sdp:
            lines.append("Content-Type: application/sdp")
        lines += [f"Content-Length: {len(sdp.encode())}", ""]
        return "\r\n".join(lines) + "\r\n" + sdp


__all__ = [
    "CLOUD_HOST",
    "CLOUD_PORT",
    "CloudSip",
    "RingCall",
    "authorization_header",
    "parse_challenge",
]
