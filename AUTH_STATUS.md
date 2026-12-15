# Auth status: WORKING since 2026-12-15

Last checked: **2026-12-15**. `python3 audi_awtrix.py --config config.json` signs in, refreshes its
token, reads both data endpoints and updates the display. Tested on a UK (GB market) account.

## How the login works now

`audi_connect.py` uses the myAudi **Auth0** login at `group.identity.vwgroup.io`. Its token endpoint
does not ask for a Play Integrity attestation, which is what closed the old paths.

1. A cached access token in `~/.audi_tokens.json` is used while it is valid (it lasts 1 hour).
2. Otherwise the cached refresh token is exchanged at `https://group.identity.vwgroup.io/oauth/token`.
3. Otherwise `Auth0HeadlessLogin` signs in with e-mail and password: it fetches `/authorize`, posts
   both to `/u/login` in one request, follows the redirects to the `localhost:8080` callback and
   exchanges the code with PKCE.
4. The access token is sent as a bearer token to `emea.bff.cariad.digital`. No `X-QMAuth` header and
   no MBB token are involved any more.

Two things came up on the first real logins and are handled in code:

- **Marketing-consent prompts.** After the password is accepted, Audi redirects to
  `identity.vwgroup.io/v2/login/ui/marketing-consent`. The script posts the page's own "Not now"
  request to `.../marketing-consent/skip`, with no channel opted in. Audi asked twice in a row, once
  for `AUDI-Marketing` and once for `AUDI-Importer-marketing`. The second prompt arrives as the
  HTTP 200 response to the first skip, not as a redirect. Skipped prompts were not shown again on
  later logins the same day.
- **Lockout protection.** A password sign-in that is rejected or blocked sets `login_failed_at` in
  the token file, and the password is not tried again for 6 hours (`LOGIN_RETRY_COOLDOWN`). Network
  errors do not start the cooldown.

## If it breaks

| Log message | Meaning | What to do |
|---|---|---|
| `Audi rejected the e-mail or the password` | Wrong credentials | Fix `config.json`, delete `~/.audi_tokens.json`, run again |
| `captcha ...`, `login stopped at a page this script cannot clear (screen=..., title=...)` or `cannot skip this marketing-consent page` | A page the script cannot answer, such as a captcha or new terms | Run `python3 audi_connect.py --browser-login` once |
| `sign-in ended without a code: ...` | Audi refused the sign-in after the password step and gave the reason shown | Act on the reason, or try the browser login to see Audi's own message |
| `will not be retried before ...` | Cooldown after one of the two failures above | Fix the cause, then delete `~/.audi_tokens.json` |
| `Token refresh failed: HTTP ...` | The token endpoint failed without rejecting the token | Nothing: the next run tries again |
| `Code exchange failed` or `invalid assertion headers` | Audi has changed the token endpoint | See the upstream links below |

The browser login needs no password in `config.json`. It was not tested here, because the headless
login worked. It is the same flow upstream has shipped as stable since v2.5.2.

## Where to look for news

- audi_connect_ha [#903](https://github.com/audiconnect/audi_connect_ha/issues/903): maintainers' status issue for the authentication change
- audi_connect_ha [#905](https://github.com/audiconnect/audi_connect_ha/pull/905): Auth0 browser login (stable in v2.5.2, 2026-11-10)
- audi_connect_ha [#928](https://github.com/audiconnect/audi_connect_ha/pull/928): headless e-mail and password login (beta v2.5.3b2, 2026-12-15), the source of `Auth0HeadlessLogin`
- [evcc `vwidentity/endpoint.go`](https://github.com/evcc-io/evcc/blob/master/vehicle/vag/vwidentity/endpoint.go): reference for the marketing-consent skip
- [robinostlund/homeassistant-volkswagencarnet#977](https://github.com/robinostlund/homeassistant-volkswagencarnet/issues/977): VW Group-wide thread, including EU Data Act discussion
- Recent upstream commits: `gh api repos/audiconnect/audi_connect_ha/commits?per_page=10`

## History

- **Until July 2026:** password login with authorization code and PKCE against the IDK token
  endpoint on the CARIAD BFF.
- **July 2026:** that endpoint began to require a Google Play Integrity attestation for new logins
  (`400 invalid assertion headers`). Existing refresh tokens kept working, and upstream moved new
  logins to the OAuth device-code grant.
- **Early October 2026:** the device-code grant was blocked (`unauthorized_client`). It still is, as
  of 2026-12-15.
- **2026-10-12:** refresh tokens from the old endpoint were rejected too. This repo was documented as
  broken on 2026-10-16.
- **2026-11-10:** upstream restored login through the Auth0 tenant with a browser step.
- **2026-12-15:** upstream released the headless variant as a beta. It was ported here the same day.

If the Auth0 path is closed in turn, the remaining option is the EU Data Act portal: read-only file
exports roughly every 15 minutes, with data that users report can lag by hours.
