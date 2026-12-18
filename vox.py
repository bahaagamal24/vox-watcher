#!/usr/bin/env python3
"""
VOX Cinemas Egypt watcher -> Telegram alerts.

Alerts you when:
  1. A new movie is listed (Coming Soon or Now Showing)
  2. Booking opens for a movie (showtimes appear on its page)
  3. A movie you were alerted about gets showtimes at a new cinema

Send /filters to the configured Telegram chat to manage movie and cinema keywords.

Usage:
  python vox.py --get-chat-id   # find your Telegram chat id (after messaging your bot)
  python vox.py --test          # check the site + send a test Telegram message
  python vox.py                 # normal run (cron runs this every 5 minutes)
"""
import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet

BASE = "https://egy.voxcinemas.com"
COMING_SOON_URL = BASE + "/movies/comingsoon"
NOW_SHOWING_URL = BASE + "/movies/whatson"

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
ENV_FILE = HERE / ".env"
LOCK_FILE = HERE / ".lock"
SUBSCRIBERS_FILE = HERE / "subscribers.enc"
SUBSCRIBERS = set()
FILTERS = {}

TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\s*(?:am|pm)\b", re.I)
SKIP_SLUGS = {"whatson", "comingsoon", "coming-soon", "now-showing"}
GENERIC_LINK_TEXT = {"showtimes", "view showtimes", "info", "book", "book now",
                     "trailer", "watch trailer", "more info"}
FAILS_BEFORE_WARNING = 6          # 6 failed runs x 5 min = 30 min
FORGET_AFTER_DAYS = 30            # forget movies unlisted for this long


# ---------- config ----------
def load_env():
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def parse_filter(value):
    return [term.strip() for term in value.split(",") if term.strip()]


load_env()
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
SUBSCRIBER_MOVIES = parse_filter(os.getenv("WATCH_MOVIES", ""))
SUBSCRIBER_CINEMAS = parse_filter(os.getenv("WATCH_CINEMAS", ""))
WATCH_MOVIES = SUBSCRIBER_MOVIES or ["Dune", "Doomsday"]
WATCH_CINEMAS = SUBSCRIBER_CINEMAS or ["Almaza"]

BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
try:
    # curl_cffi makes the connection look like a real Chrome browser
    from curl_cffi import requests as browser_requests
    session = browser_requests.Session(impersonate="chrome")
    CLIENT = "curl_cffi (Chrome)"
except ImportError:
    session = requests.Session()
    session.headers["User-Agent"] = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                     "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
    CLIENT = "requests"
session.headers.update(BROWSER_HEADERS)


# ---------- helpers ----------
def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(msg):
    print(f"[{now_iso()}] {msg}", flush=True)


def send_to(chat_id, text):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                          json={"chat_id": chat_id, "text": text}, timeout=20)
        if not r.ok or not r.json().get("ok"):
            log(f"Telegram delivery failed (HTTP {r.status_code})")
            return False
        return True
    except Exception as e:
        # Request exceptions can include the bot token in the URL.
        log(f"Telegram delivery failed ({type(e).__name__})")
        return False


def recipient_ids():
    return SUBSCRIBERS | ({CHAT_ID} if CHAT_ID else set())


def send(text, *, chat_id=None):
    recipients = recipient_ids() if chat_id is None else {chat_id}
    if not TOKEN or not any(recipients):
        log("Telegram not configured; message was: " + text)
        return False
    results = [send_to(chat_id, text) for chat_id in sorted(recipients)]
    return all(results)


def subscriber_cipher():
    # Keep subscriber identifiers out of the public state file and Git history.
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(TOKEN.encode()).digest()))


def load_subscribers():
    if not SUBSCRIBERS_FILE.exists():
        return {"chat_ids": [], "offset": 0}
    return json.loads(subscriber_cipher().decrypt(SUBSCRIBERS_FILE.read_bytes()))


def sync_subscribers():
    """Consume subscriptions and filter commands once per watcher run."""
    if not TOKEN:
        return
    registry = load_subscribers()
    SUBSCRIBERS.clear()
    SUBSCRIBERS.update(map(str, registry["chat_ids"]))
    FILTERS.clear()
    FILTERS.update(registry.get("filters", {}))
    response = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                            params={"offset": registry["offset"], "timeout": 0,
                                    "allowed_updates": json.dumps(["message"])}, timeout=20)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError("Telegram getUpdates failed; check for a webhook or another polling bot")
    updates = data.get("result", [])
    for update in updates:
        message = update.get("message", {})
        chat = message.get("chat", {})
        chat_id = str(chat.get("id", ""))
        parts = message.get("text", "").strip().split(maxsplit=1)
        command = parts[0].split("@", 1)[0].lower() if parts else ""
        if chat.get("type") == "private" and command in {"/start", "/stop"}:
            if command == "/start":
                SUBSCRIBERS.add(chat_id)
                send_to(chat_id, "Subscribed to VOX alerts. Use /filters to choose movies and cinemas or /stop to unsubscribe.")
            else:
                SUBSCRIBERS.discard(chat_id)
                if chat_id != CHAT_ID:
                    FILTERS.pop(chat_id, None)
                send_to(chat_id, "Unsubscribed from VOX alerts.")
        elif chat_id and chat_id in recipient_ids() and command in {"/filters", "/help", "/movies", "/cinemas"}:
            handle_command(chat_id, command, parts[1] if len(parts) == 2 else "")
        registry["offset"] = max(registry["offset"], update["update_id"] + 1)
    if updates:
        registry["chat_ids"] = sorted(SUBSCRIBERS)
        registry["filters"] = FILTERS
        tmp = SUBSCRIBERS_FILE.with_suffix(".tmp")
        tmp.write_bytes(subscriber_cipher().encrypt(json.dumps(registry).encode()))
        tmp.replace(SUBSCRIBERS_FILE)


def prepare_subscribers():
    try:
        sync_subscribers()
    except Exception as e:
        log(f"Subscriber sync failed ({type(e).__name__}); check Telegram polling and the token used for subscribers.enc")


def fetch(url):
    r = session.get(url, timeout=30)
    r.raise_for_status()
    return r.text


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ---------- parsing ----------
def list_movies(html):
    """Return {slug: title} for every /movies/<slug> link on a listing page."""
    soup = BeautifulSoup(html, "html.parser")
    movies = {}
    for a in soup.find_all("a", href=True):
        path = urlparse(urljoin(BASE, a["href"])).path.rstrip("/")
        m = re.fullmatch(r"/movies/([A-Za-z0-9][A-Za-z0-9\-]*)", path)
        if not m:
            continue
        slug = m.group(1).lower()
        if slug in SKIP_SLUGS:
            continue
        title = a.get_text(" ", strip=True)
        if not title:
            img = a.find("img")
            title = (img.get("alt", "") if img else "")
            title = re.sub(r"^movie poster for\s+", "", title, flags=re.I).strip()
        if title.lower() in GENERIC_LINK_TEXT:
            title = ""
        if title or slug not in movies:
            if not movies.get(slug):
                movies[slug] = title
    return {s: (t or s.replace("-", " ").title()) for s, t in movies.items()}


def booking_status(html):
    """Return (is_open, [cinema names]) based on showtimes on a movie page."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    found = False
    cinemas = set()
    for node in soup.find_all(string=TIME_RE):
        found = True
        h = node.find_previous(["h2", "h3", "h4"])
        name = h.get_text(" ", strip=True) if h else ""
        if name and "showtime" not in name.lower() and len(name) < 60:
            cinemas.add(name)
    return found, sorted(cinemas)


def matches(name, terms):
    return not terms or any(term.casefold() in name.casefold() for term in terms)


# ---------- commands ----------
def active_filters(chat_id):
    filters = FILTERS.get(chat_id, {})
    movies = WATCH_MOVIES if chat_id == CHAT_ID else SUBSCRIBER_MOVIES
    cinemas = WATCH_CINEMAS if chat_id == CHAT_ID else SUBSCRIBER_CINEMAS
    return filters.get("movies", movies), filters.get("cinemas", cinemas)


def handle_command(chat_id, command, value=""):
    if command in ("/movies", "/cinemas") and value:
        terms = parse_filter(value)
        if not terms or len(value) > 500:
            send_to(chat_id, "Use comma-separated keywords (up to 500 characters). Filters unchanged.")
            return
        FILTERS.setdefault(chat_id, {})[command[1:]] = [] if value.casefold() == "all" else terms

    movies, cinemas = active_filters(chat_id)
    send_to(chat_id, f"Movies: {', '.join(movies) or 'all'}\n"
            f"Cinemas: {', '.join(cinemas) or 'all'}\n\n"
            "Replace either list with keywords, for example:\n"
            "/movies Dune, Doomsday\n"
            "/cinemas Almaza\n"
            "Use /movies all or /cinemas all to remove a filter.\n"
            "With a cinema filter, alerts wait for matching showtimes.")


def get_chat_id():
    if not TOKEN:
        print("Put TELEGRAM_TOKEN in .env first.")
        return
    r = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates", timeout=20).json()
    ids = {u["message"]["chat"]["id"] for u in r.get("result", []) if "message" in u}
    if ids:
        print("Your chat id:", ", ".join(map(str, ids)))
    else:
        print("No messages found. Send any message to your bot in Telegram, then run this again.")


def test():
    prepare_subscribers()
    print(f"Using: {CLIENT}")
    print("Fetching Coming Soon...")
    soon = list_movies(fetch(COMING_SOON_URL))
    print(f"  {len(soon)} movies: {', '.join(list(soon.values())[:8])}{' ...' if len(soon) > 8 else ''}")
    print("Fetching Now Showing...")
    showing = list_movies(fetch(NOW_SHOWING_URL))
    print(f"  {len(showing)} movies")
    print("Checking booking status of a few movies:")
    for slug, title in list(soon.items())[:3] + list(showing.items())[:2]:
        is_open, cinemas = booking_status(fetch(f"{BASE}/movies/{slug}"))
        print(f"  {title}: {'OPEN ' + str(cinemas) if is_open else 'not open'}")
        time.sleep(1)
    delivered = send(f"✅ VOX watcher connected!\nComing Soon: {len(soon)} movies\nNow Showing: {len(showing)} movies")
    print("Test message sent to Telegram." if delivered else "Telegram test message was not delivered to all recipients.")


def run():
    prepare_subscribers()
    state = load_state()
    baseline = not state.get("initialized")
    movies = state.setdefault("movies", {})
    # Keep the original console preview when Telegram is not configured.
    audiences = {chat: active_filters(chat) for chat in sorted(recipient_ids() or {""})}
    try:
        soon = list_movies(fetch(COMING_SOON_URL))
        showing = list_movies(fetch(NOW_SHOWING_URL))
        listed = {**showing, **soon}
        if not listed:
            raise RuntimeError("No movies found. VOX may have changed its site layout.")

        # Keep the full listing history so changing filters won't replay old listings.
        watched = {}
        for slug, title in listed.items():
            is_new = slug not in movies
            info = movies.setdefault(slug, {"alerted": False, "cinemas": []})
            info["title"] = title
            info["last_seen"] = now_iso()[:10]
            interested = {chat: venues for chat, (titles, venues) in audiences.items()
                          if matches(title, titles)}
            if not interested:
                continue
            watched[slug] = interested
            if is_new and not baseline:
                where = "Coming Soon" if slug in soon else "Now Showing"
                for chat, venues in interested.items():
                    if not venues:  # Listings alone cannot confirm the cinema.
                        send(f"🎬 New on VOX Egypt ({where}): {title}\n{BASE}/movies/{slug}", chat_id=chat)

        for slug, info in movies.items():
            if slug not in listed:
                info.update(booking_open=False, alerted=False, cinemas=[], notified_cinemas=[])
                continue
            if slug not in watched:
                continue
            is_open, cinemas = booking_status(fetch(f"{BASE}/movies/{slug}"))
            time.sleep(1)
            if not is_open:
                info.update(booking_open=False, alerted=False, cinemas=[], notified_cinemas=[])
                continue

            # Track cinema changes once, then format each chat's own opening or expansion.
            known = set(info.get("notified_cinemas", [])) & set(cinemas)
            alerted = info.get("booking_open", False) and info.get("alerted", False)
            if not alerted:
                known.clear()
            delivered = True
            for chat, terms in watched[slug].items():
                if baseline:
                    break
                relevant = [c for c in cinemas if matches(c, terms)]
                if terms and not relevant:
                    continue
                new = [c for c in relevant if c not in known]
                if not alerted or (terms and new and not known.intersection(relevant)):
                    where = ", ".join(relevant) or "see page"
                    text = f"🎟️ BOOKING OPEN: {info['title']}\nCinemas: {where}\n{BASE}/movies/{slug}"
                elif new:
                    text = f"➕ More showtimes for {info['title']}: {', '.join(new)}\n{BASE}/movies/{slug}"
                else:
                    continue
                if not send(text, chat_id=chat):
                    delivered = False
            info.update(booking_open=True, cinemas=cinemas, alerted=alerted or delivered,
                        notified_cinemas=cinemas if delivered else sorted(known))

        # Forget movies unlisted for a long time
        cutoff = time.time() - FORGET_AFTER_DAYS * 86400
        for slug in [s for s, i in movies.items()
                     if datetime.fromisoformat(i.get("last_seen", now_iso())[:10]).replace(tzinfo=timezone.utc).timestamp() < cutoff]:
            del movies[slug]

        if baseline:
            state["initialized"] = True
            send(f"👀 VOX watcher is running. Tracking {len(watched)} movies.")
        if state.get("fail_alerted"):
            send("✅ VOX watcher is working again.")
        state.pop("fail_count", None)
        state.pop("fail_alerted", None)
        log(f"OK: {len(soon)} coming soon, {len(showing)} now showing")
    except Exception as e:
        state["fail_count"] = state.get("fail_count", 0) + 1
        log(f"ERROR ({state['fail_count']}): {e}")
        if state["fail_count"] >= FAILS_BEFORE_WARNING and not state.get("fail_alerted"):
            send(f"⚠️ VOX watcher has failed for ~30 minutes.\nLast error: {e}")
            state["fail_alerted"] = True
    save_state(state)


if __name__ == "__main__":
    lock = open(LOCK_FILE, "w")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        sys.exit(0)  # previous run still going
    if "--get-chat-id" in sys.argv:
        get_chat_id()
    elif "--test" in sys.argv:
        test()
    else:
        run()
