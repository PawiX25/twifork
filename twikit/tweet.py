from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING

from .errors import TweetNotAvailable
from .geo import Place
from .media import MEDIA_TYPE, _media_from_data
from .user import User
from .utils import find_dict, subobject, timestamp_to_datetime

if TYPE_CHECKING:
    from httpx import Response

    from .client.client import Client
    from .community import Community
    from .utils import Result


class Tweet:
    """
    Attributes
    ----------
    id : :class:`str`
        The unique identifier of the tweet.
    created_at : :class:`str`
        The date and time when the tweet was created.
    created_at_datetime : :class:`datetime`
        The created_at converted to datetime.
    user: :class:`User`
        Author of the tweet.
    text : :class:`str`
        The full text of the tweet.
    lang : :class:`str`
        The language of the tweet.
    in_reply_to : :class:`str`
        The tweet ID this tweet is in reply to, if any
    is_quote_status : :class:`bool`
        Indicates if the tweet is a quote status.
    quote : :class:`Tweet` | None
        The Tweet being quoted (if any)
    retweeted_tweet : :class:`Tweet` | None
        The Tweet being retweeted (if any)
    possibly_sensitive : :class:`bool`
        Indicates if the tweet content may be sensitive.
    possibly_sensitive_editable : :class:`bool`
        Indicates if the tweet's sensitivity can be edited.
    quote_count : :class:`int`
        The count of quotes for the tweet.
    media : list[:class:`.media.Photo` | :class:`.media.AnimatedGif` | :class:`.media.Video`]
        A list of media entities associated with the tweet.
        https://github.com/PawiX25/twifork/blob/main/examples/download_tweet_media.py
    reply_count : :class:`int`
        The count of replies to the tweet.
    favorite_count : :class:`int`
        The count of favorites or likes for the tweet.
    favorited : :class:`bool`
        Indicates if the tweet is favorited.
    view_count: :class:`int` | None
        The count of views.
    view_count_state : :class:`str` | None
        The state of the tweet views.
    retweet_count : :class:`int`
        The count of retweets for the tweet.
    bookmark_count : :class:`int`
        The count of bookmarks for the tweet.
    bookmarked : :class:`bool`
        Indicates if the tweet is bookmarked.
    place : :class:`.Place` | None
        The location associated with the tweet.
    editable_until_msecs : :class:`int`
        The timestamp until which the tweet is editable.
    is_translatable : :class:`bool`
        Indicates if the tweet is translatable.
    is_edit_eligible : :class:`bool`
        Indicates if the tweet is eligible for editing.
    edits_remaining : :class:`int`
        The remaining number of edits allowed for the tweet.
    edit_tweet_ids : :class:`list`[:class:`int`]
        List of tweet IDs representing the edit history of the tweet.
    replies: Result[:class:`Tweet`] | None
        Replies to the tweet.
    reply_to: list[:class:`Tweet`] | None
        A list of Tweet objects representing the tweets to which to reply.
    related_tweets : list[:class:`Tweet`] | None
        Related tweets.
    hashtags: list[:class:`str`]
        Hashtags included in the tweet text.
    has_card : :class:`bool`
        Indicates if the tweet contains a card.
    thumbnail_title : :class:`str` | None
        The title of the webpage displayed inside tweet's card.
    thumbnail_url : :class:`str` | None
        Link to the image displayed in the tweet's card.
    urls : :class:`list`
        Information about URLs contained in the tweet.
    full_text : :class:`str` | None
        The full text of the tweet. For a retweet this is the retweeted
        tweet's text, because a retweet's own copy is truncated at 140
        characters - use :attr:`text` for the raw ``RT @user: ...`` form.
    url : :class:`str`
        Canonical URL of the tweet on x.com.
    article : :class:`Article` | None
        The long-form Article attached to the tweet, if any.
    conversation_ids : list[:class:`str`] | None
        IDs of every tweet in the conversation module this tweet arrived in,
        as X grouped them. None when the tweet did not come from one.
    community : :class:`.Community` | None
        The community the tweet was posted in, on tweets from
        :func:`.Client.get_communities_timeline`. None otherwise.
        :func:`update` refreshes it only when X sends the community along;
        ``tweet.community.update()`` always does.
    source : :class:`str` | None
        The raw source anchor of the client the tweet was posted from.
    source_name : :class:`str` | None
        The client name parsed out of :attr:`source`.
    source_url : :class:`str` | None
        The client URL parsed out of :attr:`source`.
    """

    def __init__(self, client: Client, data: dict, user: User = None) -> None:
        self._client = client
        self._data = data
        self._legacy: dict = self._data['legacy']
        self.user = user

        self.replies: Result[Tweet] | None = None
        self.reply_to: list[Tweet] | None = None
        self.related_tweets: list[Tweet] | None = None
        self.thread: list[Tweet] | None = None
        self.conversation_ids: list[str] | None = None
        self.community: Community | None = None

    @property
    def id(self) -> str:
        return self._data['rest_id']

    @property
    def created_at(self) -> str:
        return self._legacy.get('created_at')

    @property
    def text(self) -> str:
        # A tweet whose legacy block is trimmed by X used to raise KeyError
        # here, taking down whole timelines over one bad entry.
        return self._legacy.get('full_text')

    @property
    def lang(self) -> str:
        return self._legacy.get('lang')

    @property
    def url(self) -> str:
        """
        The canonical URL of the tweet on x.com.

        Examples
        --------
        >>> print(tweet.url)
        https://x.com/elonmusk/status/1519480761749016577
        """
        screen_name = self.user.screen_name if self.user is not None else 'i'
        return f'https://x.com/{screen_name}/status/{self.id}'

    @property
    def article(self) -> Article | None:
        """
        The long-form Article attached to the tweet, or None.

        A tweet that carries an Article has nothing but the t.co link in
        :attr:`text`, so the title and lead have to be read from here.

        Note
        ----
        X does not ship the article body with the tweet - only the title,
        the preview text and the cover image are available.
        """
        result = subobject(
            subobject(self._data, 'article'), 'article_results'
        ).get('result')
        if not isinstance(result, dict):
            return None
        return Article(result)

    @property
    def source(self) -> str | None:
        """The raw source anchor, e.g. ``<a href="...">Twitter for iPhone</a>``."""
        # X keeps `source` on the result itself, not under `legacy` like the
        # v1.1 payload did, which is why looking in `legacy` finds nothing.
        return self._data.get('source') or self._legacy.get('source')

    @property
    def source_name(self) -> str | None:
        """The client name from :attr:`source`, e.g. ``Twitter for iPhone``."""
        source = self.source
        if not source:
            return None
        match = re.search(r'>(.*?)</a>', source)
        return match.group(1) if match else source

    @property
    def source_url(self) -> str | None:
        """The client URL from :attr:`source`."""
        source = self.source
        if not source:
            return None
        match = re.search(r'href=[\'"](.*?)[\'"]', source)
        return match.group(1) if match else None

    @property
    def in_reply_to(self) -> str | None:
        return self._legacy.get('in_reply_to_status_id_str')

    @property
    def is_quote_status(self) -> bool:
        return self._legacy['is_quote_status']

    @property
    def possibly_sensitive(self) -> bool:
        return self._legacy.get('possibly_sensitive')

    @property
    def possibly_sensitive_editable(self) -> bool:
        return self._legacy.get('possibly_sensitive_editable')

    @property
    def quote_count(self) -> int:
        return self._legacy.get('quote_count')

    @property
    def reply_count(self) -> int:
        return self._legacy['reply_count']

    @property
    def favorite_count(self) -> int:
        return self._legacy['favorite_count']

    @property
    def favorited(self) -> bool:
        return self._legacy['favorited']

    @property
    def retweet_count(self) -> int:
        return self._legacy['retweet_count']

    @property
    def _place_data(self):
        return self._legacy.get('place')

    @property
    def bookmark_count(self) -> int:
        return self._legacy.get('bookmark_count')

    @property
    def bookmarked(self) -> bool:
        return self._legacy.get('bookmarked')

    @property
    def edit_tweet_ids(self) -> list[int]:
        return self._data['edit_control'].get('edit_tweet_ids', [])

    @property
    def editable_until_msecs(self) -> int:
        return self._data['edit_control'].get('editable_until_msecs')

    @property
    def is_translatable(self) -> bool:
        return self._data.get('is_translatable')

    @property
    def is_edit_eligible(self) -> bool:
        return self._data['edit_control'].get('is_edit_eligible')

    @property
    def edits_remaining(self) -> int:
        return self._data['edit_control'].get('edits_remaining')

    @property
    def view_count(self) -> int | None:
        """
        Number of views, or None.

        Note
        ----
        Whether X sends the number is a property of the tweet, not of the call
        you made. Measured 2026-07 on one id across three endpoints: the count
        was identical from ``get_user_tweets``, ``get_tweet_by_id`` and
        ``get_tweets_by_ids``, while an older tweet came back without a count
        from all three. Two tweets in a single search response can differ.
        :attr:`view_count_state` says which you got - ``'EnabledWithCount'``
        when the number is there, ``'Enabled'`` when X withheld it - so read
        that rather than guessing from None.
        """
        return self._data.get('views', {}).get('count')

    @property
    def view_count_state(self) -> str | None:
        return self._data.get('views', {}).get('state')

    @property
    def has_community_notes(self) -> bool:
        return self._data.get('has_birdwatch_notes')

    @property
    def quote(self) -> Tweet | None:
        if self._data.get('quoted_status_result'):
            quoted_tweet = self._data['quoted_status_result']
            return tweet_from_data(self._client, quoted_tweet)

    @property
    def quoted_status_id(self) -> str | None:
        """The ID of the quoted tweet, if this tweet is a quote."""
        return self._legacy.get('quoted_status_id_str')

    @property
    def retweeted_tweet(self) -> Tweet | None:
        if self._legacy.get('retweeted_status_result'):
            retweeted_tweet = self._legacy['retweeted_status_result']
            return tweet_from_data(self._client, retweeted_tweet)

    @property
    def _note_tweet_results(self) -> dict | None:
        if 'note_tweet' in self._data and 'note_tweet_results' in self._data['note_tweet']:
            return self._data['note_tweet']['note_tweet_results']

    @property
    def full_text(self) -> str:
        note_tweet_results = self._note_tweet_results
        if note_tweet_results:
            text = subobject(note_tweet_results, 'result').get('text')
            if text is not None:
                return text
        # A retweet carries its own text hard-truncated at 140 characters
        # ending in an ellipsis; the untruncated wording only ever exists on
        # the retweeted tweet, so a property called `full_text` has to reach
        # for it. Use `text` when the literal "RT @user: ..." form is wanted.
        retweeted_tweet = self.retweeted_tweet
        if retweeted_tweet is not None:
            return retweeted_tweet.full_text
        return self.text

    @property
    def hashtags(self) -> list[str]:
        note_tweet_results = self._note_tweet_results
        if note_tweet_results:
            entity_set = subobject(
                note_tweet_results, 'result').get('entity_set') or {}
            hashtags = entity_set.get('hashtags', [])
        else:
            hashtags = (self._legacy.get('entities') or {}).get('hashtags', [])
        return [i['text'] for i in hashtags]

    @property
    def urls(self) -> list[str]:
        note_tweet_results = self._note_tweet_results
        if note_tweet_results:
            entity_set = subobject(
                note_tweet_results, 'result').get('entity_set') or {}
            return entity_set.get('urls', [])
        # Matches `hashtags`, which has always returned a list. Handing back
        # None for "no urls" made every caller guard the same call twice.
        return (self._legacy.get('entities') or {}).get('urls', []) or []

    @property
    def community_note(self) -> dict | None:
        community_note_data = self._data.get('birdwatch_pivot')
        if community_note_data and 'note' in community_note_data:
            return {
                'id': community_note_data['note']['rest_id'],
                'text': community_note_data['subtitle']['text']
            }

    @property
    def _binding_values(self) -> dict | None:
        if (
            'card' in self._data and
            'legacy' in self._data['card'] and
            'binding_values' in self._data['card']['legacy']
        ):
            card_data = self._data['card']['legacy']['binding_values']
            if isinstance(card_data, list):
                return {
                    i.get('key'): i.get('value')
                    for i in card_data
                }
            # X also sends the bindings as a plain mapping.
            if isinstance(card_data, dict):
                return card_data

    @property
    def has_card(self) -> bool:
        return 'card' in self._data

    @property
    def thumbnail_title(self) -> str | None:
        binding_values = self._binding_values
        if (
            binding_values and
            'title' in binding_values and
            'string_value' in binding_values['title']
        ):
            return binding_values['title']['string_value']

    @property
    def thumbnail_url(self) -> str | None:
        binding_values = self._binding_values
        if (
            binding_values and
            'thumbnail_image_original' in binding_values and
            'image_value' in binding_values['thumbnail_image_original'] and
            'url' in binding_values['thumbnail_image_original']['image_value']
        ):
            return binding_values['thumbnail_image_original']['image_value']['url']

    @property
    def created_at_datetime(self) -> datetime:
        return timestamp_to_datetime(self.created_at)

    @property
    def poll(self) -> Poll:
        if (
            'card' in self._data and
            'legacy' in self._data['card'] and
            'name' in self._data['card']['legacy'] and
            self._data['card']['legacy']['name'].startswith('poll')
        ):
            return Poll(self._client, self._data['card'], self)

    @property
    def place(self) -> Place:
        if self._place_data:
            return Place(self._client, self._place_data)

    @property
    def media(self) -> list[MEDIA_TYPE]:
        # `entities.media` carries only the FIRST attachment and no
        # video_info; the complete set lives in `extended_entities`. Reading
        # the wrong one silently returned 1 of 4 photos and left videos
        # without their variants.
        entities = self._legacy.get('extended_entities') or {}
        media_data = entities.get('media')
        if not media_data:
            media_data = (self._legacy.get('entities') or {}).get('media', [])
        m = []
        for entry in media_data:
            media_obj = _media_from_data(self._client, entry)
            if not media_obj:
                continue
            m.append(media_obj)
        return m

    async def delete(self) -> Response:
        """Deletes the tweet.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        Examples
        --------
        >>> await tweet.delete()
        """
        return await self._client.delete_tweet(self.id)

    async def favorite(self) -> Response:
        """
        Favorites the tweet.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        See Also
        --------
        Client.favorite_tweet
        """
        return await self._client.favorite_tweet(self.id)

    async def unfavorite(self) -> Response:
        """
        Favorites the tweet.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        See Also
        --------
        Client.unfavorite_tweet
        """
        return await self._client.unfavorite_tweet(self.id)

    async def retweet(self) -> Response:
        """
        Retweets the tweet.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        See Also
        --------
        Client.retweet
        """
        return await self._client.retweet(self.id)

    def _original_id(self) -> str:
        """
        The id of the retweeted tweet, or of this one if it is not a retweet.

        A retweet has an id of its own that some endpoints do not resolve.
        Measured: undoing a retweet with it answers 200 and removes nothing,
        its retweeters and favoriters come back empty, and a bookmark is
        refused. Likes, replies, quotes and votes do reach the original.
        """
        wrapper = self._legacy.get('retweeted_status_result')
        if wrapper is None:
            return self.id
        source = wrapper.get('result') if isinstance(wrapper, dict) else None
        if isinstance(source, dict) and 'tweet' in source:
            source = source['tweet']
        if (not isinstance(source, dict)
                or source.get('__typename') in ('TweetTombstone', 'TweetUnavailable')
                or not source.get('rest_id')):
            raise TweetNotAvailable('The original tweet is unavailable.')
        return source['rest_id']

    async def delete_retweet(self) -> Response:
        """
        Deletes the retweet. Works on the original tweet and on the retweet
        as it appears in a timeline.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        Raises
        ------
        :exc:`TweetNotAvailable` : If the tweet is a retweet and X did not
            say of which tweet.

        See Also
        --------
        Client.delete_retweet
        """
        return await self._client.delete_retweet(self._original_id())

    async def bookmark(self) -> Response:
        """
        Adds the tweet to bookmarks.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        See Also
        --------
        Client.bookmark_tweet
        """
        return await self._client.bookmark_tweet(self._original_id())

    async def delete_bookmark(self) -> Response:
        """
        Removes the tweet from bookmarks.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        See Also
        --------
        Client.delete_bookmark
        """
        return await self._client.delete_bookmark(self.id)

    async def pin(self) -> Response:
        """
        Pins the tweet to the logged-in account's profile.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        See Also
        --------
        Client.pin_tweet
        """
        return await self._client.pin_tweet(self.id)

    async def unpin(self) -> Response:
        """
        Unpins the tweet from the logged-in account's profile.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.

        See Also
        --------
        Client.unpin_tweet
        """
        return await self._client.unpin_tweet(self.id)

    async def reply(
        self,
        text: str = '',
        media_ids: list[str] | None = None,
        **kwargs
    ) -> Tweet:
        """
        Replies to the tweet.

        Parameters
        ----------
        text : :class:`str`, default=''
            The text content of the reply.
        media_ids : list[:class:`str`], default=None
            A list of media IDs or URIs to attach to the reply.
            Media IDs can be obtained by using the `upload_media` method.

        Returns
        -------
        :class:`Tweet`
            The created tweet.

        Examples
        --------
        >>> tweet_text = 'Example text'
        >>> media_ids = [
        ...     await client.upload_media('image1.png'),
        ...     await client.upload_media('image2.png')
        ... ]
        >>> await tweet.reply(
        ...     tweet_text,
        ...     media_ids=media_ids
        ... )

        See Also
        --------
        `Client.upload_media`
        """
        return await self._client.create_tweet(
            text, media_ids, reply_to=self.id, **kwargs
        )

    async def get_retweeters(
        self, count: int = 40, cursor: str | None = None
    ) -> Result[User]:
        """
        Retrieve users who retweeted the tweet.

        Parameters
        ----------
        count : :class:`int`, default=40
            The maximum number of users to retrieve.
        cursor : :class:`str`, default=None
            A string indicating the position of the cursor for pagination.

        Returns
        -------
        Result[:class:`User`]
            A list of users who retweeted the tweet.

        Examples
        --------
        >>> retweeters = await tweet.get_retweeters()
        >>> print(retweeters)
        [<User id="...">, <User id="...">, ..., <User id="...">]

        >>> more_retweeters = await retweeters.next()  # Retrieve more retweeters.
        >>> print(more_retweeters)
        [<User id="...">, <User id="...">, ..., <User id="...">]
        """
        return await self._client.get_retweeters(self._original_id(), count, cursor)

    async def get_favoriters(
        self, count: int = 40, cursor: str | None = None
    ) -> Result[User]:
        """
        Retrieve users who favorited a specific tweet.

        Parameters
        ----------
        count : :class:`int`, default=40
            The maximum number of users to retrieve.
        cursor : :class:`str`, default=None
            A string indicating the position of the cursor for pagination.

        Returns
        -------
        Result[:class:`User`]
            A list of users who favorited the tweet.

        Examples
        --------
        >>> favoriters = await tweet.get_favoriters()
        >>> print(favoriters)
        [<User id="...">, <User id="...">, ..., <User id="...">]

        >>> more_favoriters = await favoriters.next()  # Retrieve more favoriters.
        >>> print(more_favoriters)
        [<User id="...">, <User id="...">, ..., <User id="...">]
        """
        return await self._client.get_favoriters(self._original_id(), count, cursor)

    async def get_similar_tweets(self) -> list[Tweet]:
        """
        Retrieves tweets similar to the tweet (Twitter premium only).

        Returns
        -------
        list[:class:`Tweet`]
            A list of Tweet objects representing tweets
            similar to the tweet.
        """
        return await self._client.get_similar_tweets(self.id)

    async def update(self) -> None:
        new = await self._client.get_tweet_by_id(self.id)
        if self.community is not None:
            # community.py imports this module.
            from .community import Community
            data = subobject(
                subobject(new._data, 'community_results'), 'result'
            )
            # Measured: X leaves the community out of this answer. The tweet
            # is still in it, so keep what the timeline said then.
            if data.get('id_str'):
                new.community = Community(
                    self._client, {**data, 'rest_id': data['id_str']}
                )
            else:
                new.community = self.community
        self.__dict__.update(new.__dict__)

    def __repr__(self) -> str:
        return f'<Tweet id="{self.id}">'

    def __eq__(self, __value: object) -> bool:
        return isinstance(__value, Tweet) and self.id == __value.id

    def __ne__(self, __value: object) -> bool:
        return not self == __value


def tweet_from_data(client: Client, data: dict) -> Tweet:
    ':meta private:'
    tweet_data_ = find_dict(data, 'result', True)
    if not tweet_data_:
        return None
    tweet_data = tweet_data_[0]

    if tweet_data.get('__typename') == 'TweetTombstone':
        return None
    if 'tweet' in tweet_data:
        tweet_data = tweet_data['tweet']
    core = tweet_data.get('core')
    if not isinstance(core, dict):
        return None
    # A conversation can carry a promoted module whose result is the
    # advertiser's own User object: it has a `core` holding created_at, name
    # and screen_name, but no `user_results` at all. Checking only for `core`
    # and then indexing through it turned that entry into
    # KeyError: 'user_results' and took down the whole call.
    user_results = core.get('user_results')
    if not isinstance(user_results, dict) or 'result' not in user_results:
        return None
    if 'legacy' not in tweet_data:
        return None

    user_data = user_results['result']
    return Tweet(client, tweet_data, User(client, user_data))


class ScheduledTweet:
    def __init__(self, client: Client, data: dict) -> None:
        self._client = client

        self.id = data['rest_id']
        self.execute_at: int = data['scheduling_info']['execute_at']
        self.state: str = data['scheduling_info']['state']
        self.type: str = data['tweet_create_request']['type']
        self.text: str = data['tweet_create_request']['status']
        self.media = [i['media_info'] for i in data.get('media_entities', [])]

    async def delete(self) -> Response:
        """
        Delete the scheduled tweet.

        Returns
        -------
        :class:`httpx.Response`
            Response returned from twitter api.
        """
        return await self._client.delete_scheduled_tweet(self.id)

    def __repr__(self) -> str:
        return f'<ScheduledTweet id="{self.id}">'


class TweetTombstone:
    def __init__(self, client: Client, tweet_id: str, data: dict) -> None:
        self._client = client
        self.id = tweet_id
        self.text: str = data['text']['text']

    def __repr__(self) -> str:
        return f'<TweetTombstone id="{self.id}">'

    def __eq__(self, __value: object) -> bool:
        return isinstance(__value, TweetTombstone) and self.id == __value.id

    def __ne__(self, __value: object) -> bool:
        return not self == __value


class Poll:
    """Represents a poll associated with a tweet.
    Attributes
    ----------
    tweet : :class:`Tweet` | None
        The tweet associated with the poll. None on the poll returned by
        :meth:`vote`.
    tweet_id : :class:`str` | None
        The ID of the tweet associated with the poll.
    id : :class:`str`
        The unique identifier of the poll.
    name : :class:`str`
        The name of the poll.
    choices : list[:class:`dict`]
        A list containing dictionaries representing poll choices.
        Each dictionary contains 'label' and 'count' keys
        for choice label and count.
    duration_minutes : :class:`int`
        The duration of the poll in minutes.
    end_datetime_utc : :class:`str`
        The end date and time of the poll in UTC format.
    last_updated_datetime_utc : :class:`str`
        The last updated date and time of the poll in UTC format.
    selected_choice : :class:`str` | None
        Number of the selected choice.
    """

    def __init__(
        self, client: Client, data: dict, tweet: Tweet | None = None,
        tweet_id: str | None = None
    ) -> None:
        self._client = client
        self.tweet = tweet
        # The poll handed back by vote() has no Tweet object, only the id,
        # and voting again through it used to fail on `self.tweet.id`.
        self.tweet_id: str | None = tweet.id if tweet is not None else tweet_id

        legacy = data['legacy']
        binding_values = legacy['binding_values']

        if isinstance(legacy['binding_values'], list):
            binding_values = {
                i.get('key'): i.get('value')
                for i in legacy['binding_values']
            }

        self.id: str = data['rest_id']
        self.name: str = legacy['name']

        # Image polls are named poll2choice_image etc., so the text_only
        # pattern found nothing and indexing [0] raised IndexError.
        match = re.search(r'poll(\d)choice', self.name or '')
        choices_number = int(match.group(1)) if match else 0
        choices = []

        for i in range(1, choices_number + 1):
            choice_label = binding_values.get(f'choice{i}_label') or {}
            choice_count = binding_values.get(f'choice{i}_count') or {}
            choices.append({
                'number': str(i),
                'label': choice_label.get('string_value'),
                'count': choice_count.get('string_value', '0')
            })

        self.choices = choices

        # A poll that is still open ships neither per-choice counts nor
        # `last_updated_datetime_utc`, so indexing them made every freshly
        # posted poll raise KeyError on read.
        def _binding(key, kind='string_value', default=None):
            value = binding_values.get(key)
            if not isinstance(value, dict):
                return default
            return value.get(kind, default)

        duration = _binding('duration_minutes')
        self.duration_minutes = int(duration) if duration is not None else None
        self.end_datetime_utc: str | None = _binding('end_datetime_utc')
        self.last_updated_datetime_utc: str | None = _binding(
            'last_updated_datetime_utc'
        )
        self.counts_are_final: bool = bool(
            _binding('counts_are_final', 'boolean_value', False)
        )

        self.selected_choice: str | None = _binding('selected_choice')

    def _choice_number(self, label: str) -> str | None:
        for entry in self.choices:
            if entry.get('label') == label:
                return entry['number']
        return None

    async def vote(self, selected_choice: str) -> Poll:
        """
        Vote on the poll with the specified selected choice.
        Parameters
        ----------
        selected_choice : :class:`str`
            The label of the choice, or its number ('1', '2', ...). X only
            accepts the number, so a label is translated for you.
        Returns
        -------
        :class:`Poll`
            The Poll object representing the updated poll after voting.
        """
        # X wants the ordinal ("1", "2", ...), not the label - passing the
        # label through verbatim, as the signature promised, always came back
        # as CardModelProviderException. Accept either and translate.
        return await self._client.vote(
            self._choice_number(selected_choice) or str(selected_choice),
            self.id,
            self.tweet_id,
            self.name
        )

    def __repr__(self) -> str:
        return f'<Poll id="{self.id}">'

    def __eq__(self, __value: object) -> bool:
        return isinstance(__value, Poll) and self.id == __value.id

    def __ne__(self, __value: object) -> bool:
        return not self == __value


class CommunityNote:
    """Represents a community note.

    Attributes
    ----------
    id : :class:`str`
        The ID of the community note.
    text : :class:`str`
        The text content of the community note.
    misleading_tags : list[:class:`str`]
        A list of tags indicating misleading information.
    trustworthy_sources : :class:`bool`
        Indicates if the sources are trustworthy.
    helpful_tags : list[:class:`str`]
        A list of tags indicating helpful information.
    created_at : :class:`int`
        The timestamp when the note was created.
    can_appeal : :class:`bool`
        Indicates if the note can be appealed.
    appeal_status : :class:`str`
        The status of the appeal.
    is_media_note : :class:`bool`
        Indicates if the note is related to media content.
    media_note_matches : :class:`str`
        Matches related to media content.
    birdwatch_profile : :class:`dict`
        Birdwatch profile associated with the note.
    tweet_id : :class:`str`
        The ID of the tweet associated with the note.
    """
    def __init__(self, client: Client, data: dict) -> None:
        self._client = client
        self.id: str = data['rest_id']

        data_v1 = data['data_v1']
        self.text: str = data_v1['summary']['text']
        self.misleading_tags: list[str] = data_v1.get('misleading_tags')
        self.trustworthy_sources: bool = data_v1.get('trustworthy_sources')
        self.helpful_tags: list[str] = data.get('helpful_tags')
        self.created_at: int = data.get('created_at')
        self.can_appeal: bool = data.get('can_appeal')
        self.appeal_status: str = data.get('appeal_status')
        self.is_media_note: bool = data.get('is_media_note')
        self.media_note_matches: str = data.get('media_note_matches')
        self.birdwatch_profile: dict = data.get('birdwatch_profile')
        self.tweet_id: str = data['tweet_results']['result']['rest_id']

    async def update(self) -> None:
        new = await self._client.get_community_note(self.id)
        self.__dict__.update(new.__dict__)

    def __repr__(self) -> str:
        return f'<CommunityNote id="{self.id}">'

    def __eq__(self, __value: object) -> bool:
        return isinstance(__value, CommunityNote) and self.id == __value.id

    def __ne__(self, __value: object) -> bool:
        return not self == __value


class Article:
    """
    Represents a long-form Article attached to a tweet.

    Attributes
    ----------
    id : :class:`str`
        The ID of the article.
    title : :class:`str` | None
        The title of the article.
    preview_text : :class:`str` | None
        The opening text X shows as a lead.
    cover_image_url : :class:`str` | None
        The cover image, if the article has one.
    published_at : :class:`int` | None
        Unix timestamp of first publication.
    modified_at : :class:`int` | None
        Unix timestamp of the last edit.

    See Also
    --------
    .Tweet.article
    """
    def __init__(self, data: dict) -> None:
        self._data = data

        self.id: str = data.get('rest_id')
        self.title: str | None = data.get('title')
        self.preview_text: str | None = data.get('preview_text')
        self.cover_image_url: str | None = subobject(
            subobject(data, 'cover_media'), 'media_info'
        ).get('original_img_url')
        self.published_at: int | None = subobject(
            data, 'metadata'
        ).get('first_published_at_secs')
        self.modified_at: int | None = subobject(
            data, 'lifecycle_state'
        ).get('modified_at_secs')

    def __repr__(self) -> str:
        return f'<Article id="{self.id}" title="{self.title}">'
