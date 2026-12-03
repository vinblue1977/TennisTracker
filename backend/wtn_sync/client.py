"""ITF World Tennis Number GraphQL client (public endpoint, no login)."""

import json
import re
import urllib.error
import urllib.request
from typing import Any

ENDPOINT = "https://prd-itf-kube.clubspark.pro/tods-gw-api/graphql"
TIMEOUT_SECONDS = 20
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.itftennis.com",
    "Referer": "https://www.itftennis.com/",
}

QUERY = """
query($t: ID!, $start: String, $end: String) {
  wtnPast(tennisID: $t, startDate: $start, endDate: $end) {
    type ratingDate tennisNumber confidence source
    matchUps {
      id start winningSide status tournamentLevel
      score { scoreString sets { winnerGamesWon loserGamesWon tiebreaker { winnerPointsWon loserPointsWon } } }
      tournament { name }
      sides { sideNumber players { person { id tennisID standardGivenName standardFamilyName } } }
      worldTennisNumbers { personId tennisNumber type }
    }
  }
}
"""


class WtnApiError(Exception):
    """The ITF API failed or answered with errors."""


def _body_text(error: urllib.error.HTTPError) -> str:
    """First bit of an error response as plain text (for the alert and lastError), never raising."""
    try:
        raw = error.read(400).decode("utf-8", "replace")
    except OSError:
        raw = ""
    finally:
        error.close()
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", raw)).strip()[:120]


def fetch_history(tennis_id: str, start: str, end: str, endpoint: str = ENDPOINT) -> dict[str, Any]:
    """Returns the raw `wtnPast` response for one player between two ISO dates."""
    if not endpoint.startswith("https://"):
        raise WtnApiError("endpoint must be https")
    body = json.dumps({"query": QUERY, "variables": {"t": tennis_id, "start": start, "end": end}}).encode()
    # Cloudflare 403s Python's default User-Agent. curl's worked until 2026-12-02, when Lambda (AWS IPs) started
    # getting 403 too, so we send browser headers. Owner's choice; fragile, may break whenever ITF tightens it.
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT, **BROWSER_HEADERS}
    request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")  # noqa: S310 (https checked)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 (https checked)
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        raise WtnApiError(
            f"request failed: {error} cf-mitigated={error.headers.get('cf-mitigated')} {_body_text(error)}"
        ) from error
    except (OSError, ValueError) as error:
        raise WtnApiError(f"request failed: {error}") from error
    if payload.get("errors"):
        raise WtnApiError(f"API errors: {payload['errors'][0].get('message', '?')}")
    return payload
