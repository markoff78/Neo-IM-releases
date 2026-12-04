"""Mirror a published Neo IM release in its Telegram channel."""

import hashlib
import json
import os
import re
import sys
import time
from html import escape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

MAX_APK_BYTES = 50_000_000
CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096
RELEASE_TAG_PATTERN = r"v?\d+\.\d+\.\d+[A-Za-z0-9.-]*"


def request_json(request, label, timeout=30):
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as error:
        detail = ""
        if label.startswith("Telegram "):
            try:
                description = json.loads(error.read(8192)).get("description", "")
                if isinstance(description, str):
                    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
                    if token:
                        description = description.replace(token, "[redacted]")
                    detail = f" ({' '.join(description.split())[:200]})" if description else ""
            except (OSError, ValueError):
                pass
        raise RuntimeError(f"{label}: HTTP {error.code}{detail}") from None
    except (URLError, TimeoutError):
        raise RuntimeError(f"{label}: connection failed or timed out") from None


def telegram(token, method, fields, apk=None):
    headers = {"Content-Type": "application/json"}
    data = json.dumps(fields, ensure_ascii=False).encode()
    if apk is not None:
        name, content = apk
        boundary = uuid4().hex
        form_fields = {
            key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
            for key, value in fields.items()
        }
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
            for key, value in form_fields.items()
        ]
        parts.extend((
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
            'Content-Type: application/vnd.android.package-archive\r\n\r\n'.encode(),
            content,
            f"\r\n--{boundary}--\r\n".encode(),
        ))
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        data = b"".join(parts)
    request = Request(f"https://api.telegram.org/bot{token}/{method}", data=data, headers=headers)
    result = request_json(request, f"Telegram {method}", timeout=120)
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method} refused the request.")
    return result["result"]


def check_channel(token, chat_id):
    bot = telegram(token, "getMe", {})
    chat = telegram(token, "getChat", {"chat_id": chat_id})
    if chat.get("type") != "channel":
        raise RuntimeError("TELEGRAM_CHAT_ID must point to a Telegram channel.")
    member = telegram(token, "getChatMember", {"chat_id": chat["id"], "user_id": bot["id"]})
    if member.get("status") != "administrator" or not member.get("can_post_messages"):
        raise RuntimeError("The bot needs the channel's Post Messages permission.")
    print("Telegram channel and posting permission verified. No message was sent.")


def find_apk(release, repository):
    tag = release["tag_name"]
    if not re.fullmatch(RELEASE_TAG_PATTERN, tag):
        raise RuntimeError("Unexpected release tag.")
    expected_name = f"NeoIM-{tag}.apk"
    url = f"https://api.github.com/repos/{repository}/releases/{int(release['id'])}"
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"}
    for attempt in range(7):
        current = request_json(Request(url, headers=headers), "GitHub release")
        if current.get("draft"):
            raise RuntimeError("The release is a draft.")
        for asset in current["assets"]:
            if asset["name"] == expected_name and asset.get("state") == "uploaded":
                return asset
        if attempt < 6:
            time.sleep(10)
    raise RuntimeError(f"The published release has no uploaded {expected_name}.")


def download_apk(asset, repository):
    url = asset["browser_download_url"]
    if not url.startswith(f"https://github.com/{repository}/releases/download/"):
        raise RuntimeError("Unexpected APK download address.")
    if not 0 < asset["size"] <= MAX_APK_BYTES:
        raise RuntimeError("The APK exceeds Telegram's 50 MB Bot API upload limit or is empty.")
    try:
        with urlopen(url, timeout=45) as response:
            content = response.read(MAX_APK_BYTES + 1)
    except (URLError, TimeoutError):
        raise RuntimeError("Could not download the release APK from GitHub.") from None
    if len(content) != asset["size"]:
        raise RuntimeError("The APK download size does not match the GitHub release.")
    digest = asset.get("digest")
    if digest and digest != f"sha256:{hashlib.sha256(content).hexdigest()}":
        raise RuntimeError("The APK checksum does not match the GitHub release.")
    return asset["name"], content


def text_units(text):
    return len(text.encode("utf-16-le")) // 2


def split_message(text, limit):
    while text:
        if text_units(text) <= limit:
            yield text
            break
        prefix = text[:limit].encode("utf-16-le")[:limit * 2].decode("utf-16-le", errors="ignore")
        end = len(prefix)
        newline = text.rfind("\n", 0, end)
        if newline >= end // 2:
            end = newline + 1
        yield text[:end]
        text = text[end:]


def format_notes(text, bold_title=False):
    lines = text.split("\n")
    formatted = []
    for index, line in enumerate(lines):
        line_html = re.sub(r"`([^`]+)`", r"<code>\1</code>", escape(line))
        section = line.strip() and index + 1 < len(lines) and lines[index + 1].lstrip().startswith(("• ", "- "))
        if (bold_title and index == 0) or section:
            line_html = f"<b>{line_html}</b>"
        formatted.append(line_html)
    return "\n".join(formatted)


def publish(token, chat_id, event):
    release = event["release"]
    repository = event["repository"]["full_name"]
    asset = find_apk(release, repository)
    apk = download_apk(asset, repository)
    title = (release.get("name") or "").strip() or release["tag_name"]
    notes = (release.get("body") or "").strip()
    summary = notes if notes.startswith(title) else "\n\n".join(filter(None, (title, notes)))
    link_label = "Скачать APK с GitHub"
    caption_limit = CAPTION_LIMIT - text_units("\n\n" + link_label)
    too_long = text_units(summary) > caption_limit
    caption = next(split_message(title, caption_limit)).strip() if too_long else summary
    download_link = f'<a href="{escape(asset["browser_download_url"], quote=True)}">{link_label}</a>'
    fields = {
        "chat_id": chat_id,
        "caption": f"{format_notes(caption, bold_title=True)}\n\n{download_link}",
        "parse_mode": "HTML",
    }
    post = telegram(token, "sendDocument", fields, apk)
    print(f"Published {apk[0]} as Telegram message {post['message_id']}.")
    if too_long:
        for chunk in split_message(notes or summary, MESSAGE_LIMIT):
            telegram(token, "sendMessage", {
                "chat_id": chat_id,
                "text": format_notes(chunk),
                "parse_mode": "HTML",
                "reply_parameters": {"message_id": post["message_id"]},
            })


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Configure TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in GitHub Actions secrets.")
    if re.fullmatch(r"-?\d+", chat_id):
        chat_id = int(chat_id)
    elif not re.fullmatch(r"@[A-Za-z0-9_]+", chat_id):
        raise RuntimeError("TELEGRAM_CHAT_ID must be a channel username beginning with @ or a numeric channel ID.")
    event_name = os.environ["GITHUB_EVENT_NAME"]
    if event_name == "workflow_dispatch":
        tag = os.environ.get("RELEASE_TAG", "").strip()
        if not tag:
            check_channel(token, chat_id)
            return
        if not re.fullmatch(RELEASE_TAG_PATTERN, tag):
            raise RuntimeError("Unexpected release tag.")
        repository = os.environ["GITHUB_REPOSITORY"]
        url = f"https://api.github.com/repos/{repository}/releases/tags/{tag}"
        headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"}
        release = request_json(Request(url, headers=headers), "GitHub release")
        publish(token, chat_id, {"release": release, "repository": {"full_name": repository}})
    elif event_name == "release":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        if event.get("action") == "published" and not event["release"].get("draft"):
            publish(token, chat_id, event)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(str(error))
