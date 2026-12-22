"""Fetch the latest GomiDev content and write data/content.json.

Run by .github/workflows/deploy.yml on a schedule; can also be run locally:
    pip install -r scripts/requirements.txt
    python scripts/update_content.py

Optional environment variables (set them as repository secrets):
    GITHUB_TOKEN     higher GitHub API rate limit (provided automatically in Actions)
    ITCH_API_KEY     itch.io API key -> lists your itch.io games with ASCII covers
    INSTAGRAM_TOKEN  Instagram API access token -> latest posts with ASCII previews
    TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET, TIKTOK_REFRESH_TOKEN
                     TikTok Display API credentials -> latest videos with ASCII previews
                     (get the refresh token once with scripts/tiktok_auth.py)
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from ascii_art import image_to_ascii  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.json"
OUTPUT = ROOT / "data" / "content.json"
LOGO_SRC = ROOT / "logo.png"
LOGO_OUT = ROOT / "assets" / "ascii" / "logo.txt"

USER_AGENT = "GomiDev-site-updater/1.0 (+https://github.com/Grojman/GomiDev)"
GAME_TOPICS = {"game", "videogame", "gamedev", "gomidev-game"}
WIP_TOPICS = {"wip", "in-development", "work-in-progress"}

LOGO_COLS = 56
THUMB_COLS = 48


def log(msg: str) -> None:
    print(f"[update] {msg}", flush=True)


def http_get(url: str, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read()


def http_json(url: str, headers: dict | None = None):
    return json.loads(http_get(url, headers))


def http_post_json(url: str, data: dict | None = None, json_body: dict | None = None, headers: dict | None = None):
    if json_body is not None:
        body, ctype = json.dumps(json_body).encode(), "application/json"
    else:
        body, ctype = urllib.parse.urlencode(data or {}).encode(), "application/x-www-form-urlencoded"
    req = urllib.request.Request(
        url, data=body, method="POST", headers={"User-Agent": USER_AGENT, "Content-Type": ctype, **(headers or {})}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def ascii_from_url(url: str | None, cols: int = THUMB_COLS) -> str | None:
    if not url:
        return None
    try:
        return image_to_ascii(http_get(url), cols=cols)
    except Exception as exc:  # a broken thumbnail should never break the whole sync
        log(f"  could not convert image {url}: {exc}")
        return None


def username(value: str | None, pattern: str) -> str | None:
    """Accept either a bare username or a full profile URL (e.g. https://gomidev.itch.io/)."""
    if not value:
        return None
    match = re.search(pattern, value)
    return match.group(1) if match else value.strip().strip("/@")


def norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


# --------------------------------------------------------------------------- sources


def github_headers() -> dict:
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_github_repos(cfg: dict) -> list[dict]:
    user = cfg["github"]["user"]
    headers = github_headers()
    repos, page = [], 1
    while True:
        batch = http_json(
            f"https://api.github.com/users/{user}/repos?per_page=100&page={page}&sort=pushed", headers
        )
        repos += batch
        if len(batch) < 100:
            break
        page += 1
    for repo in repos:
        if repo.get("has_pages") and not repo.get("fork"):
            repo["pages_url"] = fetch_pages_url(repo)
    return repos


def fetch_pages_url(repo: dict) -> str:
    """Live GitHub Pages URL of a repo (honours custom domains); falls back to the default github.io URL."""
    try:
        url = http_json(f"https://api.github.com/repos/{repo['full_name']}/pages", github_headers()).get("html_url")
        if url:
            return url
    except Exception as exc:  # 404 without a token with pages access: use the default URL
        if getattr(exc, "code", None) != 404:
            log(f"  could not fetch pages info for {repo['full_name']}: {exc}")
    owner = repo["owner"]["login"].lower()
    if repo["name"].lower() == f"{owner}.github.io":
        return f"https://{owner}.github.io/"
    return f"https://{owner}.github.io/{repo['name']}/"


def repo_entry(repo: dict) -> dict:
    topics = set(repo.get("topics") or [])
    return {
        "title": repo["name"],
        "repo": repo["name"],
        "repo_url": repo["html_url"],
        "website": repo.get("homepage") or None,
        "pages": pages if (pages := repo.get("pages_url")) and norm(pages) != norm(repo.get("homepage")) else None,
        "description": repo.get("description"),
        "language": repo.get("language"),
        "stars": repo.get("stargazers_count", 0),
        "status": "wip" if topics & WIP_TOPICS else "released",
        "updated": repo.get("pushed_at"),
        "topics": sorted(topics),
    }


def split_repos(cfg: dict, repos: list[dict]) -> tuple[list[dict], list[dict]]:
    gh = cfg["github"]
    exclude = {r.lower() for r in gh.get("exclude", [])}
    game_names = {r.lower() for r in gh.get("game_repos", [])}
    games, software = [], []
    for repo in repos:
        if repo.get("fork") or repo["name"].lower() in exclude:
            continue
        is_game = repo["name"].lower() in game_names or set(repo.get("topics") or []) & GAME_TOPICS
        (games if is_game else software).append(repo_entry(repo))
    return games, software


def fetch_itch_games(cfg: dict) -> list[dict]:
    key = os.environ.get("ITCH_API_KEY")
    if not key:
        log("itch.io: ITCH_API_KEY not set, skipping (manual entries in config.json still apply)")
        return []
    data = http_json(f"https://itch.io/api/1/{key}/my-games")
    games = []
    for g in data.get("games", []):
        games.append(
            {
                "title": g.get("title"),
                "itch": g.get("url"),
                "description": g.get("short_text"),
                "status": "released" if g.get("published") else "wip",
                "updated": g.get("published_at") or g.get("created_at"),
                "ascii": ascii_from_url(g.get("cover_url")),
            }
        )
    log(f"itch.io: {len(games)} games")
    return games


def fetch_itch_profile(cfg: dict) -> list[dict]:
    """Games shown on the public itch.io profile (own games and collaborations). Needs no API key."""
    user = username(cfg["itch"].get("user"), r"([\w-]+)\.itch\.io")
    if not user:
        log("itch.io profile: no user configured, skipping")
        return []
    page = http_get(f"https://{user}.itch.io/").decode("utf-8", "ignore")
    games = []
    for cell in re.split(r'<div[^>]*class="game_cell[ "]', page)[1:]:
        title = re.search(r'<a\b(?=[^>]*class="title game_link")[^>]*href="([^"]+)"[^>]*>([^<]+)</a>', cell)
        if not title:
            continue
        text = re.search(r'class="game_text"[^>]*>([^<]*)<', cell)
        cover = re.search(r'data-lazy_src="([^"]+)"', cell)
        games.append(
            {
                "title": html.unescape(title[2]).strip(),
                "url": html.unescape(title[1]),
                "description": (html.unescape(text[1]).strip() or None) if text else None,
                "ascii": cover[1] if cover else None,
            }
        )
    if not games:  # layout change or block page: keep the previous data
        raise RuntimeError("no games found on the itch.io profile page")
    games = games[: cfg["limits"].get("itch", 6)]
    for game in games:
        game["ascii"] = ascii_from_url(html.unescape(game["ascii"])) if game["ascii"] else None
    log(f"itch.io profile: {len(games)} games")
    return games


def resolve_youtube_channel(cfg: dict) -> str | None:
    yt = cfg["youtube"]
    if yt.get("channel_id"):
        return yt["channel_id"]
    handle = (yt.get("handle") or "").lstrip("@")
    if not handle:
        return None
    page = http_get(f"https://www.youtube.com/@{handle}", {"Accept-Language": "en"}).decode("utf-8", "ignore")
    match = re.search(r'"(?:channelId|externalId)":"(UC[\w-]{22})"', page)
    if not match:
        raise RuntimeError(f"could not resolve channel id for @{handle}; set youtube.channel_id in config.json")
    return match.group(1)


def fetch_youtube(cfg: dict) -> list[dict]:
    channel_id = resolve_youtube_channel(cfg)
    if not channel_id:
        log("youtube: no handle/channel_id configured, skipping")
        return []
    ns = {
        "a": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }
    root = ET.fromstring(http_get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"))
    videos = []
    for entry in root.findall("a:entry", ns)[: cfg["limits"]["youtube"]]:
        vid = entry.findtext("yt:videoId", namespaces=ns)
        videos.append(
            {
                "title": entry.findtext("a:title", namespaces=ns),
                "url": entry.find("a:link", ns).get("href"),
                "date": entry.findtext("a:published", namespaces=ns),
                "ascii": ascii_from_url(f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"),
            }
        )
    log(f"youtube: {len(videos)} videos")
    return videos


def fetch_instagram(cfg: dict) -> list[dict]:
    token = os.environ.get("INSTAGRAM_TOKEN")
    if not token:
        log("instagram: INSTAGRAM_TOKEN not set, skipping")
        return []
    fields = "caption,media_type,media_url,thumbnail_url,permalink,timestamp"
    query = urllib.parse.urlencode({"fields": fields, "limit": cfg["limits"]["instagram"], "access_token": token})
    data = http_json(f"https://graph.instagram.com/me/media?{query}")
    posts = []
    for p in data.get("data", []):
        image = p.get("thumbnail_url") if p.get("media_type") == "VIDEO" else p.get("media_url")
        caption = (p.get("caption") or "").strip().splitlines()
        posts.append(
            {
                "title": caption[0][:120] if caption else None,
                "url": p.get("permalink"),
                "date": p.get("timestamp"),
                "ascii": ascii_from_url(image),
            }
        )
    log(f"instagram: {len(posts)} posts")
    return posts


def fetch_tiktok(cfg: dict) -> list[dict]:
    key, secret, refresh = (os.environ.get(f"TIKTOK_{n}") for n in ("CLIENT_KEY", "CLIENT_SECRET", "REFRESH_TOKEN"))
    if not (key and secret and refresh):
        log("tiktok: TIKTOK_CLIENT_KEY / TIKTOK_CLIENT_SECRET / TIKTOK_REFRESH_TOKEN not set, skipping")
        return []
    # Access tokens last 24 h, so get a fresh one from the (365-day) refresh token on every run.
    token = http_post_json(
        "https://open.tiktokapis.com/v2/oauth/token/",
        data={"client_key": key, "client_secret": secret, "grant_type": "refresh_token", "refresh_token": refresh},
    )
    if "access_token" not in token:
        raise RuntimeError(f"token refresh failed: {token}")
    if token.get("refresh_token") and token["refresh_token"] != refresh:
        log("tiktok: WARNING TikTok issued a new refresh token; update the TIKTOK_REFRESH_TOKEN secret")
    fields = "id,title,video_description,create_time,cover_image_url,share_url"
    data = http_post_json(
        f"https://open.tiktokapis.com/v2/video/list/?fields={fields}",
        json_body={"max_count": cfg["limits"].get("tiktok", 6)},
        headers={"Authorization": f"Bearer {token['access_token']}"},
    )
    if data.get("error", {}).get("code", "ok") != "ok":
        raise RuntimeError(f"video list failed: {data['error']}")
    videos = []
    for v in data.get("data", {}).get("videos", []):
        text = (v.get("title") or v.get("video_description") or "").strip().splitlines()
        videos.append(
            {
                "title": text[0][:120] if text else None,
                "url": v.get("share_url"),
                "date": datetime.fromtimestamp(v["create_time"], timezone.utc).isoformat() if v.get("create_time") else None,
                "ascii": ascii_from_url(v.get("cover_image_url")),
            }
        )
    log(f"tiktok: {len(videos)} videos")
    return videos


# --------------------------------------------------------------------------- merging


def merge_entries(base: list[dict], extra: list[dict]) -> list[dict]:
    """Merge `extra` into `base`, matching by repo, itch url or title. Non-null fields of `extra` win."""
    result = [dict(e) for e in base]
    for item in extra:
        match = next(
            (
                e
                for e in result
                if (item.get("repo") and norm(item["repo"]) == norm(e.get("repo")))
                or (item.get("itch") and item["itch"] == e.get("itch"))
                or (item.get("title") and norm(item["title"]) == norm(e.get("title")))
            ),
            None,
        )
        clean = {k: v for k, v in item.items() if v is not None}
        if match is None:
            result.append(clean)
        else:
            match.update(clean)
    return result


def github_repo_name(entry: dict, user: str) -> str | None:
    """Lowercase name of the `user` repo an entry points to, or None (no repo, or a repo of another owner)."""
    if url := entry.get("repo_url"):
        match = re.search(r"github\.com/([\w.-]+)/([\w.-]+)", url)
        if not match or match[1].lower() != user.lower():
            return None
        return match[2].lower().removesuffix(".git")
    return entry["repo"].lower() if entry.get("repo") else None


def only_public(entries: list[dict], public: set[str], user: str) -> list[dict]:
    """Drop manual entries whose GitHub repo is not public. Entries without a repo are kept."""
    result = []
    for entry in entries:
        name = github_repo_name(entry, user)
        if name and name not in public:
            log(f"config: hiding '{entry.get('title') or name}' (repo {name} is not public)")
        else:
            result.append(entry)
    return result


def sort_by_date(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda e: e.get("updated") or "", reverse=True)


# --------------------------------------------------------------------------- main


def main() -> None:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    previous = json.loads(OUTPUT.read_text(encoding="utf-8")) if OUTPUT.exists() else {}
    prev_media = previous.get("media", {})
    errors: list[str] = []

    def attempt(name: str, fn, fallback):
        try:
            return fn()
        except Exception as exc:
            log(f"{name}: FAILED ({exc}); keeping previous data")
            traceback.print_exc()
            errors.append(name)
            return fallback

    if LOGO_SRC.exists():
        LOGO_OUT.write_text(image_to_ascii(LOGO_SRC, cols=LOGO_COLS) + "\n", encoding="utf-8")

    repos = attempt("github", lambda: fetch_github_repos(cfg), None)
    if repos is not None:
        public = {r["name"].lower() for r in repos}
        gh_games, gh_software = split_repos(cfg, repos)
        log(f"github: {len(repos)} repos -> {len(gh_games)} games, {len(gh_software)} software")
        recent = [
            {"title": r["name"], "url": r["html_url"], "date": r.get("pushed_at"), "description": r.get("description")}
            for r in sorted(repos, key=lambda r: r.get("pushed_at") or "", reverse=True)
            if not r.get("fork") and r["name"].lower() not in {x.lower() for x in cfg["github"].get("exclude", [])}
        ][: cfg["limits"]["github"]]
    else:
        gh_games = [g for g in previous.get("games", []) if g.get("repo")]
        gh_software = [s for s in previous.get("software", []) if s.get("repo")]
        recent = prev_media.get("github", {}).get("items", [])
        public = {e["repo"].lower() for e in gh_games + gh_software}  # last known public repos

    itch_games = attempt("itch", lambda: fetch_itch_games(cfg), [g for g in previous.get("games", []) if g.get("itch") and not g.get("repo")])
    itch_feed = attempt("itch profile", lambda: fetch_itch_profile(cfg), prev_media.get("itch", {}).get("items", []))
    videos = attempt("youtube", lambda: fetch_youtube(cfg), prev_media.get("youtube", {}).get("items", []))
    posts = attempt("instagram", lambda: fetch_instagram(cfg), prev_media.get("instagram", {}).get("items", []))
    tiktoks = attempt("tiktok", lambda: fetch_tiktok(cfg), prev_media.get("tiktok", {}).get("items", []))

    gh_user = cfg["github"]["user"]
    games = merge_entries(merge_entries(gh_games, itch_games), only_public(cfg.get("games", []), public, gh_user))
    software = merge_entries(gh_software, only_public(cfg.get("software", []), public, gh_user))

    yt = cfg["youtube"]
    yt_url = (
        f"https://www.youtube.com/@{yt['handle'].lstrip('@')}"
        if yt.get("handle")
        else f"https://www.youtube.com/channel/{yt['channel_id']}" if yt.get("channel_id") else None
    )
    ig_user = username(cfg["instagram"].get("user"), r"instagram\.com/([\w.]+)")
    itch_user = username(cfg["itch"].get("user"), r"([\w-]+)\.itch\.io")
    tt_user = username(cfg.get("tiktok", {}).get("user"), r"tiktok\.com/@([\w.]+)")

    content = {
        "profiles": {
            "github": f"https://github.com/{gh_user}",
            "itch": f"https://{itch_user}.itch.io" if itch_user else None,
            "youtube": yt_url,
            "instagram": f"https://www.instagram.com/{ig_user}/" if ig_user else None,
            "tiktok": f"https://www.tiktok.com/@{tt_user}" if tt_user else None,
            "amazon": cfg["amazon"].get("author_url"),
        },
        "games": sort_by_date(games),
        "software": sort_by_date(software),
        "books": cfg.get("books", []),
        "media": {
            "github": {"url": f"https://github.com/{gh_user}", "items": recent},
            "youtube": {"url": yt_url, "items": videos},
            "instagram": {"url": f"https://www.instagram.com/{ig_user}/" if ig_user else None, "items": posts},
            "tiktok": {"url": f"https://www.tiktok.com/@{tt_user}" if tt_user else None, "items": tiktoks},
            "itch": {"url": f"https://{itch_user}.itch.io" if itch_user else None, "items": itch_feed},
        },
    }

    old = {k: v for k, v in previous.items() if k != "generated_at"}
    if content == old:
        log("no changes")
    else:
        content["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log(f"wrote {OUTPUT.relative_to(ROOT)}")

    if errors:
        log(f"finished with errors in: {', '.join(errors)}")


if __name__ == "__main__":
    main()
