# What you need to do to protect your account
Since this library uses an unofficial API, your account may be banned if you use it incorrectly. Therefore, please be sure to follow the measures below.

## Avoid sending too many requests
Sending too many requests may be perceived as suspicious behavior. Therefore, please avoid sending consecutive requests and allow time for a cooldown. Specifically, you should not send so many requests that you get stuck in a [rate limit](https://github.com/d60/twikit/blob/main/ratelimits.md).

## Reuse login information
As mentioned earlier, sending many requests can be perceived as suspicious behavior, especially logins, which are closely monitored. X no longer accepts logging in with a password through this library, so log in once in a browser, export its cookies and reuse them by using the `set_cookies`, `save_cookies` and `load_cookies` methods. The specific methods are shown below:

The first time, set the cookies exported from the browser.
```python
client.set_cookies({'auth_token': '...', 'ct0': '...'})
```
Then save the cookies.
```python
client.save_cookies('cookies.json')
```
After the second time, load the saved cookies.
```python
client.load_cookies('cookies.json')
```

## Do not send too many messages.
Twitter seems to monitor messages carefully, so it is best to refrain from excessive messaging.

## Don't tweet sensitive content.
You should not tweet sensitive content, especially content related to sexuality, violence, politics, discrimination, or hate speech. This is because such content violates Twitter's terms and conditions and may be banned.

#
**Please use Twikit safely in accordance with the above instructions!**
