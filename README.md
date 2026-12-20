# Ryan’s Collection

A personal site that collects everything I log: Letterboxd, Strava/Garmin, favourite restaurants, rollercoasters, Been, homes, BoardGameGeek, cards, Goodreads, plays and Spotify.

Live at **https://ryantores.com** (domain registered with Cloudflare, DNS pointing at GitHub Pages).

It's hosted free on **GitHub Pages**. A **GitHub Actions** job runs every 6 hours, pulls fresh data from the connected services into `site/data/auto.json`, and redeploys the site.

```
site/index.html          the page
site/data/manual.json    everything typed by hand, plus your usernames  ← edit this
site/data/auto.json      written by the sync job; don't edit
scripts/fetch_data.py    the sync job (Python standard library only)
scripts/get_token.py     one-time helper to get Strava/Spotify tokens
imports/letterboxd/      optional: drop your Letterboxd diary.csv here
.github/workflows/       the schedule
```

## What updates by itself

| Section | Source | Needs |
|---|---|---|
| Films | Letterboxd public RSS feed | your username |
| Books | Goodreads library export (upload) | drop the export file in `imports/goodreads/` |
| Board games | BoardGameGeek XML API | your username + a free BGG app token (step 6) |
| Running | Strava API (turn on Garmin → Strava auto-upload) | a Strava app + 3 secrets |
| Music | Spotify API | a Spotify app + 3 secrets |
| Rollercoasters | LoopLog public rider passport | your LoopLog username in `looplog` |

Travel (Been and frequent spots), rollercoasters, homes, plays, film favourites and the reading goal have no public API. They live in `manual.json`. Edit that file on GitHub (pencil icon → Commit) and the site redeploys in about a minute.

Until a service is connected, its section shows the sample data from `manual.json` → `samples`, with a "Sample data" tag.

---

## Setup

### 1. Put the project on GitHub
1. Create a free account at github.com.
2. Create a new **public** repository. If you name it `<your-username>.github.io`, the site lives at `https://<your-username>.github.io`. Any other name gives `https://<your-username>.github.io/<repo-name>`.
3. Upload all the files in this folder, including the hidden `.github` folder. GitHub Desktop is the easiest way to do this.

### 2. Turn on Pages
Repository → **Settings → Pages** → under "Build and deployment", set **Source** to **GitHub Actions**.

### 3. Add your usernames
Edit `site/data/manual.json` → `accounts`:
```json
"accounts": {
  "letterboxd": "yourname",
  "goodreads_rss": "https://www.goodreads.com/review/list_rss/12345678?key=abc123&shelf=read",
  "goodreads_profile": "https://www.goodreads.com/user/show/12345678-your-name",
  "bgg": "yourname",
  "strava_profile": "https://www.strava.com/athletes/12345",
  "spotify_profile": "https://open.spotify.com/user/yourid"
}
```
**Goodreads** no longer offers shelf feeds on every account, so books come from your library export instead:
1. On goodreads.com go to **My Books → Import and export** (in the left sidebar under Tools) → **Export Library**. Download `goodreads_library_export.csv` when it's ready.
2. On GitHub, open the `imports/goodreads` folder → **Add file → Upload files**, drop the file in (keep its name), and **Commit**.
3. Repeat whenever you've finished a few books. The upload replaces the old file and the site rebuilds in about a minute.

Covers come from Open Library by ISBN. Books without one get a coloured cover with the title. If your account does have an RSS link (My Books → bottom of the page), you can put it in `goodreads_rss` instead and books update on their own.

Commit. The **Actions** tab shows the job running, and the site is live when it finishes. You can also click **Run workflow** there at any time.

### 4. Connect Strava
1. Go to https://www.strava.com/settings/api and create an app. Name it anything. Set **Authorization Callback Domain** to `127.0.0.1`.
2. On your computer, run `python3 scripts/get_token.py strava`, paste the Client ID and Secret, and approve in the browser.
3. In the repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add `STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET` and `STRAVA_REFRESH_TOKEN`.

The token only reads activities visible to Everyone or Followers. Your "Only you" activities never reach the site.

### 5. Connect Spotify
1. Go to https://developer.spotify.com/dashboard → **Create app**. Set the Redirect URI to `http://127.0.0.1:8765/callback` and tick **Web API**.
2. Run `python3 scripts/get_token.py spotify`.
3. Add the secrets `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` and `SPOTIFY_REFRESH_TOKEN`.

Spotify's API doesn't provide total minutes listened. Copy that number from Wrapped into `manual.json` → `spotify.minutes` once a year.

### 6. Connect BoardGameGeek
BGG's API now requires a token. Register a (free, non-commercial) application at https://boardgamegeek.com/applications, create a token for it, and add it as the secret `BGG_TOKEN`.

### 7. Optional: keep logins fresh automatically
Strava and Spotify sometimes issue a new refresh token. If you add a secret named `GH_PAT`, the job saves new tokens for you. Create the token at GitHub → Settings → Developer settings → **Fine-grained tokens**, limit it to this repository, and give it the permission **Secrets: Read and write**. Without `GH_PAT`, the log warns you when a token changes. Re-run step 4 or 5 if that sync starts failing.

### 8. Optional: your full film history
The Letterboxd feed only has your last ~50 diary entries, so per-year counts start from when the sync began. To include everything, go to Letterboxd → Settings → **Import & Export → Export your data**. Put `diary.csv` in `imports/letterboxd/` and commit it. Older years listed in `manual.json` → `films.perYear` are used too: the larger of the two numbers wins.

---

## Preview locally
```
python3 -m http.server 8000 --bind 127.0.0.1 --directory site
```
Then open http://127.0.0.1:8000.

## Run the sync locally
```
python3 scripts/fetch_data.py --dry-run
```
For Strava, Spotify and BGG, set the same environment variables as the secrets first.
