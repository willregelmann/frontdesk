"""Who may call the host: a request needs a valid Cloudflare Access assertion for this app.

The host refuses everything else, so reaching its port some other way gets nothing.
"""

from __future__ import annotations

from typing import Callable

import jwt

Verifier = Callable[[str], bool]


def cloudflare_access(team_domain: str, audience: str, keys=None) -> Verifier:
    """Verify ``Cf-Access-Jwt-Assertion`` against the team's published keys and this app's audience.

    ``keys`` is the key source (anything with ``get_signing_key_from_jwt``); a test passes its own so the
    real decoding below still runs."""
    keys = keys or jwt.PyJWKClient(f"https://{team_domain}/cdn-cgi/access/certs", cache_keys=True)

    def verify(token: str) -> bool:
        try:
            key = keys.get_signing_key_from_jwt(token).key
            jwt.decode(token, key, algorithms=["RS256"], audience=audience, issuer=f"https://{team_domain}",
                       options={"require": ["exp"]})   # a token that never expires is refused
            return True
        except Exception:   # unreadable, expired, wrong app or wrong signer: all refused alike
            return False

    return verify
