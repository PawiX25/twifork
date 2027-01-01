"""
Space audio for clients that use a proxy.

WebRTC opens UDP sockets of its own, which an HTTP proxy cannot carry and
which show the machine's address to X. X's media server also accepts ICE over
TCP (RFC 6544), so with a proxy the only connection is a TCP one to that
server, opened through the proxy: with CONNECT for http(s):// proxies, as a
SOCKS5 stream for socks5:// ones. aiortc and aioice only know UDP. Here they
get a local candidate without a socket behind it, and everything they send
and receive on it travels over that stream.

A caller who passes a TURN server reached over TCP gets a relay instead, and
that connection is opened through the proxy in the same way.

The module also reads the HLS stream of a Space through the client's HTTP
session, for listening without WebRTC.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import ipaddress
import re
import socket
import struct
from collections import deque
from typing import TYPE_CHECKING, AsyncIterator, Callable, NamedTuple

import httpx
import m3u8

from .spaces import SpaceError

if TYPE_CHECKING:
    from .spaces import _Http

DIRECT_HINT = (
    'Pass direct=True to connect without the proxy; that shows your real IP '
    'address to X.'
)

PORT_HINT = (
    'Many HTTP proxies allow port 443 only. Use one that allows this port, as '
    'SOCKS5 proxies usually do, or pass ice_servers with a TURN server '
    f'reached over TCP on port 443. {DIRECT_HINT}'
)

#: Packets waiting for a slow proxy before old audio is dropped, half a
#: second of it.
MAX_QUEUE = 25

#: Seconds an answer may take longer than usual before audio is held back.
MAX_DELAY = 0.5

#: aioice gives a consent check 0.5 s and ends the connection after six
#: failures. With these retries it has 7.5 s: a proxy with a round trip of
#: 0.7 s used to lose a healthy connection after 33 s (measured).
CONSENT_RETRIES = 3

#: How long to wait for a TCP candidate that the SDP itself does not have.
TRICKLE_TIMEOUT = 5

#: Binding a TURN channel permits its peer for 300 s, and the channel itself
#: lasts 600 s (RFC 8656 sections 9 and 12). aioice binds again after 500 s
#: only, so a server that applies the RFC drops everything from the peer in
#: between.
CHANNEL_REFRESH_TIME = 240

CONNECT_TIMEOUT = 20

SOCKS5_ERRORS = {
    1: 'general failure',
    2: 'connection not allowed by its rules',
    3: 'network unreachable',
    4: 'host unreachable',
    5: 'connection refused',
    6: 'TTL expired',
    7: 'command not supported',
    8: 'address type not supported',
}

_PASSIVE_CANDIDATE = re.compile(
    r'((?:a=)?candidate:\S+ 1 tcp \d+ )(\S+) (\d+)'
    r'( typ (?:host|srflx|relay)\b.*\btcptype passive\b.*)', re.I
)

_TURN_URL = re.compile(
    r'(turns?):(\[[^\]]+\]|[^?:]+)(?::(\d+))?(?:\?transport=(\w+))?'
)

#: Loopback addresses of the open tunnels, see _refresh_permissions().
_tunnels: set[tuple[str, int]] = set()


def tcp_peer_connection(aiortc, proxy, on_failure: Callable):
    """
    Build an RTCPeerConnection whose only path is a TCP connection to X's
    media server through ``proxy``. ``on_failure`` receives the SpaceError
    when that connection is lost before the audio is up.
    """
    from aiortc import sdp as aiortc_sdp

    links: dict[object, _TcpLink] = {}
    early: list[tuple[str, tuple[str, int]]] = []
    early_changed = asyncio.Event()

    class TcpPeerConnection(aiortc.RTCPeerConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._applied = False
            self._tasks: set[asyncio.Task] = set()

        def _links(self) -> list[_TcpLink]:
            for transceiver in self.getTransceivers():
                connection = transceiver.sender.transport.transport._connection
                if connection not in links:
                    links[connection] = _TcpLink(proxy, connection, on_failure)
            return list(links.values())

        @property
        def localDescription(self):
            # Our candidate has no address to tell. The server does not need
            # one: it is an ICE-lite agent, which never sends checks and
            # learns where we are from ours. Without candidates there is no
            # end of them to announce either, and the description looks like
            # the offers X has always got from this library.
            description = super().localDescription
            if description is None:
                return None
            return aiortc.RTCSessionDescription(
                type=description.type,
                sdp=re.sub(
                    r'^a=(?:candidate:.*|end-of-candidates)\r?\n', '',
                    description.sdp, flags=re.M,
                ),
            )

        async def setLocalDescription(self, *args, **kwargs):
            # Has to come before aiortc gathers candidates.
            self._links()
            await super().setLocalDescription(*args, **kwargs)

        async def setRemoteDescription(self, sessionDescription):
            text = sessionDescription.sdp
            kept, addresses = [], []
            for line in text.splitlines():
                if line.startswith('a=candidate:'):
                    line, address = _passive_candidate(line)
                    if address is None:
                        continue
                    addresses.append(address)
                kept.append(line)
            if not (addresses or early or 'a=end-of-candidates' in kept):
                try:
                    await asyncio.wait_for(
                        early_changed.wait(), TRICKLE_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    pass
            if not addresses and not early:
                raise SpaceError(
                    "X's media server offers no TCP candidate for this Space, "
                    'and nothing else can go through the proxy. '
                    f'{DIRECT_HINT}'
                )
            for link in self._links():
                link.connect(addresses + [address for _, address in early])
                await link.wait_connected()
            # Those that came while we were connecting are in it too.
            sections = [n for n, line in enumerate(kept)
                        if line.startswith('m=')] + [len(kept)]
            kept[sections[1]:sections[1]] = [line for line, _ in early]
            self._applied = True
            await super().setRemoteDescription(aiortc.RTCSessionDescription(
                type=sessionDescription.type, sdp='\r\n'.join(kept) + '\r\n'
            ))

        async def addIceCandidate(self, candidate):
            if candidate is None:
                if self._applied:
                    await super().addIceCandidate(None)
                early_changed.set()
                return
            line, address = _passive_candidate(
                'a=candidate:' + aiortc_sdp.candidate_to_sdp(candidate)
            )
            if address is None:
                return
            for link in self._links():
                link.connect([address])
            if not self._applied:
                early.append((line, address))
                early_changed.set()
                return
            candidate.ip = address[0]
            await super().addIceCandidate(candidate)

        def add_trickled(self, trickled: dict) -> None:
            """Take the ``candidate`` of a Janus trickle event."""
            candidate = None
            if not trickled.get('completed'):
                text = trickled.get('candidate') or ''
                try:
                    candidate = aiortc_sdp.candidate_from_sdp(
                        text.split('candidate:', 1)[-1]
                    )
                except (ValueError, AssertionError):
                    return
                candidate.sdpMid = trickled.get('sdpMid')
                candidate.sdpMLineIndex = trickled.get('sdpMLineIndex') or 0
            task = asyncio.ensure_future(self.addIceCandidate(candidate))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        async def close(self):
            for task in list(self._tasks):
                task.cancel()
            try:
                await super().close()
            finally:
                for link in links.values():
                    await link.aclose()

    return TcpPeerConnection(aiortc.RTCConfiguration(iceServers=[]))


def _passive_candidate(
    line: str
) -> tuple[str, tuple[str, int] | None]:
    """
    The line with its address in canonical form, and that address, or None
    for any candidate that is not a TCP one we can connect to. A host name is
    not: resolving it here would go around the proxy.
    """
    match = _PASSIVE_CANDIDATE.fullmatch(line)
    if match is None:
        return line, None
    head, host, port, tail = match.groups()
    try:
        host = str(ipaddress.ip_address(host))
    except ValueError:
        return line, None
    return f'{head}{host} {port}{tail}', (host, int(port))


class _TcpLink:
    """
    Carries the datagrams of an aioice connection over TCP streams, one for
    each candidate of the other side.
    """

    def __init__(self, proxy, connection, on_failure: Callable):
        self._proxy = proxy
        self._connection = connection
        self._on_failure = on_failure
        self._streams: dict[tuple[str, int], _TcpStream] = {}
        self._protocols: dict[int, object] = {}
        #: Set when a stream connects or ends.
        self.changed = asyncio.Event()
        self.closing = False
        self._watch: asyncio.Task | None = None
        self._asked: float | None = None
        self._round_trip: float | None = None
        # Instead of a socket on every network interface.
        connection.gather_candidates = self._gather

    async def _gather(self) -> None:
        from aioice.candidate import (
            Candidate, candidate_foundation, candidate_priority
        )
        from aioice.ice import StunProtocol

        class Protocol(StunProtocol):
            async def request(self, request, addr, integrity_key=None,
                              retransmissions=None):
                if retransmissions == 0:
                    retransmissions = CONSENT_RETRIES
                return await super().request(
                    request, addr, integrity_key, retransmissions
                )

        connection = self._connection
        if connection._local_candidates_start:
            return
        connection._local_candidates_start = True
        # aioice pairs candidates with the same transport and IP version, so
        # these two meet every passive TCP candidate and no other.
        for version, host in ((4, '0.0.0.0'), (6, '::')):
            protocol = Protocol(connection)
            protocol.local_candidate = Candidate(
                foundation=candidate_foundation('host', 'tcp', host),
                component=1,
                transport='tcp',
                priority=candidate_priority(1, 'host'),
                host=host,
                port=9,
                type='host',
                tcptype='active',
            )
            protocol.connection_made(_TcpTransport(self, protocol))
            self._protocols[version] = protocol
            connection._protocols.append(protocol)
            connection._local_candidates.append(protocol.local_candidate)
        connection._local_candidates_end = True

    def connect(self, addresses: list[tuple[str, int]]) -> None:
        for address in addresses:
            if address not in self._streams:
                self._streams[address] = _TcpStream(self, self._proxy, address)

    async def wait_connected(self) -> None:
        """Wait for the first of the connections, or for all to fail."""
        while not any(stream.connected for stream in self._streams.values()):
            if all(stream.error for stream in self._streams.values()):
                raise self._failure()
            self.changed.clear()
            await self.changed.wait()
        if self._watch is None:
            self._watch = asyncio.ensure_future(self._watch_delay())

    async def _watch_delay(self) -> None:
        """
        Time the way to the media server and back once a second. Audio piles
        up in the buffers of a slow proxy, and there is no other sign of it.
        """
        from aioice.stun import TransactionError

        connection = self._connection
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(1)
            for pair in list(connection._nominated.values()):
                self._asked = loop.time()
                try:
                    await pair.protocol.request(
                        connection.build_request(pair, nominate=False),
                        pair.remote_addr,
                        integrity_key=connection.remote_password.encode(),
                    )
                except TransactionError:
                    # No answer at all is for the consent checks to judge.
                    continue
                took = loop.time() - self._asked
                self._asked = None
                if self._round_trip is None or took < self._round_trip:
                    self._round_trip = took

    def is_behind(self) -> bool:
        if self._asked is None or self._round_trip is None:
            return False
        waited = asyncio.get_running_loop().time() - self._asked
        return waited > self._round_trip + MAX_DELAY

    def send(self, data: bytes, address: tuple[str, int]) -> None:
        stream = self._streams.get(address)
        if stream is not None:
            stream.send(data)

    def received(self, data: bytes, address: tuple[str, int]) -> None:
        protocol = self._protocols.get(6 if ':' in address[0] else 4)
        if protocol is not None:
            protocol.datagram_received(data, address)

    def lost(self, stream: _TcpStream) -> None:
        self.changed.set()
        if self.closing:
            return
        address = stream.address
        if any(pair.remote_addr == address
               for pair in self._connection._nominated.values()):
            # Ends the peer connection. Losing a stream that carries nothing
            # must not: aioice before 0.11 would end it for that too.
            protocol = self._protocols[6 if ':' in address[0] else 4]
            protocol.connection_lost(ConnectionError(stream.error))
        elif all(other.error for other in self._streams.values()):
            self._on_failure(self._failure())

    def _failure(self) -> SpaceError:
        reasons = '; '.join(dict.fromkeys(
            f'port {stream.address[1]}: {stream.error}'
            for stream in self._streams.values()
        ))
        return SpaceError(
            "Space audio could not use X's media server over TCP through the "
            f'proxy ({reasons}). {PORT_HINT}'
        )

    def close(self) -> None:
        self.closing = True
        if self._watch is not None:
            self._watch.cancel()
        for stream in self._streams.values():
            stream.task.cancel()

    async def aclose(self) -> None:
        self.close()
        tasks = [stream.task for stream in self._streams.values()]
        if self._watch is not None:
            tasks.append(self._watch)
        await asyncio.gather(*tasks, return_exceptions=True)


class _TcpTransport(asyncio.DatagramTransport):
    """What aioice sees in place of a UDP socket."""

    def __init__(self, link: _TcpLink, protocol):
        super().__init__()
        self._link = link
        self._protocol = protocol

    def sendto(self, data, addr=None):
        self._link.send(bytes(data), (addr[0], addr[1]))

    def is_closing(self) -> bool:
        return self._link.closing

    def close(self) -> None:
        self._link.close()
        # aioice waits for this.
        asyncio.get_running_loop().call_soon(
            self._protocol.connection_lost, None
        )

    abort = close


class _TcpStream:
    """One connection through the proxy, framed as in RFC 4571."""

    def __init__(self, link: _TcpLink, proxy, address: tuple[str, int]):
        self.address = address
        self.error: str | None = None
        self.connected = False
        self._link = link
        self._proxy = proxy
        self._queue: deque[bytes] = deque()
        self._queued = asyncio.Event()
        self.task = asyncio.ensure_future(self._run())

    def send(self, data: bytes) -> None:
        if not self.connected:
            # ICE repeats its checks, and there is no audio yet.
            return
        # Late audio is worth nothing, and waiting behind it would delay
        # everything after it. ICE and DTLS messages are kept.
        if _is_media(data) and self._link.is_behind():
            return
        if len(self._queue) >= MAX_QUEUE:
            for index, waiting in enumerate(self._queue):
                if _is_media(waiting):
                    del self._queue[index]
                    break
            else:
                return
        self._queue.append(data)
        self._queued.set()

    async def _run(self) -> None:
        try:
            reader, writer = await _open_through_proxy(
                self._proxy, *self.address
            )
            if self._link.closing:
                # Before Python 3.12 wait_for() can lose a cancellation.
                writer.transport.abort()
                raise ConnectionError('the session was closed')
        except ConnectionError as error:
            self.error = str(error)
            self._link.lost(self)
            return
        self._limit_buffers(writer)
        sender = asyncio.ensure_future(self._send_queued(writer))
        self.connected = True
        self._link.changed.set()
        error = 'the connection ended'
        try:
            while True:
                size = int.from_bytes(await reader.readexactly(2), 'big')
                data = await reader.readexactly(size)
                if data:
                    self._link.received(data, self.address)
        except EOFError:
            error = 'the connection was closed'
        except OSError as lost:
            error = str(lost) or type(lost).__name__
        finally:
            sender.cancel()
            # The goodbye of DTLS, if there is one. A proxy that no longer
            # reads does not get to keep the connection open.
            for data in self._queue:
                if not _is_media(data):
                    writer.write(_frame(data))
            writer.close()
            asyncio.get_running_loop().call_later(1, writer.transport.abort)
            self.connected = False
            self.error = error
            self._link.lost(self)

    async def _send_queued(self, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                await self._queued.wait()
                self._queued.clear()
                while self._queue:
                    writer.write(_frame(self._queue.popleft()))
                    await writer.drain()
        except OSError:
            # _run() sees the end of the connection as well.
            pass

    @staticmethod
    def _limit_buffers(writer: asyncio.StreamWriter) -> None:
        # Without this the system takes minutes of audio for a slow proxy
        # before send() notices anything.
        # Not 0, at which asyncio's TLS transport stops for good.
        writer.transport.set_write_buffer_limits(high=1)
        sock = writer.get_extra_info('socket')
        if hasattr(socket, 'TCP_NOTSENT_LOWAT'):
            sock.setsockopt(
                socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, 4096
            )
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)


def _frame(data: bytes) -> bytes:
    return struct.pack('!H', len(data)) + data


def _is_media(data: bytes) -> bool:
    return 127 < data[0] < 192  # RFC 7983


class TurnServer(NamedTuple):
    host: str
    port: int
    tls: bool
    username: str | None
    credential: str | None


def turn_server(ice_servers: list[dict] | None) -> TurnServer:
    """Pick the TURN server to use through a proxy, TLS first."""
    found = []
    for server in ice_servers or []:
        urls = server.get('urls') or []
        for url in [urls] if isinstance(urls, str) else urls:
            match = _TURN_URL.fullmatch(url)
            if match is None:
                continue
            scheme, host, port, transport = match.groups()
            tls = scheme == 'turns'
            if (transport or ('tcp' if tls else 'udp')) != 'tcp':
                continue
            found.append(TurnServer(
                host.strip('[]'), int(port or (5349 if tls else 3478)), tls,
                server.get('username'), server.get('credential'),
            ))
    if not found:
        raise SpaceError(
            'The client has a proxy, and ice_servers has no TURN server '
            'reached over TCP, the only kind a proxy can carry. Leave '
            "ice_servers out to connect to X's media server over TCP. "
            f'{DIRECT_HINT}'
        )
    return max(found, key=lambda server: server.tls)


def require_relay_policy(aiortc) -> None:
    # Before aiortc 1.16 there is no policy to ask for, and aioice before 0.12
    # sent ICE checks from the host's own sockets even with its relay policy.
    if not hasattr(aiortc, 'RTCIceTransportPolicy'):
        raise SpaceError(
            'The client has a proxy, and a TURN server behind it needs aiortc '
            '1.16 or newer (Python 3.11 or newer). Update it with: pip '
            "install -U aiortc, or leave ice_servers out to connect to X's "
            f'media server over TCP. {DIRECT_HINT}'
        )


def relay_peer_connection(aiortc, ice_servers: list[dict] | None, proxy):
    """
    Build an RTCPeerConnection whose only path is a TURN server reached
    through ``proxy``.
    """
    require_relay_policy(aiortc)
    server = turn_server(ice_servers)
    _refresh_permissions()
    tunnel = _Tunnel(proxy, server)

    class RelayPeerConnection(aiortc.RTCPeerConnection):
        async def setLocalDescription(self, *args, **kwargs):
            # This is where aiortc gathers candidates. It gives the TURN
            # server 5 seconds, so the slow part is done beforehand.
            try:
                await tunnel.open()
                await super().setLocalDescription(*args, **kwargs)
                candidates = re.findall(
                    r'^a=candidate:.*$', self.localDescription.sdp, re.M
                )
                if not candidates:
                    raise SpaceError(
                        f'The TURN server {server.host}:{server.port} gave no '
                        'relay address, so there is no way to send Space '
                        f'audio through the proxy. {DIRECT_HINT}'
                    )
                if not all(' typ relay' in line for line in candidates):
                    raise SpaceError(
                        'aiortc gathered addresses outside the proxy; '
                        f'refusing to use them. {DIRECT_HINT}'
                    )
            except BaseException:
                tunnel.close()
                raise

        async def close(self):
            try:
                await super().close()
            finally:
                tunnel.close()

    return RelayPeerConnection(aiortc.RTCConfiguration(
        iceServers=[aiortc.RTCIceServer(
            urls='turn:{}:{}?transport=tcp'.format(*tunnel.address),
            username=server.username,
            credential=server.credential,
        )],
        iceTransportPolicy=aiortc.RTCIceTransportPolicy.RELAY,
    ))


def _refresh_permissions() -> None:
    """Make aioice refresh the channels of our tunnels in time."""
    from aioice import turn

    create = turn.create_turn_endpoint
    if getattr(create, 'twikit_tunnels', None) is _tunnels:
        return

    # aiortc has no setting for this. TURN connections other than our tunnels
    # keep aioice's own timing.
    @functools.wraps(create)
    async def create_turn_endpoint(protocol_factory, server_addr, **kwargs):
        if tuple(server_addr) in _tunnels:
            kwargs['channel_refresh_time'] = CHANNEL_REFRESH_TIME
        return await create(protocol_factory, server_addr, **kwargs)

    create_turn_endpoint.twikit_tunnels = _tunnels
    turn.create_turn_endpoint = create_turn_endpoint


class _Tunnel:
    """
    A loopback port that leads to a TURN server through a proxy.

    aioice only takes the address of the TURN server and connects to it
    itself, so it gets the address of this port. The port accepts a single
    connection. The name of the TURN server is resolved by the proxy.
    """

    def __init__(self, proxy, server: TurnServer):
        self._proxy = proxy
        self._server = server
        self._listener: asyncio.Server | None = None
        self._remote: asyncio.StreamWriter | None = None
        self._socket = socket.socket()
        self._socket.bind(('127.0.0.1', 0))
        self.address: tuple[str, int] = self._socket.getsockname()
        _tunnels.add(self.address)

    async def open(self) -> None:
        if self._remote is not None:
            return
        name = f'{self._server.host}:{self._server.port}'
        try:
            reader, self._remote = await _open_through_proxy(
                self._proxy, self._server.host, self._server.port,
                self._server.tls,
            )
        except ConnectionError as error:
            raise SpaceError(
                f'Space audio could not reach the TURN server {name} through '
                f'the proxy: {error}. Use a proxy that allows this '
                f'connection. {DIRECT_HINT}'
            ) from error

        async def attach(local_reader, local_writer):
            self._listener.close()
            await asyncio.gather(
                _copy(local_reader, self._remote),
                _copy(reader, local_writer),
            )

        self._listener = await asyncio.start_server(attach, sock=self._socket)

    def close(self) -> None:
        _tunnels.discard(self.address)
        if self._listener is not None:
            self._listener.close()
        self._socket.close()
        if self._remote is not None:
            # aioice has given the allocation back by now, there is nothing
            # left to send.
            self._remote.transport.abort()


async def _open_through_proxy(
    proxy, host: str, port: int, tls: bool = False
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """
    Connect to ``host`` through ``proxy``. Raises ConnectionError with the
    reason. Only the name of the proxy itself is ever looked up here.
    """
    if not isinstance(proxy, httpx.Proxy):
        proxy = httpx.Proxy(proxy)
    try:
        return await asyncio.wait_for(
            _dial(proxy, host, port, tls), CONNECT_TIMEOUT
        )
    except (OSError, EOFError, ValueError, asyncio.TimeoutError) as error:
        if isinstance(error, EOFError):
            reason = 'it closed the connection'
        elif isinstance(error, asyncio.TimeoutError):
            reason = f'no answer within {CONNECT_TIMEOUT} seconds'
        else:
            reason = str(error) or type(error).__name__
        raise ConnectionError(reason) from error


async def _dial(
    proxy: httpx.Proxy, host: str, port: int, tls: bool
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    url = proxy.url
    context = None
    if url.scheme == 'https':
        context = (getattr(proxy, 'ssl_context', None)
                   or httpx.create_ssl_context())
    default_port = {'http': 80, 'https': 443}.get(url.scheme, 1080)
    reader, writer = await asyncio.open_connection(
        url.host, url.port or default_port, ssl=context
    )
    try:
        if url.scheme in ('http', 'https'):
            await _http_connect(reader, writer, proxy, host, port)
        else:
            await _socks5_connect(reader, writer, proxy, host, port)
        if tls:
            await writer.start_tls(
                httpx.create_ssl_context(), server_hostname=host
            )
    except BaseException:
        writer.transport.abort()
        raise
    return reader, writer


async def _http_connect(
    reader, writer, proxy: httpx.Proxy, host: str, port: int
) -> None:
    target = f'[{host}]' if ':' in host else host
    target = f'{target}:{port}'
    headers = {'Host': target, **proxy.headers}
    if proxy.raw_auth is not None:
        token = base64.b64encode(b':'.join(proxy.raw_auth)).decode()
        headers['Proxy-Authorization'] = f'Basic {token}'
    lines = [f'CONNECT {target} HTTP/1.1',
             *(f'{name}: {value}' for name, value in headers.items())]
    writer.write(('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1'))
    head = await reader.readuntil(b'\r\n\r\n')
    status_line = head.split(b'\r\n', 1)[0].decode('latin-1')
    if not re.match(r'HTTP/1\.\d 2\d\d\b', status_line):
        raise ConnectionError(f'it answered {status_line!r}')


async def _socks5_connect(
    reader, writer, proxy: httpx.Proxy, host: str, port: int
) -> None:
    auth = proxy.raw_auth
    writer.write(b'\x05\x01' + (b'\x02' if auth else b'\x00'))
    version, method = await reader.readexactly(2)
    if version != 5 or method == 0xFF:
        raise ConnectionError(
            'it does not accept the user name and password method' if auth
            else 'it requires a user name and password'
        )
    if method == 2:
        username, password = auth
        writer.write(
            b'\x01' + bytes([len(username)]) + username
            + bytes([len(password)]) + password
        )
        if (await reader.readexactly(2))[1] != 0:
            raise ConnectionError('it rejected the user name or password')
    # Names go to the proxy as they are, so the lookup does not leak.
    try:
        address = b'\x01' + socket.inet_pton(socket.AF_INET, host)
    except OSError:
        try:
            address = b'\x04' + socket.inet_pton(socket.AF_INET6, host)
        except OSError:
            name = host.encode('idna')
            address = b'\x03' + bytes([len(name)]) + name
    writer.write(
        b'\x05\x01\x00' + address + struct.pack('!H', port)
    )
    _, reply, _, kind = await reader.readexactly(4)
    if reply != 0:
        raise ConnectionError(
            f'it answered {SOCKS5_ERRORS.get(reply, reply)}'
        )
    # The address the proxy connected from, which is of no use here.
    size = {1: 4, 4: 16}.get(kind)
    if size is None:
        size = (await reader.readexactly(1))[0]
    await reader.readexactly(size + 2)


async def _copy(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        # Ends the copy in the other direction as well.
        writer.close()


async def hls_segments(http: _Http, url: str) -> AsyncIterator[bytes]:
    """Yield the media segments of an HLS stream, following a live one."""
    async def fetch(url: str) -> httpx.Response:
        client = await http._get_client()
        response = await client.get(url, follow_redirects=True)
        if response.status_code >= 400:
            error = SpaceError(f'{url} returned HTTP {response.status_code}')
            error.status_code = response.status_code
            raise error
        return response

    async def load(url: str) -> m3u8.M3U8:
        response = await fetch(url)
        return m3u8.loads(response.text, uri=str(response.url))

    playlist = await load(url)
    if playlist.is_variant:
        url = playlist.playlists[0].absolute_uri
        playlist = await load(url)

    next_sequence = 0
    init_section = None
    while True:
        fresh = False
        first = playlist.media_sequence or 0
        for sequence, segment in enumerate(playlist.segments, first):
            if sequence < next_sequence:
                continue
            fresh = True
            next_sequence = sequence + 1
            section = segment.init_section
            if section is not None and section.absolute_uri != init_section:
                init_section = section.absolute_uri
                yield (await fetch(init_section)).content
            yield (await fetch(segment.absolute_uri)).content
        if playlist.is_endlist:
            return
        # The pace RFC 8216 section 6.3.4 asks for.
        pause = playlist.target_duration or 2
        await asyncio.sleep(pause if fresh else pause / 2)
        playlist = await load(url)
