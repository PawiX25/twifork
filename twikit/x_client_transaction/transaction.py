import re
import bs4
import json
import math
import time
import random
import base64
import asyncio
import hashlib
from typing import Union, List
from urllib.parse import urljoin, urlparse
from functools import reduce
from ..constants import DOMAIN
from ..errors import AccountLocked, ClientTransactionError, InvalidSession
from .cubic_curve import Cubic
from .interpolate import interpolate
from .rotation import convert_rotation_to_matrix
from .utils import float_to_hex, is_odd, base64_encode, fetch_home_page, page_headers

ON_DEMAND_FILE_REGEX = re.compile(
    r""",(\d+):["']ondemand\.s["']""", flags=(re.VERBOSE | re.MULTILINE))
ON_DEMAND_HASH_PATTERN = r',{}:"([0-9a-f]+)"'
INDICES_REGEX = re.compile(r"\[(\d+)\],\s*16")
# x.com now serves everyone the x-web app (Vite) instead of the webpack bundle,
# so there is no ondemand.s. The entry script imports the chunk that sets the
# x-client-transaction-id header, which lazy-loads the signer; the indices sit
# there in the same "[n],16" shape. Chunk names are bare hashes, so the chain
# is followed by content.
X_WEB_ENTRY_REGEX = re.compile(
    r"""entryHref\s*=\s*["'](https://abs\.twimg\.com/[^"']+\.js)["']""")
X_WEB_ENTRY_FALLBACK_REGEX = re.compile(
    r"""https://abs\.twimg\.com/[^"'\s]*/entry-client-[\w-]+\.js""")
X_WEB_STATIC_IMPORT_REGEX = re.compile(
    r"""(?:from|import)\s*["'](\.{1,2}/[\w./-]+\.js)["']""")
X_WEB_SIGNER_IMPORT_REGEX = re.compile(
    r"""import\([`"'](\.{1,2}/[\w./-]+\.js)[`"']\)\.then\(\(?\w+\)?=>\w+\.default\(\)""")
TRANSACTION_HEADER = "x-client-transaction-id"
FRAME_ID_REGEX = re.compile(r"loading-x-anim-\d+")
RESTRICTED_MESSAGE = (
    "x.com redirected to /account/access instead of serving the app, so the "
    "X-Client-Transaction-Id handshake cannot be performed. The account is "
    f"restricted - open https://{DOMAIN}/account/access in a browser to see "
    "whether it is locked or suspended."
)
# (entry script URL, import map) -> indices. The map decides which chunks the
# entry really loads, so it is part of the key; the cache spares the ~3 MB of
# chunks the lookup walks through on every reset().
_x_web_indices_cache: dict[tuple[str, str], tuple[int, list[int]]] = {}


class ClientTransaction:
    ADDITIONAL_RANDOM_NUMBER = 3
    DEFAULT_KEYWORD = "obfiowerehiring"
    DEFAULT_ROW_INDEX = None
    DEFAULT_KEY_BYTES_INDICES = None
    # Declared on the class so that a failed handshake surfaces as a clear
    # ClientTransactionError instead of AttributeError: no attribute 'key'.
    key = None
    key_bytes = None
    animation_key = None

    def __init__(self, logged_out: bool = False):
        # Whether the logged-out app is an acceptable source of keys. Only
        # GuestClient wants that: for the logged-in client the logged-out
        # page means its cookies were rejected, which has to stay an
        # InvalidSession instead of quietly signing as a guest.
        self.logged_out = logged_out
        self.home_page_response = None
        self._inited = False
        self._init_lock = None
        # Bumped by reset(). A handshake that started before the reset finishes
        # against the previous session, so its result has to be discarded.
        self._generation = 0

    def reset(self) -> None:
        """
        Forget the handshake so the next request performs it again.

        The keys come from an app bundle X rotates every few days, and
        they are also tied to the session that fetched them - after swapping
        cookies the old keys keep producing ids X quietly answers 404 to.
        """
        self._inited = False
        self._generation += 1
        self.key = None
        self.key_bytes = None
        self.animation_key = None
        # get_indices() falls back to this when the fresh page cannot be
        # parsed, so leaving it behind let a page fetched by the previous
        # session be reused after the reset.
        self.home_page_response = None

    def is_inited(self) -> bool:
        """Whether a full handshake has completed successfully."""
        return self._inited

    async def init(self, session, headers):
        # Every request made here fetches a page or a script, never an API
        # response. Callers passing the client's API headers (bearer
        # included) used to get an empty 401 from x.com that surfaced as a
        # misleading "refresh your cookies" InvalidSession.
        headers = page_headers(headers)
        # Serialise concurrent callers: without this every in-flight request
        # runs its own handshake (N requests -> N home page + signer fetches).
        if self._init_lock is None:
            self._init_lock = asyncio.Lock()
        async with self._init_lock:
            # Looped because a reset() can land while the handshake is in
            # flight; see the generation check below.
            while not self._inited:
                generation = self._generation
                page, response = await fetch_home_page(session, headers)
                self.check_home_page_status(response)
                home_page_response = self.validate_response(page)
                # Everything is computed into locals first: partial state must
                # never be published, otherwise a failure here leaves the
                # object wedged forever (the caller only re-inits when it sees
                # us uninitialised). get_animation_key() reads
                # DEFAULT_ROW_INDEX / DEFAULT_KEY_BYTES_INDICES off self, so
                # those two have to land before it runs. They are recomputed on
                # every attempt, so a failed run leaves nothing stale.
                (self.DEFAULT_ROW_INDEX,
                 self.DEFAULT_KEY_BYTES_INDICES) = await self.get_indices(
                    home_page_response, session, headers)
                key = self.get_key(response=home_page_response)
                key_bytes = self.get_key_bytes(key=key)
                animation_key = self.get_animation_key(
                    key_bytes=key_bytes, response=home_page_response)

                if generation != self._generation:
                    # The cookies changed while this handshake was running, so
                    # these keys belong to an account that is no longer
                    # current; publishing them would undo the reset and hand X
                    # ids it answers 404 to. Returning instead left the caller
                    # uninitialised, and it then failed with a bare "invalid
                    # response" from get_key(None) - a message naming nothing.
                    # Redo the handshake so the caller still gets a usable id.
                    continue

                # Published last and together: is_inited() is the only gate the
                # client checks, so nothing here may be visible before it flips.
                self.home_page_response = home_page_response
                self.key = key
                self.key_bytes = key_bytes
                self.animation_key = animation_key
                self._inited = True

    def check_home_page_status(self, response) -> None:
        """
        Reject a refused home page fetch before it is parsed.

        Expired or missing cookies get a full logged-out page (~45 KB) with
        status 200, which get_indices() reports as InvalidSession. An error
        status is a different failure - the request itself was turned away -
        and must not send users off to re-export cookies that are fine,
        however long the page that comes with it is.
        """
        # A restricted account is redirected to /account/access, and that page
        # is itself refused with a Cloudflare 403 - so where the fetch ended
        # up has to be looked at before the status.
        try:
            url = urlparse(str(response.url))
        except (AttributeError, RuntimeError):
            url = None
        if (url is not None and url.path.rstrip('/') == '/account/access'
                and url.hostname in (DOMAIN, f'www.{DOMAIN}')
                and not self.logged_out):
            raise AccountLocked(RESTRICTED_MESSAGE)
        status = getattr(response, 'status_code', None)
        body = getattr(response, 'content', b'') or b''
        if status is None or status < 400:
            return
        raise ClientTransactionError(
            f"x.com refused the home page fetch (HTTP {status}, "
            f"{len(body)} bytes), so the X-Client-Transaction-Id handshake "
            "cannot be performed. This is not the logged-out page expired "
            "cookies get, so refreshing them will not help: the request was "
            "rejected before the app was served - check the proxy / network "
            "path, and the headers if you call the handshake yourself."
        )

    async def get_indices(self, home_page_response, session, headers):
        key_byte_indices = []
        response = self.validate_response(
            home_page_response) or self.home_page_response
        response_str = str(response)
        on_demand_file = ON_DEMAND_FILE_REGEX.search(response_str)
        if not on_demand_file:
            entry_url = self.find_x_web_entry(response_str)
            # The logged-out app for a logged-in client means its cookies were
            # rejected; that is reported as InvalidSession below.
            if entry_url and (self.logged_out
                              or 'entry-client-logged-out-' not in entry_url):
                import_map = response.find('script', type='importmap')
                # str(): the bs4 string would keep the whole page alive as a
                # cache key.
                return await self.get_x_web_indices(
                    entry_url, session, headers,
                    str(import_map.string) if import_map else '{}')
            if self.logged_out:
                raise ClientTransactionError(
                    "x.com served neither the webpack app nor a recognisable "
                    "x-web entry script, so the X-Client-Transaction-Id "
                    "handshake cannot be performed (the page layout changed)."
                )
        if not on_demand_file:
            # Three unrelated causes used to share one message here, each
            # needing a different fix: refresh the cookies, deal with the
            # account, or update the parser. Report which one it is.
            if "ondemand.s" not in response_str:
                # A restricted account is bounced to /account/access instead,
                # which needs a completely different fix from expired cookies
                # and so must not be reported as an invalid session. Locked and
                # suspended accounts land on the same redirect, and nothing in
                # it says which one this is, so the message must not promise
                # that unlocking will help.
                if "/account/access" in response_str:
                    raise AccountLocked(RESTRICTED_MESSAGE)
                raise InvalidSession(
                    "x.com returned the logged-out page shell "
                    f"({len(response_str)} bytes, not the logged-in app), so the "
                    "X-Client-Transaction-Id handshake cannot be performed. "
                    "The cookies are most likely missing, expired or rejected "
                    "- log in again and refresh them."
                )
            raise ClientTransactionError(
                "Couldn't locate the ondemand.s chunk id in the page source "
                "(the webpack chunk map layout changed)."
            )
        on_demand_file_index = on_demand_file.group(1)
        hash_regex = re.compile(ON_DEMAND_HASH_PATTERN.format(on_demand_file_index))
        hash_match = hash_regex.search(response_str)
        if not hash_match:
            raise ClientTransactionError(
                f"Couldn't find the ondemand.s hash for chunk id {on_demand_file_index}."
            )
        filename = hash_match.group(1)
        on_demand_file_url = f"https://abs.twimg.com/responsive-web/client-web/ondemand.s.{filename}a.js"
        on_demand_file_response = await session.request(method="GET", url=on_demand_file_url, headers=headers)
        key_byte_indices_match = INDICES_REGEX.finditer(str(on_demand_file_response.text))
        for item in key_byte_indices_match:
            key_byte_indices.append(item.group(1))
        if not key_byte_indices:
            raise ClientTransactionError("Couldn't get KEY_BYTE indices")
        key_byte_indices = list(map(int, key_byte_indices))
        return key_byte_indices[0], key_byte_indices[1:]

    @staticmethod
    def find_x_web_entry(response_str):
        """Entry script URL of the x-web app, or None for any other page."""
        entry = X_WEB_ENTRY_REGEX.search(response_str)
        if entry:
            return entry.group(1)
        fallback = X_WEB_ENTRY_FALLBACK_REGEX.search(response_str)
        return fallback.group(0) if fallback else None

    async def get_x_web_indices(self, entry_url, session, headers, import_map):
        """
        Read the key byte indices for the x-web app: entry script -> the
        chunk that sets the x-client-transaction-id header -> the signer it
        lazy-loads.
        """
        cache_key = (entry_url, import_map)
        cached = _x_web_indices_cache.get(cache_key)
        if cached is not None:
            return cached[0], list(cached[1])

        try:
            imports = json.loads(import_map).get('imports') or {}
        except ValueError:
            # Browsers ignore a map they cannot parse as well.
            imports = {}
        refused = []

        def resolve(base, path):
            # Chunks import each other under names that may only exist in the
            # page's import map; requested directly those answer 404.
            url = urljoin(base, path)
            return imports.get(url, url)

        async def get(url):
            response = await session.request(
                method="GET", url=url, headers=headers)
            if response.status_code != 200:
                refused.append(f"{url} (HTTP {response.status_code})")
            return response.text

        def indices_of(text):
            return [int(m.group(1)) for m in INDICES_REGEX.finditer(text)]

        entry = await get(entry_url)
        chunks = [entry_url] + [
            resolve(entry_url, path) for path in
            dict.fromkeys(X_WEB_STATIC_IMPORT_REGEX.findall(entry))]
        indices = None
        for chunk_url in chunks:
            text = entry if chunk_url == entry_url else await get(chunk_url)
            if TRANSACTION_HEADER not in text:
                continue
            for signer_path in X_WEB_SIGNER_IMPORT_REGEX.findall(text):
                found = indices_of(await get(resolve(chunk_url, signer_path)))
                if len(found) >= 2:
                    indices = found
                    break
            if indices is not None:
                break
        if indices is None:
            reason = (f"could not fetch {', '.join(refused)}" if refused
                      else "the x-web app layout changed")
            raise ClientTransactionError(
                f"Couldn't find the X-Client-Transaction-Id signer behind "
                f"{entry_url} ({reason})."
            )
        _x_web_indices_cache[cache_key] = (indices[0], indices[1:])
        return indices[0], indices[1:]

    def validate_response(self, response: bs4.BeautifulSoup):
        if not isinstance(response, bs4.BeautifulSoup):
            raise ClientTransactionError("invalid response")
        return response

    def get_key(self, response=None):
        response = self.validate_response(response) or self.home_page_response
        # <meta name="twitter-site-verification" content="mentU...+1yPz..../IcNS+......./RaF...R+b"/>
        element = response.select_one("[name='twitter-site-verification']")
        if not element:
            raise InvalidSession(
                "Couldn't get key from the page source - the "
                "twitter-site-verification meta tag is missing, which means "
                "x.com did not serve a logged-in page. Refresh the cookies."
            )
        return element.get("content")

    def get_key_bytes(self, key: str):
        return list(base64.b64decode(bytes(key, 'utf-8')))

    def get_frames(self, response=None):
        # loading-x-anim-0...loading-x-anim-3
        response = self.validate_response(response) or self.home_page_response
        # The x-web page also carries loading-x-anim-css and
        # loading-x-anim-svgs; counting them shifted every frame index.
        return [
            frame for frame in response.select("[id^='loading-x-anim-']")
            if FRAME_ID_REGEX.fullmatch(frame.get('id', ''))
        ]

    def get_2d_array(self, key_bytes: List[Union[float, int]], response, frames: bs4.ResultSet = None):
        if not frames:
            frames = self.get_frames(response)
        # return list(list(frames[key[5] % 4].children)[0].children)[1].get("d")[9:].split("C")
        return [[int(x) for x in re.sub(r"[^\d]+", " ", item).strip().split()] for item in list(list(frames[key_bytes[5] % 4].children)[0].children)[1].get("d")[9:].split("C")]

    def solve(self, value, min_val, max_val, rounding: bool):
        result = value * (max_val-min_val) / 255 + min_val
        return math.floor(result) if rounding else round(result, 2)

    def animate(self, frames, target_time):
        # from_color = f"#{''.join(['{:x}'.format(digit) for digit in frames[:3]])}"
        # to_color = f"#{''.join(['{:x}'.format(digit) for digit in frames[3:6]])}"
        # from_rotation = "rotate(0deg)"
        # to_rotation = f"rotate({solve(frames[6], 60, 360, True)}deg)"
        # easing_values = [solve(value, -1 if count % 2 else 0, 1, False)
        #                  for count, value in enumerate(frames[7:])]
        # easing = f"cubic-bezier({','.join([str(value) for value in easing_values])})"
        # current_time = round(target_time / 10) * 10

        from_color = [float(item) for item in [*frames[:3], 1]]
        to_color = [float(item) for item in [*frames[3:6], 1]]
        from_rotation = [0.0]
        to_rotation = [self.solve(float(frames[6]), 60.0, 360.0, True)]
        frames = frames[7:]
        curves = [self.solve(float(item), is_odd(counter), 1.0, False)
                  for counter, item in enumerate(frames)]
        cubic = Cubic(curves)
        val = cubic.get_value(target_time)
        color = interpolate(from_color, to_color, val)
        color = [max(0, min(255, value)) for value in color]
        rotation = interpolate(from_rotation, to_rotation, val)
        matrix = convert_rotation_to_matrix(rotation[0])
        # str_arr = [format(int(round(color[i])), '02x') for i in range(len(color) - 1)]
        # str_arr = [format(int(round(color[i])), 'x') for i in range(len(color) - 1)]
        str_arr = [format(round(value), 'x') for value in color[:-1]]
        for value in matrix:
            rounded = round(value, 2)
            if rounded < 0:
                rounded = -rounded
            hex_value = float_to_hex(rounded)
            str_arr.append(f"0{hex_value}".lower() if hex_value.startswith(
                ".") else hex_value if hex_value else '0')
        str_arr.extend(["0", "0"])
        animation_key = re.sub(r"[.-]", "", "".join(str_arr))
        return animation_key

    def get_animation_key(self, key_bytes, response):
        total_time = 4096
        # row_index, frame_time = [key_bytes[2] % 16, key_bytes[12] % 16 * (key_bytes[14] % 16) * (key_bytes[7] % 16)]
        # row_index, frame_time = [key_bytes[2] % 16, key_bytes[2] % 16 * (key_bytes[42] % 16) * (key_bytes[45] % 16)]

        row_index = key_bytes[self.DEFAULT_ROW_INDEX] % 16
        frame_time = reduce(lambda num1, num2: num1*num2,
                            [key_bytes[index] % 16 for index in self.DEFAULT_KEY_BYTES_INDICES])
        frame_time = math.floor(frame_time / 10 + 0.5) * 10
        arr = self.get_2d_array(key_bytes, response)
        frame_row = arr[row_index]

        target_time = float(frame_time) / total_time
        animation_key = self.animate(frame_row, target_time)
        return animation_key

    def generate_transaction_id(self, method: str, path: str, response=None, key=None, animation_key=None, time_now=None):
        if not self._inited and key is None and response is None:
            # Falling through here reached get_key(None) -> validate_response
            # (None) and raised "invalid response", which names nothing and
            # sends people looking at the wrong end of the problem.
            raise ClientTransactionError(
                'The X-Client-Transaction-Id handshake has not completed, so '
                'no id can be generated. Call ClientTransaction.init() first, '
                'or let Client.request() do it - if it keeps failing, the '
                'earlier InvalidSession / AccountLocked error says why.'
            )
        time_now = time_now or math.floor(
            (time.time() * 1000 - 1682924400 * 1000) / 1000)
        time_now_bytes = [(time_now >> (i * 8)) & 0xFF for i in range(4)]
        key = key or self.key or self.get_key(response)
        key_bytes = self.get_key_bytes(key)
        animation_key = animation_key or self.animation_key or self.get_animation_key(
            key_bytes, response)
        # hash_val = hashlib.sha256(f"{method}!{path}!{time_now}bird{animation_key}".encode()).digest()
        hash_val = hashlib.sha256(
            f"{method}!{path}!{time_now}{self.DEFAULT_KEYWORD}{animation_key}".encode()).digest()
        # hash_bytes = [int(hash_val[i]) for i in range(len(hash_val))]
        hash_bytes = list(hash_val)
        random_num = random.randint(0, 255)
        bytes_arr = [*key_bytes, *time_now_bytes, *
                     hash_bytes[:16], self.ADDITIONAL_RANDOM_NUMBER]
        out = bytearray(
            [random_num, *[item ^ random_num for item in bytes_arr]])
        return base64_encode(out).strip("=")
