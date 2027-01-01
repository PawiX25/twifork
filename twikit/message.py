from __future__ import annotations

from typing import TYPE_CHECKING

from . import errors

if TYPE_CHECKING:
    from httpx import Response

    from .client.client import Client


async def _partner_id(client: Client, *participants: str) -> str:
    """
    The other side of a one-to-one conversation for the current account.
    Your own id for a conversation with yourself.
    """
    user_id = str(await client.user_id())
    participants = [str(p) for p in participants]
    if user_id not in participants:
        # Kept from another account: a reply used to go out all the same, to
        # the sender, in a conversation of its own with this account.
        raise ValueError(
            'The current account does not take part in this conversation.'
        )
    return next((p for p in participants if p != user_id), user_id)


class Conversation:
    """
    Represents a direct message conversation in the inbox.

    Attributes
    ----------
    id : :class:`str`
        The conversation ID. For a one-to-one conversation this is the two
        participant ids sorted and joined with a dash - not
        ``partner-you``, so the partner cannot be read off its position; use
        :attr:`partner_id`. For a group it is a plain ID.
    type : :class:`str`
        ``ONE_TO_ONE`` for a one-to-one conversation and ``GROUP_DM`` for a
        group - X does not use the bare word ``GROUP``. Test with
        :attr:`is_group` rather than comparing this string.
    name : :class:`str` | None
        The group name, or None for a one-to-one conversation.
    participant_ids : list[:class:`str`]
        IDs of everyone in the conversation. A conversation with yourself
        lists you once.
    partner_id : :class:`str` | None
        The other participant of a one-to-one conversation, or your own id
        for a conversation with yourself. None for a group.
    last_read_event_id : :class:`str` | None
        The ID of the last event marked as read.
    trusted : :class:`bool`
        Whether the conversation sits in the trusted inbox rather than in
        message requests.
    muted : :class:`bool`
        Whether the conversation is muted.
    is_group : :class:`bool`
        Whether this is a group conversation.

    See Also
    --------
    .Client.get_dm_inbox
    """
    def __init__(
        self, client: Client, data: dict, my_id: str | None = None
    ) -> None:
        self._client = client
        self._data = data

        self.id: str = data['conversation_id']
        self.type: str = data.get('type')
        self.name: str | None = data.get('name')
        self.participant_ids: list[str] = [
            p.get('user_id') for p in data.get('participants', [])
        ]
        self.last_read_event_id: str | None = data.get('last_read_event_id')
        self.partner_id: str | None = None
        self.trusted: bool = data.get('trusted', False)
        self.muted: bool = data.get('muted', False)
        # X labels group conversations GROUP_DM, not GROUP - matching the
        # bare word silently treats every group as one-to-one.
        self.is_group: bool = str(self.type).startswith('GROUP')
        # The conversation id is the two ids sorted, not "partner-you", so
        # the partner cannot be read off its position - compare against our
        # own id instead.
        if my_id is not None and not self.is_group:
            # A conversation with yourself lists exactly one participant - you -
            # so there is no "other" id to find and the lookup came back None,
            # which then addressed the conversation "None-<your id>".
            self.partner_id = next(
                (p for p in self.participant_ids if p != my_id), my_id
            )

    async def get_history(self, max_id: str | None = None):
        """
        Retrieves the message history of this conversation.

        See Also
        --------
        .Client.get_dm_history
        .Client.get_group_dm_history
        """
        # get_dm_history takes the *partner's* user id and assembles the
        # conversation id itself, so handing it the id we already have would
        # build a nonexistent one. Route by conversation type instead.
        if self.is_group:
            return await self._client.get_group_dm_history(self.id, max_id)
        partner_id = await _partner_id(self._client, *self.participant_ids)
        return await self._client.get_dm_history(partner_id, max_id)

    def __repr__(self) -> str:
        return f'<Conversation id="{self.id}">'

    def __eq__(self, other) -> bool:
        return isinstance(other, Conversation) and self.id == other.id

    def __ne__(self, other) -> bool:
        return not self == other


class Message:
    """
    Represents a direct message.

    Attributes
    ----------
    id : :class:`str`
        The ID of the message.
    time : :class:`str`
        The timestamp of the message.
    text : :class:`str`
        The text content of the message.
    attachment : :class:`dict` | None
        Attachment information, or None without an attachment.
    attachment_url : :class:`str` | None
        Direct media URL of the attachment. It is not publicly fetchable -
        use :func:`download_attachment`.
    reply_data : :class:`dict` | None
        The message this one replies to, or None for a new message.
    replied_to_id : :class:`str` | None
        The ID of the message this one replies to.
    replied_to_text : :class:`str` | None
        The text of the message this one replies to.
    reactions : list[:class:`dict`]
        The reactions on the message as X sends them, empty when there are
        none. Each one carries ``emoji_reaction`` (the emoji),
        ``reaction_key``, ``sender_id``, ``time`` and its own ``id``. Filled
        in for messages read from a conversation history.
    """
    def __init__(
        self,
        client: Client,
        data: dict,
        sender_id: str,
        recipient_id: str
    ) -> None:
        self._client = client
        self.sender_id = sender_id
        self.recipient_id = recipient_id

        self.id: str = data['id']
        self.time: str = data['time']
        self.text: str = data['text']
        self.attachment: dict | None = data.get('attachment')
        # X carries the message being replied to inline as `reply_data`;
        # nothing read it, so replies were indistinguishable from new messages.
        self.reply_data: dict | None = data.get('reply_data')
        self.reactions: list[dict] = data.get('message_reactions') or []

    async def download_attachment(self) -> bytes:
        """
        Downloads the media attached to this message.

        The URL X puts in :attr:`attachment` points at ``ton.twitter.com``,
        which is not a public CDN - fetching it without the session cookies
        answers 302 and no bytes. This goes through the logged in client
        instead.

        Returns
        -------
        :class:`bytes`
            The raw media.

        Raises
        ------
        ValueError
            If the message has no attachment.
        TwitterException
            If the final download response is unsuccessful.

        Examples
        --------
        >>> data = await message.download_attachment()
        >>> with open('image.png', 'wb') as f:
        ...     f.write(data)
        """
        url = self.attachment_url
        if url is None:
            raise ValueError('This message has no attachment.')
        # Two things are needed and neither is obvious: the bearer headers
        # (without them the redirect target answers 404) and following the
        # redirect at all (httpx does not by default, so the call would
        # succeed and hand back zero bytes).
        headers = self._client._base_headers
        headers.pop('content-type', None)
        response = await self._client._send(
            'GET', url, headers=headers, follow_redirects=True
        )
        status = response.status_code
        if not response.is_success:
            # The error page used to be handed over as the media.
            error = {
                400: errors.BadRequest, 401: errors.Unauthorized,
                403: errors.Forbidden, 404: errors.NotFound,
                408: errors.RequestTimeout, 429: errors.TooManyRequests,
            }.get(status, errors.ServerError if response.is_server_error else errors.TwitterException)
            raise error(f'Attachment unavailable ({status})', headers=response.headers)
        return response.content

    @property
    def attachment_url(self) -> str | None:
        """The direct media URL of the attachment, or None."""
        attachment = self.attachment
        if not isinstance(attachment, dict):
            return None
        for value in attachment.values():
            if isinstance(value, dict):
                url = value.get('media_url_https') or value.get('media_url')
                if url:
                    return url
        return None

    @property
    def replied_to_id(self) -> str | None:
        return (self.reply_data or {}).get('id')

    @property
    def replied_to_text(self) -> str | None:
        return (self.reply_data or {}).get('text')

    async def reply(self, text: str, media_id: str | None = None) -> Message:
        """Replies to the message.

        Parameters
        ----------
        text : :class:`str`
            The text content of the direct message.
        media_id : :class:`str`, default=None
            The media ID associated with any media content
            to be included in the message.
            Media ID can be received by using the :func:`.upload_media` method.

        Returns
        -------
        :class:`Message`
            `Message` object containing information about the message sent.

        Raises
        ------
        ValueError
            If the client was switched to an account that neither sent nor
            received this message. The same goes for the reactions.

        See Also
        --------
        Client.send_dm
        """
        send_to = await _partner_id(
            self._client, self.sender_id, self.recipient_id
        )
        return await self._client.send_dm(send_to, text, media_id, self.id)

    async def add_reaction(self, emoji: str) -> Response:
        """
        Adds a reaction to the message.

        Parameters
        ----------
        emoji : :class:`str`
            The emoji to be added as a reaction.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.
        """
        partner_id = await _partner_id(
            self._client, self.sender_id, self.recipient_id
        )
        conversation_id = f'{partner_id}-{await self._client.user_id()}'
        return await self._client.add_reaction_to_message(
            self.id, conversation_id, emoji
        )

    async def remove_reaction(self, emoji: str) -> Response:
        """
        Removes a reaction from the message.

        Parameters
        ----------
        emoji : :class:`str`
            The emoji to be removed.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.
        """
        partner_id = await _partner_id(
            self._client, self.sender_id, self.recipient_id
        )
        conversation_id = f'{partner_id}-{await self._client.user_id()}'
        return await self._client.remove_reaction_from_message(
            self.id, conversation_id, emoji
        )

    async def delete(self) -> Response:
        """
        Deletes the message.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        See Also
        --------
        Client.delete_dm
        """
        return await self._client.delete_dm(self.id)

    def __eq__(self, __value: object) -> bool:
        return isinstance(__value, Message) and self.id == __value.id

    def __ne__(self, __value: object) -> bool:
        return not self == __value

    def __repr__(self) -> str:
        return f'<Message id="{self.id}">'
