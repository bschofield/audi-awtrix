#!/usr/bin/env python3
"""
Standalone Audi Connect API client.

Auth flow (myAudi Auth0 login, as used by audiconnect/audi_connect_ha since v2.5.2):
1. Use the cached access token from ~/.audi_tokens.json while it is valid.
2. Otherwise refresh it with the cached refresh token.
3. Otherwise sign in with e-mail and password by driving the Auth0 Universal
   Login page, and exchange the resulting authorization code (PKCE).
4. Use the bearer token against the CARIAD BFF vehicle APIs.

If step 3 is blocked (for example by a captcha), sign in once in a browser:

    python3 audi_connect.py --browser-login

The headless sign-in is a port of auth0_headless.py from audi_connect_ha, which
is itself a port of the sign-in developed in VW Group Connect by Prash Balan
(@its-me-prash): https://github.com/its-me-prash/vwgroup-connect-ha/pull/2377

Endpoints:
- Vehicles list: https://emea.bff.cariad.digital/vehicle/v1/vehicles
"""

import asyncio
import aiohttp
import json
import hashlib
import base64
import os
import re
import secrets
from urllib.parse import urlencode, urljoin, urlsplit, parse_qs
from pathlib import Path
from datetime import datetime, timedelta

# myAudi Auth0 tenant. Unlike the old IDK token endpoint on the CARIAD BFF, its
# token endpoint does not require a Play Integrity attestation.
AUTH0_BASE_URL = "https://group.identity.vwgroup.io"
AUTH0_AUTHORIZE_URL = AUTH0_BASE_URL + "/authorize"
AUTH0_TOKEN_URL = AUTH0_BASE_URL + "/oauth/token"
AUTH0_AUDIENCE = "https://api.cariad.com"
AUTH0_SCOPE = "openid profile offline_access"
AUTH0_REDIRECT_URI = "http://localhost:8080/myaudi-callback"
AUTH0_LOCALE = "en-GB"
# Optional prompt Audi shows after a successful login to accounts that have not
# answered the marketing question
MARKETING_CONSENT_URL = "https://identity.vwgroup.io/v2/login/ui/marketing-consent"

# App identity (from the myAudi Android app)
CLIENT_ID = "09b6cbec-cd19-4589-82fd-363dfa8c24da@apps_vw-dilab_com"
APP_VERSION = "4.31.0"
USER_AGENT = "Android/4.31.0 (Build 800341641.root project 'myaudi_android'.ext.buildTime) Android/13"
# The identity the headless sign-in was measured with upstream. Changing it
# changes what the login page sees.
LOGIN_USER_AGENT = "Android/5.10.1 (Build 800345183.2611170047) Android/13"

# Token cache
TOKEN_FILE = Path.home() / ".audi_tokens.json"

# Refresh this long before the access token expires
TOKEN_EXPIRY_MARGIN = timedelta(seconds=60)
# After a password sign-in is rejected or blocked, wait this long before trying
# again. Repeated failed logins can get the account locked, and this script
# normally runs from cron every 15 minutes.
LOGIN_RETRY_COOLDOWN = timedelta(hours=6)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
NETWORK_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, OSError)


class AudiAuthError(Exception):
    """Authentication failed."""


class AudiTokenRejected(AudiAuthError):
    """The token endpoint rejected a grant. A new sign-in is needed."""


class AudiInvalidCredentials(AudiAuthError):
    """Audi rejected the e-mail or the password."""


class AudiLoginUnavailable(AudiAuthError):
    """The headless sign-in hit a page it cannot clear (captcha, unknown screen)."""


def log(msg: str):
    """Print message with timestamp prefix."""
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}")


def generate_code_verifier():
    """Generate PKCE code verifier."""
    return (
        base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    )


def generate_code_challenge(verifier):
    """Generate PKCE code challenge from verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_authorize_url(code_challenge, state):
    """Build the myAudi Auth0 authorization URL for one sign-in attempt."""
    params = {
        "client_id": CLIENT_ID,
        "audience": AUTH0_AUDIENCE,
        "redirect_uri": AUTH0_REDIRECT_URI,
        "response_type": "code",
        "scope": AUTH0_SCOPE,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
        "ui_locales": AUTH0_LOCALE,
    }
    return AUTH0_AUTHORIZE_URL + "?" + urlencode(params)


def without_query(url):
    """The URL without its query string and fragment."""
    return url.split("?", 1)[0].split("#", 1)[0]


def code_from_callback(location, state):
    """Return the authorization code if `location` is the registered callback.

    Returns None for any other URL, and for a callback that carries no code.
    The code is accepted only for the OAuth state of this attempt.
    """
    if not location or without_query(location) != AUTH0_REDIRECT_URI:
        return None
    query = parse_qs(urlsplit(location).query)
    codes = query.get("code")
    if not codes:
        return None
    returned = (query.get("state") or [""])[0]
    if not returned or not secrets.compare_digest(returned, state):
        raise AudiLoginUnavailable("callback state does not match")
    return codes[0]


# --- Auth0 Universal Login page helpers -------------------------------------
#
# The page's real state lives in a base64 JSON blob ("ACUL context"), not in its
# visible markup: the screen name, the transaction state and whether a captcha
# is actually required.

_ACUL_BLOB = re.compile(r'atob\("([A-Za-z0-9+/=]+)"')
_ACUL_SDK = "@auth0/auth0-acul-js@1.2.0"


def _acul_context(html):
    match = _ACUL_BLOB.search(html or "")
    if not match:
        return None
    try:
        context = json.loads(base64.b64decode(match.group(1)).decode("utf-8"))
    except ValueError:  # bad base64, bad UTF-8 and bad JSON are all ValueErrors
        return None
    return context if isinstance(context, dict) else None


def _acul_screen_name(url, html):
    """The screen name, e.g. 'login', 'login-id' or 'passkey-enrollment'."""
    context = _acul_context(html)
    if context is not None:
        screen = context.get("screen")
        name = screen.get("name") if isinstance(screen, dict) else None
        if isinstance(name, str) and name:
            return name
    path = urlsplit(url).path
    if "/u/" in path:
        segment = path.split("/u/", 1)[1].split("/", 1)[0]
        if segment:
            return segment
    return None


def _acul_captcha_present(html):
    """True only when the page carries a captcha to solve.

    Every Auth0 login page mentions "captcha" in its JavaScript, so the keyword
    alone means nothing.
    """
    context = _acul_context(html)
    screen = context.get("screen") if context is not None else None
    captcha = screen.get("captcha") if isinstance(screen, dict) else None
    if isinstance(captcha, dict):
        return bool(
            captcha.get("image")
            or captcha.get("provider")
            or captcha.get("siteKey")
            or captcha.get("sitekey")
        )
    return False


def _page_title(html):
    """The page <title>, for a log line. Never the body or a form value."""
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.IGNORECASE | re.DOTALL)
    return re.sub(r"\s+", " ", match.group(1)).strip()[:80] if match else ""


# --- Marketing-consent page helper -------------------------------------------

_IDK_ASSIGNMENT = re.compile(r"window\._IDK\s*=\s*")


def _marketing_skip_form(url, html):
    """Build what the marketing-consent page's "Not now" button posts.

    The page is a script-rendered app with its data in window._IDK.Data. No
    marketing channel is opted into: a channel tied to the basic agreement keeps
    its value and every other one is sent as not used (the same request evcc and
    ioBroker.vw-connect send). Returns None if the page lacks the data.
    """
    data = None
    match = _IDK_ASSIGNMENT.search(html or "")
    if match:
        try:
            idk, _ = json.JSONDecoder().raw_decode(html, match.end())
            data = idk.get("Data")
        except (ValueError, AttributeError):
            data = None
    if not isinstance(data, dict):
        data = {}
    query = parse_qs(urlsplit(url).query)

    form = {}
    for channel in data.get("channels") or []:
        if isinstance(channel, dict) and channel.get("channelId"):
            bound = channel.get("channelType") == "BOUND_TO_BASIC_AGREEMENT"
            form[f"channel{channel['channelId']}"] = "true" if bound else "not_used"
    form["state"] = data.get("state") or (query.get("state") or [""])[0]
    form["relayState"] = data.get("relayStateToken") or (query.get("relayState") or [""])[0]
    if not form["state"] or not form["relayState"]:
        return None
    for key in ("mdKey", "mdLanguage"):
        if data.get(key):
            form[key] = data[key]
    return form


class Auth0HeadlessLogin:
    """Drive the Auth0 Universal Login page to an authorization code.

    Needs a session of its own: the sign-in relies on the cookies the login
    pages set. Log lines carry host, path and HTTP status only, never a query
    string (which carries the state or the code), the e-mail or the password.
    """

    SETTLE_SECONDS = 2.5  # the login service needs a moment after the credential POST
    MAX_BODY = 200000
    MAX_HOPS = 12
    MAX_CONSENT_PROMPTS = 4
    GET_HEADERS = {"User-Agent": LOGIN_USER_AGENT}
    FORM_HEADERS = {
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": LOGIN_USER_AGENT,
    }

    def __init__(self, session):
        self._session = session

    async def _request(self, method, url, data=None, headers=None):
        """One request without following redirects. Returns (status, location, body)."""
        async with self._session.request(
            method,
            url,
            data=data,
            headers=dict(headers or {}),
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            body = (await resp.text(errors="replace"))[: self.MAX_BODY]
            where = urlsplit(url)
            log(f"  {method} {where.hostname}{where.path} -> {resp.status}")
            return resp.status, resp.headers.get("Location", "") or "", body

    async def _skip_passkey(self, url, html):
        """Decline a passkey-enrollment screen. Returns the Location to resume at."""
        context = _acul_context(html)
        if context is None:
            return None
        state = (context.get("transaction") or {}).get("state")
        if not state:
            return None
        form = dict((context.get("untrustedData") or {}).get("submittedFormData") or {})
        form.update(
            {
                "state": state,
                "action": "abort-passkey-enrollment",
                "acul-sdk": _ACUL_SDK,
            }
        )
        headers = dict(self.FORM_HEADERS)
        headers["acul-sdk"] = _ACUL_SDK
        status, location, _ = await self._request(
            "POST", url, data=urlencode(form), headers=headers
        )
        return location if status in REDIRECT_STATUSES and location else None

    async def _skip_marketing_consent(self, url, html, answered):
        """Answer marketing-consent prompts with "Not now". Returns the Location to resume at.

        Audi can ask more than once (for AUDI AG, then for the national importer).
        A further prompt is served in place, as the response to the previous skip.
        `answered` collects the prompts answered during this sign-in, so that a
        prompt which comes back stops the sign-in instead of looping.
        """
        skip_url = MARKETING_CONSENT_URL + "/skip"
        where = urlsplit(url)
        headers = dict(self.FORM_HEADERS)
        headers["Origin"] = f"{where.scheme}://{where.netloc}"
        for _ in range(self.MAX_CONSENT_PROMPTS):
            form = _marketing_skip_form(url, html)
            if form is None:
                raise AudiLoginUnavailable(
                    f"cannot skip this marketing-consent page (title={_page_title(html)!r})"
                )
            prompt = form.get("mdKey", "")
            if prompt in answered:
                raise AudiLoginUnavailable("marketing-consent prompt came back after 'Not now'")
            answered.add(prompt)
            log(f"  Marketing-consent prompt {prompt}: answering 'Not now'")
            headers["Referer"] = url
            status, location, html = await self._request(
                "POST", skip_url, data=urlencode(form), headers=headers
            )
            if status in REDIRECT_STATUSES and location:
                return location
            if status != 200:
                raise AudiLoginUnavailable(f"marketing-consent skip returned HTTP {status}")
            url = skip_url
        raise AudiLoginUnavailable("marketing-consent prompts did not end")

    async def _follow_to_code(self, location, state):
        """Follow the redirect chain after the credential POST to the callback code."""
        current = AUTH0_BASE_URL
        answered_prompts = set()
        for _ in range(self.MAX_HOPS):
            if not location:
                raise AudiLoginUnavailable("redirect chain stopped with no next step")
            target = urljoin(current, location)
            code = code_from_callback(target, state)
            if code:
                return code
            if without_query(target) == AUTH0_REDIRECT_URI:
                # Auth0 reports a refused sign-in as ?error=... on the callback
                query = parse_qs(urlsplit(target).query)
                error = (query.get("error_description") or query.get("error") or ["no error given"])[0]
                raise AudiLoginUnavailable(f"sign-in ended without a code: {error}")

            status, next_location, body = await self._request(
                "GET", target, headers=self.GET_HEADERS
            )
            if status in REDIRECT_STATUSES:
                current, location = target, next_location
                continue
            if status != 200:
                where = urlsplit(target)
                raise AudiLoginUnavailable(
                    f"login stopped with HTTP {status} at {where.hostname}{where.path}"
                )

            # A rendered page: clear it if it is one of the known optional prompts
            if without_query(target) == MARKETING_CONSENT_URL:
                location = await self._skip_marketing_consent(target, body, answered_prompts)
                current = MARKETING_CONSENT_URL + "/skip"
                continue
            screen = _acul_screen_name(target, body)
            if screen and "passkey" in screen:
                location = await self._skip_passkey(target, body)
                if not location:
                    raise AudiLoginUnavailable("passkey-enrollment decline did not resume")
                current = target
                continue
            if _acul_captcha_present(body):
                raise AudiLoginUnavailable("captcha after the login step")
            raise AudiLoginUnavailable(
                f"login stopped at a page this script cannot clear "
                f"(screen={screen or '?'}, title={_page_title(body)!r})"
            )
        raise AudiLoginUnavailable("redirect chain did not reach the callback")

    async def login(self, authorize_url, state, email, password):
        """Sign in with e-mail and password and return an authorization code.

        Raises AudiInvalidCredentials for a wrong e-mail or password and
        AudiLoginUnavailable for a captcha or any other page it cannot clear.
        """
        # 1) GET /authorize: redirects to the login screen and carries the Auth0
        #    transaction state.
        status, location, _ = await self._request(
            "GET", authorize_url, headers=self.GET_HEADERS
        )
        if not location:
            raise AudiLoginUnavailable(
                f"/authorize did not reach a login screen (HTTP {status})"
            )
        code = code_from_callback(location, state)
        if code:
            return code
        auth0_state = (parse_qs(urlsplit(location).query).get("state") or [""])[0]

        # 2) Render the login screen so the transaction is initialised.
        screen_url = urljoin(AUTH0_BASE_URL, location)
        status, next_location, body = await self._request(
            "GET", screen_url, headers=self.GET_HEADERS
        )
        hops = 0
        while status in REDIRECT_STATUSES and next_location and hops < 4:
            screen_url = urljoin(screen_url, next_location)
            status, next_location, body = await self._request(
                "GET", screen_url, headers=self.GET_HEADERS
            )
            hops += 1
        auth0_state = (
            parse_qs(urlsplit(screen_url).query).get("state") or [auth0_state]
        )[0]
        if status != 200:
            raise AudiLoginUnavailable(f"login screen returned HTTP {status}")
        if _acul_captcha_present(body):
            raise AudiLoginUnavailable("captcha at the login screen")
        if not auth0_state:
            raise AudiLoginUnavailable("no login-transaction state in the authorize redirect")
        if "/u/login/identifier" in urlsplit(screen_url).path:
            # This tenant serves e-mail and password on one screen. The split
            # (identifier-first) sequence is unproven, so don't guess at it.
            raise AudiLoginUnavailable("login page asked for the e-mail on its own screen")

        # 3) E-mail and password in ONE POST to /u/login. The URL is built from
        #    AUTH0_BASE_URL, so the password only ever goes to that host.
        form = urlencode(
            {
                "state": auth0_state,
                "username": email,
                "password": password,
                "action": "default",
                "js-available": "true",
                "webauthn-available": "false",
                "is-brave": "false",
                "webauthn-platform-available": "false",
            }
        )
        login_url = AUTH0_BASE_URL + "/u/login?" + urlencode({"state": auth0_state})
        status, location, body = await self._request(
            "POST", login_url, data=form, headers=self.FORM_HEADERS
        )
        if status in (400, 401):
            # A rejected POST can carry a captcha page: that is not a wrong password.
            if _acul_captcha_present(body):
                raise AudiLoginUnavailable(f"captcha after the login POST (HTTP {status})")
            raise AudiInvalidCredentials("Audi rejected the e-mail or the password")
        if status == 200:
            if _acul_captcha_present(body):
                raise AudiLoginUnavailable("captcha at the login step")
            screen = _acul_screen_name(login_url, body)
            if screen and "passkey" in screen:
                location = await self._skip_passkey(login_url, body) or ""
                if not location:
                    raise AudiLoginUnavailable("passkey-enrollment decline did not resume")
            else:
                raise AudiLoginUnavailable(
                    f"login step did not redirect "
                    f"(screen={screen or '?'}, title={_page_title(body)!r})"
                )
        elif status not in REDIRECT_STATUSES or not location:
            raise AudiLoginUnavailable(f"login POST returned HTTP {status}")

        # 4) Settle, then follow the redirect chain to the callback's ?code=.
        await asyncio.sleep(self.SETTLE_SECONDS)
        return await self._follow_to_code(location, state)


class AudiConnect:
    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password
        self.session = None

        # Token storage
        self.access_token = None
        self.refresh_token = None
        self.token_expiry = None
        # When the last password sign-in was rejected or blocked
        self.login_failed_at = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *args):
        if self.session:
            await self.session.close()

    def _load_tokens(self):
        """Load cached tokens from file, if there is one."""
        if not TOKEN_FILE.exists():
            return
        try:
            data = json.loads(TOKEN_FILE.read_text())
            self.access_token = data.get("access_token")
            self.refresh_token = data.get("refresh_token")
            if data.get("token_expiry"):
                self.token_expiry = datetime.fromisoformat(data["token_expiry"])
            if data.get("login_failed_at"):
                self.login_failed_at = datetime.fromisoformat(data["login_failed_at"])
        except Exception as e:
            log(f"Failed to load tokens: {e}")

    def _save_tokens(self):
        """Save tokens to file, readable by the owner only.

        Written to a temporary file and renamed, so an interrupted write cannot
        lose the refresh token.
        """
        data = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "token_expiry": (
                self.token_expiry.isoformat() if self.token_expiry else None
            ),
            "login_failed_at": (
                self.login_failed_at.isoformat() if self.login_failed_at else None
            ),
        }
        tmp_file = str(TOKEN_FILE) + ".tmp"
        fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            # The mode given to os.open does not apply to a leftover temporary file
            os.fchmod(f.fileno(), 0o600)
            json.dump(data, f, indent=2)
        os.replace(tmp_file, str(TOKEN_FILE))

    def _set_tokens(self, tokens):
        """Adopt a token endpoint response and cache it."""
        self.access_token = tokens["access_token"]
        # A refresh response may omit the refresh token: keep the current one.
        self.refresh_token = tokens.get("refresh_token") or self.refresh_token
        expires_in = tokens.get("expires_in", 3600)
        self.token_expiry = datetime.now() + timedelta(seconds=expires_in)
        self.login_failed_at = None
        self._save_tokens()

    async def _token_request(self, data, context):
        """POST to the Auth0 token endpoint and return the token response."""
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        async with self.session.post(
            AUTH0_TOKEN_URL,
            # Spaces as %20 rather than +, as audi_connect_ha sends them
            data=urlencode(data).replace("+", "%20"),
            headers=headers,
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            status = resp.status
            text = await resp.text()

        try:
            result = json.loads(text)
        except ValueError:
            result = None
        if not isinstance(result, dict):
            result = {}
        if "access_token" not in result:
            detail = result.get("error_description") or result.get("error") or text[:200]
            if result.get("error") == "invalid_grant":
                raise AudiTokenRejected(f"{context}: {detail}")
            raise AudiAuthError(f"{context}: HTTP {status} - {detail}")
        return result

    async def _exchange_code(self, code, code_verifier):
        """Exchange an authorization code for tokens."""
        tokens = await self._token_request(
            {
                "client_id": CLIENT_ID,
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": code_verifier,
                "redirect_uri": AUTH0_REDIRECT_URI,
            },
            "Code exchange failed",
        )
        if not tokens.get("refresh_token"):
            raise AudiAuthError("Code exchange did not return a refresh token")
        self._set_tokens(tokens)

    async def _refresh_tokens(self):
        """Get a new access token with the refresh token."""
        tokens = await self._token_request(
            {
                "client_id": CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
                "audience": AUTH0_AUDIENCE,
                "scope": AUTH0_SCOPE,
            },
            "Token refresh failed",
        )
        self._set_tokens(tokens)

    async def _password_login(self):
        """Sign in with e-mail and password, without a browser."""
        if self.login_failed_at:
            retry_at = self.login_failed_at + LOGIN_RETRY_COOLDOWN
            if datetime.now() < retry_at:
                raise AudiAuthError(
                    f"Password sign-in failed at {self.login_failed_at:%Y-%m-%d %H:%M} "
                    f"and will not be retried before {retry_at:%Y-%m-%d %H:%M}, to avoid "
                    f"locking the account. Check the credentials and delete {TOKEN_FILE} "
                    f"to retry now, or run: python3 audi_connect.py --browser-login"
                )
        if not self.username or not self.password:
            raise AudiAuthError("No username and password to sign in with")

        log("Signing in with e-mail and password...")
        code_verifier = generate_code_verifier()
        state = secrets.token_urlsafe(24)
        authorize_url = build_authorize_url(generate_code_challenge(code_verifier), state)

        try:
            # A session of its own, so the login cookies stay out of the API session
            async with aiohttp.ClientSession() as login_session:
                code = await Auth0HeadlessLogin(login_session).login(
                    authorize_url, state, self.username, self.password
                )
            await self._exchange_code(code, code_verifier)
        except NETWORK_ERRORS:
            # Nothing was rejected: the next run may simply try again
            raise
        except Exception:
            self.login_failed_at = datetime.now()
            self._save_tokens()
            raise
        log("Login successful!")

    async def browser_login(self):
        """Sign in interactively in a browser. The fallback when the headless sign-in is blocked."""
        code_verifier = generate_code_verifier()
        state = secrets.token_urlsafe(24)
        authorize_url = build_authorize_url(generate_code_challenge(code_verifier), state)

        print("1. Open this link in a private browser window and sign in to myAudi:\n")
        print(authorize_url)
        print(
            "\n2. The browser then fails to load a page at localhost:8080. That is expected."
            "\n3. Copy the full address of that page from the address bar and paste it here.\n"
        )
        pasted = input("Callback address: ").strip()

        # Some browsers drop the leading http:// when copying, so only the query is used
        query = parse_qs(pasted.split("?", 1)[1].split("#", 1)[0]) if "?" in pasted else {}
        code = (query.get("code") or [""])[0]
        returned = (query.get("state") or [""])[0]
        if not code:
            error = (query.get("error_description") or query.get("error") or [""])[0]
            raise AudiAuthError(f"No code in the pasted address. {error}".strip())
        if not secrets.compare_digest(returned, state):
            raise AudiAuthError("The pasted address belongs to a different sign-in attempt")

        await self._exchange_code(code, code_verifier)
        log(f"Login successful! Tokens saved to {TOKEN_FILE}")

    async def _renew_tokens(self):
        """Refresh the tokens, signing in again if the refresh token is rejected."""
        if self.refresh_token:
            try:
                await self._refresh_tokens()
                return
            except AudiTokenRejected as e:
                log(f"{e}, signing in again")
        await self._password_login()

    async def login(self):
        """Get a valid access token: cached, refreshed, or from a new sign-in."""
        self._load_tokens()
        if (
            self.access_token
            and self.token_expiry
            and datetime.now() < self.token_expiry - TOKEN_EXPIRY_MARGIN
        ):
            log("Using cached access token")
            return True

        if self.refresh_token:
            log("Refreshing access token...")
        await self._renew_tokens()
        return True

    async def authenticated_get(self, url, max_retries=3):
        """Authenticated GET. Renews the token once on 401 and retries on 5xx.

        Returns (status, body text).
        """
        renewed = False
        attempt = 1
        while True:
            headers = {
                "User-Agent": USER_AGENT,
                "Authorization": f"Bearer {self.access_token}",
                "Accept": "application/json",
                "X-App-Version": APP_VERSION,
                "X-App-Name": "myAudi",
            }
            async with self.session.get(url, headers=headers) as resp:
                status, text = resp.status, await resp.text()

            if status == 401 and not renewed:
                log("Access token rejected, renewing...")
                await self._renew_tokens()
                renewed = True
                continue
            if 500 <= status < 600 and attempt < max_retries:
                delay = 2 ** (attempt - 1)
                log(f"Got {status}, retrying in {delay}s (attempt {attempt}/{max_retries})...")
                await asyncio.sleep(delay)
                attempt += 1
                continue
            return status, text

    async def get_vehicles(self):
        """Get list of vehicles from cariad.digital API."""
        url = "https://emea.bff.cariad.digital/vehicle/v1/vehicles"
        status, text = await self.authenticated_get(url)
        if status != 200:
            raise Exception(f"Failed to get vehicles: {status} - {text}")
        return json.loads(text)


async def main():
    import argparse

    parser = argparse.ArgumentParser(description="Audi Connect API client")
    parser.add_argument("--config", "-c", type=Path, help="Config file to read username and password from")
    parser.add_argument("--username", "-u", help="Audi Connect username")
    parser.add_argument("--password", "-p", help="Audi Connect password")
    parser.add_argument(
        "--browser-login",
        action="store_true",
        help="Sign in once in a browser and cache the tokens (no username or password needed)",
    )
    args = parser.parse_args()

    username, password = args.username, args.password
    if args.config:
        config = json.loads(args.config.read_text())
        username = username or config.get("username")
        password = password or config.get("password")

    async with AudiConnect(username, password) as audi:
        if args.browser_login:
            await audi.browser_login()
        else:
            await audi.login()

        log("Getting vehicles...")
        vehicles = await audi.get_vehicles()
        print(json.dumps(vehicles, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
