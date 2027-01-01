import asyncio

from twikit import Client
from twikit.streaming import Topic

# User ID of the DM partner. While this runs, every message from them is
# answered from your account with REPLY_MESSAGE.
PARTNER_ID = '...'
REPLY_MESSAGE = 'Hello'

client = Client()


async def get_last_message_id() -> int:
    """ID of the newest message from the partner, 0 without any."""
    messages = await client.get_dm_history(PARTNER_ID)
    return max(
        (int(m.id) for m in messages if m.sender_id == PARTNER_ID), default=0
    )


async def main():
    client.load_cookies('cookies.json')

    topics = {
        Topic.dm_update(f'{await client.user_id()}-{PARTNER_ID}')
    }
    async with await client.get_streaming_session(topics) as session:
        # Messages that are already there are not answered.
        answered_id = await get_last_message_id()

        async for topic, payload in session:
            # An update does not say which message it is about, so it is only
            # a sign to look for a new one. So is `config`, which comes after
            # reconnecting.
            if not payload.dm_update and not payload.config:
                continue
            last_id = await get_last_message_id()
            if last_id > answered_id:
                # Before sending: a reply whose outcome is unknown, after a
                # timeout for instance, must not be sent again.
                answered_id = last_id
                await client.send_dm(PARTNER_ID, REPLY_MESSAGE)

asyncio.run(main())
