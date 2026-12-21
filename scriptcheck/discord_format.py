"""What the bot posts in Discord: colour-coded embeds instead of plain text.

Plain Markdown in a channel reads as a wall: long thread names, timestamps in
one fixed timezone, and every delivered script repeated twice a day. Embeds
give each status its own colour bar, and Discord's ``<t:...>`` timestamps show
every reader the time in their own timezone and count down live ("in 8 hours").

Pings never go in an embed (Discord ignores mentions there), so the mention
stays in the message text above the embeds.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from .models import Assignment, Status

# Discord's own palette, so it sits naturally in the client in light and dark.
RED = 0xED4245
ORANGE = 0xF0883E
YELLOW = 0xFEE75C
GREY = 0x80848E
BLURPLE = 0x5865F2
GREEN = 0x57F287
TEAL = 0x3BA55C

STATUS_STYLE = {
    Status.OVERDUE: ("\U0001f534", "Overdue", RED),
    Status.DUE_TODAY: ("\U0001f7e0", "Due today", ORANGE),
    Status.DUE_SOON: ("\U0001f7e1", "Due soon", YELLOW),
    Status.NO_DEADLINE: ("❓", "No deadline found", BLURPLE),
    Status.PENDING: ("⚪", "Coming up", GREY),
    Status.SUBMITTED_LATE: ("\U0001f7e2", "Delivered late", TEAL),
    Status.SUBMITTED: ("✅", "Delivered", GREEN),
}

#: The order sections appear in, most urgent first.
SECTION_ORDER = [
    Status.OVERDUE,
    Status.DUE_TODAY,
    Status.DUE_SOON,
    Status.NO_DEADLINE,
    Status.PENDING,
    Status.SUBMITTED_LATE,
    Status.SUBMITTED,
]

#: Delivered scripts older than this are left off the digest; the board has them.
DELIVERED_LOOKBACK = timedelta(days=7)

# Discord's limits, with a little headroom.
EMBED_DESC_LIMIT = 3900
MESSAGE_EMBED_LIMIT = 10
MESSAGE_CHAR_LIMIT = 5800


def ts(dt: Optional[datetime], style: str = "f") -> str:
    """A Discord timestamp: rendered in each reader's own timezone."""

    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return f"<t:{int(dt.timestamp())}:{style}>"


def _span(seconds: float) -> str:
    seconds = abs(int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _name(a: Assignment) -> str:
    return (a.title or a.thread_name or "Untitled").replace("[", "(").replace("]", ")")


def _link(text: str, url: str) -> str:
    return f"[{text}]({url})" if url else text


def item_block(a: Assignment, now: datetime) -> str:
    """Two short lines per script: its name, then the facts that matter."""

    head = f"**{_link(_clip(_name(a), 90), a.jump_url)}**"
    facts: list[str] = []
    if a.slot:
        facts.append(f"`{a.slot}`")
    first = a.first_submission
    if first and first.posted_at:
        facts.append(f"delivered {ts(first.posted_at, 'R')}")
        if a.deadline:
            gap = (a.deadline - first.posted_at).total_seconds()
            facts.append(f"{_span(gap)} early" if gap >= 0 else f"**{_span(gap)} late**")
    elif a.deadline:
        word = "was due" if a.deadline < now else "due"
        facts.append(f"{word} {ts(a.deadline, 'R')} · {ts(a.deadline, 'f')}")
    else:
        facts.append("no deadline in the brief")
    if a.word_count:
        facts.append(f"{a.word_count:,} words")
    lines = [head, " · ".join(facts)]
    for warning in a.warnings[:2]:
        lines.append(f"-# ⚠️ {_clip(warning.lstrip('! '), 160)}")
    return "\n".join(lines)


def _section_embeds(status: Status, blocks: list[str]) -> list[dict]:
    emoji, label, colour = STATUS_STYLE[status]
    embeds: list[dict] = []
    current: list[str] = []
    size = 0
    for block in blocks:
        if current and size + len(block) + 2 > EMBED_DESC_LIMIT:
            embeds.append(current)
            current, size = [], 0
        current.append(block)
        size += len(block) + 2
    if current:
        embeds.append(current)
    out = []
    for i, part in enumerate(embeds):
        title = f"{emoji}  {label} · {len(blocks)}" if i == 0 else f"{label} (cont.)"
        out.append({"title": title, "description": "\n\n".join(part), "color": colour})
    return out


def summary_line(items: Iterable[Assignment]) -> str:
    counts: dict[Status, int] = {}
    for a in items:
        counts[a.status] = counts.get(a.status, 0) + 1
    parts = [
        f"{STATUS_STYLE[s][0]} {counts[s]} {STATUS_STYLE[s][1].lower()}"
        for s in SECTION_ORDER
        if counts.get(s)
    ]
    return "  ·  ".join(parts) if parts else "Nothing on the board."


#: With the Runway picture, it already shows these; only what needs you gets a card.
ACTION_SECTIONS = {Status.OVERDUE, Status.DUE_TODAY, Status.DUE_SOON, Status.NO_DEADLINE}


def digest_embeds(
    items: list[Assignment],
    now: Optional[datetime] = None,
    title: str = "Script Board",
    board_url: str = "",
    picture: bool = False,
    tz: str = "America/New_York",
) -> list[dict]:
    """The twice-daily digest: a header, then one colour-coded card per status.

    With ``picture``, the header carries the Runway graphic, and only the
    sections that need you follow it, as clickable cards.
    """

    now = now or datetime.now(timezone.utc)
    shown = [
        a
        for a in items
        if a.status in STATUS_STYLE
        and (
            not a.status.is_submitted
            or not a.first_submission
            or not a.first_submission.posted_at
            or now - a.first_submission.posted_at <= DELIVERED_LOOKBACK
        )
    ]
    header: dict = {
        "title": title,
        "description": summary_line(i for i in items if i.status in STATUS_STYLE),
        "color": RED if any(a.status is Status.OVERDUE for a in items) else BLURPLE,
        "timestamp": now.astimezone(timezone.utc).isoformat(),
        "footer": {"text": "Script Check"},
    }
    if board_url:
        header["url"] = board_url
    if picture:
        drawn = _draw(lambda g: g.render_runway(items, now=now, tz=tz, title=title))
        if drawn:
            from .notify import with_image

            # The picture's own tiles carry the counts.
            header["description"] = ""
            header = with_image(header, "runway.png", drawn)
        else:
            picture = False
    embeds = [header]
    for status in SECTION_ORDER:
        if picture and status not in ACTION_SECTIONS:
            continue
        group = [a for a in shown if a.status is status]
        if group:
            embeds.extend(_section_embeds(status, [item_block(a, now) for a in group]))
    shown_ids = {id(a) for a in shown}
    hidden = sum(1 for a in items if a.status.is_submitted and id(a) not in shown_ids)
    if hidden:
        embeds[0]["description"] += f"\n-# {hidden} older deliveries are on the board, not repeated here."
    embeds[0]["description"] = embeds[0]["description"].strip()
    if not embeds[0]["description"]:
        embeds[0].pop("description")
    return embeds


def _draw(render) -> Optional[bytes]:
    """Draw a picture, or None if that is not possible here.

    A missing library or a drawing bug must never stop a reminder, so any
    failure falls back to the text cards.
    """

    try:
        from . import graphics

        if not graphics.available():
            return None
        return render(graphics)
    except Exception:  # pragma: no cover - logged by the caller's logger
        import logging

        logging.getLogger("scriptcheck").exception("drawing failed; sending text only")
        return None


def alert_embeds(alerts, now=None, picture: bool = False, tz: str = "America/New_York") -> list[dict]:
    """The live alerts as cards, each with its countdown-ring picture."""

    embeds = []
    for i, alert in enumerate(alerts[:MESSAGE_EMBED_LIMIT * 3]):
        embed = alert_embed(alert, now)
        if picture:
            drawn = _draw(lambda g: g.render_alert_card(alert, now=now, tz=tz))
            if drawn:
                from .notify import with_image

                # The card says it all; keep only the clickable title above it.
                embed.pop("description", None)
                embed = with_image(embed, f"alert-{i}.png", drawn)
        embeds.append(embed)
    return embeds


ALERT_STYLE = {
    "overdue": ("Deadline missed", RED),
    "due_in": ("Due soon", ORANGE),
    "new_assignment": ("New script assigned", BLURPLE),
    "delivered": ("Delivered", GREEN),
    "deadline_changed": ("Deadline moved", YELLOW),
    "needs_review": ("Check the brief", GREY),
}


def alert_embed(alert, now: Optional[datetime] = None) -> dict:
    """One live alert as a compact card: what happened, which script, when."""

    now = now or datetime.now(timezone.utc)
    label, colour = ALERT_STYLE.get(alert.kind, ("Update", GREY))
    deadline = getattr(alert, "deadline", None)
    lines: list[str] = []
    if alert.kind == "overdue" and deadline:
        lines.append(f"Was due {ts(deadline, 'R')}, and nothing has been delivered yet.")
    elif alert.kind == "due_in" and deadline:
        lines.append(f"Due **{ts(deadline, 'R')}** · {ts(deadline, 'f')}")
    elif alert.kind == "new_assignment" and deadline:
        lines.append(f"Due {ts(deadline, 'R')} · {ts(deadline, 'f')}")
    elif alert.kind == "deadline_changed" and deadline:
        lines.append(f"New deadline: **{ts(deadline, 'f')}** ({ts(deadline, 'R')})")
    else:
        lines.append(alert.text)
    facts = []
    if getattr(alert, "slot", ""):
        facts.append(f"`{alert.slot}`")
    if getattr(alert, "word_count", None):
        facts.append(f"{alert.word_count:,} words")
    if facts:
        lines.append(" · ".join(facts))
    embed = {
        "author": {"name": label},
        "title": _clip(alert.title or "Untitled", 240),
        "description": "\n".join(lines),
        "color": colour,
    }
    if alert.url:
        embed["url"] = alert.url
    return embed


def failure_embed(run_url: str) -> dict:
    return {
        "title": "Script board did not update",
        "description": (
            "The scheduled run failed, so the board is stale and no reminder was "
            "sent. Don't trust it until this is fixed."
        ),
        "color": RED,
        "url": run_url,
    }


def _embed_size(embed: dict) -> int:
    size = len(embed.get("title", "")) + len(embed.get("description", ""))
    size += len(embed.get("footer", {}).get("text", ""))
    size += len(embed.get("author", {}).get("name", ""))
    return size


def batch_embeds(embeds: list[dict]) -> list[list[dict]]:
    """Group embeds into messages within Discord's per-message limits."""

    batches: list[list[dict]] = []
    current: list[dict] = []
    size = 0
    for embed in embeds:
        n = _embed_size(embed)
        if current and (len(current) >= MESSAGE_EMBED_LIMIT or size + n > MESSAGE_CHAR_LIMIT):
            batches.append(current)
            current, size = [], 0
        current.append(embed)
        size += n
    if current:
        batches.append(current)
    return batches
