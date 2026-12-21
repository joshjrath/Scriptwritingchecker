"""Drawn graphics for Discord: the Runway digest and countdown-ring alert cards.

Text in a channel can say a deadline is close; a picture can *show* it. The
digest is drawn as a runway: every script is a fuse burning from NOW toward its
deadline, overdue ones have burned past it, and deliveries land as checks. Each
live alert is a card with a ring showing how much of the writing window is gone.

Everything is drawn at 2x and scaled down, which is how a library without
anti-aliased shapes still produces smooth curves. Pillow is optional: without
it, ``available()`` is False and the bot posts its embeds alone.
"""

from __future__ import annotations

import io
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from .models import Assignment, Status

try:  # pragma: no cover - exercised implicitly by every test that draws
    from PIL import Image, ImageDraw, ImageFont

    _HAVE_PIL = True
except Exception:  # pragma: no cover
    _HAVE_PIL = False

FONT_DIR = Path(__file__).parent / "fonts"

# Dark chart surface and inks, from the validated status palette. Status
# colour is never the only cue: every coloured mark sits beside a word.
SURFACE = (25, 25, 25)
RAISED = (34, 34, 36)
TEXT = (239, 239, 239)
TEXT_2 = (156, 156, 156)
GRID = (48, 48, 48)
AXIS = (71, 71, 71)
CRITICAL = (220, 60, 61)
SERIOUS = (241, 138, 89)
WARNING = (251, 179, 21)
GOOD = (10, 172, 35)
NEUTRAL = (156, 156, 156)
INFO = (88, 101, 242)

STATUS_COLOUR = {
    Status.OVERDUE: CRITICAL,
    Status.DUE_TODAY: SERIOUS,
    Status.DUE_SOON: WARNING,
    Status.PENDING: NEUTRAL,
    Status.NO_DEADLINE: NEUTRAL,
    Status.SUBMITTED_LATE: GOOD,
    Status.SUBMITTED: GOOD,
}

ROW_ORDER = [
    Status.OVERDUE,
    Status.DUE_TODAY,
    Status.DUE_SOON,
    Status.NO_DEADLINE,
    Status.PENDING,
    Status.SUBMITTED_LATE,
    Status.SUBMITTED,
]

WIDTH = 1200
SS = 2  # supersampling factor
MAX_ROWS = 8
DELIVERED_LOOKBACK = timedelta(days=7)
#: Assumed writing window when the brief never said when it was assigned.
DEFAULT_WINDOW = timedelta(days=7)


def available() -> bool:
    return _HAVE_PIL


# --- drawing primitives -----------------------------------------------------


class _Canvas:
    """A 2x canvas whose coordinates are given in output pixels."""

    _fonts: dict = {}

    def __init__(self, width: int, height: int):
        self.width, self.height = width, height
        self.image = Image.new("RGB", (width * SS, height * SS), SURFACE)
        self.draw = ImageDraw.Draw(self.image)

    @staticmethod
    def font(weight: str, size: int):
        key = (weight, size)
        if key not in _Canvas._fonts:
            name = {
                "regular": "Inter-Regular.otf",
                "semibold": "Inter-SemiBold.otf",
                "bold": "Inter-Bold.otf",
                "black": "Inter-ExtraBold.otf",
                "mono": "JetBrainsMono-Medium.ttf",
            }[weight]
            _Canvas._fonts[key] = ImageFont.truetype(str(FONT_DIR / name), size * SS)
        return _Canvas._fonts[key]

    def text(self, xy, text, weight="regular", size=28, fill=TEXT, anchor="la", spacing=0):
        x, y = xy
        font = self.font(weight, size)
        if spacing:
            # Letter-spaced caps for kickers: draw glyph by glyph, from the left.
            width = self.text_width(text, weight, size, spacing)
            if anchor[0] == "r":
                x -= width
            elif anchor[0] == "m":
                x -= width / 2
            anchor = "l" + anchor[1]
            cx = x * SS
            for ch in text:
                self.draw.text((cx, y * SS), ch, font=font, fill=fill, anchor=anchor)
                cx += font.getlength(ch) + spacing * SS
            return
        self.draw.text((x * SS, y * SS), text, font=font, fill=fill, anchor=anchor)

    def label(self, xy, text, weight, size, fill, backing, anchor="lm"):
        x, y = xy
        w = self.text_width(text, weight, size)
        left = x - (w if anchor[0] == "r" else w / 2 if anchor[0] == "m" else 0)
        self.rounded((left - 8, y - size * 0.7, left + w + 8, y + size * 0.7), 8, fill=backing)
        self.text(xy, text, weight, size, fill, anchor=anchor)

    def text_width(self, text, weight="regular", size=28, spacing=0) -> float:
        width = self.font(weight, size).getlength(text) / SS
        return width + spacing * max(len(text) - 1, 0) if spacing else width

    def fit(self, text, weight, size, max_width) -> str:
        if self.text_width(text, weight, size) <= max_width:
            return text
        while text and self.text_width(text + "…", weight, size) > max_width:
            text = text[:-1]
        return text.rstrip() + "…"

    def line(self, a, b, fill, width):
        (x1, y1), (x2, y2) = a, b
        self.draw.line([(x1 * SS, y1 * SS), (x2 * SS, y2 * SS)], fill=fill, width=int(width * SS))
        # Round caps, so a fuse reads as a soft stroke rather than a slab.
        r = width / 2
        for x, y in (a, b):
            self.circle((x, y), r, fill)

    def dashed(self, a, b, fill, width, dash=10, gap=10):
        (x1, y1), (x2, y2) = a, b
        length = math.hypot(x2 - x1, y2 - y1)
        if not length:
            return
        dx, dy = (x2 - x1) / length, (y2 - y1) / length
        pos = 0.0
        while pos < length:
            end = min(pos + dash, length)
            self.line((x1 + dx * pos, y1 + dy * pos), (x1 + dx * end, y1 + dy * end), fill, width)
            pos += dash + gap

    def circle(self, centre, radius, fill=None, outline=None, width=0):
        x, y = centre
        box = [(x - radius) * SS, (y - radius) * SS, (x + radius) * SS, (y + radius) * SS]
        self.draw.ellipse(box, fill=fill, outline=outline, width=int(width * SS))

    def arc(self, centre, radius, start, end, fill, width):
        x, y = centre
        box = [(x - radius) * SS, (y - radius) * SS, (x + radius) * SS, (y + radius) * SS]
        self.draw.arc(box, start, end, fill=fill, width=int(width * SS))

    def rounded(self, box, radius, fill=None, outline=None, width=0):
        x1, y1, x2, y2 = box
        self.draw.rounded_rectangle(
            [x1 * SS, y1 * SS, x2 * SS, y2 * SS],
            radius=radius * SS,
            fill=fill,
            outline=outline,
            width=int(width * SS),
        )

    def png(self) -> bytes:
        out = self.image.resize((self.width, self.height), Image.LANCZOS)
        buffer = io.BytesIO()
        out.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


def _glyph(c: _Canvas, kind: str, centre, radius, colour):
    """A small status icon: a filled disc with a white symbol inside."""

    x, y = centre
    c.circle(centre, radius, fill=colour)
    ink = (11, 11, 11) if colour == WARNING else (255, 255, 255)
    w = max(radius * 0.2, 2.5)
    r = radius
    if kind == "alert":
        c.line((x, y - r * 0.45), (x, y + r * 0.1), ink, w)
        c.circle((x, y + r * 0.42), w * 0.65, fill=ink)
    elif kind == "clock":
        c.line((x, y), (x, y - r * 0.5), ink, w)
        c.line((x, y), (x + r * 0.38, y + r * 0.16), ink, w)
    elif kind == "check":
        c.line((x - r * 0.42, y + r * 0.02), (x - r * 0.1, y + r * 0.34), ink, w)
        c.line((x - r * 0.1, y + r * 0.34), (x + r * 0.45, y - r * 0.32), ink, w)
    elif kind == "plus":
        c.line((x - r * 0.42, y), (x + r * 0.42, y), ink, w)
        c.line((x, y - r * 0.42), (x, y + r * 0.42), ink, w)
    elif kind == "move":
        c.line((x - r * 0.45, y), (x + r * 0.4, y), ink, w)
        c.line((x + r * 0.4, y), (x + r * 0.08, y - r * 0.3), ink, w)
        c.line((x + r * 0.4, y), (x + r * 0.08, y + r * 0.3), ink, w)
    else:  # question
        c.text((x, y + r * 0.04), "?", "black", int(r * 1.2), ink, anchor="mm")


def _span(seconds: float) -> str:
    seconds = abs(int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m"


def _zone(tz: str):
    try:
        return ZoneInfo(tz)
    except Exception:  # pragma: no cover - bad config falls back to UTC
        return timezone.utc


def _local(dt: datetime, tz: str, fmt: str) -> str:
    return dt.astimezone(_zone(tz)).strftime(fmt).replace(" 0", " ")


def _name(a: Assignment) -> str:
    return a.title or a.thread_name or "Untitled"


# --- the Runway: the digest graphic --------------------------------------------


def _runway_rows(items: list[Assignment], now: datetime) -> list[Assignment]:
    rows = []
    for status in ROW_ORDER:
        for a in items:
            if a.status is not status:
                continue
            if status.is_submitted:
                first = a.first_submission
                if not (first and first.posted_at and now - first.posted_at <= DELIVERED_LOOKBACK):
                    continue
            rows.append(a)
    return rows


def render_runway(
    items: list[Assignment],
    now: Optional[datetime] = None,
    tz: str = "America/New_York",
    title: str = "Script Runway",
) -> bytes:
    """The digest as one picture: every script on a shared timeline."""

    now = now or datetime.now(timezone.utc)
    rows = _runway_rows(items, now)
    shown, extra = rows[:MAX_ROWS], max(len(rows) - MAX_ROWS, 0)

    pad = 56
    row_h = 100
    top = 300
    plot_top = top + 64
    height = plot_top + max(len(shown), 1) * row_h + 96
    c = _Canvas(WIDTH, height)

    # Header -----------------------------------------------------------------
    c.text((pad, 52), title.upper(), "semibold", 26, TEXT_2, spacing=4)
    zone_abbr = now.astimezone(_zone(tz)).strftime("%Z")
    c.text(
        (WIDTH - pad, 52),
        _local(now, tz, "%a %b %d · %I:%M %p ").upper() + zone_abbr,
        "semibold", 26, TEXT_2, anchor="ra", spacing=2,
    )

    counts = {
        "overdue": sum(a.status is Status.OVERDUE for a in items),
        "due": sum(a.status in (Status.DUE_TODAY, Status.DUE_SOON) for a in items),
        "upcoming": sum(a.status in (Status.PENDING, Status.NO_DEADLINE) for a in items),
        "delivered": sum(
            1 for a in rows if a.status.is_submitted
        ),
    }
    tiles = [
        ("overdue", "Overdue", CRITICAL, "alert"),
        ("due", "Due soon", SERIOUS, "clock"),
        ("upcoming", "Coming up", NEUTRAL, "clock"),
        ("delivered", "Delivered · 7d", GOOD, "check"),
    ]
    tile_w = (WIDTH - pad * 2 - 24 * 3) / 4
    for i, (key, label, colour, glyph) in enumerate(tiles):
        x = pad + i * (tile_w + 24)
        hot = key == "overdue" and counts[key]
        c.rounded(
            (x, 104, x + tile_w, 252), 20,
            fill=(52, 26, 27) if hot else RAISED,
            outline=CRITICAL if hot else None, width=2 if hot else 0,
        )
        c.text((x + 28, 126), str(counts[key]), "black", 76, TEXT)
        _glyph(c, glyph, (x + 40, 222), 12, colour if counts[key] else AXIS)
        c.text((x + 62, 222), label, "semibold", 27, TEXT if counts[key] else TEXT_2, anchor="lm")

    # Timeline geometry ---------------------------------------------------------
    label_w = 460
    x0 = pad + label_w + 20
    x1 = WIDTH - pad - 118  # room for the label after the last marker
    deadlines = [a.deadline for a in shown if a.deadline]
    deliveries = [
        a.first_submission.posted_at
        for a in shown
        if a.first_submission and a.first_submission.posted_at
    ]
    start = min([now - timedelta(days=1)] + deadlines + deliveries)
    end = max([now + timedelta(days=3)] + deadlines)
    past = (now - max(start, now - timedelta(days=7))).total_seconds() + 6 * 3600
    future = (min(end, now + timedelta(days=14)) - now).total_seconds() + 6 * 3600
    nx = x0 + (x1 - x0) * 0.3

    def X(dt: datetime) -> float:
        # A runway in perspective: the next hours get the most room, and the
        # days further out compress toward the horizon on either side of NOW.
        d = (dt - now).total_seconds()
        if d >= 0:
            return nx + (x1 - nx) * min(d / future, 1.0) ** 0.6
        return nx - (nx - x0) * min(-d / past, 1.0) ** 0.6

    grid_bottom = plot_top + max(len(shown), 1) * row_h
    row_fill = {}
    for i in range(len(shown)):
        cy = plot_top + i * row_h + row_h / 2
        row_fill[i] = (31, 31, 32) if i % 2 == 0 else SURFACE
        if i % 2 == 0:
            c.rounded((pad - 16, cy - row_h / 2 + 6, WIDTH - pad + 16, cy + row_h / 2 - 6), 14, fill=row_fill[i])

    # Day grid at local midnights; a label only where it has room to breathe.
    zone = _zone(tz)
    day = (now - timedelta(seconds=past)).astimezone(zone).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) + timedelta(days=1)
    horizon = now + timedelta(seconds=future)
    pill_w = 74
    taken = [(nx - pill_w / 2 - 10, nx + pill_w / 2 + 10)]
    while day < horizon:
        x = X(day)
        c.line((x, plot_top - 4), (x, grid_bottom), GRID, 1.5)
        text = day.strftime("%a %d").upper()
        w = c.text_width(text, "semibold", 22, 1)
        span = (x - w / 2 - 8, x + w / 2 + 8)
        if all(span[1] < a or span[0] > b for a, b in taken) and span[1] < WIDTH - pad:
            c.text((x, top + 28), text, "semibold", 22, TEXT_2, anchor="mm", spacing=1)
            taken.append(span)
        day += timedelta(days=1)

    # NOW: the one line everything is measured against.
    c.line((nx, plot_top - 8), (nx, grid_bottom + 8), TEXT, 3)
    c.rounded((nx - pill_w / 2, top + 10, nx + pill_w / 2, top + 46), 18, fill=TEXT)
    c.text((nx, top + 28), "NOW", "black", 20, SURFACE, anchor="mm")

    if not shown:
        c.text((WIDTH / 2, plot_top + row_h / 2), "Nothing on the runway.", "semibold", 30, TEXT_2, anchor="mm")

    # Rows ----------------------------------------------------------------------
    for i, a in enumerate(shown):
        cy = plot_top + i * row_h + row_h / 2
        colour = STATUS_COLOUR.get(a.status, NEUTRAL)
        bg = row_fill[i]

        glyph = {
            Status.OVERDUE: "alert",
            Status.NO_DEADLINE: "question",
            Status.SUBMITTED: "check",
            Status.SUBMITTED_LATE: "check",
        }.get(a.status, "clock")
        _glyph(c, glyph, (pad + 15, cy - 14), 15, colour)
        c.text((pad + 42, cy - 14), c.fit(_name(a), "semibold", 31, label_w - 46), "semibold", 31, TEXT, anchor="lm")
        sub = " · ".join(
            bit for bit in (a.slot, f"{a.word_count:,} words" if a.word_count else "") if bit
        )
        if sub:
            c.text((pad + 42, cy + 23), sub, "mono", 22, TEXT_2, anchor="lm")

        first = a.first_submission
        if first and first.posted_at:
            dx = X(first.posted_at)
            end_x = dx
            if a.deadline:
                tx = X(a.deadline)
                end_x = max(dx, tx)
                c.line((tx, cy - 18), (tx, cy + 18), TEXT_2, 2)
                if abs(dx - tx) > 2:
                    c.line((min(dx, tx), cy), (max(dx, tx), cy), GOOD if dx <= tx else CRITICAL, 4)
                gap = (a.deadline - first.posted_at).total_seconds()
                text = f"{_span(gap)} early" if gap >= 0 else f"{_span(gap)} late"
            else:
                text = "delivered"
            c.circle((dx, cy), 19, fill=bg)
            _glyph(c, "check", (dx, cy), 15, GOOD)
            c.label((end_x + 30, cy), text, "semibold", 26, TEXT_2, bg)
        elif a.deadline and a.deadline < now:
            dx = X(a.deadline)
            # The fuse has burned past the deadline: a hot stroke up to NOW.
            c.line((dx, cy), (nx, cy), CRITICAL, 10)
            c.circle((dx, cy), 15, fill=bg, outline=CRITICAL, width=6)
            c.label((nx + 22, cy), f"{_span((now - a.deadline).total_seconds())} late", "bold", 31, TEXT, bg)
        elif a.deadline:
            dx = X(a.deadline)
            c.line((nx, cy), (dx, cy), colour, 10)
            c.circle((dx, cy), 17, fill=bg)
            c.circle((dx, cy), 12, fill=colour)
            c.label((dx + 28, cy), _span((a.deadline - now).total_seconds()), "bold", 31, TEXT, bg)
        else:
            c.dashed((nx, cy), (x1, cy), NEUTRAL, 4)
            c.label((x1 + 16, cy), "no date", "semibold", 26, TEXT_2, bg)

    footer = f"Times in {zone_abbr} · deliveries from the last 7 days"
    if extra:
        footer = f"+{extra} more on the board · " + footer
    c.text((pad, height - 44), footer, "regular", 25, TEXT_2, anchor="lm")
    return c.png()


# --- alert cards -------------------------------------------------------------

ALERT_LOOK = {
    "overdue": ("DEADLINE MISSED", CRITICAL, "alert"),
    "due_in": ("DUE SOON", SERIOUS, "clock"),
    "new_assignment": ("NEW SCRIPT", INFO, "plus"),
    "delivered": ("DELIVERED", GOOD, "check"),
    "deadline_changed": ("DEADLINE MOVED", WARNING, "move"),
    "needs_review": ("CHECK THE BRIEF", NEUTRAL, "question"),
}


def _wrap(c: _Canvas, text: str, weight: str, size: int, width: float, lines: int) -> list[str]:
    words, out, current = text.split(), [], ""
    for word in words:
        trial = f"{current} {word}".strip()
        if c.text_width(trial, weight, size) <= width:
            current = trial
            continue
        if current:
            out.append(current)
        current = word
        if len(out) == lines:
            break
    if current and len(out) < lines:
        out.append(current)
    if len(out) == lines and " ".join(out) != " ".join(words):
        out[-1] = c.fit(out[-1] + " …", weight, size, width)
    return out


def render_alert_card(alert, now: Optional[datetime] = None, tz: str = "America/New_York") -> bytes:
    """One alert as a card: what happened, how far gone, and the countdown ring."""

    now = now or datetime.now(timezone.utc)
    kicker, colour, glyph = ALERT_LOOK.get(alert.kind, ("UPDATE", NEUTRAL, "question"))
    height = 460
    pad = 56
    c = _Canvas(WIDTH, height)
    deadline = getattr(alert, "deadline", None)
    assigned = getattr(alert, "assigned_at", None)
    delivered = getattr(alert, "delivered_at", None)

    # Ring: how much of the writing window has gone.
    rx, ry, rr = WIDTH - pad - 150, height / 2, 132
    c.circle((rx, ry), rr + 22, fill=RAISED)
    c.arc((rx, ry), rr, 0, 360, GRID, 22)
    fraction = None
    if deadline:
        opened = assigned if assigned and assigned < deadline else deadline - DEFAULT_WINDOW
        until = delivered or now
        total = (deadline - opened).total_seconds()
        fraction = max(0.0, min(1.0, (until - opened).total_seconds() / total)) if total > 0 else 1.0
    if fraction is not None:
        if fraction > 0:
            c.arc((rx, ry), rr, -90, -90 + 360 * fraction, colour, 22)
        if fraction < 1:
            # The tip: where the window stands right now, ringed off the track.
            tip = math.radians(-90 + 360 * fraction)
            at = (rx + rr * math.cos(tip), ry + rr * math.sin(tip))
            c.circle(at, 19, fill=RAISED)
            c.circle(at, 14, fill=colour)

    if alert.kind == "overdue":
        centre, under = "100%", "WINDOW GONE"
    elif alert.kind == "delivered":
        centre, under = None, "DELIVERED"
    elif fraction is not None:
        centre, under = f"{round(fraction * 100)}%", "WINDOW USED"
    else:
        centre, under = "?", "NO DEADLINE"
    if centre:
        c.text((rx, ry - 10), centre, "black", 56, TEXT, anchor="mm")
    else:
        _glyph(c, "check", (rx, ry - 12), 40, GOOD)
    c.text((rx, ry + 42), under, "semibold", 17, TEXT_2, anchor="mm", spacing=3)

    # Kicker, title, big number.
    text_w = rx - rr - 40 - pad - 24
    _glyph(c, glyph, (pad + 20, 70), 20, colour)
    c.text((pad + 54, 70), kicker, "bold", 24, TEXT, anchor="lm", spacing=4)
    lines = _wrap(c, alert.title or "Untitled", "bold", 44, text_w, 2)
    for i, line in enumerate(lines):
        c.text((pad, 116 + i * 54), line, "bold", 44, TEXT)

    figure, unit = "", ""
    if alert.kind == "overdue" and deadline:
        figure, unit = _span((now - deadline).total_seconds()), "LATE"
    elif alert.kind in ("due_in", "new_assignment") and deadline:
        figure, unit = _span((deadline - now).total_seconds()), "LEFT"
    elif alert.kind == "delivered" and deadline and delivered:
        gap = (deadline - delivered).total_seconds()
        figure, unit = _span(gap), "EARLY" if gap >= 0 else "LATE"
    elif alert.kind == "deadline_changed" and deadline:
        figure, unit = _local(deadline, tz, "%b %d"), _local(deadline, tz, "%I:%M %p").upper()
    elif alert.kind == "needs_review":
        figure, unit = "?", "NO DATE READ"
    fig_y = 116 + len(lines) * 54 + 22
    if figure:
        c.text((pad - 4, fig_y), figure, "black", 104, TEXT)
        fw = c.text_width(figure, "black", 104)
        c.text((pad + fw + 18, fig_y + 92), unit, "bold", 26, TEXT_2, anchor="ls", spacing=3)

    facts = [getattr(alert, "slot", "")]
    if getattr(alert, "word_count", None):
        facts.append(f"{alert.word_count:,} words")
    if deadline:
        facts.append("due " + _local(deadline, tz, "%a %b %d, %I:%M %p ") + deadline.astimezone(_zone(tz)).strftime("%Z"))
    c.text((pad, height - 52), "  ·  ".join(f for f in facts if f), "mono", 22, TEXT_2, anchor="lm")
    return c.png()
