#!/usr/bin/env python3
"""One-time helper: get a refresh token for Strava or Spotify.

    python3 scripts/get_token.py strava
    python3 scripts/get_token.py spotify

It asks for your app's Client ID and Client Secret, opens the service's sign-in page
in your browser, and prints a refresh token. Paste the three values into your GitHub
repository's secrets (see README). Nothing is saved to disk.
"""
import base64
import getpass
import http.server
import json
import secrets
import sys
import urllib.parse
import urllib.request
import webbrowser

PORT = 8765
REDIRECT = f"http://127.0.0.1:{PORT}/callback"
SERVICES = {
    "strava": {
        "authorize": "https://www.strava.com/oauth/authorize",
        "token": "https://www.strava.com/oauth/token",
        # activity:read only covers activities visible to Everyone/Followers, never "Only you".
        "params": {"scope": "read,activity:read", "approval_prompt": "auto"},
    },
    "spotify": {
        "authorize": "https://accounts.spotify.com/authorize",
        "token": "https://accounts.spotify.com/api/token",
        "params": {"scope": "user-top-read user-read-recently-played user-read-currently-playing playlist-read-private"},
    },
}


def main():
    name = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
    if name not in SERVICES:
        sys.exit("Usage: python3 scripts/get_token.py strava|spotify")
    svc = SERVICES[name]
    cid = input(f"{name.title()} Client ID: ").strip()
    secret = getpass.getpass(f"{name.title()} Client Secret (hidden): ").strip()
    state = secrets.token_urlsafe(16)

    url = svc["authorize"] + "?" + urllib.parse.urlencode(
        {"client_id": cid, "response_type": "code", "redirect_uri": REDIRECT, "state": state, **svc["params"]})
    got = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if not self.path.startswith("/callback"):
                self.send_response(404); self.end_headers(); return
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab and go back to the terminal.")

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    print(f"\nOpening your browser to sign in to {name.title()}. If it doesn't open, visit:\n{url}\n")
    webbrowser.open(url)
    while "code" not in got and "error" not in got:
        server.handle_request()
    server.server_close()

    if got.get("state") != state:
        sys.exit("The sign-in reply didn't match this request. Please try again.")
    if "error" in got:
        sys.exit(f"Sign-in was cancelled or refused: {got['error']}")

    data = {"grant_type": "authorization_code", "code": got["code"], "redirect_uri": REDIRECT}
    headers = {"User-Agent": "personal-logbook-sync/1.0"}
    if name == "strava":
        data.update(client_id=cid, client_secret=secret)
    else:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()
    req = urllib.request.Request(svc["token"], data=urllib.parse.urlencode(data).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            tok = json.loads(r.read())
    except urllib.error.HTTPError as e:
        reason = e.read().decode("utf-8", "replace")[:300]
        hint = " The Client Secret was probably mistyped or pasted with a space: run this again." if "invalid_client" in reason else ""
        sys.exit(f"\n{name.title()} refused the sign-in (HTTP {e.code}): {reason}{hint}")

    prefix = name.upper()
    print("\nAdd these three secrets to your GitHub repository (Settings → Secrets and variables → Actions):\n")
    print(f"  {prefix}_CLIENT_ID      = {cid}")
    print(f"  {prefix}_CLIENT_SECRET  = (the secret you just typed)")
    print(f"  {prefix}_REFRESH_TOKEN  = {tok['refresh_token']}\n")


if __name__ == "__main__":
    main()
