"""
Space audio for clients that use a proxy.

WebRTC opens UDP sockets of its own, which an HTTP proxy cannot carry and
which show the machine's address to X. With a proxy, the audio is instead
relayed by a TURN server over TCP, and that one connection is opened through
the proxy: with CONNECT for http(s):// proxies, as a SOCKS5 stream for
socks5:// ones. No other ICE candidate is gathered, so there is no other path.

The module also reads the HLS stream of a Space through the client's HTTP
session, for listening without WebRTC.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import re
import socket
import struct
from typing import TYPE_CHECKING, AsyncIterator, NamedTuple

import httpx
import m3u8

from .spaces import SpaceError

if TYPE_CHECKING:
    from .spaces import _Http

DIRECT_HINT = (
    'Pass direct=True to connect without the proxy; that shows your real IP '
    'address to X.'
)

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

_TURN_URL = re.compile(
    r'(turns?):(\[[^\]]+\]|[^?:]+)(?::(\d+))?(?:\?transport=(\w+))?'
)

#: Loopback addresses of the open tunnels, see _refresh_permissions().
_tunnels: set[tuple[str, int]] = set()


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
            'The client has a proxy, and Space audio can only go through it '
            'with a TURN server reached over TCP. None was given by X, or by '
            f'the ice_servers argument if it was used. {DIRECT_HINT}'
        )
    return max(found, key=lambda server: server.tls)


def require_relay_policy(aiortc) -> None:
    # Before aiortc 1.16 there is no policy to ask for, and aioice before 0.12
    # sent ICE checks from the host's own sockets even with its relay policy.
    if not hasattr(aiortc, 'RTCIceTransportPolicy'):
        raise SpaceError(
            'The client has a proxy, and sending Space audio through it needs '
            'aiortc 1.16 or newer (Python 3.11 or newer). Update it with: '
            f'pip install -U aiortc. {DIRECT_HINT}'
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
        self._proxy = (
            proxy if isinstance(proxy, httpx.Proxy) else httpx.Proxy(proxy)
        )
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
            reader, self._remote = await asyncio.wait_for(
                self._connect(), CONNECT_TIMEOUT
            )
        except (OSError, EOFError, ValueError, asyncio.TimeoutError) as error:
            if isinstance(error, EOFError):
                reason = 'it closed the connection'
            elif isinstance(error, asyncio.TimeoutError):
                reason = f'no answer within {CONNECT_TIMEOUT} seconds'
            else:
                reason = str(error) or type(error).__name__
            raise SpaceError(
                f'Space audio could not reach the TURN server {name} through '
                f'the proxy: {reason}. Use a proxy that allows this '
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

    async def _connect(
        self
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        url = self._proxy.url
        context = None
        if url.scheme == 'https':
            context = (getattr(self._proxy, 'ssl_context', None)
                       or httpx.create_ssl_context())
        default_port = {'http': 80, 'https': 443}.get(url.scheme, 1080)
        reader, writer = await asyncio.open_connection(
            url.host, url.port or default_port, ssl=context
        )
        try:
            if url.scheme in ('http', 'https'):
                await self._http_connect(reader, writer)
            else:
                await self._socks5_connect(reader, writer)
            if self._server.tls:
                await writer.start_tls(
                    httpx.create_ssl_context(),
                    server_hostname=self._server.host,
                )
        except BaseException:
            writer.transport.abort()
            raise
        return reader, writer

    async def _http_connect(self, reader, writer) -> None:
        host = self._server.host
        target = f'[{host}]' if ':' in host else host
        target = f'{target}:{self._server.port}'
        headers = {'Host': target, **self._proxy.headers}
        if self._proxy.raw_auth is not None:
            token = base64.b64encode(b':'.join(self._proxy.raw_auth)).decode()
            headers['Proxy-Authorization'] = f'Basic {token}'
        lines = [f'CONNECT {target} HTTP/1.1',
                 *(f'{name}: {value}' for name, value in headers.items())]
        writer.write(('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1'))
        head = await reader.readuntil(b'\r\n\r\n')
        status_line = head.split(b'\r\n', 1)[0].decode('latin-1')
        if not re.match(r'HTTP/1\.\d 2\d\d\b', status_line):
            raise ConnectionError(f'it answered {status_line!r}')

    async def _socks5_connect(self, reader, writer) -> None:
        auth = self._proxy.raw_auth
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
        host = self._server.host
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
            b'\x05\x01\x00' + address + struct.pack('!H', self._server.port)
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
