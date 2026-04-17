"""
OAuth bridge Lambda — makes Plex's PIN-based OAuth compatible with
Alexa Account Linking (which expects standard OAuth 2.0).

Flow
----
1. Alexa redirects user to  GET /oauth/authorize?response_type=code
                                &client_id=...&redirect_uri=...&state=...
2. Bridge creates a Plex PIN, stores {pin_id, redirect_uri, state} in DynamoDB,
   and redirects the browser to app.plex.tv for the user to log in.
3. After Plex auth, plex.tv redirects to  GET /oauth/callback?pin_id=...
4. Bridge polls the PIN endpoint, exchanges it for a Plex token, mints a
   short-lived auth code, and redirects back to Alexa with ?code=...&state=...
5. Alexa calls  POST /oauth/token  to exchange the code for the Plex token.
   Bridge returns {"access_token": "<plex_token>", ...}.

Environment variables
---------------------
PLEX_CLIENT_ID   UUID identifying this Alexa skill to Plex  (required)
DYNAMODB_TABLE   DynamoDB table for PIN / code state         (default: plex-oauth-state)
API_BASE_URL     HTTPS URL of this API Gateway stage        (required)
"""

import base64
import json
import logging
import os
import time
import uuid
from urllib.parse import parse_qs, urlencode

import boto3
import requests

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

PLEX_CLIENT_ID = os.environ["PLEX_CLIENT_ID"]
DYNAMODB_TABLE = os.environ.get("DYNAMODB_TABLE", "plex-oauth-state")
API_BASE_URL = os.environ["API_BASE_URL"].rstrip("/")

PLEX_TV_BASE = "https://plex.tv"
PLEX_HEADERS = {
    "X-Plex-Client-Identifier": PLEX_CLIENT_ID,
    "X-Plex-Product": "Alexa Plex Music Skill",
    "X-Plex-Version": "1.0.0",
    "Accept": "application/json",
}

_dynamodb = boto3.resource("dynamodb")
_table = _dynamodb.Table(DYNAMODB_TABLE)

PIN_TTL = 300       # 5 minutes for the Plex PIN
CODE_TTL = 600      # 10 minutes for our auth code


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

def lambda_handler(event, context):
    path = event.get("path", "/")
    method = (event.get("httpMethod") or "GET").upper()

    if path == "/oauth/authorize" and method == "GET":
        return _handle_authorize(event)
    if path == "/oauth/callback" and method == "GET":
        return _handle_callback(event)
    if path == "/oauth/token" and method == "POST":
        return _handle_token(event)

    return _response(404, "text/plain", "Not Found")


# ---------------------------------------------------------------------------
# Step 1 — /oauth/authorize
# ---------------------------------------------------------------------------

def _handle_authorize(event):
    qs = event.get("queryStringParameters") or {}
    redirect_uri = qs.get("redirect_uri", "")
    state = qs.get("state", "")

    # Create a Plex PIN
    resp = requests.post(
        f"{PLEX_TV_BASE}/api/v2/pins",
        headers=PLEX_HEADERS,
        json={"strong": True},
        timeout=8,
    )
    if not resp.ok:
        logger.error("Plex PIN creation failed: %s %s", resp.status_code, resp.text)
        return _response(502, "text/plain", "Failed to create Plex PIN.")

    pin_data = resp.json()
    pin_id = str(pin_data["id"])
    pin_code = pin_data["code"]

    # Persist state so the callback can reconstruct the Alexa redirect
    _table.put_item(Item={
        "pk": f"pin_{pin_id}",
        "pin_id": pin_id,
        "redirect_uri": redirect_uri,
        "alexa_state": state,
        "ttl": int(time.time()) + PIN_TTL,
    })

    callback_url = f"{API_BASE_URL}/oauth/callback?pin_id={pin_id}"
    plex_auth_url = (
        "https://app.plex.tv/auth#?"
        + urlencode({
            "clientID": PLEX_CLIENT_ID,
            "code": pin_code,
            "forwardUrl": callback_url,
            "context[device][product]": "Alexa Plex Music Skill",
        })
    )

    return {"statusCode": 302, "headers": {"Location": plex_auth_url}, "body": ""}


# ---------------------------------------------------------------------------
# Step 2 — /oauth/callback  (called by Plex after the user authorises)
# ---------------------------------------------------------------------------

def _handle_callback(event):
    qs = event.get("queryStringParameters") or {}
    pin_id = qs.get("pin_id")
    if not pin_id:
        return _response(400, "text/plain", "Missing pin_id.")

    # Retrieve stored state
    result = _table.get_item(Key={"pk": f"pin_{pin_id}"})
    item = result.get("Item")
    if not item:
        return _response(400, "text/html", _html("Fehler", "Ungültiger oder abgelaufener Vorgang."))

    # Retrieve the Plex auth token
    resp = requests.get(
        f"{PLEX_TV_BASE}/api/v2/pins/{pin_id}",
        headers=PLEX_HEADERS,
        timeout=8,
    )
    if not resp.ok:
        logger.error("PIN poll failed: %s", resp.text)
        return _response(502, "text/html", _html("Fehler", "Plex-Authentifizierung fehlgeschlagen."))

    auth_token = resp.json().get("authToken")
    if not auth_token:
        # User may have denied access or token isn't ready yet
        return _response(
            200,
            "text/html",
            _html(
                "Warten…",
                "Autorisierung noch nicht abgeschlossen. "
                "Bitte schließe die Plex-Anmeldung ab und lade diese Seite neu.",
            ),
        )

    # Mint a short-lived auth code and store it
    auth_code = str(uuid.uuid4())
    _table.put_item(Item={
        "pk": f"code_{auth_code}",
        "plex_token": auth_token,
        "ttl": int(time.time()) + CODE_TTL,
    })

    # Clean up the PIN record
    _table.delete_item(Key={"pk": f"pin_{pin_id}"})

    # Redirect back to Alexa
    redirect_uri = item["redirect_uri"]
    alexa_state = item.get("alexa_state", "")
    location = f"{redirect_uri}?code={auth_code}&state={alexa_state}"
    return {"statusCode": 302, "headers": {"Location": location}, "body": ""}


# ---------------------------------------------------------------------------
# Step 3 — /oauth/token  (called by Alexa to exchange code for access token)
# ---------------------------------------------------------------------------

def _handle_token(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()

    params = parse_qs(body)
    code = (params.get("code") or [None])[0]

    if not code:
        return _json_response(400, {"error": "invalid_request", "error_description": "missing code"})

    result = _table.get_item(Key={"pk": f"code_{code}"})
    item = result.get("Item")
    if not item:
        return _json_response(400, {"error": "invalid_grant", "error_description": "code not found or expired"})

    plex_token = item["plex_token"]
    _table.delete_item(Key={"pk": f"code_{code}"})

    return _json_response(200, {
        "access_token": plex_token,
        "token_type": "Bearer",
        "expires_in": 31536000,   # Plex tokens don't expire; report 1 year
    })


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _response(status: int, content_type: str, body: str) -> dict:
    return {
        "statusCode": status,
        "headers": {"Content-Type": content_type},
        "body": body,
    }


def _json_response(status: int, data: dict) -> dict:
    return _response(status, "application/json", json.dumps(data))


def _html(title: str, message: str) -> str:
    return (
        f"<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{title}</title></head>"
        f"<body><h2>{title}</h2><p>{message}</p></body></html>"
    )
