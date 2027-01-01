import asyncio
from twikit import Client

TWEET_ID = '...'

client = Client('en-US')


async def main():
    client.load_cookies('cookies.json')
    tweet = await client.get_tweet_by_id(TWEET_ID)

    for i, media in enumerate(tweet.media):
        if media.type == 'photo':
            await media.download(f'media_{i}.jpg')
        if media.type == 'animated_gif':
            await media.streams[-1].download(f'media_{i}.mp4')
        if media.type == 'video':
            await media.streams[-1].download(f'media_{i}.mp4')

asyncio.run(main())
