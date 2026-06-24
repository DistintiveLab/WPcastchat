#!/usr/bin/env python3
"""
Matterbridge → WordPress REST API Middleware
Connects to Matterbridge API /api/stream (HTTP chunked streaming),
transforms messages to WordPress REST API format,
and POSTs to the WordPress REST API endpoints.
"""

import os
import json
import logging
import logging.handlers
import threading
import time
import base64
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path

from dotenv import load_dotenv
import requests
import subprocess
import textwrap

# ── Load .env ──────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent
load_dotenv(SCRIPT_DIR / ".env")

# ── Logging ────────────────────────────────────────────────────
log_handler = logging.handlers.RotatingFileHandler(
    SCRIPT_DIR / "middleware.log",
    maxBytes=5 * 1024 * 1024,
    backupCount=3,
)
log_handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s"
))
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logger.addHandler(log_handler)
logger.addHandler(logging.StreamHandler())

# ── WordPress REST API Configuration ───────────────────────────
WP_BASE_URL = os.getenv("WP_BASE_URL", "https://mydomain.com").rstrip("/")
WP_API_URL = f"{WP_BASE_URL}/wp-json/wp/v2"
WP_USERNAME = os.getenv("WP_USERNAME", "")
WP_APP_PASSWORD = os.getenv("WP_APP_PASSWORD", "")

# ── Matterbridge Configuration ─────────────────────────────────
MATTERBRIDGE_API_URL = os.getenv(
    "MATTERBRIDGE_API_URL",
    "http://127.0.0.1:8424"
)
MATTERBRIDGE_API_TOKEN = os.getenv("MATTERBRIDGE_API_TOKEN", "your-api-token")

# ── Media Handling ─────────────────────────────────────────────
MEDIA_BASE_URL = os.getenv(
    "MEDIA_BASE_URL",
    "https://mydomain.com/matterbridge-media/"
)

# ── Card Generation Configuration ────────────────────────────
STAMP_PATH = os.getenv("STAMP_PATH", "carimbo.png")
CARDS_DIR = os.getenv("CARDS_DIR", "cards")
CARD_BG_COLOR = os.getenv("CARD_BG_COLOR", "#1a1a2e")
CARD_TEXT_COLOR = os.getenv("CARD_TEXT_COLOR", "#ffffff")
CARD_STAMP_OPACITY = os.getenv("CARD_STAMP_OPACITY", "70")

# ── Post Configuration ─────────────────────────────────────────
WP_POST_AUTHOR = os.getenv("WP_POST_AUTHOR", "1")
WP_POST_STATUS = os.getenv("WP_POST_STATUS", "draft")
WP_POST_TYPE = os.getenv("WP_POST_TYPE", "post")
WP_COMMENT_STATUS = os.getenv("WP_COMMENT_STATUS", "closed")
WP_POST_CATEGORY = os.getenv("WP_POST_CATEGORY", "")
WP_TAGS_INPUT = os.getenv("WP_TAGS_INPUT", "matterbridge")

# ── Session (reuses connections) ───────────────────────────────
http_session = requests.Session()

# WordPress REST API auth using Application Passwords (Basic Auth)
# The requests library handles the Authorization header automatically
# when using auth=(username, password)
wp_auth = (WP_USERNAME, WP_APP_PASSWORD) if WP_USERNAME and WP_APP_PASSWORD else None

# Matterbridge auth
if MATTERBRIDGE_API_TOKEN:
    http_session.headers.update({
        "Authorization": f"Bearer {MATTERBRIDGE_API_TOKEN}",
    })


def fix_media_url(url: str) -> str:
    """Convert relative matterbridge URL to full public URL."""
    if not url:
        return ""
    if url.startswith("http"):
        return url
    # Remove leading digits like "1/" or "2/" from matterbridge path
    parts = url.split("/")
    if len(parts) >= 3 and parts[0].isdigit():
        url = "/".join(parts[1:])
    return MEDIA_BASE_URL.rstrip("/") + "/" + url


def extract_files_from_extra(extra: dict) -> list:
    """Extract file info list from Extra field."""
    if not extra:
        return []

    files_raw = extra.get("file", [])
    if not files_raw:
        return []

    if isinstance(files_raw, dict):
        files_raw = [files_raw]

    result = []
    for f in files_raw:
        if isinstance(f, dict):
            result.append({
                "Name":    f.get("Name", ""),
                "URL":     f.get("URL", ""),
                "Comment": f.get("Comment", ""),
                "Data":    f.get("Data", ""),
            })
    return result


def generate_card(text: str, post_id_hint: str = "") -> str:
    """Generate a card image from text using ImageMagick.
    Returns the path to the generated JPG."""

    now = datetime.now()
    os.makedirs(CARDS_DIR, exist_ok=True)

    filename = f"card_{now.strftime('%Y%m%d_%H%M%S')}_{post_id_hint}.jpg"
    out_path = os.path.join(CARDS_DIR, filename)

    # Wrap text to ~35 chars per line
    wrapped = textwrap.fill(text, width=35)
    # Escape special chars for ImageMagick
    escaped_text = wrapped.replace("'", "'\\''").replace("%", "%%")

    # Build ImageMagick command
    cmd = [
        "convert",
        # Canvas: 1080x1080, background color
        "-size", "1080x1080",
        f"xc:{CARD_BG_COLOR}",
        # Stamp overlay (semi-transparent, centered)
        "(", STAMP_PATH,
        "-resize", "600x600",
        "-alpha", "set",
        "-channel", "A",
        "-evaluate", "multiply", f"0.{CARD_STAMP_OPACITY}",
        ")",
        "-gravity", "center",
        "-composite",
        # Text
        "-fill", CARD_TEXT_COLOR,
        "-font", "DejaVu-Sans-Bold",
        "-pointsize", "42",
        "-gravity", "center",
        "-annotate", "+0+0", escaped_text,
        # Output
        "-quality", "90",
        out_path,
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            logger.error(f"ImageMagick error: {result.stderr}")
            return ""
        logger.info(f"Generated card: {out_path}")
        return out_path
    except Exception as e:
        logger.error(f"Failed to generate card: {e}")
        return ""


def upload_media_to_wp(image_path: str) -> str:
    """Upload an image to WordPress via REST API /wp/v2/media.
    Returns the attachment ID."""

    if not wp_auth:
        logger.error("WP_USERNAME and WP_APP_PASSWORD must be set for media upload")
        return ""

    upload_url = f"{WP_API_URL}/media"

    # Determine content type from file extension
    ext = os.path.splitext(image_path)[1].lower()
    content_type_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".webp": "image/webp",
    }
    content_type = content_type_map.get(ext, "application/octet-stream")
    filename = os.path.basename(image_path)

    try:
        with open(image_path, "rb") as f:
            headers = {
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Type": content_type,
            }
            response = requests.post(
                upload_url,
                auth=wp_auth,
                headers=headers,
                data=f.read(),
                timeout=30,
            )

        logger.info(f"Media upload response: {response.status_code} — {response.text[:500]}")

        if response.status_code in (200, 201):
            data = response.json()
            attachment_id = str(data.get("id", ""))
            if attachment_id:
                logger.info(f"Uploaded media ID: {attachment_id}")
                return attachment_id
        else:
            logger.error(f"Media upload failed: {response.status_code} — {response.text[:500]}")
        return ""
    except Exception as e:
        logger.error(f"Failed to upload media: {e}")
        return ""


def create_wp_post(payload: dict) -> dict:
    """Create a post via WordPress REST API.
    Returns the response JSON or None on failure."""

    if not wp_auth:
        logger.error("WP_USERNAME and WP_APP_PASSWORD must be set to create posts")
        return None

    posts_url = f"{WP_API_URL}/posts"

    try:
        response = requests.post(
            posts_url,
            auth=wp_auth,
            headers={"Content-Type": "application/json"},
            json=payload,
            timeout=30,
        )

        logger.info(f"WordPress create_post response: {response.status_code} — {response.text[:500]}")

        if response.status_code in (200, 201):
            return response.json()
        else:
            logger.error(f"Failed to create post: {response.status_code} — {response.text[:500]}")
            return None
    except requests.RequestException as e:
        logger.error(f"Failed to create WordPress post: {e}")
        return None


def transform_payload(mb_msg: dict) -> dict:
    """Transform Matterbridge message to WordPress REST API payload."""

    now = datetime.now()
    now_gmt = datetime.now(timezone.utc)

    # Schedule 12h in future
    publish_time = now + timedelta(hours=12)
    publish_time_gmt = now_gmt + timedelta(hours=12)

    # Use resolved text (from process_message)
    text = mb_msg.get("_resolved_text", mb_msg.get("text", ""))

    username = mb_msg.get("username", "abreu").lstrip("[] ").lstrip("@")
    gateway = mb_msg.get("gateway", "")
    account = mb_msg.get("account", "")
    avatar = mb_msg.get("avatar", "")
    extra = mb_msg.get("Extra", {})

    # Skip placeholder avatars
    if "identicons" in avatar or "github.com" in avatar:
        avatar = ""

    # Extract files from Extra
    files = extract_files_from_extra(extra)

    # If text is empty, use Comment from first file
    if not text.strip() and files and files[0].get("Comment"):
        text = files[0]["Comment"]

    # Extract title from first line
    lines = text.split("\n")
    post_title = None
    content_lines = lines

    if lines and lines[0].lower().startswith("título: "):
        post_title = lines[0][7:].strip()
        content_lines = lines[1:]

    if not post_title:
        post_title = f"{username} — {now.strftime('%Y-%m-%d %H:%M')}"

    content_text = "\n".join(content_lines).strip()

    # Build post content
    post_content = ""
    if avatar:
        post_content += f'<p><img src="{avatar}" alt="{username}" width="32" height="32" /> '
        post_content += f'<strong>{username}</strong></p>\n'
    else:
        post_content += f'<p><strong>{username}</strong></p>\n'

    # Embed media files
    image_exts = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg")
    doc_exts = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip")

    for f in files:
        file_url = fix_media_url(f.get("URL", ""))
        file_name = f.get("Name", "")

        if not file_url:
            continue

        lower = file_url.lower()
        if any(lower.endswith(e) for e in image_exts):
            post_content += f'<p><img src="{file_url}" alt="{file_name}" style="max-width:100%;" /></p>\n'
        elif any(lower.endswith(e) for e in doc_exts):
            post_content += f'<p><a href="{file_url}">📄 {file_name}</a></p>\n'
        else:
            post_content += f'<p><a href="{file_url}">📎 {file_name}</a></p>\n'

    # Append text content
    if content_text:
        post_content += f"<p>{content_text}</p>"

    # Build tags
    tags = set()
    if WP_TAGS_INPUT:
        tags.update(t.strip() for t in WP_TAGS_INPUT.split(",") if t.strip())
    if gateway:
        tags.add(gateway)
    if account:
        tags.add(account)

    # Build WordPress REST API payload
    # Note: categories and tags need to be resolved to IDs for the REST API
    # For simplicity, we pass them as names; WordPress may auto-create or you
    # may need to map them to IDs beforehand.
    wp_payload = {
        "title": post_title,
        "content": post_content,
        "status": WP_POST_STATUS,
        "type": WP_POST_TYPE,
        "author": int(WP_POST_AUTHOR) if WP_POST_AUTHOR.isdigit() else WP_POST_AUTHOR,
        "date": publish_time.strftime("%Y-%m-%dT%H:%M:%S"),  # ISO 8601 format
        "date_gmt": publish_time_gmt.strftime("%Y-%m-%dT%H:%M:%S"),
        "comment_status": WP_COMMENT_STATUS,
        "ping_status": "closed",
    }

    # Handle categories - REST API expects category IDs
    # If WP_POST_CATEGORY is set, we pass it. Note: this should ideally be an ID.
    # For string categories, you may need to create/find them first.
    if WP_POST_CATEGORY:
        try:
            # Try to parse as integer ID(s)
            cat_ids = [int(x.strip()) for x in WP_POST_CATEGORY.split(",") if x.strip()]
            if cat_ids:
                wp_payload["categories"] = cat_ids
        except ValueError:
            # If not numeric, pass as string (WordPress may handle or ignore)
            logger.warning(f"WP_POST_CATEGORY contains non-numeric values: {WP_POST_CATEGORY}")

    # Handle tags - REST API expects tag IDs
    # For string tags, we can pass them as a list; WordPress will create if needed
    # depending on your setup. Alternatively, you may need to create tags first.
    if tags:
        tag_list = [t for t in tags if t]
        if tag_list:
            wp_payload["tags"] = tag_list

    # Add meta fields (requires ACF or custom meta registration in REST API)
    # Standard WordPress REST API uses meta key for registered meta fields
    wp_payload["meta"] = {
        "_matterbridge_gateway": gateway,
        "_matterbridge_account": account,
        "_matterbridge_username": username,
    }

    # Remove empty values
    wp_payload = {k: v for k, v in wp_payload.items() if v not in ("", [], {}, None)}

    return wp_payload


def process_message(line: str):
    line = line.strip()
    if not line:
        return

    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        return

    event = data.get("event", "")
    if event and event not in ("msg", "message"):
        return

    # Only process messages starting with "título: "
    text = data.get("text", "")
    extra = data.get("Extra", {})
    files = extract_files_from_extra(extra)
    if not text.strip() and files and files[0].get("Comment"):
        text = files[0]["Comment"]

    if not text.strip().lower().startswith("título: "):
        logger.info(f"Skipping message — no 'title:' prefix: {text[:80]}")
        return

    # Put the resolved text back so transform_payload can use it
    data["_resolved_text"] = text
    forward_to_wordpress(data)


def forward_to_wordpress(mb_msg: dict):
    """Full flow: generate card if no media, upload, create post via REST API."""

    extra = mb_msg.get("Extra", {})
    files = extract_files_from_extra(extra)

    has_media = any(f.get("URL") for f in files)

    featured_media_id = ""

    if not has_media:
        # Generate card from text
        text = mb_msg.get("_resolved_text", mb_msg.get("text", ""))
        # Remove "title:" line for the card content
        content_for_card = text
        if content_for_card.lower().startswith("título: "):
            content_for_card = "\n".join(content_for_card.split("\n")[1:]).strip()

        if content_for_card:
            card_path = generate_card(content_for_card)
            if card_path:
                # Upload card to WordPress
                featured_media_id = upload_media_to_wp(card_path)

    # Build post payload
    wp_payload = transform_payload(mb_msg)

    if wp_payload is None:
        return

    # Set featured image
    if featured_media_id:
        wp_payload["featured_media"] = int(featured_media_id)

    # Also set featured_media for messages WITH media (use first image)
    if has_media and not featured_media_id:
        for f in files:
            url = fix_media_url(f.get("URL", ""))
            if any(url.lower().endswith(e) for e in (".jpg", ".jpeg", ".png", ".gif", ".webp")):
                # Download, upload as media, get ID
                try:
                    img_resp = requests.get(url, timeout=15)
                    if img_resp.status_code == 200:
                        tmp = tempfile.NamedTemporaryFile(
                            suffix=".jpg", delete=False, dir=CARDS_DIR
                        )
                        tmp.write(img_resp.content)
                        tmp.close()
                        featured_media_id = upload_media_to_wp(tmp.name)
                        os.unlink(tmp.name)
                        if featured_media_id:
                            wp_payload["featured_media"] = int(featured_media_id)
                        break
                except Exception as e:
                    logger.error(f"Failed to download media for featured: {e}")

    logger.info(f"Forwarding to WordPress REST API: {json.dumps(wp_payload, indent=2)}")

    # Create the post via REST API
    result = create_wp_post(wp_payload)
    if result:
        post_id = result.get("id")
        post_link = result.get("link", "")
        logger.info(f"Post created successfully: ID={post_id}, Link={post_link}")
    else:
        logger.error("Failed to create WordPress post")


# ── Stream listener ────────────────────────────────────────────

def stream_loop():
    """
    Connect to Matterbridge /api/stream and read chunked lines.
    Auto-reconnects on failure.
    """
    stream_url = f"{MATTERBRIDGE_API_URL}/api/stream"
    params = {}
    if MATTERBRIDGE_API_TOKEN:
        params["token"] = MATTERBRIDGE_API_TOKEN

    while True:
        try:
            logger.info(f"🔌 Connecting to Matterbridge stream: {stream_url}")
            response = http_session.get(
                stream_url,
                params=params,
                stream=True,       # enable chunked streaming
                timeout=None,      # no read timeout for long-lived stream
            )

            if response.status_code != 200:
                logger.error(
                    f"Stream returned HTTP {response.status_code}: {response.text[:500]}"
                )
                time.sleep(5)
                continue

            logger.info(
                "✅ Connected to Matterbridge stream — listening for messages")

            # Read line by line from the chunked stream
            for raw_line in response.iter_lines(decode_unicode=True):
                if raw_line:
                    try:
                        process_message(raw_line)
                    except Exception as e:
                        logger.error(f"Error processing line: {e}")

            # If we get here, the stream closed normally
            logger.warning("Stream ended (server closed connection)")

        except requests.ConnectionError as e:
            logger.error(f"Connection error: {e}")
        except requests.Timeout:
            logger.error("Connection timed out")
        except Exception as e:
            logger.error(f"Unexpected stream error: {e}")

        # Auto-reconnect
        logger.info("Reconnecting in 5 seconds...")
        time.sleep(5)


# ── Health check HTTP server ───────────────────────────────────

def run_health_server():
    """Tiny health check on port 8423."""
    from http.server import HTTPServer, BaseHTTPRequestHandler

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{\"status\":\"ok\"}')
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 8423), HealthHandler)
    logger.info("💚 Health check on http://127.0.0.1:8423/health")
    server.serve_forever()


# ── Main ───────────────────────────────────────────────────────

if __name__ == "__main__":
    logger.info("🚀 Matterbridge-WP REST API Middleware starting")
    logger.info(f"   Matterbridge API: {MATTERBRIDGE_API_URL}")
    logger.info(f"   WordPress API:    {WP_API_URL}")
    logger.info(f"   WP Username:      {WP_USERNAME}")

    if not wp_auth:
        logger.warning("⚠️  WP_USERNAME and WP_APP_PASSWORD not set — posts will fail!")

    # Health check in background
    health_thread = threading.Thread(target=run_health_server, daemon=True)
    health_thread.start()

    # Stream listener (blocking, auto-reconnects)
    stream_loop()
