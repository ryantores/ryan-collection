#!/usr/bin/env python3
"""Pull the latest data from each connected service into site/data/auto.json.

Runs on a schedule in GitHub Actions. You can also run it yourself:
    python3 scripts/fetch_data.py            # update site/data/auto.json
    python3 scripts/fetch_data.py --dry-run  # just print what it found

Usernames come from "accounts" in site/data/manual.json.
Keys for Strava, Spotify and BGG come from environment variables (GitHub secrets).
A section that isn't set up, or that fails, keeps its previous data.
Uses only the Python standard library, so there is nothing to install.
"""
import base64
import csv
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANUAL = ROOT / "site/data/manual.json"
AUTO = ROOT / "site/data/auto.json"
IMPORTS = ROOT / "imports"
UA = "personal-logbook-sync/1.0"
YEAR = dt.date.today().year
DRY = "--dry-run" in sys.argv


def warn(msg):
    print(f"::warning::{msg}" if os.environ.get("GITHUB_ACTIONS") else f"warning: {msg}")


def http(url, data=None, headers=None, tries=4):
    """GET (or POST when data is given), retrying on rate limits and BGG's 'queued' replies."""
    hdrs = {"User-Agent": UA, **(headers or {})}
    body = data if isinstance(data, bytes) else urllib.parse.urlencode(data).encode() if data is not None else None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=hdrs), timeout=30) as r:
                if r.status == 202:  # BGG: "your request is queued, try again shortly"
                    time.sleep(5 * (i + 1))
                    continue
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(5 * (i + 1))
                continue
            # Login endpoints explain refusals (e.g. "invalid_grant"); show that, never the request.
            reason = ""
            try:
                body = json.loads(e.read() or b"{}")
                reason = " ".join(str(body.get(k, "")) for k in ("error", "error_description", "message")).strip()
            except Exception:
                pass
            raise RuntimeError(f"HTTP {e.code} from {url.split('?')[0]}" + (f": {reason[:200]}" if reason else "")) from None
    raise RuntimeError(f"no answer from {url.split('?')[0]} after {tries} tries")


def getjson(url, **kw):
    return json.loads(http(url, **kw))


def save_rotated(name, value):
    """Strava and Spotify may hand back a new refresh token. Save it so the workflow can store it."""
    if not value or value == os.environ.get(name):
        return
    folder = Path(os.environ.get("RUNNER_TEMP") or ROOT / ".tokens") / "rotated"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(value)
    if os.environ.get("HAS_PAT") != "true":
        warn(f"{name} changed. Add a GH_PAT secret (see README) so it is saved automatically, "
             f"or run scripts/get_token.py again if this sync starts failing.")


def num(s, kind=float):
    try:
        return kind(s)
    except (TypeError, ValueError):
        return None


# ---------- Letterboxd: public RSS feed (last ~50 diary entries) + optional one-time export ----------
LB = {"lb": "https://letterboxd.com"}


LB_DIR = IMPORTS / "letterboxd"
LB_CACHE = ROOT / "cache" / "letterboxd.json"   # diary entries seen in the feed, kept between runs
STRAVA_CAL = ROOT / "cache" / "strava_calories.json"   # calories per activity (only in each full record)
STRAVA_CACHE = ROOT / "cache" / "strava.json"   # per-activity heart-rate zones and effort, kept between runs


def wiki_picture(name, hint="", must=""):
    """English Wikipedia article for `name` (exact title first, else the closest-titled search hit
    for "name hint"): its lead picture and link. `must` (lowercase) has to appear in the article's
    description or summary (a regex), to avoid wrong matches."""
    import difflib
    def summary(title):
        try:
            d = getjson("https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title.replace(" ", "_"), safe=""))
        except RuntimeError:
            return None
        text = f'{d.get("description", "")} {d.get("extract", "")}'.lower()
        if d.get("type") == "disambiguation" or (must and not re.search(must, text)):
            return None
        return {"img": (d.get("thumbnail") or {}).get("source", ""), "url": d.get("content_urls", {}).get("desktop", {}).get("page", "")}
    found = summary(name)
    if found:
        return found
    api = "https://en.wikipedia.org/w/api.php?action=query&list=search&format=json&srlimit=5&srsearch="
    hits = [h["title"] for h in getjson(api + urllib.parse.quote(f"{name} {hint}".strip())).get("query", {}).get("search", [])]
    norm = lambda x: re.sub(r"[^a-z0-9 ]", "", x.lower())
    for title in sorted(hits, key=lambda t: -difflib.SequenceMatcher(None, norm(name), norm(t)).ratio()):
        found = summary(title)
        if found:
            return found
    return {}


def tv(lists, old):
    """Posters, years and links for my top TV lists, from TVmaze (free, no key). Looked up once per show."""
    known = {e["n"]: e for group in ("scripted", "unscripted") for e in old.get(group, []) if e.get("img")}
    def show(name):
        if name in known:
            return known[name]
        hits = getjson("https://api.tvmaze.com/search/shows?q=" + urllib.parse.quote(name))
        time.sleep(0.6)  # TVmaze allows about 20 requests every 10 seconds
        if not hits:
            return {"n": name}
        s = hits[0]["show"]
        return {"n": name, "y": (s.get("premiered") or "")[:4], "img": (s.get("image") or {}).get("medium", ""), "url": s.get("url", "")}
    return {group: [show(n) for n in lists.get(group, [])] for group in ("scripted", "unscripted")}


def lb_poster(uri):
    """Poster from a film's Letterboxd page (its structured data names the official poster)."""
    try:
        page = http(uri).decode("utf-8", "replace")   # boxd.it short links redirect to the film page
    except Exception:
        return ""
    m = re.search(r'"image":"(https://a\.ltrbxd\.com/resized/[^"]+)"', page)
    return m.group(1) if m else ""


def lb_list(url):
    """Every film on a public Letterboxd list: [(short id, "Title (Year)")], following its pages."""
    out, page = [], 1
    while page <= 12:
        html_ = http(url.rstrip("/") + (f"/page/{page}/" if page > 1 else "/")).decode("utf-8", "replace")
        found = re.findall(r'data-item-full-display-name="([^"]*)"[^>]*?data-postered-identifier=\'\{&quot;lid&quot;:&quot;([A-Za-z0-9]+)&quot;', html_)
        out += [(lid, html.unescape(name)) for name, lid in found]
        if f"/page/{page + 1}/" not in html_ or not found:
            break
        page += 1
        time.sleep(2)
    return out


def lb_runtime(uri):
    """Runtime in minutes from a film's Letterboxd page, or 0 if it has none."""
    page = http(uri).decode("utf-8", "replace")
    m = re.search(r"(\d+)&nbsp;mins", page)
    return int(m.group(1)) if m else 0


def lb_film(uri):
    """Letterboxd average rating and poster from a film's page (for the random film picker)."""
    page = http(uri).decode("utf-8", "replace")
    avg = re.search(r'"ratingValue":\s*([0-9.]+)', page)
    img = re.search(r'"image":"(https://a\.ltrbxd\.com/resized/[^"]+)"', page)
    return {"avg": round(float(avg.group(1)), 2) if avg else None,
            "img": img.group(1).replace("-0-600-0-900-", "-0-230-0-345-") if img else ""}


def lb_rankings(groups, old):
    """Ryan's ranked Letterboxd lists, grouped as in manual.json, read straight from each list page."""
    cache = json.loads(LB_CACHE.read_text(encoding="utf-8")) if LB_CACHE.exists() else {}
    slugimg = cache.get("slugimg", {})
    prev = {l["url"]: l for g in (old.get("groups") or []) for l in g.get("lists", [])}
    out, looked = [], 0
    for g in groups:
        lists = []
        for label, url in g.get("lists", []):
            try:
                films, desc, title, page = [], "", "", 1
                while True:
                    html_ = http(url.rstrip("/") + ("/" if page == 1 else f"/page/{page}/")).decode("utf-8", "replace")
                    if page == 1:
                        m = re.search(r'<meta name="description" content="([^"]*)"', html_)
                        desc = html.unescape(m.group(1)) if m else ""
                        m = re.search(r'og:title" content="([^"]*)"', html_)
                        title = html.unescape(m.group(1)) if m else label
                    for li in re.finditer(r'<li class="posteritem[^"]*"([^>]*)>(.*?)</li>', html_, re.S):
                        r = re.search(r'data-owner-rating="(\d+)"', li.group(1))
                        name = re.search(r'data-item-name="([^"]*)"', li.group(2))
                        link = re.search(r'data-item-link="/film/([^/"]+)/"', li.group(2))
                        if name and link:
                            films.append([html.unescape(name.group(1)), link.group(1), int(r.group(1)) / 2 if r and r.group(1) != "0" else None])
                    if f'/page/{page + 1}/' not in html_:
                        break
                    page += 1
                    time.sleep(1)
                about = desc.split("About this list:", 1)[1] if "About this list:" in desc else ""
                rated = [f[2] for f in films if f[2]]
                for f in films[:3]:  # posters for the top three, looked up once and kept
                    if f[1] not in slugimg and looked < 60:
                        looked += 1
                        try:
                            slugimg[f[1]] = lb_film(f"https://letterboxd.com/film/{f[1]}/").get("img", "")
                        except Exception:
                            pass
                        time.sleep(1)
                lists.append({"label": label, "url": url, "title": title,
                              "completed": "Completed:" in about, "inProgress": "Completing:" in about,
                              "avg": round(sum(rated) / len(rated), 2) if rated else None, "n": len(films),
                              "films": films, "top": [slugimg.get(f[1], "") for f in films[:3]]})
            except Exception as e:
                warn(f"rankings: {label} ({e}); keeping previous")
                if url in prev:
                    lists.append(prev[url])
            time.sleep(1)
        out.append({"name": g["name"], "order": g.get("order", "rank"), "lists": lists})
    if not DRY:
        cache = json.loads(LB_CACHE.read_text(encoding="utf-8")) if LB_CACHE.exists() else {}
        cache["slugimg"] = slugimg
        LB_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=0, sort_keys=True) + "\n", encoding="utf-8")
    return {"groups": out}


def lb_csv(name):
    f = LB_DIR / name
    if not f.exists():
        return []
    with f.open(encoding="utf-8-sig") as fh:
        return [r for r in csv.DictReader(fh) if r.get("Name")]


def letterboxd(user, old, pinned_top=(), fav_directors=(), wiki_titles=None, lists=(), runtime_batch=200, info_batch=350, hours_ref=None):
    fkey = lambda t, y: f"{t}|{y or ''}"
    cache = json.loads(LB_CACHE.read_text(encoding="utf-8")) if LB_CACHE.exists() else {}
    diary = cache.get("diary") or {f'{fkey(e["t"], e.get("y"))}|{e.get("d")}': e for e in old.get("history", [])}
    films = {}   # every film ever watched: key -> {t, y, uri}

    for r in lb_csv("watched.csv"):
        y = num(r.get("Year"), int)
        films.setdefault(fkey(r["Name"], y), {"t": r["Name"], "y": y, "uri": r.get("Letterboxd URI", "")})
    ratings = {}
    for r in lb_csv("ratings.csv"):
        y = num(r.get("Year"), int)
        ratings[fkey(r["Name"], y)] = (num(r.get("Rating")) or 0, r.get("Date") or "")
        films.setdefault(fkey(r["Name"], y), {"t": r["Name"], "y": y, "uri": r.get("Letterboxd URI", "")})
    for r in lb_csv("diary.csv"):
        y = num(r.get("Year"), int)
        e = {"t": r["Name"], "y": y, "d": r.get("Watched Date") or r.get("Date") or "", "r": num(r.get("Rating"))}
        diary.setdefault(f'{fkey(e["t"], y)}|{e["d"]}', e)

    root = ET.fromstring(http(f"https://letterboxd.com/{urllib.parse.quote(user)}/rss/"))
    for it in root.iter("item"):
        title = it.findtext("lb:filmTitle", namespaces=LB)
        if not title:  # lists and other non-diary items
            continue
        poster = re.search(r'<img src="([^"]+)"', it.findtext("description") or "")
        e = {"t": title, "y": num(it.findtext("lb:filmYear", namespaces=LB), int),
             "d": it.findtext("lb:watchedDate", namespaces=LB) or "",
             "r": num(it.findtext("lb:memberRating", namespaces=LB)),
             "poster": poster.group(1) if poster else "", "url": (it.findtext("link") or "").strip()}
        k = f'{fkey(e["t"], e["y"])}|{e["d"]}'
        diary[k] = {**diary.get(k, {}), **{a: b for a, b in e.items() if b not in (None, "")}}

    for e in diary.values():
        films.setdefault(fkey(e["t"], e.get("y")), {"t": e["t"], "y": e.get("y"), "uri": ""})

    entries = sorted(diary.values(), key=lambda e: e.get("d") or "", reverse=True)
    per_year = {}
    for e in entries:
        if str(e.get("d"))[:4].isdigit():
            per_year[e["d"][:4]] = per_year.get(e["d"][:4], 0) + 1
    this_year = {fkey(e["t"], e.get("y")) for e in entries if str(e.get("d")).startswith(str(YEAR))}

    # Top 10: films pinned in manual.json first, then highest rated (ties: watched more often, then rated more recently).
    logs = {}
    for e in entries:
        logs[fkey(e["t"], e.get("y"))] = logs.get(fkey(e["t"], e.get("y")), 0) + 1
    for e in entries:
        if e.get("r") and fkey(e["t"], e.get("y")) not in ratings:
            ratings[fkey(e["t"], e.get("y"))] = (e["r"], e.get("d") or "")
    by_title = {f["t"].lower(): k for k, f in films.items()}
    pinned = [by_title[t.lower()] for t in pinned_top if t.lower() in by_title]
    ranked = sorted(ratings, key=lambda k: (ratings[k][0], logs.get(k, 0), ratings[k][1]), reverse=True)
    top_keys = list(dict.fromkeys(pinned + ranked))[:10]
    # The export's boxd.it short links open each film's Letterboxd page.
    film_out = lambda k: {"t": films[k]["t"], "y": films[k]["y"], "url": films[k]["uri"] if films[k]["uri"].startswith("https://") else ""}

    # Posters for the top 10 and photos of favourite directors: looked up once, then kept.
    posters, people = cache.get("posters", {}), cache.get("people", {})
    for k in top_keys:
        uri = films[k]["uri"]
        if uri.startswith("https://") and not posters.get(uri):
            posters[uri] = lb_poster(uri)   # an empty result is retried on the next run
            time.sleep(3)
    for name in fav_directors:
        if name not in people:
            try:
                people[name] = wiki_picture((wiki_titles or {}).get(name, name), "film director", must="film")
            except Exception as e:
                warn(f"films: no photo for {name} yet ({e})")

    # List progress: films on each list matched to my watched films by Letterboxd short id.
    seen_ids = {f["uri"].rstrip("/").rsplit("/", 1)[-1] for f in films.values() if f["uri"].startswith("https://boxd.it/")}
    old_lists = {l.get("name"): l for l in old.get("lists", [])}
    list_out = []
    for spec in lists:
        try:
            items = lb_list(spec["url"])
            if not items:
                raise ValueError("no films found")
            list_out.append({"name": spec["name"], "url": spec["url"], "total": len(items),
                             "seen": sum(1 for lid, _ in items if lid in seen_ids)})
        except Exception as e:
            warn(f"films: list {spec.get('name')}: {e} (keeping previous numbers)")
            if spec.get("name") in old_lists:
                list_out.append(old_lists[spec["name"]])

    # Hours watched: runtimes are looked up a batch at a time and kept, so the total fills in over a few runs.
    runtimes = cache.get("runtimes", {})
    todo = [f["uri"] for f in films.values() if f["uri"].startswith("https://") and f["uri"] not in runtimes][:runtime_batch]
    for uri in todo:
        try:
            runtimes[uri] = lb_runtime(uri)
        except Exception as e:
            warn(f"films: runtime lookup stopped ({e}); will continue next run")
            break
        time.sleep(2)
    # Random film picker: Letterboxd average and poster for every watched film, looked up in batches and kept.
    info = cache.get("info", {})
    todo = [f["uri"] for f in films.values() if f["uri"].startswith("https://") and f["uri"] not in info][:info_batch]
    for uri in todo:
        try:
            info[uri] = lb_film(uri)
        except Exception as e:
            warn(f"films: average-rating lookup stopped ({e}); will continue next run")
            break
        time.sleep(1.5)
    pool = []
    for k, f in films.items():
        i = info.get(f["uri"])
        if i:
            r = ratings.get(k, (None,))[0]
            pool.append([f["t"], f["y"], r or None, i.get("avg"), i.get("img", ""), f["uri"]])
    timed = [runtimes[f["uri"]] for f in films.values() if runtimes.get(f["uri"])]
    untimed = sum(1 for f in films.values() if f["uri"] not in runtimes)
    minutes = sum(timed) + (round(sum(timed) / len(timed)) * untimed if timed else 0)
    # Exact hours: Letterboxd's stats page (read by hand, in manual.json films.hoursRef) is the anchor;
    # films logged after it add their own runtime (or the average runtime until it's looked up).
    hours_exact = False
    if hours_ref and hours_ref.get("hours"):
        base = cache.get("hoursBase") or {}
        if base.get("asOf") != hours_ref.get("asOf"):
            base = {"asOf": hours_ref.get("asOf"), "keys": sorted(films)}
        cache["hoursBase"] = base
        avg_rt = round(sum(timed) / len(timed)) if timed else 105
        known = set(base["keys"])
        extra = sum(runtimes.get(f["uri"]) or avg_rt for k, f in films.items() if k not in known)
        minutes, hours_exact = hours_ref["hours"] * 60 + extra, True

    if not DRY:
        LB_CACHE.parent.mkdir(exist_ok=True)
        LB_CACHE.write_text(json.dumps({**cache, "diary": diary, "posters": posters, "people": people, "runtimes": runtimes, "info": info},
                                       ensure_ascii=False, indent=0, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "export": bool(lb_csv("watched.csv")),
        "total": len(films),
        "rated": len([v for v in ratings.values() if v[0]]),
        "avgRating": round(sum(v[0] for v in ratings.values() if v[0]) / max(1, len([v for v in ratings.values() if v[0]])), 2),
        "fiveStars": len([v for v in ratings.values() if v[0] == 5]),
        "thisYear": len(this_year),
        "perYear": per_year,
        "hours": round(minutes / 60) if (timed or hours_exact) else None,
        "hoursEstimated": bool(untimed) and not hours_exact,
        "lists": list_out,
        "pool": pool,
        "top": [{**film_out(k), "r": ratings.get(k, (None,))[0], "poster": posters.get(films[k]["uri"], "")} for k in top_keys],
        "directors": [{"n": n, **people.get(n, {})} for n in fav_directors],
        "recent": [{"t": e["t"], "y": e.get("y"), "d": e.get("d"), "r": e.get("r"), "poster": e.get("poster", ""), "url": e.get("url", "")} for e in entries[:8]],
    }


# ---------- Goodreads: shelf RSS feeds (the link carries a personal key) ----------
def goodreads(feed, old):
    """feed is the RSS link copied from your Goodreads "My Books" page."""
    parts = urllib.parse.urlparse(feed)
    if "list_rss" not in parts.path:
        raise RuntimeError("goodreads_rss should be the RSS link from your My Books page (it contains list_rss)")
    query = {k: v for k, v in urllib.parse.parse_qsl(parts.query) if k != "shelf"}

    def shelf(name):
        url = parts._replace(query=urllib.parse.urlencode({**query, "shelf": name})).geturl()
        root = ET.fromstring(http(url))
        for it in root.iter("item"):
            read_at = (it.findtext("user_read_at") or "").strip()
            try:
                d = parsedate_to_datetime(read_at).date().isoformat() if read_at else ""
            except (TypeError, ValueError):
                d = ""
            yield {"t": (it.findtext("title") or "").strip(), "a": (it.findtext("author_name") or "").strip(),
                   "r": num(it.findtext("user_rating"), int) or None, "d": d,
                   "cover": it.findtext("book_large_image_url") or it.findtext("book_image_url") or "",
                   "url": it.findtext("link") or ""}

    key = lambda e: f'{e["t"]}|{e["a"]}'
    hist = {key(e): e for e in old.get("history", [])}
    for e in shelf("read"):
        hist[key(e)] = e
    return {"history": sorted(hist.values(), key=lambda e: e.get("d") or "", reverse=True),
            "current": list(shelf("currently-reading"))}


GOODREADS_CSV = IMPORTS / "goodreads" / "goodreads_library_export.csv"


GR_STAR = {"active": 1, "75pct": .75, "50pct": .5, "25pct": .25, "inactive": 0}


def _gr_widget(path, params):
    url = "https://www.goodreads.com/review/" + path + "?" + urllib.parse.urlencode(params)
    js = http(url, headers={"User-Agent": "Mozilla/5.0"}).decode("utf-8", "replace")
    # The widget is a JavaScript string; undo its escaping to get the HTML back.
    m = re.search(r"var widget_code = '(.*?)';\s*var widget_div", js, re.S) or re.search(r"var widget_code = '(.*)'", js, re.S)
    body = m.group(1) if m else js
    body = body.replace("\\/", "/").replace('\\"', '"').replace("\\n", "\n").replace("\\'", "'")
    return body


def _gr_cover(src):
    # Ask Goodreads for a bigger cover than the widget's thumbnail.
    return re.sub(r"\._S[XY]\d+_", "._SY400_", src or "")


def _gr_shelf(uid, shelf, order, wid, n=200):
    body = _gr_widget(f"custom_widget/{uid}.shelf", {
        "cover_position": "left", "cover_size": "medium", "num_books": n, "order": order, "shelf": shelf,
        "show_author": 1, "show_cover": 1, "show_rating": 1, "show_review": 0, "show_tags": 0, "show_title": 1,
        "sort": "date_added", "widget_id": wid})
    out = []
    for blk in body.split('gr_custom_each_container')[1:]:
        rid = re.search(r"review/show/(\d+)", blk)
        title = re.search(r'<a title="([^"]*)"', blk)
        if not (rid and title):
            continue
        img = re.search(r'<img alt="[^"]*" border="0" src="([^"]+)"', blk)
        author = re.search(r'author/show/[^"]*">([^<]*)</a>', blk)
        stars = [GR_STAR.get(x, 0) for x in re.findall(r"gr_flat_red_star_(\w+)\.png", blk)]
        out.append({"id": rid.group(1), "t": html.unescape(title.group(1)), "a": html.unescape(author.group(1)) if author else "",
                    "cover": _gr_cover(img.group(1) if img else ""), "r": round(sum(stars) * 4) / 4 or None,
                    "url": f"https://www.goodreads.com/review/show/{rid.group(1)}"})
    return out


def goodreads_challenge(url):
    """This year's Reading Challenge from its public page: books read, goal, and the books counted."""
    page = http(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"}).decode("utf-8", "replace")  # plain Accept gets the full page
    m = re.search(r"read\s+(\d+)\s+of\s+(\d+)\s+books?", page)
    if not m:
        raise RuntimeError("Goodreads challenge page had no progress line")
    year = re.search(r"(\d{4}) reading challenge", page, re.I)
    books = []
    for b in re.finditer(r'<a[^>]*href="(/book/show/[^"]+)"[^>]*>\s*<img alt="([^"]+) by ([^"]+)" title="[^"]*" class="bookCover" src="([^"]+)"', page):
        books.append({"t": html.unescape(b.group(2)), "a": html.unescape(b.group(3)), "url": "https://www.goodreads.com" + b.group(1), "cover": b.group(4)})
    return {"year": int(year.group(1)) if year else dt.date.today().year, "read": int(m.group(1)), "goal": int(m.group(2)), "url": url, "books": books}


def goodreads_widgets(uid, old):
    """Read the public Goodreads widgets (the embed codes on Goodreads → Widgets): no login or key."""
    uid = re.sub(r"\D", "", str(uid))
    newest = _gr_shelf(uid, "read", "d", 11)
    if not newest:
        raise RuntimeError("Goodreads widget returned no books")
    oldest = _gr_shelf(uid, "read", "a", 12)
    ids = {b["id"] for b in newest} | {b["id"] for b in oldest}
    # Each widget call returns at most 100 books: newest-first plus oldest-first covers up to 200.
    total = len(ids) if (len(newest) < 100 or {b["id"] for b in newest} & {b["id"] for b in oldest}) else None
    current = _gr_shelf(uid, "currently-reading", "d", 13, 20)
    body = _gr_widget(f"grid_widget/{uid}.favorites", {"cover_size": "medium", "num_books": 20, "order": "d", "shelf": "read", "sort": "rating", "widget_id": 14})
    favs = []
    for title, kind, ref, img in re.findall(r'<a title="([^"]*)" rel="nofollow" href="https://www.goodreads.com/(review|book)/show/([^"?]+)[^"]*"><img alt="[^"]*" border="0" src="([^"]+)"', body):
        name = re.sub(r"\s*\([^)]*#\d+(\.\d+)?\)$", "", html.unescape(title))  # drop "(Series, #12)"
        favs.append({"t": name, "full": html.unescape(title), "url": f"https://www.goodreads.com/{kind}/show/{ref}", "cover": _gr_cover(img)})
    rated = [b["r"] for b in newest + [b for b in oldest if b["id"] not in {x["id"] for x in newest}] if b["r"]]
    return {"source": "widgets", "total": total, "totalAtLeast": len(ids), "avg": round(sum(rated) / len(rated), 2) if rated else None,
            "recent": newest[:12], "current": current, "favorites": favs}


def _bgg_widget(user, show, n):
    url = "https://boardgamegeek.com/jswidget.php?" + urllib.parse.urlencode({
        "username": user, "numitems": n, "header": 0, "text": "title", "images": "medium", "show": show,
        "imagesonly": 1, "imagepos": "right", "domains[]": "boardgame"})
    body = http(url, headers={"User-Agent": "Mozilla/5.0"}).decode("utf-8", "replace")
    body = body.replace('\\"', '"').replace("\\'", "'").replace("\\/", "/")
    out, seen = [], set()
    for blk in body.split('class="BGGitem"')[1:]:
        link = re.search(r'href="(https://boardgamegeek.com/boardgame/(\d+)/[^"?]+)', blk)
        name = re.search(r'utm_medium=gamelink[^"]*"\s*>([^<]+)</a>', blk)
        img = re.search(r'srcset="[^"]*?,\s*(https://cf.geekdo-images.com/[^"\s]+)\s+2x', blk) or re.search(r'src="(https://cf.geekdo-images.com/[^"]+)"', blk)
        if not (link and name) or link.group(2) in seen:
            continue
        seen.add(link.group(2))
        out.append({"id": link.group(2), "n": html.unescape(name.group(1).strip()), "url": link.group(1),
                    "img": img.group(1) if img else ""})
    return out


def bgg_widgets(user, old):
    """Read the public BoardGameGeek widgets (Top 10 and collection): no API token needed."""
    top = _bgg_widget(user, "top10", 10)
    games = {}
    for _ in range(3):  # the random widget returns the whole collection when asked for more than it holds
        for g in _bgg_widget(user, "random", 200):
            games[g["id"]] = g
    for g in top:  # Top 10 games are ones played even when not marked Owned
        games.setdefault(g["id"], g)
    for i in range(30):  # small draws sometimes reach games the large draw misses (BGG caches each URL)
        for g in _bgg_widget(user, "random", 5 + i % 7):
            games.setdefault(g["id"], g)
    if not top and not games:
        raise RuntimeError("BGG widget returned no games")
    try:
        recent = _bgg_widget(user, "recentplays", 3)
    except Exception as e:
        print("BGG recent plays:", e); recent = (old or {}).get("recent", [])
    return {"source": "widgets", "top10": top, "recent": recent,
            "collection": sorted(games.values(), key=lambda g: g["n"].lower())}


def goodreads_csv(old):
    """Read the file from Goodreads → My Books → Import and export → Export library."""
    clean = lambda s: re.sub(r'^="?|"$', "", (s or "").strip())  # ISBNs come as ="978..."
    hist, current = [], []
    with GOODREADS_CSV.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            shelf = row.get("Exclusive Shelf", "")
            if shelf not in ("read", "currently-reading"):
                continue
            isbn = clean(row.get("ISBN13")) or clean(row.get("ISBN"))
            e = {"t": row.get("Title", "").strip(), "a": row.get("Author", "").strip(),
                 "r": num(row.get("My Rating"), int) or None,
                 "d": (row.get("Date Read") or "").strip().replace("/", "-"),
                 "cover": f"https://covers.openlibrary.org/b/isbn/{isbn}-M.jpg?default=false" if isbn else "",
                 "url": f"https://www.goodreads.com/book/show/{row['Book Id']}" if row.get("Book Id") else ""}
            (hist if shelf == "read" else current).append(e)
    return {"history": sorted(hist, key=lambda e: e["d"], reverse=True), "current": current}


# ---------- Strava: official API (every activity type) ----------
SHORT_NAMES = {"HighIntensityIntervalTraining": "HIIT", "StandUpPaddling": "Paddleboarding"}


def sport_label(t):
    """'TrailRun' -> 'Trail run', 'WeightTraining' -> 'Weight training', 'EBikeRide' -> 'E-bike ride'."""
    if t in SHORT_NAMES:
        return SHORT_NAMES[t]
    words = re.findall(r"[A-Z][a-z]*|[a-z]+|\d+", t.replace("EBike", "Ebike")) or [t]
    text = " ".join(w.lower() for w in words)
    return (text[:1].upper() + text[1:]).replace("Ebike", "E-bike").replace("ebike", "e-bike")


def strava(old):
    cid, secret, refresh = (os.environ.get(k) for k in ("STRAVA_CLIENT_ID", "STRAVA_CLIENT_SECRET", "STRAVA_REFRESH_TOKEN"))
    tok = getjson("https://www.strava.com/oauth/token", data={
        "client_id": cid, "client_secret": secret, "grant_type": "refresh_token", "refresh_token": refresh})
    save_rotated("STRAVA_REFRESH_TOKEN", tok.get("refresh_token"))
    auth = {"Authorization": f"Bearer {tok['access_token']}"}
    api = "https://www.strava.com/api/v3"

    # 100 days before New Year, so the Fitness line is warmed up by January.
    # ...and at least a full year back, for the "Past Year, by Sport" tiles.
    year_ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=365)
    after = min(int(dt.datetime(YEAR, 1, 1, tzinfo=dt.timezone.utc).timestamp()) - 100 * 86400, int(year_ago.timestamp()))
    acts, page = [], 1
    while True:
        batch = getjson(f"{api}/athlete/activities?after={after}&per_page=200&page={page}", headers=auth)
        acts += batch
        if len(batch) < 200:
            break
        page += 1
    year = [a for a in acts if a.get("start_date_local", "").startswith(str(YEAR))]

    hours, km, sports, msports = [0.0] * 12, [0.0] * 12, {}, [{} for _ in range(12)]
    for a in year:
        m = int(a["start_date_local"][5:7]) - 1
        h, d = a.get("moving_time", 0) / 3600, a.get("distance", 0) / 1000
        hours[m] += h
        km[m] += d
        lbl = sport_label(a.get("sport_type") or a.get("type") or "Workout")
        msports[m][lbl] = msports[m].get(lbl, 0) + h

    # sport tiles: the past 365 days, so January isn't empty
    cutoff = year_ago.strftime("%Y-%m-%dT%H:%M:%S")
    for a in acts:
        if (a.get("start_date") or "") < cutoff:
            continue
        h, d = a.get("moving_time", 0) / 3600, a.get("distance", 0) / 1000
        s = sports.setdefault(sport_label(a.get("sport_type") or a.get("type") or "Workout"), {"n": 0, "h": 0.0, "km": 0.0, "raw": a.get("sport_type") or a.get("type") or ""})
        s["n"] += 1; s["h"] += h; s["km"] += d

    def duration(sec):
        h, m = divmod(round(sec / 60), 60)
        return (f"{h}h {m:02d}m" if m else f"{h}h") if h else f"{m} min"

    def pace(a):
        miles = a.get("distance", 0) / 1609.344
        if not miles or (a.get("sport_type") or a.get("type")) not in ("Run", "TrailRun", "VirtualRun", "Walk", "Hike"):
            return ""
        s = a["moving_time"] / miles
        return f"{int(s // 60)}:{int(s % 60):02d}/mi"

    # Latest activities, even from last year if this year is quiet so far.
    latest = sorted(acts, key=lambda a: a["start_date_local"], reverse=True)[:6]
    if len(latest) < 6:
        latest = getjson(f"{api}/athlete/activities?per_page=6", headers=auth)

    # Calories are only in each activity's full record: read up to 60 a run, newest first, and keep them.
    cal = json.loads(STRAVA_CAL.read_text(encoding="utf-8")) if STRAVA_CAL.exists() else {}
    need = [a for a in sorted(year, key=lambda a: a["start_date_local"], reverse=True) if str(a["id"]) not in cal]
    for a in [a for a in latest if str(a["id"]) not in cal] + need[:60]:
        if str(a["id"]) in cal:
            continue
        try:
            cal[str(a["id"])] = round(getjson(f"{api}/activities/{a['id']}", headers=auth).get("calories") or 0)
        except Exception as e:
            warn(f"strava calories: stopped ({e}); will continue next run")
            break
    if not DRY:
        STRAVA_CAL.parent.mkdir(exist_ok=True)
        STRAVA_CAL.write_text(json.dumps(cal, separators=(",", ":")) + "\n", encoding="utf-8")
    calories = lambda a: cal.get(str(a["id"]), 0)
    cal_months = [0] * 12
    for a in year:
        cal_months[int(a["start_date_local"][5:7]) - 1] += cal.get(str(a["id"]), 0)

    out = {
        "year": YEAR,
        "months": [round(h, 1) for h in hours],
        "monthsKm": [round(k, 1) for k in km],
        "monthSports": [sorted(([k, round(v, 1)] for k, v in ms.items() if v >= 0.05), key=lambda r: -r[1]) for ms in msports],
        "count": len(year),
        "calories": sum(cal_months), "calMonths": cal_months,
        "calCover": [sum(1 for a in year if str(a["id"]) in cal), len(year)],
        "hours": round(sum(hours)),
        "ytdKm": round(sum(km)),
        "sports": sorted(([k, v["n"], round(v["h"], 1), round(v["km"]), v["raw"]] for k, v in sports.items()), key=lambda r: -r[2]),
        "recent": [{"id": a.get("id"), "name": a.get("name", "Activity"), "type": sport_label(a.get("sport_type") or a.get("type") or ""),
                    "d": a["start_date_local"][:10], "km": round(a.get("distance", 0) / 1000, 1),
                    "time": duration(a.get("moving_time", 0)), "pace": pace(a),
                    "hr": round(a["average_heartrate"]) if a.get("average_heartrate") else None,
                    "cal": calories(a) or None} for a in latest],
    }
    climbs = sorted((a for a in acts if (a.get("sport_type") or a.get("type")) in ("RockClimbing",)),
                    key=lambda a: a["start_date_local"], reverse=True)[:6]
    out["climbs"] = [{"name": a.get("name", "Climbing"), "d": a["start_date_local"][:10],
                      "time": duration(a.get("moving_time", 0))} for a in climbs]
    try:
        out.update(strava_effort(acts, auth, api, old, batch=0))  # zones chart removed: no heart-rate stream reads
    except Exception as e:  # effort, fitness and zones are extras; never break the rest
        warn(f"strava effort/zones: {e}")
        for k in ("weeks", "zones", "zonesCover"):
            if k in old:
                out[k] = old[k]
    try:
        me = getjson(f"{api}/athlete", headers=auth)
        stats = getjson(f"{api}/athletes/{me['id']}/stats", headers=auth)
        out["allTimeKm"] = round(sum(stats.get(k, {}).get("distance", 0) for k in ("all_run_totals", "all_ride_totals", "all_swim_totals")) / 1000)
    except Exception as e:  # all-time total is a nice-to-have
        warn(f"strava all-time total: {e}")
        if "allTimeKm" in old:
            out["allTimeKm"] = old["allTimeKm"]
    return out


def strava_effort(acts, auth, api, old, batch=40):
    """Weekly Relative Effort, an estimated Fitness line, and time in heart-rate zones.

    Strava's API has no Fitness number, so it is rebuilt the way Strava describes it: a 42-day
    weighted average of daily Relative Effort. Relative Effort comes from each activity's
    suffer_score when Strava provides it, otherwise from time in zones (minutes x zone number).
    Zones come from each activity's heart-rate stream, a few dozen activities per run, kept in a cache.
    """
    cache = json.loads(STRAVA_CACHE.read_text(encoding="utf-8")) if STRAVA_CACHE.exists() else {}
    bounds = None
    try:  # the athlete's own zones, if the token allows it
        z = getjson(f"{api}/athlete/zones", headers=auth).get("heart_rate", {}).get("zones", [])
        if len(z) == 5:
            bounds = [b["min"] for b in z[1:]]
    except Exception:
        pass
    if not bounds:  # otherwise standard percentages of the highest heart rate seen
        hrmax = max([a.get("max_heartrate") or 0 for a in acts] + [0]) or 190
        bounds = [round(hrmax * f) for f in (0.6, 0.7, 0.8, 0.9)]
    zone_of = lambda hr: sum(hr >= b for b in bounds)

    todo = [a for a in sorted(acts, key=lambda a: a["start_date_local"], reverse=True)
            if a.get("has_heartrate") and str(a["id"]) not in cache][:batch]
    for a in todo:
        try:
            st = getjson(f"{api}/activities/{a['id']}/streams?keys=heartrate,time&key_by_type=true", headers=auth)
        except Exception as e:
            warn(f"strava zones: stopped ({e}); will continue next run")
            break
        hr, t = st.get("heartrate", {}).get("data", []), st.get("time", {}).get("data", [])
        secs = [0] * 5
        for i in range(1, min(len(hr), len(t))):
            secs[zone_of(hr[i])] += min(t[i] - t[i - 1], 30)
        cache[str(a["id"])] = secs
    if not DRY:
        STRAVA_CACHE.parent.mkdir(exist_ok=True)
        STRAVA_CACHE.write_text(json.dumps(cache, separators=(",", ":")) + "\n", encoding="utf-8")

    def effort(a):
        if a.get("suffer_score"):
            return float(a["suffer_score"])
        z = cache.get(str(a["id"]))
        return sum(s / 60 * (i + 1) for i, s in enumerate(z)) / 2 if z else None

    daily, known, total = {}, 0, 0
    for a in acts:
        day = a["start_date_local"][:10]
        e = effort(a)
        total += 1
        if e is not None:
            known += 1
            daily[day] = daily.get(day, 0) + e
    start = dt.date(YEAR, 1, 1) - dt.timedelta(days=100)
    today = dt.date.today()
    fit, weeks, wk = 0.0, [], None
    d = start
    while d <= today:
        fit += (daily.get(d.isoformat(), 0) - fit) / 42
        if d.year == YEAR or (d.year == YEAR - 1 and d.isocalendar()[1] == dt.date(YEAR, 1, 1).isocalendar()[1]):
            monday = d - dt.timedelta(days=d.weekday())
            if wk is None or wk[0] != monday.isoformat():
                wk = [monday.isoformat(), 0.0, 0.0]
                weeks.append(wk)
            wk[1] += daily.get(d.isoformat(), 0)
            wk[2] = fit
        d += dt.timedelta(days=1)
    weeks = [[w[0], round(w[1]), round(w[2], 1)] for w in weeks if w[0][:4] == str(YEAR) or w is weeks[0]]

    zones = [0] * 5
    year_ids = [str(a["id"]) for a in acts if a.get("start_date_local", "").startswith(str(YEAR))]
    covered = 0
    for i in year_ids:
        if i in cache:
            covered += 1
            zones = [x + y for x, y in zip(zones, cache[i])]
    return {"weeks": weeks, "zones": [round(z / 3600, 1) for z in zones],
            "zonesCover": [covered, len([a for a in acts if a.get("start_date_local", "").startswith(str(YEAR)) and a.get("has_heartrate")])],
            "effortCover": [known, total]}


# ---------- Spotify: official API ----------
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def monthly_playlists(get, base_year, old):
    """Playlists named JAN..DEC (first year), then JAN1..DEC1 (next year), and so on."""
    try:
        # Needs the playlist-read-private permission (run scripts/get_token.py spotify again to grant it).
        found, url = [], "me/playlists?limit=50"
        while url:
            d = get(url)
            found += d.get("items", [])
            url = (d.get("next") or "").replace("https://api.spotify.com/v1/", "")
        out = []
        for pl in found:
            m = re.fullmatch(r"([A-Za-z]{3})(\d*)", (pl.get("name") or "").strip())
            if not m or m.group(1).upper() not in MONTHS or not pl.get("public", True):
                continue
            imgs = pl.get("images") or []
            out.append({"y": base_year + int(m.group(2) or 0), "m": MONTHS.index(m.group(1).upper()) + 1, "n": pl["name"],
                        "id": pl.get("id", ""), "img": (imgs[0] or {}).get("url", "") if imgs else ""})
        if out:
            return sorted(out, key=lambda x: (-x["y"], x["m"]))
        print("::warning::spotify playlists: none found (keeping previous list)")
    except Exception as e:
        print(f"::warning::spotify playlists: {e} (keeping previous list)")
    return old


def spotify(old, playlist_cfg=None):
    cid, secret, refresh = (os.environ.get(k) for k in ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REFRESH_TOKEN"))
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    tok = getjson("https://accounts.spotify.com/api/token",
                  data={"grant_type": "refresh_token", "refresh_token": refresh},
                  headers={"Authorization": f"Basic {basic}"})
    save_rotated("SPOTIFY_REFRESH_TOKEN", tok.get("refresh_token"))
    auth = {"Authorization": f"Bearer {tok['access_token']}"}
    get = lambda path: getjson(f"https://api.spotify.com/v1/{path}", headers=auth)
    pic = lambda imgs: (imgs[1] if len(imgs) > 1 else imgs[0])["url"] if imgs else ""

    artists = get("me/top/artists?time_range=medium_term&limit=20").get("items", [])
    tracks = get("me/top/tracks?time_range=medium_term&limit=10").get("items", [])
    genres = {}
    for a in artists:
        for g in a.get("genres", []):
            genres[g] = genres.get(g, 0) + 1
    # What I'm playing (needs user-read-currently-playing) or, failing that, the last thing I played.
    track_out = lambda t: {"n": t["name"], "a": ", ".join(x["name"] for x in t.get("artists", [])),
                           "img": pic(t.get("album", {}).get("images", [])), "url": t.get("external_urls", {}).get("spotify", "")}
    now = None
    try:
        cur = get("me/player/currently-playing")
        if cur and cur.get("is_playing") and (cur.get("item") or {}).get("type") == "track":
            now = {**track_out(cur["item"]), "playing": True,
                   "at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    except Exception:
        pass
    if not now:
        try:
            items = get("me/player/recently-played?limit=1").get("items", [])
            if items:
                now = {**track_out(items[0]["track"]), "playing": False, "at": items[0].get("played_at", "")}
        except Exception:
            now = old.get("now")
    playlists = old.get("playlists", [])
    if playlist_cfg:
        playlists = monthly_playlists(get, playlist_cfg.get("baseYear", 2020), playlists)
    return {
        "playlists": playlists,
        "now": now,
        "artists": [{"n": a["name"], "img": pic(a.get("images", [])), "url": a.get("external_urls", {}).get("spotify", "")}
                    for a in artists[:14]],
        "genres": sorted(genres.items(), key=lambda kv: -kv[1])[:6],
        "tracks": [{"n": t["name"], "a": ", ".join(x["name"] for x in t.get("artists", [])),
                    "img": pic(t.get("album", {}).get("images", [])), "url": t.get("external_urls", {}).get("spotify", "")}
                   for t in tracks],
    }


# ---------- Discogs: record collection (needs a personal access token) ----------
def discogs(user, old, hide_folders=()):
    auth = {"Authorization": f"Discogs token={os.environ['DISCOGS_TOKEN']}"}
    hidden = set()
    if hide_folders:  # leave out records filed in these Discogs folders (by name, any case)
        want = {f.strip().lower() for f in hide_folders}
        folders = getjson(f"https://api.discogs.com/users/{urllib.parse.quote(user)}/collection/folders", headers=auth).get("folders", [])
        hidden = {f["id"] for f in folders if f.get("name", "").strip().lower() in want}
    base = f"https://api.discogs.com/users/{urllib.parse.quote(user)}/collection/folders/0/releases"
    records, page = [], 1
    while True:
        d = getjson(f"{base}?per_page=100&page={page}&sort=added&sort_order=desc", headers=auth)
        records += d.get("releases", [])
        if page >= d.get("pagination", {}).get("pages", 1):
            break
        page += 1
        time.sleep(1.1)  # Discogs allows 60 requests a minute
    artist_name = lambda a: re.sub(r" \(\d+\)$", "", a["name"])  # "Prince (2)" -> "Prince"
    out, artists, formats, decades, genres = [], {}, {}, {}, {}
    for r in records:
        if r.get("folder_id") in hidden:
            continue
        b = r.get("basic_information", {})
        names = [artist_name(a) for a in b.get("artists", [])]
        fmt = (b.get("formats") or [{}])[0].get("name", "")
        year = b.get("year") or None
        for n in names:
            artists[n] = artists.get(n, 0) + 1
        if fmt:
            formats[fmt] = formats.get(fmt, 0) + 1
        for g in b.get("genres") or []:
            genres[g] = genres.get(g, 0) + 1
        if year:
            decades[f"{year // 10 * 10}s"] = decades.get(f"{year // 10 * 10}s", 0) + 1
        out.append({"t": b.get("title", ""), "a": ", ".join(names), "y": year, "f": fmt, "added": (r.get("date_added") or "")[:10],
                    "img": b.get("cover_image") or b.get("thumb") or "", "url": f"https://www.discogs.com/release/{b.get('id')}" if b.get("id") else ""})
    return {
        "count": len(out),
        "records": out,
        "artists": sorted(artists.items(), key=lambda kv: (-kv[1], kv[0]))[:8],
        "formats": sorted(formats.items(), key=lambda kv: -kv[1]),
        "decades": sorted(decades.items()),
        "genres": sorted(genres.items(), key=lambda kv: (-kv[1], kv[0])),
    }


# ---------- Video games: Brawl Stars, Clash Royale (Supercell APIs via RoyaleAPI's proxy), Fortnite ----------
# Supercell keys only work from listed IP addresses; RoyaleAPI's proxy has a fixed one (45.79.218.79) to list.
SUPERCELL = {"Brawl Stars": ("https://bsproxy.royaleapi.dev/v1/players/", "BRAWLSTARS_TOKEN"),
             "Clash Royale": ("https://proxy.royaleapi.dev/v1/players/", "CLASHROYALE_TOKEN")}


def videogames(games, old):
    out = {}
    for g in games:
        name = g.get("name", "")
        try:
            if name in SUPERCELL and g.get("tag") and os.environ.get(SUPERCELL[name][1]):
                base, key = SUPERCELL[name]
                tag = "#" + g["tag"].strip().lstrip("#").upper()
                p = getjson(base + urllib.parse.quote(tag), headers={"Authorization": f"Bearer {os.environ[key]}"})
                if name == "Brawl Stars":
                    stats = [["Trophies", p.get("trophies")], ["Best", p.get("highestTrophies")],
                             ["3v3 wins", p.get("3vs3Victories")], ["Brawlers", len(p.get("brawlers", []))]]
                else:
                    stats = [["Trophies", p.get("trophies")], ["Best", p.get("bestTrophies")],
                             ["Wins", p.get("wins")], ["Arena", (p.get("arena") or {}).get("name")]]
                out[name] = {"player": p.get("name", ""), "stats": [s for s in stats if s[1] not in (None, "")]}
            elif name == "Fortnite" and g.get("epic") and os.environ.get("FORTNITE_API_KEY"):
                d = getjson("https://fortnite-api.com/v2/stats/br/v2?name=" + urllib.parse.quote(g["epic"].strip()),
                            headers={"Authorization": os.environ["FORTNITE_API_KEY"]}).get("data", {})
                o = ((d.get("stats") or {}).get("all") or {}).get("overall") or {}
                stats = [["Wins", o.get("wins")], ["Win rate", f'{o["winRate"]:.1f}%' if o.get("winRate") is not None else None],
                         ["Kills", o.get("kills")], ["Matches", o.get("matches")]]
                out[name] = {"player": (d.get("account") or {}).get("name", ""), "stats": [s for s in stats if s[1] not in (None, "")]}
        except Exception as e:
            print(f"::warning::videogames: {name}: {e} (keeping previous data)")
            if name in old:
                out[name] = old[name]
    return out


# ---------- Sports: team records from ESPN's public scoreboard data ----------
def sports(teams, old):
    out, year = {}, dt.datetime.now(dt.timezone.utc).year
    for t in teams:
        try:
            team = getjson(f"https://site.api.espn.com/apis/site/v2/sports/{t['espn']}/teams/{t['id']}")["team"]
            items = (team.get("record") or {}).get("items") or []
            rec = next((i.get("summary") for i in items if i.get("type") == "total"), None)
            note = team.get("standingSummary") or ""
            if not rec:  # off-season: fall back to the last regular season's final record
                sport, league = t["espn"].split("/")
                for y in (year, year - 1):
                    try:
                        d = getjson(f"https://sports.core.api.espn.com/v2/sports/{sport}/leagues/{league}/seasons/{y}/types/2/teams/{team['id']}/record")
                        rec = next((i.get("summary") for i in d.get("items", []) if i.get("type") == "total"), None)
                        if rec:
                            note = f"{y} final record"
                            break
                    except Exception:
                        pass
            if rec:
                out[t["name"]] = {"record": rec, "note": note}
            elif t["name"] in old:
                out[t["name"]] = old[t["name"]]
        except Exception as e:
            print(f"::warning::sports: {t.get('name')}: {e} (keeping previous data)")
            if t.get("name") in old:
                out[t["name"]] = old[t["name"]]
    return out


# ---------- Concerts: artist photos from Spotify's public link previews ----------
def concerts(shows, old):
    """Artist photos from Spotify's public oEmbed."""
    out = {}
    for c in shows:
        url = c.get("spotify", "")
        if url in old:
            out[url] = dict(old[url])
            continue
        try:
            d = getjson("https://open.spotify.com/oembed?url=" + urllib.parse.quote(url, safe=""))
            out[url] = {"img": d.get("thumbnail_url", "")}
        except Exception as e:
            print(f"::warning::concerts: {c.get('artist')}: {e}")
    return out


# ---------- BoardGameGeek: XML API ----------
def bgg(user, old):
    """BoardGameGeek's XML API (needs the BGG_TOKEN secret): every game played or owned, and the full play log.
    The Top 10 still comes from the public widget, since the API has no personal top-10 list.
    Only game names, counts and dates are kept: never the names of the people played with."""
    old = old or {}
    auth = {"Authorization": f"Bearer {os.environ['BGG_TOKEN']}"}
    base = "https://boardgamegeek.com/xmlapi2"
    q = urllib.parse.quote(user)

    def xml(url):
        root = ET.fromstring(http(url, headers=auth, tries=8))
        if root.tag == "errors" or root.find("error") is not None:
            raise RuntimeError("BGG says: " + (" ".join(e.text or "" for e in root.iter("message")) or "error"))
        return root

    # 1. collection: played games and owned games (expansions left out)
    old_img = {g["id"]: g.get("img") for g in (old.get("collection") or []) + (old.get("top10") or []) if g.get("img")}
    games = {}
    for flt in ("",):  # the whole collection, like the widget used
        for it in xml(f"{base}/collection?username={q}&stats=1&excludesubtype=boardgameexpansion").iter("item"):
            gid = it.get("objectid"); st = it.find("status"); r = it.find("stats/rating")
            g = games.setdefault(gid, {"id": gid, "n": html.unescape(it.findtext("name") or ""),
                                       "url": f"https://boardgamegeek.com/boardgame/{gid}",
                                       "img": old_img.get(gid) or it.findtext("thumbnail") or "",
                                       "plays": num(it.findtext("numplays"), int) or 0,
                                       "rating": num(r.get("value")) if r is not None else None,
                                       "avg": round(num(r.find("average").get("value")) or 0, 1) or None if r is not None and r.find("average") is not None else None,
                                       "own": False})
            if st is not None and st.get("own") == "1":
                g["own"] = True
        time.sleep(2)  # BGG rate-limits
    if not games:
        raise RuntimeError("BGG returned an empty collection")

    # 2. play log, 100 plays a page, newest first
    plays = []
    try:
        page = 1
        while True:
            root = xml(f"{base}/plays?username={q}&subtype=boardgame&page={page}")
            batch = root.findall("play")
            for pl in batch:
                it = pl.find("item")
                if it is None:
                    continue
                plays.append({"d": pl.get("date") or "", "q": num(pl.get("quantity"), int) or 1,
                              "id": it.get("objectid"), "n": html.unescape(it.get("name") or "")})
            total = num(root.get("total"), int) or 0
            if not batch or page * 100 >= total or page >= 50:
                break
            page += 1; time.sleep(2)
    except Exception as e:
        print("BGG plays:", e)
        plays = None

    # games played = everything in the BGG collection; currently owned = games marked Own there
    print(f"BGG: {len(games)} games in collection, {sum(g['own'] for g in games.values())} marked owned, "
          f"{sum(1 for g in games.values() if g['plays'])} with logged plays")
    out = {"source": "api", "top10": [], "played": len(games), "owned": sum(1 for g in games.values() if g["own"]),
           "collection": sorted(games.values(), key=lambda g: g["n"].lower())}
    try:
        out["top10"] = _bgg_widget(user, "top10", 10)
    except Exception as e:
        print("BGG top 10 widget:", e); out["top10"] = old.get("top10", [])

    if plays is None:  # keep the last good play stats
        for k in ("recent",):
            if k in old: out[k] = old[k]
        return out

    names = {pl["id"]: pl["n"] for pl in plays}
    card = lambda gid: {"id": gid, "n": games.get(gid, {}).get("n") or names.get(gid, ""),
                        "url": f"https://boardgamegeek.com/boardgame/{gid}",
                        "img": games.get(gid, {}).get("img") or old_img.get(gid, "")}
    seen, recent = set(), []
    for pl in sorted(plays, key=lambda p: p["d"], reverse=True):
        if pl["id"] not in seen:
            seen.add(pl["id"]); recent.append(card(pl["id"]))
        if len(recent) == 3:
            break
    out["recent"] = recent
    return out


# ---------- LoopLog: the public views behind your rider passport page ----------
def looplog_connection(user):
    """Find LoopLog's database address and public (publishable) key in its own web app,
    so nothing is stored here and a key change on their side doesn't break the sync."""
    page = http(f"https://app.looplog.club/u/{urllib.parse.quote(user)}").decode("utf-8", "replace")
    chunks = list(dict.fromkeys(re.findall(r'/_next/static/chunks/[^"\']+\.js', page)))
    url = key = None
    for path in chunks[:60]:
        js = http("https://app.looplog.club" + path).decode("utf-8", "replace")
        url = url or (re.search(r"https://[a-z0-9]+\.supabase\.co", js) or [None])[0]
        key = key or (re.search(r"sb_publishable_[A-Za-z0-9_-]+", js) or [None])[0]
        if url and key:
            return url, key
    raise RuntimeError("couldn't find LoopLog's public data address in its web app")


def looplog(user, old):
    # passport_preview is what LoopLog itself serves to logged-out visitors of /u/<username>.
    base, key = looplog_connection(user)
    d = getjson(f"{base}/rest/v1/rpc/passport_preview", data=json.dumps({"p_username": user}).encode(),
                headers={"apikey": key, "Content-Type": "application/json", "Accept": "application/json"})
    if not d:
        raise RuntimeError(f"no public LoopLog passport for '{user}'")
    pics = dict(old.get("pics") or {})
    for t in d.get("top_rides") or []:
        name = t.get("name")
        if name and name not in pics:
            try:
                pics[name] = wiki_picture(name, f'{t.get("park_name") or ""} roller coaster', must="coaster|ride|attraction")
            except Exception as e:
                warn(f"coasters: no picture for {name} yet ({e})")
    grouped = {}
    for p in d.get("parks") or []:
        grouped.setdefault(p.get("country") or "Other", []).append(p["name"])
    return {
        "count": d.get("credits") or 0,
        "rides": d.get("rides") or 0,
        "top": [[t["name"], t.get("park_name") or "", t.get("rating")] for t in d.get("top_rides") or [] if t.get("name")],
        "pics": {t["name"]: pics.get(t["name"], {}) for t in d.get("top_rides") or [] if t.get("name")},
        "parks": {k: sorted(v) for k, v in sorted(grouped.items(), key=lambda kv: -len(kv[1]))},
    }


def main():
    manual = json.loads(MANUAL.read_text(encoding="utf-8"))
    acc = manual.get("accounts", {})
    auto = json.loads(AUTO.read_text(encoding="utf-8")) if AUTO.exists() else {}
    env = lambda *keys: all(os.environ.get(k) for k in keys)

    jobs = {
        "films": (acc.get("letterboxd"), lambda old: letterboxd(acc["letterboxd"].strip(), old, (manual.get("films") or {}).get("top10") or [], (manual.get("films") or {}).get("directors") or [], (manual.get("films") or {}).get("wikipedia") or {}, (manual.get("films") or {}).get("lists") or [], hours_ref=(manual.get("films") or {}).get("hoursRef"))),
        "bookchallenge": ((manual.get("books") or {}).get("challenge"), lambda old: goodreads_challenge(manual["books"]["challenge"])),
        "books": (acc.get("goodreads_profile"), lambda old: goodreads_widgets(re.search(r"/user/show/(\d+)", acc["goodreads_profile"]).group(1), old)),
        "activity": (env("STRAVA_CLIENT_ID", "STRAVA_CLIENT_SECRET", "STRAVA_REFRESH_TOKEN"), strava),
        "spotify": (env("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REFRESH_TOKEN"), lambda old: spotify(old, manual.get("spotify", {}).get("playlists"))),
        "tv": (manual.get("tv"), lambda old: tv(manual["tv"], old)),
        "records": (acc.get("discogs") and env("DISCOGS_TOKEN"), lambda old: discogs(acc["discogs"].strip(), old, (manual.get("records") or {}).get("hideFolders") or [])),
        "sports": (manual.get("sports", {}).get("teams"), lambda old: sports(manual["sports"]["teams"], old)),
        "concerts": (manual.get("concerts"), lambda old: concerts(manual["concerts"], old)),
        "videogames": (manual.get("videogames"), lambda old: videogames(manual["videogames"], old)),
        "rankings": ((manual.get("rankings") or {}).get("groups"), lambda old: lb_rankings(manual["rankings"]["groups"], old)),
        "games": (acc.get("bgg"), lambda old: bgg(acc["bgg"].strip(), old) if os.environ.get("BGG_TOKEN") else bgg_widgets(acc["bgg"].strip(), old)),
        "coasters": (acc.get("looplog"), lambda old: looplog(acc["looplog"].strip(), old)),
    }
    auto.pop("running", None)  # replaced by "activity" (all Strava sports)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for name, (ready, fetch) in jobs.items():
        if not ready:
            print(f"{name}: not set up yet, skipping")
            continue
        old = auto.get(name, {})
        try:
            new = fetch(old)
        except Exception as e:
            warn(f"{name}: {e} (keeping previous data)")
            continue
        changed = {k: v for k, v in old.items() if k != "synced"} != new
        # Only stamp when something changed, so the repo isn't committed to on every run.
        auto[name] = {**new, "synced": now if changed or "synced" not in old else old["synced"]}
        size = len(new.get("recent") if name == "films" else new.get("history") or new.get("list") or new.get("artists") or new.get("recent") or new.get("top") or [])
        print(f"{name}: ok ({size} items{', changed' if changed else ', no change'})")

    if DRY:
        print(json.dumps(auto, ensure_ascii=False, indent=1)[:3000])
    else:
        AUTO.write_text(json.dumps(auto, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
