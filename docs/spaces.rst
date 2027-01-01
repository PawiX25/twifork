X Spaces
========

twifork can read, create, moderate and end X Spaces (audio rooms) using the
same cookie-authenticated session as the rest of the library — no API key
needed.

All Space operations live on ``client.spaces`` (a :class:`twikit.spaces.Spaces`
instance). Reading (metadata, search, HLS stream url, chat history) requires
nothing extra. Creating and ending a Space works too, driven by the same
proxsee + Janus HTTP flow the web client uses. Only the WebRTC **voice**
paths (speaking into / listening to the live audio) need the optional
packages:

.. code-block:: bash

    pip install twifork[spaces]   # aiortc, websockets, python-socks

Quick tour
----------

.. code-block:: python

    import asyncio
    import twikit

    async def main():
        client = twikit.Client(language='ja')
        client.set_cookies({'auth_token': '...', 'ct0': '...'})

        # metadata
        space = await client.spaces.get_space('1DXGydznBYWKM')
        print(space.state, space.title, space.media_key)

        # search live spaces
        live = await client.spaces.search('vtuber', filter='Live')

        # HLS stream url (listen/replay with ffmpeg: ffmpeg -i <url> out.m4a)
        stream = await client.spaces.get_stream(space.media_key)
        print(stream.hls_url)

        # chat history; X gives no access to it at the moment, see
        # "Measured chat behaviour" below
        try:
            chat = await client.spaces.chat(space)
            for msg in await chat.history(limit=10):
                print(msg.body)
            await chat.close()
        except twikit.SpaceError as error:
            print('no chat:', error)

        # create a live space, then end it
        created = await client.spaces.create_space(
            title='hello from twifork',
            conversation_controls=2,      # 0=request/approval, 2=everyone
        )
        await client.spaces.end_space(created['broadcast']['id'])

        # close the connections
        await client.spaces.aclose()
        await client.http.aclose()

    asyncio.run(main())

Reference
---------

Metadata / discovery
    - :meth:`twikit.spaces.Spaces.get_space` / ``get_space_by_url``
    - :meth:`twikit.spaces.Spaces.search` — hydrates the id-only search
      results by default; use ``hydrate=False`` to avoid the additional
      ``AudioSpaceById`` requests when only ids are needed.
    - :meth:`twikit.spaces.Spaces.topics`

Broadcast lifecycle
    - :meth:`twikit.spaces.Spaces.create_space` — creates and (by default)
      publishes the Space. ``scheduled_start_time`` is epoch milliseconds
      (seconds are converted automatically). Live publishing drives the Janus
      room flow internally; no extra packages needed.
    - :meth:`twikit.spaces.Spaces.end_space` — raises :class:`SpaceError`
      when X refuses and the Space is not over already.
    - :meth:`twikit.spaces.Spaces.cancel_scheduled_space` /
      ``get_scheduled_spaces``

Streaming
    - :meth:`twikit.spaces.Spaces.get_stream` — HLS url + chat token from a
      media key.
    - :meth:`twikit.spaces.Spaces.host` — publish the creator's audio after
      ``create_space``; pass that method's response plus an audio track.
    - :meth:`twikit.spaces.Spaces.speak` / ``listen`` — guest publisher and
      listener WebRTC paths (requires ``aiortc``; experimental). ``listen``
      retries a failed Janus/DTLS negotiation up to three times by default.

Chat
    - :meth:`twikit.spaces.Spaces.chat` — history over HTTP plus a live
      WebSocket when the Space is running (requires ``websockets``).
    - :meth:`twikit.spaces.Spaces.stream_live_chat` — live chat via the web
      client's HTTP stream, no extra deps.

Moderation (host/admin)
    - mute/unmute speaker, mute/unmute space, raise/lower hand,
      approve/reject speaker requests, remove participant, add/remove admin,
      invite to speak, set space settings — all under
      :meth:`twikit.spaces.Spaces` shortcuts or :class:`twikit.spaces.ChatmanApi`.

Accounts and proxy
------------------

* **Take ``client.spaces`` again after changing the account.** A
  :class:`twikit.spaces.Spaces` object or a chat kept in a variable belongs
  to the account it logged in with. After ``set_cookies()`` with another
  account it raises :class:`ClientTransactionError` instead of going on as
  the previous one.
* **The proxy of the client covers the HTTP calls and the chat WebSocket.**
  Without one both follow the proxy environment variables. If the proxy
  cannot be used, ``chat.listen()`` and ``chat.send()`` raise
  :class:`SpaceError`; the chat never connects directly instead. A SOCKS
  proxy needs ``python-socks`` and any proxy needs ``websockets`` 15.0, both
  part of ``twifork[spaces]``.
* **An open chat keeps the connection it was opened with.** After a change
  of ``client.proxy`` the next HTTP call uses the new one; call
  ``await chat.connect()`` to open the chat again through it, and start
  ``chat.listen()`` again.
* **Open audio also stays on the proxy it was opened with.** Close the
  session and open it again to move it.

Under the hood
--------------

Spaces are built on three services:

* **X GraphQL** — ``AudioSpaceById``, ``AudioSpaceSearch``,
  ``BrowseSpaceTopics``, ``AuthenticatePeriscope`` (current query ids are
  pinned in ``twikit/client/gql.py``).
* **proxsee** (``proxsee-cf.pscp.tv``) — the Periscope v2 API:
  ``loginTwitterToken`` (exchanges the AuthenticatePeriscope JWT for a
  session cookie), ``createBroadcast`` / ``publishBroadcast`` /
  ``endBroadcast``, ``accessChat(Public)``, ``turnServers``,
  ``getScheduledAudioBroadcasts``, …
* **Janus WebRTC gateway** (``gw-prod-*.pscp.tv``) — the audio room:
  create session → attach ``janus.plugin.videoroom`` → create room → join as
  publisher/subscriber → SDP exchange.

Chat history messages are parsed into :class:`twikit.spaces.ChatMessage`.
The live WebSocket speaks the chatman protocol (``/chatapi/v1/chatnow``,
auth + join control frames).

Measured chat behaviour against the production chatman:

* **As of November 2026 X returns an empty ``endpoint`` from
  ``accessChat``** (the web client gets the same answer), so there is no
  chatman host to talk to: ``chat()`` / ``SpaceChat.connect()`` raise
  :class:`SpaceError` instead of returning a session that cannot read or
  send. The points below were measured before that change.
* **History works for live and recorded replay** — ``chat.history()``
  returns both join/presence events and messages sent while the Space was
  live (message bodies come back with ``type`` 1 = Chat). An ended Space
  needs an actual recording: setting replay availability without publishing
  audio does not make X retain a replay chat token.
* **The history endpoint 404s for the first ~60 seconds** after a Space
  is created. Wait a bit (or retry) before calling ``history()``.
* **Sending is two-way verified.** ``chat.send()`` broadcasts over the
  chatnow WebSocket and every participant receives it; sent messages also
  end up in history. The message body ``type`` is the numeric X8 enum
  (1 = Chat) — the string ``"Chat"`` is rejected.
* **Use ``accessChat``, not ``accessChatPublic``.** Public access comes
  back ``read_only: true`` and ``send()`` refuses to work.
* **Ended Spaces 404 on ``live_video_stream/status``** — ``chat()`` falls
  back to the chat token embedded in the ``AudioSpaceById`` payload.
* ``stream_live_chat`` (the web client's ``/live-chat`` HTTP stream) is
  gated behind X feature flags and is not reliably reachable; prefer the
  WebSocket (``chat.listen()``) for live chat.

Tweet sharing (verified live):

* ``add_sharing(space_id, tweet_id)`` attaches a tweet to the Space
  (GraphQL ``audio_space_add_sharing`` with
  ``{audio_space_id, sharing: {shared_tweet: {tweet_id}}}`` — the old
  ``{id, twitterUserIds}`` shape fails with GRAPHQL_VALIDATION_FAILED).
* The sharing id comes back in ``AudioSpaceById`` as
  ``data.sharings.items[].sharing_id``; ``Space.sharing_ids`` lists them.
* ``delete_sharing(space_id, sharing_id)`` removes it again (verified:
  sharing_ids returns to ``[]``). The follow-up ``AudioSpaceById`` read is
  eventually consistent and can show the removed id for a few seconds.
* ``associate_tweet_with_broadcast`` (proxsee) links a tweet to the
  broadcast — returns ``{"success": true}``.

Speaking flow (measured):

* ``request_to_speak``/``cancel_speaker_request`` work standalone
  (chatman is initialized internally) on Spaces that require approval
  (``conversation_controls=0``); on ``=2`` (everyone) ``request_to_speak``
  403s because it is unnecessary.
* ``listen()`` joins the WebRTC room the way the web client joins as a
  speaker, so it only works where X answers ``can_auto_join: true``. On a
  Space that requires approval it raises :class:`SpaceError` straight away;
  use ``request_to_speak()`` and wait for the host, or listen over HLS
  (``stream_audio()``) like the web client does.
* ``raise_hand``/``lower_hand`` are role-dependent emoji reaction
  endpoints. The host on their own session and approved active speakers
  can raise and lower a hand; a listener still waiting for approval gets
  404, and a session that belongs to someone else gets 403. They do not
  replace the speaker-request flow above.
* A host can mute an active speaker. X deliberately refuses a host-side
  ``unmute_speaker`` with 403; the speaker must call it on their own session
  to turn their microphone back on. Both directions were verified live.
* ``stream_eject`` requires the speaker's Chatman session UUID plus their
  Janus handle, session, room and participant ids. The ids are available on
  the active :class:`twikit.spaces.SpaceVoiceSession`; a UUID-only payload is
  rejected by X with HTTP 400.

A full working example lives in ``examples/spaces.py``.

Multi-space operation (verified live):

* One account can participate in several Spaces at once, even from a
  single ``Client`` instance: ``join()`` and ``request_to_speak()`` return
  a distinct ``session_uuid`` per Space, and the host sees the guest request
  in each Space's ``get_call_status()``.
* Simultaneous listening and speaking work too: one client can receive
  audio from multiple Spaces or publish to multiple independent Janus rooms
  at the same time. Keep each returned :class:`SpaceVoiceSession` open for
  as long as that Space should remain connected.
* ``get_space().participants`` can lag behind real membership — use
  ``get_call_status()`` for authoritative participant/request state.

Audio and proxies:

* **With** ``Client(proxy=...)`` **audio goes through the proxy.**
  ``speak()``, ``listen()`` and ``host()`` then connect to X's media server
  over TCP (ICE-TCP) instead of UDP, and open that connection through the
  proxy: ``http://``, ``https://`` or ``socks5://``, with or without
  credentials. No other socket is opened, no STUN server is asked, and the
  session description sent to X holds no address. TCP repeats lost packets
  instead of skipping them, so a bad line is heard as gaps; audio that a slow
  proxy cannot keep up with is dropped rather than played late. The same
  happens when the way through the proxy becomes more than half a second
  slower during a session; open the session again then.
* **The proxy has to allow the port**, 40002 in January 2027. SOCKS5 proxies
  usually do, while many HTTP proxies allow 443 only. For those pass
  ``ice_servers`` with a TURN server of your own that is reached over TCP on
  port 443; that connection is then opened through the proxy. It needs
  aiortc 1.16 or newer, and so Python 3.11::

      ice_servers=[{
          'urls': 'turns:turn.example.com:443?transport=tcp',
          'username': '...', 'credential': '...',
      }]

  X itself no longer provides a TURN server: as of January 2027
  ``turnServers`` names only a STUN server.
* **If that is not possible they raise** :class:`twikit.spaces.SpaceError`
  instead of connecting directly.
* **Pass** ``direct=True`` to connect without the proxy. That was the
  behaviour before 2.5.3 and shows your real IP address to X.
* ``stream_audio(space)`` listens over HLS through the proxy, without WebRTC,
  without extra packages and without joining the Space::

      with open('space.aac', 'wb') as f:
          async for segment in client.spaces.stream_audio(space):
              f.write(segment)

  ffmpeg or a player given ``stream_url()`` connects by itself and does not
  use the client's proxy.
* Only the client's own ``proxy`` counts. A proxy taken from environment
  variables such as ``HTTPS_PROXY`` carries the HTTP requests but not the
  audio.

WebRTC voice notes (learned the hard way against the production SFU):

* **No TURN by default.** Without a proxy ``speak()`` / ``listen()`` /
  ``host()`` connect directly unless you pass ``ice_servers`` explicitly.
* **Aborted connections.** When the connection to the media server is lost,
  ``session.pc.connectionState`` leaves ``connected`` and a listener's track
  raises ``MediaStreamError``. Nothing reconnects by itself.
* **Publishers do not subscribe to their own feed.** ``host()`` and
  ``speak()`` attach a second videoroom handle on the same Janus session,
  as the web client does, but subscribe to nothing on it - the web client
  skips its own feed too. Earlier versions tried and Janus always answered
  428 "No such feed"; a Space hosted without the attempt stays ``Running``
  (measured for 234 s with audio flowing). Do not subscribe to your own
  feed by hand either: the offer Janus answers with stops the outgoing
  audio.
* **Pace your audio track.** aiortc sends RTP as fast as
  ``AudioStreamTrack.recv()`` yields frames — it does not pace in real
  time. A naive track that returns 20ms frames back-to-back plays back
  at ~15x speed. Sleep ``0.02`` seconds per 20ms frame in ``recv()``.
* **Unmute + publishStream.** After the SDP offer, ``speak()`` calls
  ``audiospace/unmuteSpeaker`` (X starts hosts auto-muted) and
  ``audiospace/stream/publish`` (announces the published stream to the
  backend). Both are best-effort.
* **One poller per Janus session.** A second long-poll task on the same
  session steals events (the SDP answer gets lost and ICE stays
  ``new``). The session's main handle long-polls and dispatches events
  by ``sender`` handle id.
* **Wait for DTLS, not only ICE.** ICE can be ``completed`` while the peer
  connection remains ``connecting`` and receives no RTP. Voice methods only
  return after ``connectionState == 'connected'``; failed SDP tasks and DTLS
  timeouts are surfaced as :class:`twikit.spaces.SpaceError`.
