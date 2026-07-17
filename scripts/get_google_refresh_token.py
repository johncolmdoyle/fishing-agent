"""
One-time LOCAL script to generate a Google OAuth refresh token for the fishing agent.

Run this once on your own machine (never in Lambda). Prerequisites:
  1. In Google Cloud Console, create a project (or reuse one) and enable the
     "Google Calendar API".
  2. Under APIs & Services > Credentials, create an OAuth client ID of type
     "Desktop app". Download the client_id / client_secret.
  3. pip install google-auth-oauthlib

Run:
    python get_google_refresh_token.py

It opens a browser for you to log in and consent, then prints a refresh_token.
Store that refresh_token, along with client_id and client_secret, as a JSON
secret in AWS Secrets Manager under the name your terraform config expects
(default: "fishing-agent/google-oauth"), e.g.:

    aws secretsmanager create-secret \\
        --name fishing-agent/google-oauth \\
        --secret-string '{"client_id":"...","client_secret":"...","refresh_token":"..."}'

Read-only Calendar scope is enough — the agent only checks free/busy, it
never creates or modifies events.
"""

import json

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]

CLIENT_ID = "YOUR_CLIENT_ID_HERE"
CLIENT_SECRET = "YOUR_CLIENT_SECRET_HERE"

flow = InstalledAppFlow.from_client_config(
    {
        "installed": {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    },
    SCOPES,
)

creds = flow.run_local_server(port=0)

secret_json = {
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
    "refresh_token": creds.refresh_token,
}

print("\nSave this as the fishing-agent/google-oauth secret in Secrets Manager:\n")
print(json.dumps(secret_json, indent=2))
