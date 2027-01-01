import asyncio
from typing import NoReturn

from httpx import TransportError
from twikit import Client, ServerError, TooManyRequests, Tweet

client = Client()

USER_ID = '44196397'
CHECK_INTERVAL = 60 * 5


def callback(tweet: Tweet) -> None:
    print(f'New tweet posted : {tweet.text}')


async def get_tweets_since(last_id: int) -> list[Tweet]:
    """The tweets newer than `last_id`, oldest first."""
    new_tweets = {}
    tweets = await client.get_user_tweets(USER_ID, 'Replies')
    while True:
        # IDs grow with time, and unlike dates no two are the same. The tab
        # also shows tweets of others, as context.
        page = [
            tweet for tweet in tweets
            if int(tweet.id) > last_id and tweet.user.id == USER_ID
        ]
        if not page:
            return sorted(new_tweets.values(), key=lambda t: int(t.id))
        new_tweets.update((tweet.id, tweet) for tweet in page)
        # More may have been posted than fits on one page.
        tweets = await tweets.next()


async def main() -> NoReturn:
    client.load_cookies('cookies.json')

    # An account without tweets returns an empty page.
    tweets = await client.get_user_tweets(USER_ID, 'Replies')
    last_id = max((int(tweet.id) for tweet in tweets), default=0)

    while True:
        await asyncio.sleep(CHECK_INTERVAL)
        try:
            new_tweets = await get_tweets_since(last_id)
        except (TooManyRequests, ServerError, TransportError) as e:
            # Nothing is lost: the next check starts from the same tweet.
            print(f'Check failed, trying again later: {e!r}')
            continue
        for tweet in new_tweets:
            callback(tweet)
            last_id = int(tweet.id)

asyncio.run(main())
