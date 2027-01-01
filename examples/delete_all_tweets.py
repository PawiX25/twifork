import asyncio
import time

from twikit import Client, TooManyRequests, TwitterException

client = Client('en-US')


async def main():
    client.load_cookies('cookies.json')
    client_user = await client.user()

    # Get all posts. Keyed by ID, since a post can come back on another page,
    # and without the posts of others that the tab shows as context.
    all_tweets = {}
    tweets = await client_user.get_tweets('Replies')

    while len(tweets) != 0:
        for tweet in tweets:
            if tweet.user.id == client_user.id:
                all_tweets[tweet.id] = tweet
        tweets = await tweets.next()

    # Deleting cannot be undone.
    answer = input(
        f'Delete {len(all_tweets)} tweets of @{client_user.screen_name} '
        'for good? Type "yes" to continue: '
    )
    if answer != 'yes':
        return

    started_time = time.time()
    failed = {}
    for tweet in all_tweets.values():
        try:
            await tweet.delete()
        except TooManyRequests:
            print('Rate limited, stopping here. Run the script again later.')
            break
        except TwitterException as e:
            failed[tweet.id] = e
        else:
            print(f'Deleted {tweet.id}')
        await asyncio.sleep(1)

    for tweet_id, error in failed.items():
        print(f'Not deleted: {tweet_id} ({error})')
    print(f'Time: {time.time() - started_time}')

asyncio.run(main())
