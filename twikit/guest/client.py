from __future__ import annotations

import asyncio
import copy
import json
import warnings
from functools import partial
from http.cookiejar import CookieJar
from typing import Any, Literal
from urllib.parse import urlparse

from httpx import (
    AsyncClient, AsyncHTTPTransport, Cookies, Request, Response, Timeout
)
from httpx._utils import URLPattern

from ..client.gql import GQLClient
from ..client.v11 import V11Client
from ..constants import COOKIE_DOMAINS, DOMAIN, TOKEN
from ..errors import (
    BadRequest,
    Forbidden,
    NotFound,
    RequestTimeout,
    ServerError,
    TooManyRequests,
    TweetNotAvailable,
    TwitterException,
    Unauthorized,
    UserNotFound,
    UserUnavailable
)
from ..geo import Place
from ..utils import (
    Result,
    curl_proxy,
    fatal_errors,
    find_dict,
    find_entry_by_type,
    first_dict,
    httpx_transport_to_url,
    limited,
    subobject
)
from ..x_client_transaction import ClientTransaction
from .tweet import Tweet
from .user import User


def tweet_from_data(client: GuestClient, data: dict) -> Tweet:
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
    # Same shape as the logged-in parser guards against: a promoted module
    # carries the advertiser's User object, whose `core` has no user_results.
    user_results = core.get('user_results')
    if not isinstance(user_results, dict) or 'result' not in user_results:
        return None
    if 'legacy' not in tweet_data:
        return None

    user_data = user_results['result']
    return Tweet(client, tweet_data, User(client, user_data))


def _timeline_instructions(response: dict) -> list:
    """
    The instructions of a user timeline, empty when X sent none.

    An id X cannot parse answers with errors and no `data`, a protected
    account with a bare UserUnavailable. Both read as an account without
    tweets, so they are raised.
    """
    instructions = first_dict(response, 'instructions')
    if isinstance(instructions, list):
        return instructions
    if not isinstance(response, dict):
        return []
    user = subobject(subobject(subobject(response, 'data'), 'user'), 'result')
    if user.get('__typename') == 'UserUnavailable':
        raise UserUnavailable(
            user.get('message') or
            'The account is protected, suspended or deactivated.'
        )
    errors = fatal_errors({'errors': response.get('errors')})
    if errors:
        raise TwitterException(
            errors[0].get('message') or 'Failed to retrieve the tweets.'
        )
    return []


class _TransactionSession:
    """
    Session for the transaction handshake, routed through _send.

    It works on a copy of the cookies, so nothing the page sets reaches the
    client and nothing has to be put back afterwards.
    """
    def __init__(self, client: GuestClient) -> None:
        self._client = client
        self._cookies = Cookies(client.http.cookies)

    async def request(self, method: str = 'GET', url: str = '', **kwargs):
        return await self._client._send(
            method, url, jar=self._cookies, **kwargs
        )


def _curl_timeout(timeout):
    """
    An httpx timeout in the terms of curl_cffi, which silently ignores an
    :class:`httpx.Timeout` and takes (connect, read) or a limit for the
    whole request.
    """
    if timeout is None or isinstance(timeout, (int, float)):
        return timeout
    timeout = Timeout(timeout)
    if timeout.connect is None:
        return timeout.read
    # curl_cffi takes a connect limit only next to one for the request; a day
    # stands for none.
    return timeout.connect, 86400 if timeout.read is None else timeout.read


def _take_curl_cookies(
    jar: Cookies, sent: CookieJar, received: CookieJar, url: str
) -> None:
    """
    Bring ``jar`` in line with the cookies curl holds after a request it
    started with ``sent``: what X set is stored, what X deleted is dropped.
    """
    host = urlparse(url).hostname

    def key(cookie):
        return (
            cookie.domain.lstrip('.') or host, cookie.domain_specified,
            cookie.path, cookie.name
        )

    left = {key(cookie): cookie for cookie in sent}
    changed = []
    for cookie in received:
        old = left.get(key(cookie))
        # curl_cffi strips the quotes around a value.
        if (
            old is not None
            and (old.value or '').strip('"') == cookie.value
            and old.expires == cookie.expires
        ):
            del left[key(cookie)]
        else:
            changed.append(cookie)
    for cookie in left.values():
        try:
            jar.jar.clear(cookie.domain, cookie.path, cookie.name)
        except KeyError:
            # Another response dropped it in the meantime.
            pass
    for cookie in changed:
        jar.jar.set_cookie(cookie)


def _is_bad_guest_token(response: Response) -> bool:
    """Whether X refused the request because the guest token is dead."""
    if response.status_code != 403:
        return False
    try:
        errors = response.json().get('errors')
    except (json.decoder.JSONDecodeError, AttributeError):
        return False
    return isinstance(errors, list) and any(
        isinstance(error, dict) and error.get('code') == 239
        for error in errors
    )


class GuestClient:
    """
    A client for interacting with the Twitter API as a guest.
    This class is used for interacting with the Twitter API
    without requiring authentication.

    The guest token expires when it goes unused for a couple of hours; the
    client fetches a new one and repeats the request when X reports that.

    Parameters
    ----------
    language : :class:`str` | None, default='en-US'
        The language code to use in API requests. None sends no language.
    proxy : :class:`str` | None, default=None
        The proxy server URL to use for request
        (e.g., 'http://0.0.0.0:0000').
    impersonate : :class:`str` | None, default=None
        Browser whose TLS fingerprint to present (e.g., 'chrome124'), as in
        :class:`.Client`. Needs the optional ``curl_cffi`` backend
        (``pip install twifork[impersonate]``). Off by default; turn it on
        when X answers 403 to requests that are otherwise valid, which
        :func:`get_user_by_id` does to httpx built against an older OpenSSL.

    Examples
    --------
    >>> client = GuestClient()
    >>> await client.activate()  # Activate the client by generating a guest token.
    """

    def __init__(
        self,
        language: str | None = 'en-US',
        proxy: str | None = None,
        impersonate: str | None = None,
        **kwargs
    ) -> None:
        if 'proxies' in kwargs:
            message = (
                "The 'proxies' argument is now deprecated. Use 'proxy' "
                "instead. https://github.com/encode/httpx/pull/2879"
            )
            warnings.warn(message)

        # AsyncClient builds the proxy transport itself, with the rest of
        # kwargs (verify, http2, ...); going through the `proxy` setter here
        # swapped in a bare transport and dropped them.
        self.http = AsyncClient(proxy=proxy, **kwargs)
        self.language = language
        self._impersonate = impersonate
        self._curl_session = None
        if impersonate is not None:
            from curl_cffi.requests import AsyncSession
            self._curl_session = AsyncSession(
                proxy=curl_proxy(proxy), impersonate=impersonate
            )
            if 'timeout' in kwargs:
                self._curl_session.timeout = _curl_timeout(kwargs['timeout'])

        self._token = TOKEN
        self._user_agent = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                            'AppleWebKit/537.36 (KHTML, like Gecko) '
                            'Chrome/122.0.0.0 Safari/537.36')
        self._guest_token: str | None = None  # set when activate method is called
        self._refresh_lock = asyncio.Lock()
        self.gql = GQLClient(self)
        self.v11 = V11Client(self)
        # Guests only ever see the logged-out app, which carries its keys
        # differently; without this every call died with InvalidSession.
        self.client_transaction = ClientTransaction(logged_out=True)

        # Cookies given as a dict carry no domain, and httpx sends those to
        # every host. A jar that names its domains is left as it is.
        for cookie in list(self.http.cookies.jar):
            if cookie.domain in ('', DOMAIN):
                self.http.cookies.jar.clear(
                    cookie.domain, cookie.path, cookie.name
                )
                for domain in COOKIE_DOMAINS:
                    self.http.cookies.set(
                        cookie.name, cookie.value, domain=domain
                    )

    async def _send(
        self, method: str, url: str, jar: Cookies | None = None, **kwargs
    ) -> Response:
        """
        Raw request, matching :meth:`Client._send`.

        Media and Stream reach for this to fetch binaries; without it every
        guest-side download died with AttributeError instead of returning
        bytes. Goes through curl_cffi when ``impersonate=`` is set and
        through plain httpx otherwise.

        :meta private:
        """
        if jar is None:
            jar = self.http.cookies
        if self._curl_session is None:
            # httpx stores response cookies in the client that sent the
            # request, so send from a view of it that keeps this jar.
            http = copy.copy(self.http)
            http._cookies = jar
            return await http.request(method, url, **kwargs)
        forwarded = {
            key: kwargs[key] for key in (
                'headers', 'params', 'data', 'json', 'timeout'
            ) if key in kwargs
        }
        if 'timeout' in forwarded:
            forwarded['timeout'] = _curl_timeout(forwarded['timeout'])
        # httpx does not follow redirects unless asked, curl_cffi does.
        forwarded['allow_redirects'] = kwargs.get('follow_redirects', False)
        # The httpx jar stays the only one: curl gets a copy of it, domains and
        # paths included, so that it picks what belongs to each URL - after a
        # redirect too - and what it ends up with is taken back.
        sent = Cookies(jar).jar
        sent.clear_expired_cookies()
        r = await self._curl_session.request(
            method, url, cookies=sent, **forwarded
        )
        _take_curl_cookies(jar, sent, r.cookies.jar, url)
        self._curl_session.cookies.clear()
        # curl_cffi already decompressed the body.
        resp_headers = {
            k: v for k, v in r.headers.items()
            if k.lower() not in ('content-encoding', 'content-length')
        }
        return Response(
            status_code=r.status_code,
            headers=resp_headers,
            content=r.content,
            # The URL after redirects, as in an httpx response.
            request=Request(method, r.url or url),
        )

    async def _ensure_transaction(self) -> None:
        if self.client_transaction.is_inited():
            return
        ct_headers = {
            'Cache-Control': 'no-cache',
            'Referer': f'https://{DOMAIN}',
            'User-Agent': self._user_agent
        }
        if self.language is not None:
            ct_headers['Accept-Language'] = (
                f'{self.language},{self.language.split("-")[0]};q=0.9'
            )
        # Through _send, so impersonate= covers the handshake as well.
        await self.client_transaction.init(
            _TransactionSession(self), ct_headers
        )

    async def request(
        self,
        method: str,
        url: str,
        raise_exception: bool = True,
        **kwargs
    ) -> tuple[dict | Any, Response]:
        ':meta private:'
        # A copy: callers may share one dict between requests, and a refresh in
        # one of them made the others mistake the new token for the dead one.
        headers = dict(kwargs.pop('headers', {}))

        await self._ensure_transaction()
        tid = self.client_transaction.generate_transaction_id(method=method, path=urlparse(url).path)
        headers['X-Client-Transaction-Id'] = tid

        response = await self._send(method, url, headers=headers, **kwargs)

        # A guest token dies after roughly two and a half hours without use
        # and X then answers 403, code 239. Fetch a new one and repeat the
        # request once instead of leaving every long-running caller to do it.
        sent_token = next(
            (v for k, v in headers.items() if k.lower() == 'x-guest-token'),
            None
        )
        if sent_token is not None and _is_bad_guest_token(response):
            async with self._refresh_lock:
                # A concurrent request may have replaced the token already.
                if self._guest_token == sent_token:
                    await self.activate()
            for key in list(headers):
                if key.lower() == 'x-guest-token':
                    headers[key] = self._guest_token
            # The keys may have been reset while the token was fetched.
            await self._ensure_transaction()
            headers['X-Client-Transaction-Id'] = (
                self.client_transaction.generate_transaction_id(
                    method=method, path=urlparse(url).path
                )
            )
            response = await self._send(
                method, url, headers=headers, **kwargs
            )

        try:
            response_data = response.json()
        except json.decoder.JSONDecodeError:
            response_data = response.text

        status_code = response.status_code

        if status_code >= 400 and raise_exception:
            message = f'status: {status_code}, message: "{response.text}"'
            if status_code == 400:
                raise BadRequest(message, headers=response.headers)
            elif status_code == 401:
                raise Unauthorized(message, headers=response.headers)
            elif status_code == 403:
                raise Forbidden(message, headers=response.headers)
            elif status_code == 404:
                raise NotFound(message, headers=response.headers)
            elif status_code == 408:
                raise RequestTimeout(message, headers=response.headers)
            elif status_code == 429:
                raise TooManyRequests(message, headers=response.headers)
            elif 500 <= status_code < 600:
                raise ServerError(message, headers=response.headers)
            else:
                raise TwitterException(message, headers=response.headers)

        return response_data, response

    async def get(self, url, **kwargs) -> tuple[dict | Any, Response]:
        ':meta private:'
        return await self.request('GET', url, **kwargs)

    async def post(self, url, **kwargs) -> tuple[dict | Any, Response]:
        ':meta private:'
        return await self.request('POST', url, **kwargs)

    @property
    def proxy(self) -> str:
        ':meta private:'
        transport: AsyncHTTPTransport = self.http._mounts.get(
            URLPattern('all://')
        )
        if transport is None:
            return None
        if not hasattr(transport._pool, '_proxy_url'):
            return None
        return httpx_transport_to_url(transport)

    @proxy.setter
    def proxy(self, url: str) -> None:
        self.http._mounts = {
            URLPattern('all://'): AsyncHTTPTransport(proxy=url)
        }
        if self._curl_session is not None:
            # With impersonate= the requests go out here, and kept using the
            # proxy the client was created with.
            self._curl_session.proxies = {'all': curl_proxy(url)} if url else {}

    @property
    def _base_headers(self) -> dict[str, str]:
        """
        Base headers for Twitter API requests.
        """
        headers = {
            'authorization': f'Bearer {self._token}',
            'content-type': 'application/json',
            'X-Twitter-Active-User': 'yes',
            'Referer': f'https://{DOMAIN}',
            'User-Agent': self._user_agent,
        }

        if self.language is not None:
            headers['Accept-Language'] = self.language
            headers['X-Twitter-Client-Language'] = self.language

        if self._guest_token is not None:
            headers['X-Guest-Token'] = self._guest_token

        return headers

    async def activate(self) -> str:
        """
        Activate the client by generating a guest token.
        """
        response, _ = await self.v11.guest_activate()
        self._guest_token = response['guest_token']
        return self._guest_token

    async def get_user_by_screen_name(self, screen_name: str) -> User:
        """
        Retrieves a user object based on the provided screen name.

        Parameters
        ----------
        screen_name : :class:`str`
            The screen name of the user to retrieve.

        Returns
        -------
        :class:`.user.User`
            An instance of the `User` class containing user details.

        Examples
        --------
        >>> user = await client.get_user_by_screen_name('example_user')
        >>> print(user)
        <User id="...">
        """
        response, _ = await self.gql.user_by_screen_name(screen_name)
        return self._user_from_response(response)

    async def get_user_by_id(self, user_id: str) -> User:
        """
        Retrieves a user object based on the provided user ID.

        Parameters
        ----------
        user_id : :class:`str`
            The ID of the user to retrieve.

        Returns
        -------
        :class:`.user.User`
            An instance of the `User` class

        Examples
        --------
        >>> user = await client.get_user_by_id('123456789')
        >>> print(user)
        <User id="123456789">
        """
        response, _ = await self.gql.user_by_rest_id(user_id)
        return self._user_from_response(response)

    def _user_from_response(self, response: dict) -> User:
        # Same guards as the logged-in client: an unknown user comes back
        # without `user` (or without `data` for an id X cannot parse).
        user_data = subobject(subobject(response.get('data') or {}, 'user'), 'result')
        if not user_data:
            raise UserNotFound('The user does not exist.')
        if user_data.get('__typename') == 'UserUnavailable':
            raise UserUnavailable(user_data.get('message'))
        return User(self, user_data)

    async def get_user_tweets(
        self,
        user_id: str,
        tweet_type: Literal['Tweets'] = 'Tweets',
        count: int = 40,
    ) -> list[Tweet]:
        """
        Fetches tweets from a specific user's timeline.

        Parameters
        ----------
        user_id : :class:`str`
            The ID of the Twitter user whose tweets to retrieve.
            To get the user id from the screen name, you can use
            `get_user_by_screen_name` method.
        tweet_type : {'Tweets'}, default='Tweets'
            The type of tweets to retrieve.
        count : :class:`int`, default=40
            The number of tweets to retrieve.

        Returns
        -------
        list[:class:`.tweet.Tweet`]
            A Result object containing a list of `Tweet` objects.

        Examples
        --------
        >>> user_id = '...'

        If you only have the screen name, you can get the user id as follows:

        >>> screen_name = 'example_user'
        >>> user = await client.get_user_by_screen_name(screen_name)
        >>> user_id = user.id

        >>> tweets = await client.get_user_tweets(user_id)
        >>> for tweet in tweets:
        ...    print(tweet)
        <Tweet id="...">
        <Tweet id="...">
        ...
        ...

        See Also
        --------
        .get_user_by_screen_name
        """
        tweet_type = tweet_type.capitalize()
        if tweet_type != 'Tweets':
            raise ValueError(
                f"Invalid tweet_type {tweet_type!r}; only 'Tweets' is "
                'available to a guest.'
            )
        response, _ = await self.gql.user_tweets(user_id, count, None)
        instructions = _timeline_instructions(response)
        results = []

        # The pinned tweet arrives in an instruction of its own. It goes to
        # the top, the way the profile and Client show it.
        pinned = {}
        for instruction in instructions:
            if instruction.get('type') == 'TimelinePinEntry':
                tweet = tweet_from_data(self, instruction.get('entry'))
                if tweet is not None:
                    pinned[tweet.id] = tweet
                    results.append(tweet)

        # An account with no tweets has no TimelineAddEntries instruction.
        instruction = find_entry_by_type(instructions, 'TimelineAddEntries')
        items = instruction['entries'] if instruction is not None else []

        for item in items:
            entry_id = item['entryId']
            if not entry_id.startswith(('tweet', 'profile-conversation', 'profile-grid')):
                continue
            if entry_id.startswith('profile-conversation'):
                tweets = [
                    tweet_from_data(self, i) for i in item['content']['items']
                ]
            else:
                tweets = [tweet_from_data(self, item)]
            tweets = [tweet for tweet in tweets if tweet is not None]
            if not tweets:
                continue
            tweet = pinned.get(tweets[0].id, tweets[0])
            if len(tweets) > 1 and all(
                t.user.id == tweet.user.id for t in tweets
            ):
                # X groups a self-thread into one entry; only its first tweet
                # is a result, the rest is reachable from there.
                tweet.thread = [tweet, *tweets[1:]]
            if tweet.id not in pinned:
                results.append(tweet)

        return results

    async def get_tweet_by_id(self, tweet_id: str) -> Tweet:
        """
        Fetches a tweet by tweet ID.

        Parameters
        ----------
        tweet_id : :class:`str`
            The ID of the tweet.

        Returns
        -------
        :class:`.tweet.Tweet`
            Tweet object

        Examples
        --------
        >>> await client.get_tweet_by_id('123456789')
        <Tweet id="123456789">
        """
        response, _ = await self.gql.tweet_result_by_rest_id(tweet_id)
        tweet = tweet_from_data(self, response)
        if tweet is None:
            raise TweetNotAvailable('The tweet is not available.')
        return tweet

    async def get_place(self, id: str) -> Place:
        """
        Fetches a place by ID, e.g. to complete the one a tweet carries.

        Parameters
        ----------
        id : :class:`str`
            The ID of the place.

        Returns
        -------
        :class:`.Place`
        """
        response, _ = await self.v11.get_place(id)
        return Place(self, response)

    async def get_user_highlights_tweets(
        self,
        user_id: str,
        count: int = 20,
        cursor: str | None = None
    ) -> Result[Tweet]:
        """
        Retrieves highlighted tweets from a user's timeline.

        Parameters
        ----------
        user_id : :class:`str`
            The user ID
        count : :class:`int`, default=20
            The number of tweets to retrieve.

        Returns
        -------
        Result[:class:`.tweet.Tweet`]
            An instance of the `Result` class containing the highlighted tweets.

        Examples
        --------
        >>> result = await client.get_user_highlights_tweets('123456789')
        >>> for tweet in result:
        ...     print(tweet)
        <Tweet id="...">
        <Tweet id="...">
        ...
        ...

        >>> more_results = await result.next()  # Retrieve more highlighted tweets
        >>> for tweet in more_results:
        ...     print(tweet)
        <Tweet id="...">
        <Tweet id="...">
        ...
        ...
        """
        response, _ = await self.gql.user_highlights_tweets(user_id, count, cursor)

        instructions = _timeline_instructions(response)
        instruction = find_entry_by_type(instructions, 'TimelineAddEntries')
        if instruction is None:
            return Result.empty()
        entries = instruction['entries']
        previous_cursor = None
        next_cursor = None
        results = []

        for entry in entries:
            entryId = entry['entryId']
            if entryId.startswith('tweet'):
                tweet = tweet_from_data(self, entry)
                if tweet is not None:
                    results.append(tweet)
            elif entryId.startswith('cursor-top'):
                previous_cursor = entry['content']['value']
            elif entryId.startswith('cursor-bottom'):
                next_cursor = entry['content']['value']

        # X treats `count` as a hint; hand the surplus back through next(),
        # as Client does.
        results, overflow = limited(results, count)

        return Result(
            results,
            partial(self.get_user_highlights_tweets, user_id, count, next_cursor) if next_cursor else None,
            next_cursor,
            partial(self.get_user_highlights_tweets, user_id, count, previous_cursor) if previous_cursor else None,
            previous_cursor,
            overflow=overflow,
            page_size=count
        )
