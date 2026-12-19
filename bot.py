#!/usr/bin/env python3
"""PoE2 patch notes -> Fluxer.

Checks Grinding Gear Games' Path of Exile 2 patch notes list and posts each
new post once to a Fluxer channel webhook, as a rich embed. Python standard
library only.

Usage:
  python bot.py                 run forever, checking every POLL_MINUTES
  python bot.py --once          check once and exit (cron, GitHub Actions); exits 1 only
                                when this run raised a new alert
  python bot.py --preview [N]   print the newest N posts as they would look; posts nothing
  python bot.py --test-post     send one test message to the webhook
  python bot.py --post-latest   post the newest patch note now, even if it was posted before

Settings come from environment variables; see .env.example.
"""

import json
import logging
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.1"


# ---------------------------------------------------------------- settings

def env(name, default=""):
    value = os.environ.get(name, "").strip()
    return value if value else default


def env_int(name, default):
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


def env_float(name, default):
    try:
        return float(env(name, str(default)))
    except ValueError:
        return default


def env_color(name, default):
    raw = env(name, default).lstrip("#").lower().removeprefix("0x")
    try:
        return int(raw, 16)
    except ValueError:
        return int(default, 16)


SOURCE_URL = env(
    "SOURCE_URL",
    "https://pathofexile2.com/internal-api/community/posts"
    "?limit=40&offset=0&sort=new&tags[]=patch-notes",
)
POST_URL_TEMPLATE = env("POST_URL_TEMPLATE", "https://pathofexile2.com/community/post/{id}")
WEBHOOK_URL = env("FLUXER_WEBHOOK_URL")
ALERT_WEBHOOK_URL = env("ALERT_WEBHOOK_URL")
STATE_FILE = Path(env("STATE_FILE", "/data/state.json"))
POLL_MINUTES = env_float("POLL_MINUTES", 5)
PING_ROLE_ID = env("PING_ROLE_ID")
PING_TYPES = {t.strip() for t in env("PING_TYPES", "content_update").split(",") if t.strip()}
HOTFIX_MODE = env("HOTFIX_MODE", "full").lower()  # full | compact | off
LINES_PER_SECTION = env_int("EXCERPT_LINES", 8)
ALERT_AFTER_FAILURES = env_int("ALERT_AFTER_FAILURES", 6)
BOT_NAME = env("BOT_NAME", "Still sane, Exile?")
AVATAR_URL = env("AVATAR_URL")
CONTACT = env("CONTACT")
DRY_RUN = env("DRY_RUN", "0") in ("1", "true", "yes")

# Look of the embed
GAME_LABEL = env("GAME_LABEL", "PATH OF EXILE 2")
EMBED_COLOR = env_color("EMBED_COLOR", "AF6025")  # the orange of unique items in PoE
IMAGE_URL = env("IMAGE_URL")                      # optional banner when a post has no image
SECTION_EMOJIS = env("SECTION_EMOJIS", "1") in ("1", "true", "yes")
FOOTER_TEXT = env("FOOTER_TEXT", "Full notes: click the title")

MAX_DESCRIPTION = 3800      # embed description limit is 4,096; keep a margin
MAX_LINE = 260              # longest single line before it is cut
SEEN_KEEP = 1000            # how many post IDs to remember
HTTP_TIMEOUT = 20

USER_AGENT = f"poe2-fluxer-patch-bot/{VERSION}" + (f" (contact: {CONTACT})" if CONTACT else "")

KIND_LABEL = {"hotfix": "Hotfix", "patch": "Patch Notes", "content_update": "Content Update"}

# Emoji for a section heading: the first group whose words appear in the heading wins.
SECTION_EMOJI = [
    (("known issue",), "⚠️"),
    (("bug fix", "fixes"), "🛠️"),
    (("crash", "performance", "stability"), "⚙️"),
    (("league", "conquerors"), "⚔️"),
    (("endgame", "atlas", "map"), "🗺️"),
    (("skill", "gem", "support"), "✨"),
    (("ascendanc", "class", "passive"), "👑"),
    (("unique", "item", "currency", "craft", "rune"), "💎"),
    (("monster", "boss"), "💀"),
    (("user interface", "ui ", "interface"), "🖥️"),
    (("quest", "campaign", "act "), "📜"),
    (("player", "balance"), "⚖️"),
    (("new content", "feature"), "🆕"),
    (("microtransaction", "store", "shop"), "🛒"),
]
DEFAULT_EMOJI = "📌"

log = logging.getLogger("poe2bot")


# ---------------------------------------------------------------- http

class HttpError(Exception):
    def __init__(self, status, body="", retry_after=None):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.retry_after = retry_after


def http_request(method, url, payload=None):
    data = None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        retry_after = None
        header = e.headers.get("Retry-After") if e.headers else None
        if header:
            try:
                retry_after = float(header)
            except ValueError:
                retry_after = None
        if retry_after is None:
            try:
                retry_after = float(json.loads(body).get("retry_after"))
            except Exception:
                retry_after = None
        raise HttpError(e.code, body, retry_after) from None


def fetch_posts():
    """Return the patch note posts, newest first. Raises on any problem."""
    status, body = http_request("GET", SOURCE_URL)
    data = json.loads(body)
    posts = data.get("data") if isinstance(data, dict) else None
    if not isinstance(posts, list):
        raise ValueError("source returned an unexpected format (no 'data' list)")
    result = []
    for p in posts:
        if not isinstance(p, dict) or "id" not in p or "title" not in p:
            raise ValueError("source returned a post without id or title")
        if p.get("type", "patch_notes") != "patch_notes":
            continue
        result.append(p)
    return result


def send_webhook(url, payload, attempts=5):
    """POST to a Fluxer webhook. Waits and retries on 429. Raises HttpError otherwise."""
    for attempt in range(1, attempts + 1):
        try:
            return http_request("POST", url, payload)
        except HttpError as e:
            if e.status == 429 and attempt < attempts:
                wait = e.retry_after if e.retry_after is not None else 5
                wait = min(max(wait, 0.5), 120)
                log.warning("Fluxer rate limit hit; waiting %.1fs before resending", wait)
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt < attempts:
                wait = min(2 ** attempt, 30)
                log.warning("Could not reach Fluxer (%s); retrying in %ss", e, wait)
                time.sleep(wait)
                continue
            raise


# ---------------------------------------------------------------- reading GGG's post body

def classify(title):
    t = title.lower()
    if "hotfix" in t:
        return "hotfix"
    if t.startswith("content update"):
        return "content_update"
    return "patch"


def node_text(node):
    """Plain text of a rich-text node and its children."""
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "hardBreak":
        return " "
    return "".join(node_text(c) for c in node.get("content") or [])


def tidy(text):
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def escape(text):
    """Stop GGG's text from being read as Markdown formatting."""
    return re.sub(r"([\\*_~`|>])", r"\\\1", text)


def cut(text, size):
    return text if len(text) <= size else text[: size - 1].rstrip() + "…"


def parse_post(post):
    """Split a post body into sections: [{"title": str or None, "lines": [str]}], plus its first image."""
    title = tidy(post.get("title", "")).lower()
    sections = [{"title": None, "lines": []}]
    images = []

    def start_section(name):
        current = sections[-1]
        if current["title"] is None and not current["lines"]:
            current["title"] = name
        else:
            sections.append({"title": name, "lines": []})

    def add(line):
        sections[-1]["lines"].append(line)

    def walk(node, depth):
        if not isinstance(node, dict):
            raise ValueError("unexpected node in post body")
        kind = node.get("type")
        children = node.get("content") or []
        if kind == "heading":
            text = tidy(node_text(node))
            if not text or text.lower() == title:
                return
            level = (node.get("attrs") or {}).get("level") or 2
            if level <= 2:
                start_section(text)
            else:
                add(f"**{escape(text)}**")
        elif kind in ("bulletList", "orderedList"):
            for item in children:
                walk(item, depth + 1)
        elif kind == "listItem":
            first = True
            for child in children:
                if first and isinstance(child, dict) and child.get("type") == "paragraph":
                    text = tidy(node_text(child))
                    if text:
                        bullet = "•" if depth <= 1 else "◦"
                        add("\u2003" * (depth - 1) + f"{bullet} {escape(text)}")
                    first = False
                else:
                    walk(child, depth)
        elif kind == "paragraph":
            text = tidy(node_text(node))
            if text:
                add(f"*{escape(text)}*")
        elif kind == "image":
            src = (node.get("attrs") or {}).get("src") or ""
            if src.startswith("https://"):
                images.append(src)
        else:
            for child in children:
                walk(child, depth)

    walk(post.get("content") or {}, 0)
    sections = [s for s in sections if s["lines"] or s["title"]]
    return sections, (images[0] if images else None)


def emoji_for(heading):
    if not SECTION_EMOJIS:
        return ""
    h = heading.lower() + " "
    for words, emoji in SECTION_EMOJI:
        if any(w in h for w in words):
            return emoji + " "
    return DEFAULT_EMOJI + " "


def build_description(sections):
    blocks, used = [], 0
    for i, section in enumerate(sections):
        lines = section["lines"]
        shown = [cut(line, MAX_LINE) for line in lines[:LINES_PER_SECTION]]
        if len(lines) > LINES_PER_SECTION:
            shown.append(f"…and {len(lines) - LINES_PER_SECTION} more in the full notes")
        if section["title"]:
            shown.insert(0, f"{emoji_for(section['title'])}**{escape(section['title'])}**")
        block = "\n".join(shown)
        if not block:
            continue
        if used + len(block) + 2 > MAX_DESCRIPTION - 80:
            left = len(sections) - i
            blocks.append(f"…and {left} more section{'s' if left != 1 else ''} in the full notes")
            break
        blocks.append(block)
        used += len(block) + 2
    return "\n\n".join(blocks)


def build_embed(post):
    title = tidy(post["title"])
    kind = classify(title)
    embed = {
        "author": {"name": f"{GAME_LABEL} · {KIND_LABEL[kind]}"},
        "title": cut(title, 256),
        "url": POST_URL_TEMPLATE.format(id=post["id"]),
        "color": EMBED_COLOR,
        "footer": {"text": FOOTER_TEXT},
    }
    created = post.get("createTime")
    if created:
        embed["timestamp"] = created

    image = None
    if not (kind == "hotfix" and HOTFIX_MODE == "compact"):
        try:
            sections, image = parse_post(post)
            description = build_description(sections)
            if description:
                embed["description"] = description
        except Exception:  # unreadable body: title, link and footer only
            log.warning("Could not read the body of post %s; posting the title and link only", post.get("id"))
    image = image or IMAGE_URL
    if image:
        embed["image"] = {"url": image}
    return embed


def build_payload(post):
    kind = classify(post["title"])
    ping = bool(PING_ROLE_ID) and kind in PING_TYPES
    payload = {
        "username": BOT_NAME,
        "embeds": [build_embed(post)],
        "nonce": f"poe2-{post['id']}"[:32],
        # Only the patch ping role may notify anyone; text from the notes never can.
        "allowed_mentions": {"parse": [], "roles": [PING_ROLE_ID] if ping else []},
    }
    if ping:
        payload["content"] = f"<@&{PING_ROLE_ID}>"
    if AVATAR_URL:
        payload["avatar_url"] = AVATAR_URL
    return payload


def render_text(payload):
    """A plain-text picture of a payload, for --preview and DRY_RUN."""
    e = payload["embeds"][0]
    out = [f"[{payload['username']}]"]
    if payload.get("content"):
        out.append(payload["content"])
    out.append(f"| {e['author']['name']}")
    out.append(f"| {e['title']}  <{e['url']}>")
    if e.get("description"):
        out.append("|")
        out += [f"| {line}" for line in e["description"].split("\n")]
    if e.get("image"):
        out.append(f"| [image: {e['image']['url']}]")
    stamp = e.get("timestamp", "")[:16].replace("T", " ")
    out.append(f"| {e['footer']['text']}" + (f" • {stamp} UTC" if stamp else ""))
    return "\n".join(out)


# ---------------------------------------------------------------- state

def load_state():
    if not STATE_FILE.exists():
        return {"seen": None, "failures": 0, "alerted": False}
    with STATE_FILE.open(encoding="utf-8") as f:
        state = json.load(f)
    state.setdefault("failures", 0)
    state.setdefault("alerted", False)
    return state


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if state.get("seen") is not None:
        state["seen"] = state["seen"][-SEEN_KEEP:]
    tmp = STATE_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f)
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------------- alerts

def alert(text):
    log.error("ALERT: %s", text)
    if not ALERT_WEBHOOK_URL or DRY_RUN:
        return
    try:
        send_webhook(ALERT_WEBHOOK_URL, {
            "content": f"**PoE2 patch bot:** {text}",
            "username": BOT_NAME,
            "allowed_mentions": {"parse": []},
        }, attempts=2)
    except Exception as e:
        log.error("Could not send the alert either: %s", e)


ALERT_RAISED = False  # set when this run sent a new problem alert (used for --once exit code)


def raise_alert(state, text):
    global ALERT_RAISED
    alert(text)
    state["alerted"] = True
    ALERT_RAISED = True


def record_failure(state, reason):
    if state.get("alerted"):
        # Already reported. Leave the state unchanged so nothing new is saved each run.
        log.warning("Still failing (already alerted): %s", reason)
        return
    state["failures"] = state.get("failures", 0) + 1
    log.warning("Problem %d in a row: %s", state["failures"], reason)
    if state["failures"] >= ALERT_AFTER_FAILURES:
        raise_alert(state, f"{state['failures']} problems in a row. Latest: {reason}")


def record_success(state):
    if state.get("alerted"):
        alert("Working again.")
    state["failures"] = 0
    state["alerted"] = False


# ---------------------------------------------------------------- main work

def run_once():
    state = load_state()

    try:
        posts = fetch_posts()
    except Exception as e:
        record_failure(state, f"could not read the patch notes list ({e})")
        save_state(state)
        return False

    ids = [p["id"] for p in posts]

    if state["seen"] is None:
        state["seen"] = sorted(ids)
        record_success(state)
        save_state(state)
        log.info("First run: recorded %d existing posts as seen and posted nothing.", len(ids))
        return True

    seen = set(state["seen"])
    new = sorted((p for p in posts if p["id"] not in seen), key=lambda p: (p.get("createTime", ""), p["id"]))
    if not new:
        record_success(state)
        save_state(state)
        log.info("No new patch notes.")
        return True

    for post in new:
        title = post["title"].strip()
        if classify(title) == "hotfix" and HOTFIX_MODE == "off":
            log.info("Skipping %s (hotfixes are off)", title)
            state["seen"].append(post["id"])
            save_state(state)
            continue

        payload = build_payload(post)
        if DRY_RUN:
            log.info("DRY RUN, would post:\n%s", render_text(payload))
            state["seen"].append(post["id"])
            save_state(state)
            continue

        try:
            send_webhook(WEBHOOK_URL, payload)
        except HttpError as e:
            if e.status in (401, 403, 404):
                record_failure(state, f"Fluxer refused the webhook (HTTP {e.status}); it may have been deleted")
                if not state.get("alerted"):
                    raise_alert(state, f"Fluxer refused the webhook (HTTP {e.status}). Check that it still exists.")
            else:
                record_failure(state, f"Fluxer error while posting {title} ({e})")
            save_state(state)
            return False
        except Exception as e:
            record_failure(state, f"could not post {title} ({e})")
            save_state(state)
            return False

        state["seen"].append(post["id"])
        save_state(state)
        log.info("Posted %s", title)
        time.sleep(1.5)  # stays well inside Fluxer's per-webhook rate limit

    record_success(state)
    save_state(state)
    return True


def preview(count):
    posts = fetch_posts()[:count]
    for post in reversed(posts):
        print("=" * 60)
        print(render_text(build_payload(post)))
    print("=" * 60)
    print(f"Previewed {len(posts)} post(s). Nothing was posted.")


def test_post():
    payload = {
        "username": BOT_NAME,
        "embeds": [{
            "author": {"name": f"{GAME_LABEL} · Test"},
            "title": "Patch notes bot is connected",
            "description": "New Path of Exile 2 patch notes will appear in this channel.",
            "color": EMBED_COLOR,
        }],
        "allowed_mentions": {"parse": []},
    }
    if AVATAR_URL:
        payload["avatar_url"] = AVATAR_URL
    send_webhook(WEBHOOK_URL, payload)
    print("Test message sent. Check the channel.")


def post_latest():
    posts = fetch_posts()
    if not posts:
        print("No posts found.")
        return
    latest = posts[0]
    payload = build_payload(latest)
    payload.pop("nonce", None)
    send_webhook(WEBHOOK_URL, payload)
    print(f"Posted {latest['title']}.")
    # If the bot has already run, remember this post so the next check doesn't post it again.
    if STATE_FILE.exists():
        state = load_state()
        if state.get("seen") is not None and latest["id"] not in state["seen"]:
            state["seen"].append(latest["id"])
            save_state(state)
            print("Marked it as posted, so the next check won't repost it.")


def main(argv):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    cmd = argv[1] if len(argv) > 1 else ""
    needs_webhook = cmd in ("", "--once", "--test-post", "--post-latest")
    if needs_webhook and not WEBHOOK_URL and not DRY_RUN:
        print("FLUXER_WEBHOOK_URL is not set. Add it as a secret (GitHub) or in .env (Docker).", file=sys.stderr)
        return 2

    if cmd == "--preview":
        preview(int(argv[2]) if len(argv) > 2 else 3)
        return 0
    if cmd == "--test-post":
        test_post()
        return 0
    if cmd == "--post-latest":
        post_latest()
        return 0
    if cmd == "--once":
        # Exit 1 only when this run raised a new alert, so a scheduler that emails on
        # failure (like GitHub Actions) sends one email per outage, not one per check.
        run_once()
        return 1 if ALERT_RAISED else 0
    if cmd:
        print(__doc__)
        return 2

    log.info("Starting. Checking every %s minutes.", POLL_MINUTES)
    while True:
        run_once()
        time.sleep(POLL_MINUTES * 60 + random.uniform(0, 30))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
