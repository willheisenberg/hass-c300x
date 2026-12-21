"""Cloud SIP client against a fake flexisip proxy on localhost (plain TCP, no TLS, no network)."""
from __future__ import annotations

import asyncio
import re

import pytest

from custom_components.doorentry.call import DoorCall
from custom_components.doorentry.cloud import CloudSip, RingCall, authorization_header, parse_challenge
from custom_components.doorentry.sip import SipError, SipMessage
from custom_components.doorentry.srtp import new_inline_key

GATEWAY_ID = "1234567"
DOMAIN = f"{GATEWAY_ID}.bs.iotleg.com"
ACCOUNT = f"user-example.com-HOMEASSISTANT@{DOMAIN}"
PASSWORD = "sip-secret"

# localhost only: the fake proxy runs in the test
pytestmark = pytest.mark.enable_socket
NONCE = "nonce-1"


class FakeProxy:
    """Minimal registrar: Digest challenge, then 200; lets the test push requests to the client."""

    def __init__(self) -> None:
        self.received: asyncio.Queue[SipMessage] = asyncio.Queue()
        self.writer: asyncio.StreamWriter | None = None
        self.connections = 0
        self.registered = asyncio.Event()
        self.server: asyncio.Server | None = None
        self.port = 0
        self.authorizations: list[str] = []

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.writer:
            self.writer.close()
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self.writer = writer
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                head = head.lstrip(b"\r\n")
                if not head:
                    continue  # CRLF keep-alive
                length = re.search(rb"Content-Length:\s*(\d+)", head, re.IGNORECASE)
                body = await reader.readexactly(int(length.group(1))) if length else b""
                msg = SipMessage.parse((head + body).decode())
                if not msg.is_response and msg.method == "REGISTER":
                    await self._register(msg)
                else:
                    await self.received.put(msg)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    async def _register(self, msg: SipMessage) -> None:
        auth = msg.header("Authorization")
        if not auth:
            self.send(response(msg, 401, "Unauthorized",
                               [f'WWW-Authenticate: Digest realm="{DOMAIN}", nonce="{NONCE}", qop="auth"']))
            return
        params = parse_challenge(auth)
        expected = authorization_header(
            {"realm": DOMAIN, "nonce": NONCE, "qop": "auth"}, method="REGISTER", uri=params["uri"],
            username=params["username"], password=PASSWORD, cnonce=params["cnonce"], nc=int(params["nc"], 16),
        )
        self.authorizations.append(auth)
        if parse_challenge(expected)["response"] != params["response"]:
            self.send(response(msg, 403, "Forbidden"))
            return
        self.send(response(msg, 200, "Registration successful", [f"{msg.header('Contact')};expires=600"]))
        self.registered.set()

    def send(self, raw: str) -> None:
        self.writer.write(raw.encode())

    async def next(self, method: str, status: int | None = None) -> SipMessage:
        while True:
            msg = await asyncio.wait_for(self.received.get(), 5)
            if msg.method == method and (status is None or msg.status == status):
                return msg


def response(req: SipMessage, code: int, reason: str, extra: list[str] = ()) -> str:
    lines = [f"SIP/2.0 {code} {reason}"]
    for name in ("Via", "From", "To", "Call-ID", "CSeq"):
        lines += [f"{name}: {v}" for v in req.all(name)]
    return "\r\n".join([*lines, *extra, "Content-Length: 0", "", ""])


SDP = "v=0\r\no=- 1 1 IN IP4 192.0.2.1\r\ns=-\r\nc=IN IP4 192.0.2.1\r\nt=0 0\r\nm=audio 4000 RTP/SAVP 97\r\n"


def invite(caller: str = "MHT", call_id: str = "ring-1") -> str:
    via = "Via: SIP/2.0/TLS 192.0.2.1:5228;branch=z9hG4bKring1"
    return "\r\n".join([
        f"INVITE sip:{ACCOUNT} SIP/2.0", via,
        f"From: <sip:{caller}@{DOMAIN}>;tag=caller1", f"To: <sip:{ACCOUNT}>",
        f"Call-ID: {call_id}", "CSeq: 20 INVITE", f"Contact: <sip:{caller}@192.0.2.1:5228;transport=tls>",
        "Content-Type: application/sdp", f"Content-Length: {len(SDP)}", "", SDP,
    ])


def cancel(call_id: str = "ring-1") -> str:
    return "\r\n".join([
        f"CANCEL sip:{ACCOUNT} SIP/2.0", "Via: SIP/2.0/TLS 192.0.2.1:5228;branch=z9hG4bKring1",
        f"From: <sip:MHT@{DOMAIN}>;tag=caller1", f"To: <sip:{ACCOUNT}>",
        f"Call-ID: {call_id}", "CSeq: 20 CANCEL", "Content-Length: 0", "", "",
    ])


@pytest.fixture
async def proxy():
    p = FakeProxy()
    await p.start()
    yield p
    await p.stop()


@pytest.fixture
async def client(proxy):
    events: list[tuple] = []
    cloud = CloudSip(
        GATEWAY_ID, ACCOUNT, PASSWORD, None, host="127.0.0.1", port=proxy.port,
        on_ring=lambda call: events.append(("ring", call)),
        on_ring_end=lambda call_id, reason: events.append(("end", call_id, reason)),
        on_state=lambda up: events.append(("state", up)),
        retry_delay=0.05,
    )
    cloud.events = events
    await cloud.start()
    await asyncio.wait_for(proxy.registered.wait(), 5)
    yield cloud
    await cloud.stop()


async def test_register_with_digest(proxy, client) -> None:
    auth = parse_challenge(proxy.authorizations[0])
    assert auth["username"] == ACCOUNT.split("@")[0]
    assert auth["realm"] == DOMAIN
    for _ in range(50):
        if client.connected:
            break
        await asyncio.sleep(0.01)
    assert client.connected
    assert ("state", True) in client.events


async def test_ring_then_cancel(proxy, client) -> None:
    proxy.send("\r\n")  # keep-alive pong in front of the request must not break parsing
    proxy.send(invite())
    await proxy.next("INVITE", 100)
    ringing = await proxy.next("INVITE", 180)
    assert ";tag=" in ringing.header("To")
    ring = next(e[1] for e in client.events if e[0] == "ring")
    assert isinstance(ring, RingCall)
    assert ring.call_id == "ring-1"
    assert ring.caller == f"sip:MHT@{DOMAIN}"
    assert "m=audio" in ring.sdp

    proxy.send(cancel())
    ok = await proxy.next("CANCEL", 200)
    terminated = await proxy.next("INVITE", 487)
    assert ok.header("Call-ID") == terminated.header("Call-ID") == "ring-1"
    # the 487 keeps the To tag of the 180 (same dialog)
    assert terminated.header("To") == ringing.header("To")
    await asyncio.sleep(0.05)
    assert ("end", "ring-1", "cancelled") in client.events
    assert client.ringing == {}


async def test_unknown_caller_is_rejected(proxy, client) -> None:
    proxy.send(invite(caller="someone", call_id="spam"))
    busy = await proxy.next("INVITE", 486)
    assert busy.header("Call-ID") == "spam"
    assert not [e for e in client.events if e[0] == "ring"]


async def test_reconnects_after_connection_loss(proxy, client) -> None:
    proxy.registered.clear()
    proxy.writer.close()
    await asyncio.wait_for(proxy.registered.wait(), 5)
    assert proxy.connections == 2
    for _ in range(50):
        if client.events.count(("state", True)) == 2:
            break
        await asyncio.sleep(0.01)
    assert client.events == [("state", True), ("state", False), ("state", True)]


async def test_connection_loss_ends_ringing(proxy, client) -> None:
    proxy.send(invite())
    await proxy.next("INVITE", 180)
    proxy.writer.close()
    for _ in range(100):
        if ("end", "ring-1", "disconnected") in client.events:
            break
        await asyncio.sleep(0.02)
    assert ("end", "ring-1", "disconnected") in client.events


async def test_register_with_ha1_only(proxy) -> None:
    """Accounts imported from the app only have HA1 = MD5(user:realm:password)."""
    import hashlib
    user = ACCOUNT.split("@")[0]
    ha1 = hashlib.md5(f"{user}:{DOMAIN}:{PASSWORD}".encode()).hexdigest()
    cloud = CloudSip(GATEWAY_ID, ACCOUNT, None, None, ha1=ha1, host="127.0.0.1", port=proxy.port,
                     on_ring=lambda call: None, on_ring_end=lambda call_id, reason: None, retry_delay=0.05)
    await cloud.start()
    try:
        await asyncio.wait_for(proxy.registered.wait(), 5)  # the proxy answers 403 on a wrong digest
    finally:
        await cloud.stop()


def test_password_or_ha1_required() -> None:
    with pytest.raises(ValueError):
        CloudSip(GATEWAY_ID, ACCOUNT, None, None, on_ring=lambda c: None, on_ring_end=lambda c, r: None)


async def test_early_media_sends_183_without_answering(proxy, client) -> None:
    proxy.send(invite())
    ringing = await proxy.next("INVITE", 180)
    assert client.local_ip == "127.0.0.1"
    answer_sdp = "v=0\r\nc=IN IP4 127.0.0.1\r\nm=video 40002 RTP/SAVP 96\r\na=recvonly\r\n"
    assert await client.send_early_media("ring-1", answer_sdp)
    progress = await proxy.next("INVITE", 183)
    assert progress.header("To") == ringing.header("To")  # same early dialog
    assert progress.header("Content-Type") == "application/sdp"
    assert progress.header("Contact")
    assert progress.body == answer_sdp

    proxy.send(cancel())
    await proxy.next("INVITE", 487)  # still only ringing: the call was never answered
    assert not await client.send_early_media("ring-1", answer_sdp)  # over


def ack(to: str, call_id: str = "ring-1") -> str:
    return "\r\n".join([
        f"ACK sip:{ACCOUNT} SIP/2.0", "Via: SIP/2.0/TLS 192.0.2.1:5228;branch=z9hG4bKack1",
        f"From: <sip:MHT@{DOMAIN}>;tag=caller1", f"To: {to}",
        f"Call-ID: {call_id}", "CSeq: 20 ACK", "Content-Length: 0", "", "",
    ])


def bye_from_station(to: str, call_id: str = "ring-1") -> str:
    return "\r\n".join([
        f"BYE sip:{ACCOUNT} SIP/2.0", "Via: SIP/2.0/TLS 192.0.2.1:5228;branch=z9hG4bKbye1",
        f"From: <sip:MHT@{DOMAIN}>;tag=caller1", f"To: {to}",
        f"Call-ID: {call_id}", "CSeq: 21 BYE", "Content-Length: 0", "", "",
    ])


ROUTED_INVITE_EXTRA = "Record-Route: <sip:192.0.2.1:5228;transport=tls;lr>"


async def _answered(proxy, client) -> SipMessage:
    proxy.send(invite().replace("Call-ID: ring-1", f"{ROUTED_INVITE_EXTRA}\r\nCall-ID: ring-1"))
    await proxy.next("INVITE", 180)
    assert await client.answer("ring-1", "v=0\r\nm=audio 40000 RTP/SAVP 96\r\na=sendrecv\r\n")
    ok = await proxy.next("INVITE", 200)
    proxy.send(ack(ok.header("To")))
    return ok


async def test_answer_then_hang_up(proxy, client) -> None:
    ok = await _answered(proxy, client)
    assert ok.header("Content-Type") == "application/sdp"
    assert "a=sendrecv" in ok.body
    assert ok.header("Record-Route") == "<sip:192.0.2.1:5228;transport=tls;lr>"
    assert "ring-1" in client.calls and "ring-1" not in client.ringing

    proxy.send(cancel())  # too late: the call is answered, the CANCEL changes nothing
    await proxy.next("CANCEL", 200)

    hangup = asyncio.create_task(client.hangup("ring-1"))
    bye = await proxy.next("BYE")
    # in-dialog request from the callee: our To tag is now the From tag, via the recorded route
    assert bye.first_line.startswith("BYE sip:MHT@192.0.2.1:5228;transport=tls SIP/2.0")
    assert bye.header("Route") == "<sip:192.0.2.1:5228;transport=tls;lr>"
    assert bye.header("From").endswith(";tag=" + ok.header("To").split(";tag=")[1])
    assert bye.header("To") == f"<sip:MHT@{DOMAIN}>;tag=caller1"
    proxy.send(response(bye, 200, "OK"))
    assert await hangup
    assert ("end", "ring-1", "hangup") in client.events
    assert client.calls == {}
    assert not [e for e in client.events if e == ("end", "ring-1", "cancelled")]


async def test_station_hangs_up_answered_call(proxy, client) -> None:
    ok = await _answered(proxy, client)
    proxy.send(bye_from_station(ok.header("To")))
    await proxy.next("BYE", 200)
    await asyncio.sleep(0.05)
    assert ("end", "ring-1", "bye") in client.events
    assert client.calls == {}


async def test_200_retransmitted_until_ack(proxy, client, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.doorentry.cloud.T1", 0.02)
    proxy.send(invite())
    await proxy.next("INVITE", 180)
    assert await client.answer("ring-1", "v=0\r\n")
    first = await proxy.next("INVITE", 200)
    again = await proxy.next("INVITE", 200)
    assert again.header("To") == first.header("To")
    proxy.send(ack(first.header("To")))
    await asyncio.sleep(0.1)
    while not proxy.received.empty():
        assert proxy.received.get_nowait().status != 200  # no more retransmissions after the ACK


async def test_reject_ringing_call(proxy, client) -> None:
    proxy.send(invite())
    await proxy.next("INVITE", 180)
    assert await client.reject("ring-1")
    busy = await proxy.next("INVITE", 486)
    assert busy.header("Call-ID") == "ring-1"
    assert ("end", "ring-1", "rejected") in client.events
    assert client.ringing == {}
    assert not await client.answer("ring-1", "v=0\r\n")  # over


class FakeGatewayProxy:
    """Cloud proxy in front of the gateway: 407 for unauthenticated MESSAGE/INVITE, then 200."""

    def __init__(self) -> None:
        self.requests: list[SipMessage] = []
        self.relay: asyncio.DatagramTransport | None = None
        self.relay_packets: list[tuple[bytes, tuple]] = []
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()
        packets = self.relay_packets

        class Relay(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                packets.append((data, addr))

        self.relay, _ = await loop.create_datagram_endpoint(Relay, local_addr=("127.0.0.1", 0))
        self.relay_port = self.relay.get_extra_info("sockname")[1]

    async def stop(self) -> None:
        self.relay.close()
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).lstrip(b"\r\n")
                if not head:
                    continue
                length = re.search(rb"Content-Length:\s*(\d+)", head, re.IGNORECASE)
                body = await reader.readexactly(int(length.group(1))) if length else b""
                msg = SipMessage.parse((head + body).decode())
                self.requests.append(msg)
                writer.write(self._answer(msg).encode())
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    def _answer(self, msg: SipMessage) -> str:
        if msg.method in ("ACK",):
            return ""
        if msg.method in ("MESSAGE", "INVITE"):
            auth = msg.header("Proxy-Authorization")
            if not auth:
                return response(msg, 407, "Proxy Authentication Required",
                                [f'Proxy-Authenticate: Digest realm="{DOMAIN}", nonce="{NONCE}", qop="auth"'])
            params = parse_challenge(auth)
            expected = authorization_header(
                {"realm": DOMAIN, "nonce": NONCE, "qop": "auth"}, method=msg.method, uri=params["uri"],
                username=params["username"], password=PASSWORD, cnonce=params["cnonce"], nc=int(params["nc"], 16))
            if parse_challenge(expected)["response"] != params["response"]:
                return response(msg, 403, "Forbidden")
        if msg.method == "INVITE":
            sdp = (f"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                   f"m=audio {self.relay_port} RTP/SAVP 98\r\na=rtpmap:98 speex/8000\r\n"
                   f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{new_inline_key()}\r\n"
                   f"m=video {self.relay_port} RTP/SAVP 99\r\na=rtpmap:99 H264/90000\r\na=sendonly\r\n"
                   f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{new_inline_key()}\r\n")
            to = f"{msg.header('To')};tag=gw1"
            lines = ["SIP/2.0 200 Ok", *(f"{n}: {v}" for n in ("Via", "From") for v in msg.all(n)),
                     f"To: {to}", f"Call-ID: {msg.header('Call-ID')}", f"CSeq: {msg.header('CSeq')}",
                     f"Contact: <sip:MHT@127.0.0.1:{self.port};transport=tls>", "Content-Type: application/sdp",
                     f"Content-Length: {len(sdp)}", "", sdp]
            return "\r\n".join(lines)
        return response(msg, 200, "Ok")


@pytest.fixture
async def gw_proxy():
    p = FakeGatewayProxy()
    await p.start()
    yield p
    await p.stop()


async def _cloud_conn(gw_proxy, password: str = PASSWORD):
    cloud = CloudSip(GATEWAY_ID, ACCOUNT, password, None, host="127.0.0.1", port=gw_proxy.port,
                     on_ring=lambda call: None, on_ring_end=lambda call_id, reason: None)
    return await cloud.open_connection("MHT")


async def test_message_through_the_cloud_authenticates(gw_proxy) -> None:
    conn = await _cloud_conn(gw_proxy)
    try:
        await conn.message("*8*19*20##")
        await conn.message("*8*20*20##")  # the stored challenge is answered right away
    finally:
        await conn.close()
    methods = [(m.method, bool(m.header("Proxy-Authorization"))) for m in gw_proxy.requests]
    assert methods == [("MESSAGE", False), ("MESSAGE", True), ("MESSAGE", True)]
    assert gw_proxy.requests[0].first_line == f"MESSAGE sip:MHT@{DOMAIN} SIP/2.0"
    assert not any(m.method == "REGISTER" for m in gw_proxy.requests)  # rings never come here


async def test_wrong_password_is_refused(gw_proxy) -> None:
    conn = await _cloud_conn(gw_proxy, password="wrong")
    try:
        with pytest.raises(SipError, match="403"):
            await conn.message("*8*19*20##")
    finally:
        await conn.close()


async def test_call_through_the_cloud(gw_proxy) -> None:
    """INVITE: 407, ACK, INVITE again with CSeq + 1; then RTP keep-alives open the relay."""
    conn = await _cloud_conn(gw_proxy)
    call = DoorCall(conn, "212")
    try:
        await call.start()
        for _ in range(100):
            if len({addr for _, addr in gw_proxy.relay_packets}) == 2:
                break
            await asyncio.sleep(0.01)
    finally:
        await call.hangup()
        await conn.close()
    invites = [m for m in gw_proxy.requests if m.method == "INVITE"]
    ack = next(m for m in gw_proxy.requests if m.method == "ACK")
    assert [i.header("CSeq") for i in invites] == ["1 INVITE", "2 INVITE"]
    assert ack.header("CSeq") == "1 ACK" and ";tag=" not in (invites[0].header("To") or "")
    assert invites[1].header("Proxy-Authorization") and "a=DEVADDR:212" in invites[1].body
    assert ";ob>" in invites[1].header("Contact")
    assert len({addr for _, addr in gw_proxy.relay_packets}) == 2  # from our audio and video ports
    assert all(len(data) == 12 + 10 and data[1] & 0x7F == 127 for data, _ in gw_proxy.relay_packets)


async def test_cloud_connects_over_ipv4_first(monkeypatch) -> None:
    """Seen 2026-12-20: over IPv6 the proxy took the connection but never answered a REGISTER."""
    import socket

    from custom_components.doorentry.cloud import CloudConnection

    families: list[int] = []
    fail = {"v4": False}
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    real = asyncio.open_connection

    async def fake_open(host, port, **kwargs):
        families.append(kwargs.get("family"))
        if kwargs.get("family") == socket.AF_INET and len(families) == 1 and fail["v4"]:
            raise OSError("no IPv4 route")
        return await real(host, port, **kwargs)

    monkeypatch.setattr(asyncio, "open_connection", fake_open)
    for fail["v4"], expected in ((False, [socket.AF_INET]), (True, [socket.AF_INET, socket.AF_UNSPEC])):
        families.clear()
        conn = CloudConnection("gw", "acc", None, "127.0.0.1", port)
        await conn.connect()
        assert families == expected
        await conn.close()
    server.close()
