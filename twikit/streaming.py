from __future__ import annotations

import asyncio
import warnings
from typing import TYPE_CHECKING, AsyncGenerator, NamedTuple

from httpx import TransportError

if TYPE_CHECKING:
    from .client.client import Client


class StreamingSession:
    """
    Represents a streaming session.

    Attributes
    ----------
    id : :class:`str`
        The ID or the session.
    topics : set[:class:`str`]
        The topics to stream.

    Note
    ----
    A session belongs to the account that opened it. Once the client is
    given the cookies of another one, iterating, reconnecting and updating
    the subscriptions raise :class:`.ClientTransactionError`; open a new
    session for the new account. A loop already waiting for an event raises
    when the next line arrives.

    See Also
    --------
    .Client.get_streaming_session
    """
    def __init__(
        self, client: Client, session_id: str,
        stream: AsyncGenerator[Payload], topics: set[str], auto_reconnect: bool
    ) -> None:
        self._client = client
        self.id = session_id
        self._stream = stream
        self.topics = topics
        self.auto_reconnect = auto_reconnect
        self.subscription_ttl_millis: int | None = None
        self._renewer: asyncio.Task | None = None
        self._closed = False
        self._closing = asyncio.Event()
        self._account = client.http.cookies
        # One change of the subscriptions at a time: a renewal still on its
        # way brought back a topic that was unsubscribed meanwhile.
        self._updating = asyncio.Lock()

    async def reconnect(self) -> tuple[str, Payload]:
        """
        Reconnects the session.
        """
        async with self._updating:
            stream, config_event = await self._client._open_stream(
                self.topics, self._account
            )
            self.id = config_event[1].config.session_id
            self.subscription_ttl_millis = config_event[1].config.subscription_ttl_millis
            self._stream = stream
        if self._closed:
            # close() ran while this was connecting and could only reach the
            # stream being replaced.
            await stream.aclose()
        return config_event

    async def _renew_subscriptions(self) -> None:
        # X drops the subscriptions once `subscription_ttl_millis` (120 s)
        # passes without a renewal and closes the connection soon after,
        # losing events until a reconnect. The web client renews them at
        # half the TTL.
        while True:
            await asyncio.sleep((self.subscription_ttl_millis or 120000) / 2000)
            if self._client.http.cookies is not self._account:
                return
            try:
                async with self._updating:
                    await self._client._update_subscriptions(self, set(self.topics))
            except Exception:
                # A dead session shows up on the stream itself.
                pass

    async def update_subscriptions(
        self,
        subscribe: set[str] | None = None,
        unsubscribe: set[str] | None = None
    ) -> Payload:
        """
        Updates subscriptions for the session.

        Parameters
        ----------
        subscribe : set[:class:`str`], default=None
            Topics to subscribe to.
        unsubscribe : set[:class:`str`], default=None
            Topics to unsubscribe from.

        Examples
        --------
        >>> from twikit.streaming import Topic
        ...
        >>> subscribe_topics = {
        ...     Topic.tweet_engagement('1749528513'),
        ...     Topic.tweet_engagement('1765829534')
        ... }
        >>> unsubscribe_topics = {
        ...     Topic.tweet_engagement('17396176529'),
        ...     Topic.dm_update('17544932482-174455537996'),
        ...     Topic.dm_typing('17544932482-174455537996')
        ... }
        >>> await session.update_subscriptions(
        ...     subscribe_topics, unsubscribe_topics
        ... )

        Note
        ----
        dm_update and dm_update cannot be added.

        See Also
        --------
        .Topic
        """
        async with self._updating:
            return await self._client._update_subscriptions(
                self, subscribe, unsubscribe
            )

    async def __aiter__(self) -> AsyncGenerator[tuple[str, Payload]]:
        renewer = self._renewer = asyncio.create_task(self._renew_subscriptions())
        loop = asyncio.get_running_loop()
        connected_at = loop.time()
        delay = 0
        try:
            while True:
                try:
                    async for event in self._stream:
                        if self._closed:
                            break
                        yield event
                except TransportError:
                    # Only a clean end of the stream used to be reconnected;
                    # a dropped connection ended the iteration.
                    if not self.auto_reconnect and not self._closed:
                        raise
                if not self.auto_reconnect or self._closed:
                    await self._stream.aclose()
                    break
                # At once after a connection that held, then 1, 2, 4... up to
                # 60 seconds apart for as long as they keep failing.
                if loop.time() - connected_at > 60:
                    delay = 0
                event = None
                while event is None:
                    try:
                        # Ends early when close() is called.
                        await asyncio.wait_for(self._closing.wait(), delay)
                    except asyncio.TimeoutError:
                        pass
                    if self._closed:
                        return
                    delay = min(delay * 2 or 1, 60)
                    try:
                        event = await self.reconnect()
                    except TransportError as e:
                        # Without a word a wrong proxy looks like a quiet
                        # stream, since the attempts never end.
                        warnings.warn(
                            'The stream is disconnected and could not be '
                            f'reopened ({type(e).__name__}); still trying.'
                        )
                if self._closed:
                    break
                connected_at = loop.time()
                yield event
        finally:
            renewer.cancel()

    async def close(self) -> None:
        """
        Closes the streaming connection.

        Note
        ----
        Called while another task is waiting on the stream, the connection
        is released when the next line arrives, not immediately. Called while
        it waits to reconnect, no new connection is opened.

        Examples
        --------
        >>> async with await client.get_streaming_session(topics) as session:
        ...     async for topic, payload in session:
        ...         ...
        """
        self._closed = True
        self._closing.set()
        if self._renewer is not None:
            self._renewer.cancel()
        try:
            await self._stream.aclose()
        except RuntimeError:
            # Another task is waiting on the stream right now; it closes
            # the connection itself when the next line arrives.
            pass

    async def __aenter__(self) -> StreamingSession:
        return self

    async def __aexit__(self, *args) -> None:
        await self.close()

    def __repr__(self) -> str:
        return f'<StreamingSession id="{self.id}">'


def _event_from_data(name: str, data: dict) -> StreamEventType:
    if name == 'config':
        session_id = data['session_id']
        subscription_ttl_millis = data['subscription_ttl_millis']
        heartbeat_millis = data['heartbeat_millis']
        return ConfigEvent(
            session_id, subscription_ttl_millis,
            heartbeat_millis
        )

    if name == 'subscriptions':
        errors = data['errors']
        return SubscriptionsEvent(errors)

    if name == 'tweet_engagement':
        like_count = data.get('like_count')
        retweet_count = data.get('retweet_count')
        quote_count = data.get('quote_count')
        reply_count = data.get('reply_count')
        view_count = None
        view_count_state = None
        if 'view_count_info' in data:
            # A tweet whose views are not counted yet gets only `state`.
            view_count = data['view_count_info'].get('count')
            view_count_state = data['view_count_info'].get('state')
        return TweetEngagementEvent(
            like_count, retweet_count, view_count,
            view_count_state, quote_count, reply_count
        )

    if name == 'dm_update':
        conversation_id = data['conversation_id']
        user_id = data['user_id']
        return DMUpdateEvent(conversation_id, user_id)

    if name == 'dm_typing':
        conversation_id = data['conversation_id']
        user_id = data['user_id']
        return DMTypingEvent(conversation_id, user_id)


def _payload_from_data(data: dict) -> Payload:
    # An event type this version does not know must not end the stream.
    events = {
        name: _event_from_data(name, data)
        for (name, data) in data.items()
        if name in Payload._fields
    }
    return Payload(**events)


class Payload(NamedTuple):
    """
    Represents a payload containing several types of events.
    """
    config: ConfigEvent | None = None  #: The configuration event.
    subscriptions: SubscriptionsEvent | None = None  #: The subscriptions event.
    tweet_engagement: TweetEngagementEvent | None = None  #: The tweet engagement event.
    dm_update: DMUpdateEvent | None = None  #: The direct message update event.
    dm_typing: DMTypingEvent | None = None  #: The direct message typing event.

    def __repr__(self) -> str:
        items = self._asdict().items()
        fields = [f'{i[0]}={i[1]}' for i in items if i[1] is not None]
        return f'Payload({" ".join(fields)})'


class ConfigEvent(NamedTuple):
    """
    Event representing configuration data.
    """
    session_id: str  #: The session ID associated with the configuration.
    subscription_ttl_millis: int  #: The time to live for the subscription.
    heartbeat_millis: int  #: The heartbeat interval in milliseconds.


class SubscriptionsEvent(NamedTuple):
    """
    Event representing subscription status.
    """
    errors: list  #: A list of errors.


class TweetEngagementEvent(NamedTuple):
    """
    Event representing tweet engagement metrics.
    """
    like_count: str | None  #: The number of likes on the tweet.
    retweet_count: str | None  #: The number of retweets of the tweet.
    view_count: str | None  #: The number of views of the tweet.
    view_count_state: str | None  #: The state of view count.
    quote_count: str | None  #: The number of quotes of the tweet.
    reply_count: str | None  #: The number of replies to the tweet.


class DMUpdateEvent(NamedTuple):
    """
    Event representing a (DM) update.
    """
    conversation_id: str  #: The ID of the conversation associated with the DM.
    user_id: str  #: ID of the user who sent the DM.


class DMTypingEvent(NamedTuple):
    """
    Event representing typing indication in a DM conversation.
    """
    conversation_id: str  #: The conversation where typing indication occurred.
    user_id: str  #: The ID of the typing user.

StreamEventType = (ConfigEvent | SubscriptionsEvent |
                   TweetEngagementEvent | DMUpdateEvent | DMTypingEvent)


class Topic:
    """
    Utility class for generating topic strings for streaming.
    """
    @staticmethod
    def tweet_engagement(tweet_id: str) -> str:
        """
        Generates a topic string for tweet engagement events.

        Parameters
        ----------
        tweet_id : :class:`str`
            The ID of the tweet.

        Returns
        -------
        :class:`str`
            The topic string for tweet engagement events.
        """
        return f'/tweet_engagement/{tweet_id}'

    @staticmethod
    def dm_update(conversation_id: str) -> str:
        """
        Generates a topic string for direct message update events.

        Parameters
        ----------
        conversation_id : :class:`str`
            The ID of the conversation.
            Group ID (00000000) or partner_ID-your_ID (00000000-00000001)

        Returns
        -------
        :class:`str`
            The topic string for direct message update events.
        """
        return f'/dm_update/{conversation_id}'

    @staticmethod
    def dm_typing(conversation_id: str) -> str:
        """
        Generates a topic string for direct message typing events.

        Parameters
        ----------
        conversation_id : :class:`str`
            The ID of the conversation.
            Group ID (00000000) or partner_ID-your_ID (00000000-00000001)

        Returns
        -------
        :class:`str`
            The topic string for direct message typing events.
        """
        return f'/dm_typing/{conversation_id}'
