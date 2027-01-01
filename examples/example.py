import asyncio

from twikit import Client

###########################################

# Cookies exported from a browser where the account is logged in,
# e.g. {"auth_token": "...", "ct0": "..."}
COOKIES_FILE = 'cookies.json'

# The steps marked with ACT follow, send a DM, like, retweet and post from
# your account, where others can see it. They are skipped unless you set this
# to True; replace the placeholders first.
ACT = False

client = Client('en-US')

async def main():
    # Asynchronous client methods are coroutines and
    # must be called using `await`.
    client.load_cookies(COOKIES_FILE)

    ###########################################

    # Search Latest Tweets
    tweets = await client.search_tweet('query', 'Latest')
    for tweet in tweets:
        print(tweet)
    # Search more tweets
    more_tweets = await tweets.next()

    ###########################################

    # Search users
    users = await client.search_user('query')
    for user in users:
        print(user)
    # Search more users
    more_users = await users.next()

    ###########################################

    # Get user by screen name
    USER_SCREEN_NAME = 'example_user'
    user = await client.get_user_by_screen_name(USER_SCREEN_NAME)

    # Access user attributes
    print(
        f'id: {user.id}',
        f'name: {user.name}',
        f'followers: {user.followers_count}',
        f'tweets count: {user.statuses_count}',
        sep='\n'
    )

    if ACT:
        # Follow user
        await user.follow()
        # Unfollow user
        await user.unfollow()

    # Get user tweets
    user_tweets = await user.get_tweets('Tweets')
    for tweet in user_tweets:
        print(tweet)
    # Get more tweets
    more_user_tweets = await user_tweets.next()

    ###########################################

    if ACT:
        # Send dm to a user
        media_id = await client.upload_media('./image.png')
        await user.send_dm('dm text', media_id)

    # Get dm history
    messages = await user.get_dm_history()
    for message in messages:
        print(message)
    # Get more messages
    more_messages = await messages.next()

    ###########################################

    # Get tweet by ID
    TWEET_ID = '0000000000'
    tweet = await client.get_tweet_by_id(TWEET_ID)

    # Access tweet attributes
    print(
        f'id: {tweet.id}',
        f'text {tweet.text}',
        f'favorite count: {tweet.favorite_count}',
        f'media: {tweet.media}',
        sep='\n'
    )

    if ACT:
        # Favorite tweet
        await tweet.favorite()
        # Unfavorite tweet
        await tweet.unfavorite()
        # Retweet tweet
        await tweet.retweet()
        # Delete retweet
        await tweet.delete_retweet()

        # Reply to tweet
        await tweet.reply('tweet content')

    ###########################################

    if ACT:
        # Create tweet with media
        TWEET_TEXT = 'tweet with media'
        MEDIA_IDS = [
            await client.upload_media('./media1.png'),
            await client.upload_media('./media2.png'),
            await client.upload_media('./media3.png')
        ]

        await client.create_tweet(TWEET_TEXT, MEDIA_IDS)

        # Create tweet with a poll
        TWEET_TEXT = 'tweet with a poll'
        POLL_URI = await client.create_poll(
            ['Option 1', 'Option 2', 'Option 3'], duration_minutes=60
        )

        await client.create_tweet(TWEET_TEXT, poll_uri=POLL_URI)

    ###########################################

    # Get news trends
    trends = await client.get_trends('news')
    for trend in trends:
        print(trend)

    ###########################################

asyncio.run(main())
