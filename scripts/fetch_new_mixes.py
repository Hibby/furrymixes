#!/usr/bin/env python3
"""
Fetch new mixes from artist Mixcloud/SoundCloud pages listed in ARTISTS.md,
diff against what's already tracked under content/, and drop stub files for
anything new under content/uncategorised/, guessing an event/edition folder
structure where possible. Mixes with "demo" in the title/slug are treated as
event-less and filed under content/uncategorised/mixes/ instead, with the
mix's own title and upload date pre-filled.

The DJ's own description (the part before any "Tracklist" heading) is
written both into the front matter `description` field -- which feeds the
site's SEO/OG meta description automatically -- and into the visible page
body, so it's not lost to a human reading the page. Whatever follows a
"Tracklist" heading in the source is carried across verbatim into the
body's own "## Tracklist" section, whether it's a numbered list or a plain
sentence of artist names -- no reformatting is attempted either way. If no
tracklist heading is found, the old empty "1. \n2. \n3." placeholder is
used instead, same as before.

Usage:
    python3 scripts/fetch_new_mixes.py [--dry-run] [--artist "Name"]
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from taxonomy import Taxonomy
from artwork import CoverStore, HTTPClient, mixcloud_api_url, mixcloud_artwork, soundcloud_artwork, RateLimited

ROOT = Path(__file__).resolve().parent.parent
ARTISTS_MD = ROOT / "ARTISTS.md"
CONTENT = ROOT / "content"
EVENTS_DIR = CONTENT / "events"
ARTISTS_DIR = CONTENT / "artists"
UNCATEGORISED_DIR = CONTENT / "uncategorised"

USER_AGENT = "furrymixes-fetch-new-mixes/1.0 (+https://furrymix.es)"

DEMO_RE = re.compile(r"\bdemo\b", re.IGNORECASE)
TRACKLIST_HEADING_RE = re.compile(
    r"^\s*#{0,3}\s*tracklist\s*:?\s*$", re.IGNORECASE | re.MULTILINE
)


def is_demo(mix):
    return bool(DEMO_RE.search(f"{mix['name']} {mix['slug']}"))


VERBOSE = False
HTTP = HTTPClient()


def vlog(msg):
    if VERBOSE:
        print(f"      [v] {msg}")


def http_get(url, headers=None):
    vlog(f"GET {url}")
    return HTTP.read(url, max_bytes=8 * 1024 * 1024, headers={"User-Agent": USER_AGENT, **(headers or {})})


# Public show metadata is requested only through api.mixcloud.com.
PAGE_FETCH_DELAY = 0.5
MAX_CONSECUTIVE_FAILURES = 3


class PageFetchFailed(Exception):
    pass


def http_get_page_with_backoff(url):
    """Shared HTTP client provides pacing, bounded retries and Retry-After handling."""
    try:
        return http_get(url).decode("utf-8")
    except (urllib.error.URLError, TimeoutError, RateLimited) as exc:
        raise PageFetchFailed(str(exc)) from exc


def http_get_json(url, headers=None):
    return json.loads(http_get(url, headers))


def slugify(name):
    s = name.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


# ---------------------------------------------------------------------------
# ARTISTS.md parsing
# ---------------------------------------------------------------------------

def parse_artists_md():
    text = ARTISTS_MD.read_text()
    artists = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        name, platform, profile = cells[0], cells[1], cells[2]
        if name in ("Artist",) or set(name) == {"-"}:
            continue
        if platform not in ("Mixcloud", "SoundCloud"):
            continue
        # profile column may have trailing notes in parens, e.g.
        # "... (posted on Tazzle's account, B2B set)"
        m = re.search(r"https?://\S+", profile)
        if not m:
            continue
        url = m.group(0)
        artists.append({"name": name, "platform": platform, "profile_url": url})
    return artists


# ---------------------------------------------------------------------------
# Already-known embed URLs
# ---------------------------------------------------------------------------

def normalize_url(url):
    url = url.strip().rstrip("/")
    url = re.sub(r"^https?://(www\.)?", "https://", url)
    return url.lower()


def known_embed_urls():
    known = set()
    pattern = re.compile(r'embed:\s*\n\s*url:\s*"([^"]+)"')
    for md in CONTENT.rglob("*.md"):
        try:
            text = md.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        for m in pattern.finditer(text):
            known.add(normalize_url(m.group(1)))
    return known


# ---------------------------------------------------------------------------
# Description / tracklist splitting
# ---------------------------------------------------------------------------

def split_description_and_tracklist(full_text):
    """Splits on a 'Tracklist' heading (any casing, optional #/##/### and
    trailing colon). Everything before is the DJ's own description;
    everything after is kept verbatim as the tracklist section -- a
    numbered list stays a list, a sentence of names stays a sentence."""
    if not full_text:
        return "", ""
    match = TRACKLIST_HEADING_RE.search(full_text)
    if not match:
        return full_text.strip(), ""
    description = full_text[: match.start()].strip()
    tracklist = full_text[match.end():].strip()
    return description, tracklist


def resolve_description_and_tracklist(mix):
    """Returns (description, tracklist). Prefers an explicitly-fetched
    mix['tracklist'] (Mixcloud, returned by its show API --
    see fetch_mixcloud_extras). Otherwise falls back to splitting
    mix['description'] on a Tracklist heading, which is how SoundCloud
    DJs typically write it, combined into one description blob."""
    explicit_tracklist = mix.get("tracklist", "")
    if explicit_tracklist:
        return mix["description"].strip(), explicit_tracklist
    return split_description_and_tracklist(mix["description"])


# ---------------------------------------------------------------------------
# Mixcloud
# ---------------------------------------------------------------------------

def fetch_mixcloud_mixes(profile_url):
    m = re.search(r"mixcloud\.com/([^/]+)/?", profile_url)
    if not m:
        raise ValueError(f"Could not parse Mixcloud username from {profile_url}")
    username = m.group(1)
    mixes = []
    url = f"https://api.mixcloud.com/{username}/cloudcasts/?limit=50"
    while url:
        data = http_get_json(url)
        for item in data.get("data", []):
            mixes.append({
                "url": item["url"],
                "name": item.get("name", ""),
                "slug": item.get("slug", ""),
                "tags": [t["name"] for t in item.get("tags", [])],
                "created": item.get("created_time", "")[:10],
                # Mixcloud's list API doesn't return the show description --
                # left blank here and filled in later, per-mix, only for
                # mixes that turn out to be genuinely new (see
                # fetch_mixcloud_extras below), to avoid an extra page
                # fetch for every mix in an artist's whole history.
                "description": "",
                "artwork_url": mixcloud_artwork(item),
                "artwork_known": "pictures" in item,
            })
        url = data.get("paging", {}).get("next")
        if url:
            time.sleep(0.3)
    return mixes


def build_featuring_line(sections, shown=5):
    """Builds the same "Playing tracks by A, B, C and more." summary line
    Mixcloud shows on its own pages, from the API's per-track sections."""
    artists = []
    for section in sections or []:
        track = section.get("track") or {}
        name = (track.get("artist") or {}).get("name")
        if name and name not in artists:
            artists.append(name)
    if not artists:
        return ""
    line = "Playing tracks by " + ", ".join(artists[:shown])
    return line + (" and more." if len(artists) > shown else ".")


def fetch_mixcloud_extras(show_url):
    """Returns description, tracklist and artwork metadata for a Mixcloud show via Mixcloud's
    own public API (api.mixcloud.com/<user>/<slug>/), not the HTML page.

    The HTML pages sit behind a Cloudflare managed challenge ("Just a
    moment..." / cf-mitigated: challenge) that scripts can't pass, but the
    API isn't behind it -- it's the route Mixcloud intends scripts to use.
    The list endpoint used by fetch_mixcloud_mixes() omits descriptions,
    which is why this makes one extra per-show call, only for new mixes.

    Returns None if the call fails, so the caller skips writing a stub
    and retries next run."""
    api_url = mixcloud_api_url(show_url)
    try:
        data = json.loads(http_get_page_with_backoff(api_url))
    except (PageFetchFailed, json.JSONDecodeError) as exc:
        print(f"    ! couldn't fetch show details from API: {exc}", file=sys.stderr)
        return None

    description = html.unescape(data.get("description") or "").strip()
    tracklist = build_featuring_line(data.get("sections"))
    vlog(f"  API: description {len(description)} chars, "
         f"{len(data.get('sections') or [])} track section(s)")
    return dict(description=description, tracklist=tracklist,
                artwork_url=mixcloud_artwork(data), artwork_known=True)


# ---------------------------------------------------------------------------
# SoundCloud
# ---------------------------------------------------------------------------

_soundcloud_client_id_cache = None


def get_soundcloud_client_id(profile_url):
    global _soundcloud_client_id_cache
    if _soundcloud_client_id_cache:
        return _soundcloud_client_id_cache

    html = http_get(profile_url).decode("utf-8", errors="ignore")
    script_urls = re.findall(r'https://a-v2\.sndcdn\.com/assets/[^"\']+\.js', html)
    for script_url in script_urls:
        try:
            js = http_get(script_url).decode("utf-8", errors="ignore")
        except urllib.error.URLError:
            continue
        m = re.search(r'client_id:"([a-zA-Z0-9]+)"', js)
        if m:
            _soundcloud_client_id_cache = m.group(1)
            return _soundcloud_client_id_cache
    raise RuntimeError("Could not scrape a SoundCloud client_id")


def fetch_soundcloud_mixes(profile_url):
    client_id = get_soundcloud_client_id(profile_url)
    resolve_url = (
        "https://api-v2.soundcloud.com/resolve"
        f"?url={urllib.parse.quote(profile_url, safe='')}&client_id={client_id}"
    )
    user = http_get_json(resolve_url)
    user_id = user["id"]

    mixes = []
    url = (
        f"https://api-v2.soundcloud.com/users/{user_id}/tracks"
        f"?client_id={client_id}&limit=50"
    )
    while url:
        data = http_get_json(url)
        for item in data.get("collection", []):
            tags = []
            if item.get("genre"):
                tags.append(item["genre"])
            if item.get("tag_list"):
                # SoundCloud tag_list is space separated, quoted multi-word tags
                pairs = re.findall(r'"([^"]+)"|(\S+)', item["tag_list"])
                tags += [a or b for a, b in pairs if (a or b)]
            mixes.append({
                "url": item["permalink_url"],
                "name": item.get("title", ""),
                "slug": item.get("permalink", ""),
                "tags": tags,
                "created": (item.get("created_at") or "")[:10],
                "description": (item.get("description") or "").strip(),
                "artwork_url": soundcloud_artwork(item),
                "artwork_known": True,
            })
        url = data.get("next_href")
        if url:
            url += f"&client_id={client_id}"
            time.sleep(0.3)
    return mixes


# ---------------------------------------------------------------------------
# Artist field resolution
# ---------------------------------------------------------------------------

def known_artist_slugs():
    return {p.name for p in ARTISTS_DIR.iterdir() if p.is_dir()} if ARTISTS_DIR.exists() else set()


def resolve_artist_field(name, mix, artist_slugs):
    source = urllib.parse.urlsplit(mix["url"])
    account = source.path.strip("/").split("/", 1)[0].lower()
    duo = ["double-o-7", "otterloser", "otomiru"]
    if (source.hostname in ("mixcloud.com", "www.mixcloud.com")
            and account in ("otterloser", "otomirumusic")
            and set(duo) <= artist_slugs
            and re.search(r"\bdouble[\s-]+[o0][\s-]*7\b",
                          f"{mix['name']} {mix['slug']}", re.IGNORECASE)):
        return duo
    # Shared MeowMix / Px Mixcloud account (pixel_p1x3l): split by mix name,
    # keyed off the mix URL rather than the ARTISTS.md name text since that
    # name includes a parenthetical, e.g. "MeowMix (Kittz + Px duo)".
    if "pixel_p1x3l" in mix["url"].lower():
        text = f"{mix['name']} {mix['slug']}".lower()
        target = "meowmix" if "meowmix" in text else "px"
        if target in artist_slugs:
            return [target]
    slug = slugify(name)
    if slug in artist_slugs:
        return [slug]
    return [name]


# ---------------------------------------------------------------------------
# Event / edition guessing
# ---------------------------------------------------------------------------

def event_vocabulary():
    """{event_dir_name: [edition_dir_name, ...]} from content/events/*"""
    vocab = {}
    if not EVENTS_DIR.exists():
        return vocab
    for event_dir in EVENTS_DIR.iterdir():
        if not event_dir.is_dir():
            continue
        editions = [
            p.name for p in event_dir.iterdir()
            if p.is_dir() and (p / "_index.md").exists()
        ]
        vocab[event_dir.name] = editions
    return vocab


def guess_event_edition(mix, vocab):
    text = f"{mix['name']} {mix['slug']}".lower()
    for event_name, editions in vocab.items():
        needle = event_name.replace("-", " ")
        if event_name.lower() in text or needle in text:
            for edition in editions:
                edition_needle = edition.lower().replace("-", " ")
                if edition.lower() in text or edition_needle in text:
                    return event_name, edition
                year_m = re.search(r"(19|20)\d{2}", edition)
                if year_m and year_m.group(0) in text:
                    return event_name, edition
            year_m = re.search(r"(19|20)\d{2}", text)
            if year_m:
                return event_name, year_m.group(0)
            if mix["created"]:
                return event_name, mix["created"][:4]
            return event_name, "unknown-edition"
    return None, None


# ---------------------------------------------------------------------------
# Stub file writing
# ---------------------------------------------------------------------------

def yaml_list(values):
    return "[" + ", ".join(json.dumps(v) for v in values) + "]"


def build_stub(mix, artists, classification, title=""):
    genres = classification["genres"]
    Taxonomy().check_categories(genres, allow_empty=True)
    description, tracklist = resolve_description_and_tracklist(mix)

    front = "---\n"
    front += "embed:\n"
    front += f'  url: "{mix["url"]}"\n'
    front += f'date: {mix["created"] or ""}\n'
    front += f'artists: {yaml_list(artists)}\n'
    front += f'genres: {yaml_list(genres)}\n'
    front += f'original_genres: {yaml_list(mix["tags"])}\n'
    if not genres:
        front += 'genre_review_required: true\n'
    front += f'title: {json.dumps(title)}\n'
    front += "---\n\n"

    body = f"{description}\n\n" if description else "\n"
    if tracklist:
        body += "## Tracklist\n\n" + tracklist + "\n"
    else:
        body += "## Tracklist\n1. \n2. \n3. \n"

    return front + body


def target_path(subdir_parts, artist_slug_or_name):
    artist_part = slugify(artist_slug_or_name)
    base = UNCATEGORISED_DIR.joinpath(*subdir_parts)
    path = base / f"{artist_part}.md"
    n = 2
    while path.exists():
        path = base / f"{artist_part}-{n}.md"
        n += 1
    return path


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    global VERBOSE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print planned files without writing them")
    parser.add_argument("--artist", help="Only process this artist name (as written in ARTISTS.md)")
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Print requested metadata URLs",
    )
    args = parser.parse_args()
    VERBOSE = args.verbose

    artists = parse_artists_md()
    if args.artist:
        artists = [a for a in artists if a["name"].lower() == args.artist.lower()]
        if not artists:
            print(f"No artist named {args.artist!r} found in ARTISTS.md", file=sys.stderr)
            return 1

    known = known_embed_urls()
    artist_slugs = known_artist_slugs()
    vocab = event_vocabulary()
    taxonomy = Taxonomy()
    covers = CoverStore(ROOT, client=HTTP)

    created = 0
    consecutive_failures = 0
    metadata_blocked = False
    skipped_for_retry = 0
    for artist in artists:
        name, platform, profile_url = artist["name"], artist["platform"], artist["profile_url"]
        print(f"[{platform}] {name}: {profile_url}")
        try:
            if platform == "Mixcloud":
                mixes = fetch_mixcloud_mixes(profile_url)
            else:
                mixes = fetch_soundcloud_mixes(profile_url)
        except (urllib.error.URLError, RuntimeError, ValueError, KeyError, RateLimited) as exc:
            print(f"  ! failed to fetch: {exc}", file=sys.stderr)
            continue

        new_mixes = [m for m in mixes if normalize_url(m["url"]) not in known]
        print(f"  {len(mixes)} mixes found, {len(new_mixes)} new")

        for mix in new_mixes:
            classification = taxonomy.classify(mix["tags"], mix["url"])
            if classification["status"] != "eligible":
                print(f"  ~ {classification['status']} by policy: {mix['url']}")
                continue
            # Mixcloud never gives us description/tracklist up front --
            # fetch both together now, but only for mixes we're actually
            # about to write a file for.
            if platform == "Mixcloud" and not mix["description"] and "tracklist" not in mix:
                if metadata_blocked:
                    skipped_for_retry += 1
                    continue
                extras = fetch_mixcloud_extras(mix["url"])
                time.sleep(PAGE_FETCH_DELAY)
                if extras is None:
                    # Don't write a stub with a missing description: it
                    # would count as "known" and never be retried.
                    consecutive_failures += 1
                    skipped_for_retry += 1
                    print(f"  ~ skipped for now, will retry next run: {mix['url']}")
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        metadata_blocked = True
                        print(
                            f"  ! {consecutive_failures} page fetches failed in a row -- "
                            "pausing Mixcloud show metadata requests for the rest of this run",
                            file=sys.stderr,
                        )
                    continue
                consecutive_failures = 0
                # Preserve list-response artwork if details omit the pictures field.
                if not extras.get("artwork_url") and mix.get("artwork_url"):
                    extras["artwork_url"] = mix["artwork_url"]
                mix.update(extras)

            artist_credit = resolve_artist_field(name, mix, artist_slugs)

            if is_demo(mix):
                # Demo mixes aren't tied to an event; file them under
                # uncategorised/mixes/ (mirrors content/events/mixes/), with
                # the mix's own title and upload date rather than an event
                # guess.
                path = target_path(["mixes"], artist_credit[0])
                stub = build_stub(mix, artist_credit, classification, title=mix["name"])
            else:
                event, edition = guess_event_edition(mix, vocab)
                subdir = [event, edition] if event else ["_unsorted"]
                path = target_path(subdir, artist_credit[0])
                stub = build_stub(mix, artist_credit, classification)

            print(f"  -> {path.relative_to(ROOT)}  ({mix['url']})")
            print(f"     genres: {classification['genres']}; unresolved: {classification['unresolved']}")
            if not classification["genres"]:
                print("     ! genre review required; retained in staging")
            if args.dry_run:
                status, note = covers.ensure(path, mix["url"], artwork_url=mix.get("artwork_url"),
                                             artwork_known=mix.get("artwork_known", False), dry_run=True)
                print(f"     artwork {status}: {note}")
                continue

            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(stub)
            known.add(normalize_url(mix["url"]))
            created += 1
            # Cover retrieval is optional and must never roll back a valid imported set.
            try:
                status, note = covers.ensure(path, mix["url"], artwork_url=mix.get("artwork_url"),
                                             artwork_known=mix.get("artwork_known", False))
                print(f"     artwork {status}: {note}")
            except Exception as exc:
                print(f"     artwork failed (set retained): {exc}", file=sys.stderr)

    if not args.dry_run:
        covers.save()
        print(f"\nWrote {created} new stub file(s) under content/uncategorised/")
    if skipped_for_retry:
        print(
            f"Skipped {skipped_for_retry} Mixcloud mix(es) whose pages couldn't be "
            "fetched -- they'll be picked up automatically on the next run."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
