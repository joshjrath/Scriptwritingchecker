"""Push a digest to a Discord webhook (stdlib only)."""

from __future__ import annotations

import copy
import json
import urllib.error
import urllib.request
import uuid

MAX_LEN = 1900


def chunk(text: str, limit: int = MAX_LEN) -> list[str]:
    """Split on line boundaries so each chunk fits a Discord message."""

    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines():
        line = line[:limit]
        if size + len(line) + 1 > limit and current:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return [c for c in chunks if c.strip()]


def mention_payload(user_ids) -> tuple[str, dict]:
    """The ping prefix and the allowed_mentions that make it ping.

    ``user_ids`` is a list of user IDs, or ``"everyone"`` / ``"here"`` to
    ping the whole channel. With IDs, Discord only pings the users named in
    ``allowed_mentions.users``, so nothing else in a message (a role or
    @everyone quoted from a brief) can.
    """

    if isinstance(user_ids, str):
        target = user_ids.strip().lower().lstrip("@")
        if target in ("everyone", "here"):
            return f"@{target}", {"parse": ["everyone"]}
        user_ids = [user_ids]
    ids = list(dict.fromkeys(
        str(u).strip() for u in (user_ids or []) if str(u).strip().isdigit()
    ))
    prefix = " ".join(f"<@{u}>" for u in ids)
    return prefix, {"parse": [], "users": ids[:100]}


def with_image(embed: dict, name: str, data: bytes) -> dict:
    """Mark an embed to carry a drawn PNG, uploaded alongside the message."""

    embed = dict(embed)
    embed["_file"] = (name, data)
    return embed


def _attach(payload: dict) -> dict:
    """Move each embed's picture into the message's uploads."""

    files = []
    for embed in payload.get("embeds", []):
        drawn = embed.pop("_file", None)
        if drawn:
            name, data = drawn
            embed["image"] = {"url": f"attachment://{name}"}
            files.append((name, data))
    if files:
        payload["_files"] = files
    return payload


def without_files(payload: dict) -> dict:
    """The same message with its pictures taken off, as a fallback."""

    bare = {k: copy.deepcopy(v) for k, v in payload.items() if k != "_files"}
    for embed in bare.get("embeds", []):
        if str(embed.get("image", {}).get("url", "")).startswith("attachment://"):
            embed.pop("image")
    return bare


def encode_multipart(payload: dict) -> tuple[bytes, str]:
    """A webhook body with uploads, in the shape Discord expects."""

    files = payload.get("_files", [])
    body = {k: v for k, v in payload.items() if k != "_files"}
    body["attachments"] = [{"id": i, "filename": name} for i, (name, _) in enumerate(files)]
    boundary = uuid.uuid4().hex
    parts = [
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="payload_json"\r\n'
        "Content-Type: application/json\r\n\r\n".encode()
        + json.dumps(body).encode()
        + b"\r\n"
    ]
    for i, (name, data) in enumerate(files):
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="files[{i}]"; filename="{name}"\r\n'
            "Content-Type: image/png\r\n\r\n".encode()
            + data
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def build_payloads(
    content: str = "",
    embeds=None,
    username: str = "Script Check",
    mention_user_ids=None,
) -> list[dict]:
    """The webhook messages for some text and/or embeds.

    With ``mention_user_ids``, the first message opens with a ping to them.
    Without, nobody is pinged, whatever the text says.
    """

    from .discord_format import batch_embeds

    prefix, allowed = mention_payload(mention_user_ids)
    if prefix:
        content = f"{prefix}\n{content}" if content else prefix
    else:
        allowed = {"parse": []}
    texts = chunk(content) if content else []
    batches = batch_embeds([dict(e) for e in (embeds or [])])
    payloads: list[dict] = []
    for i in range(max(len(texts), len(batches))):
        payload: dict = {"username": username, "allowed_mentions": allowed}
        if i < len(texts):
            payload["content"] = texts[i]
        if i < len(batches):
            payload["embeds"] = batches[i]
        payloads.append(_attach(payload))
    return payloads


def send_webhook(
    url: str,
    content: str = "",
    username: str = "Script Check",
    mention_user_ids=None,
    embeds=None,
) -> int:
    """Post to a Discord webhook. Returns the number of messages sent."""

    if not url:
        raise ValueError("No webhook URL configured.")
    sent = 0
    for message in build_payloads(content, embeds, username, mention_user_ids):
        if message.get("_files"):
            try:
                _post(url, *encode_multipart(message))
            except (urllib.error.HTTPError, OSError):
                # A picture must never cost the reminder: send it bare.
                _post(url, json.dumps(without_files(message)).encode(), "application/json")
        else:
            _post(url, json.dumps(message).encode(), "application/json")
        sent += 1
    return sent


#: Discord sits behind Cloudflare, which answers Python's default
#: "Python-urllib" User-Agent with 403 Forbidden.
USER_AGENT = "DiscordBot (scriptcheck, 1.0)"


def _post(url: str, data: bytes, content_type: str) -> None:
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": content_type, "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        if response.status >= 300:  # pragma: no cover - urllib raises instead
            raise RuntimeError(f"Webhook returned {response.status}")
