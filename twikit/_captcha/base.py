from __future__ import annotations

import re
from typing import TYPE_CHECKING, NamedTuple

from bs4 import BeautifulSoup
from httpx import Response
from ..constants import DOMAIN
from ..ui_metrics import solve_ui_metrics

if TYPE_CHECKING:
    from ..client.client import Client


def unlock_obstacle(response: Response) -> tuple[str, str] | None:
    """
    Names what a fetched ``/account/access`` page asks for when it is not
    something :func:`.Client.unlock` can complete, as ``(reason, detail)``.
    None for an Arkose challenge and for pages with only a button to press.

    Every marker here was read off a page X served in November 2026.
    """
    html = response.text
    if response.status_code == 403 and (
        response.headers.get('cf-mitigated') == 'challenge'
        or 'Just a moment...' in html
    ):
        return 'cloudflare', (
            'X answered /account/access with a Cloudflare challenge '
            '(HTTP 403), which only a real browser passes.'
        )
    soup = BeautifulSoup(html, 'lxml')
    if soup.find(id='arkose_iframe') is not None:
        return None
    if soup.find(id='qrcodetext') is not None:
        return 'app_check', (
            'X asks to confirm you are a human by scanning a QR code with '
            'the X phone app.'
        )
    # The first page says "Verify your email address"; the next ones say
    # "Please verify your email address", offer "Send email" or ask for the
    # code in a field named token (all seen live in December 2026).
    if (
        'verify your email address' in html.lower()
        or soup.find('input', {'type': 'submit', 'value': 'Send email'})
        or soup.find('input', {'name': 'token'})
    ):
        return 'email_verification', (
            'X asks to verify the email address of the account.'
        )
    return None


class UnlockHTML(NamedTuple):
    authenticity_token: str
    assignment_token: str
    needs_unlock: bool
    start_button: bool
    finish_button: bool
    delete_button: bool
    blob: str
    nsi: str | None = None


class CaptchaSolver:
    client: Client
    max_attempts: int

    CAPTCHA_URL = f'https://{DOMAIN}/account/access'
    CAPTCHA_SITE_KEY = '0152B4EB-D2DC-460A-89A1-629838B529C9'

    async def get_unlock_html(self) -> tuple[Response, UnlockHTML]:
        headers = {
            'X-Twitter-Client-Language': 'en-US',
            'User-Agent': self.client._user_agent,
            'Upgrade-Insecure-Requests': '1'
        }
        # A plain page fetch: through client.get() it first ran the x-web
        # handshake, which a locked account fails with AccountLocked, so
        # the page was never reached on the accounts it exists for.
        response = await self.client._send(
            'GET', self.CAPTCHA_URL, headers=headers
        )
        # _send() skips the cookie upkeep request() does; X sets a
        # host-scoped ct0 here too.
        self.client._remove_duplicate_ct0_cookie()
        return response, parse_unlock_html(response.text)

    async def ui_metrix(self) -> str:
        # Same plain fetch as confirm_unlock() uses: client.get() runs the
        # x-web handshake, which a locked account fails with AccountLocked.
        js = await self.client._ui_metrics()
        return re.findall(r'return ({.*?});', js, re.DOTALL)[0]

    async def confirm_unlock(
        self,
        authenticity_token: str,
        assignment_token: str,
        verification_string: str = None,
        ui_metrics: bool = False,
        nsi: str | None = None,
    ) -> tuple[Response, UnlockHTML]:
        data = {
            'authenticity_token': authenticity_token,
            'assignment_token': assignment_token,
            'lang': 'en',
            'flow': '',
        }
        if nsi is not None:
            data['nsi'] = nsi
        params = {}
        if verification_string:
            data['verification_string'] = verification_string
            data['language_code'] = 'en'
            params['lang'] = 'en'
        if ui_metrics:
            account = self.client.http.cookies
            data['ui_metrics'] = solve_ui_metrics(
                await self.client._ui_metrics()
            )
            # The form belongs to the account whose page it came from.
            self.client._raise_if_account_changed(account)
        headers = {
            'X-Twitter-Client-Language': 'en-US',
            'User-Agent': self.client._user_agent,
            'Content-Type': 'application/x-www-form-urlencoded',
            'Upgrade-Insecure-Requests': '1',
            'Origin': f'https://{DOMAIN}',
            'Referer': self.CAPTCHA_URL
        }
        # Plain form POST: through client.post() it first runs the x-web
        # handshake, which a locked account fails with AccountLocked.
        response = await self.client._send(
            'POST', self.CAPTCHA_URL, params=params, data=data, headers=headers
        )
        self.client._remove_duplicate_ct0_cookie()
        return response, parse_unlock_html(response.text)


def parse_unlock_html(html: str) -> UnlockHTML:
    soup = BeautifulSoup(html, 'lxml')

    authenticity_token = None
    authenticity_token_element = soup.find(
        'input', {'name': 'authenticity_token'}
    )
    if authenticity_token_element is not None:
        authenticity_token: str = authenticity_token_element.get('value')

    assignment_token = None
    assignment_token_element = soup.find('input', {'name': 'assignment_token'})
    if assignment_token_element is not None:
        assignment_token = assignment_token_element.get('value')

    verification_string = soup.find('input', id='verification_string')
    needs_unlock = bool(verification_string)
    start_button = bool(soup.find('input', value='Start'))
    finish_button = bool(soup.find('input', value='Continue to X'))
    delete_button = bool(soup.find('input', value='Delete'))

    iframe = soup.find(id='arkose_iframe')
    blob = re.findall(r'data=(.+)', iframe['src'])[0] if iframe else None

    nsi_element = soup.find('input', {'name': 'nsi'})
    nsi = nsi_element.get('value') if nsi_element is not None else None

    return UnlockHTML(
        authenticity_token,
        assignment_token,
        needs_unlock,
        start_button,
        finish_button,
        delete_button,
        blob,
        nsi,
    )
