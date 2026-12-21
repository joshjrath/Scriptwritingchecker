"""The Discord embeds the bot posts."""

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scriptcheck.alerts import DUE_IN, OVERDUE, Alert
from scriptcheck.config import Config
from scriptcheck.discord_format import (
    MESSAGE_EMBED_LIMIT,
    RED,
    alert_embed,
    batch_embeds,
    digest_embeds,
    ts,
)
from scriptcheck.engine import build_assignments
from scriptcheck.models import Assignment, Status, Submission
from scriptcheck.notify import build_payloads
from scriptcheck.sources.export_json import load_threads

FIXTURE = Path(__file__).parent / "fixtures" / "sample_threads.json"
NOW = datetime(2026, 9, 20, 19, 30, tzinfo=timezone.utc)
CONFIG = Config(
    my_user_ids=["111111111111111111"],
    my_roles=["SCRIPT"],
    overrides_file="/nonexistent-overrides.json",
)


def board():
    return build_assignments(load_threads(FIXTURE), CONFIG, now=NOW)


class TestDigest(unittest.TestCase):
    def setUp(self):
        self.embeds = digest_embeds(board(), now=NOW, board_url="https://board")

    def test_header_summarises_and_links_the_board(self):
        header = self.embeds[0]
        self.assertEqual(header["url"], "https://board")
        self.assertIn("2 overdue", header["description"])
        self.assertEqual(header["color"], RED)

    def test_sections_are_most_urgent_first(self):
        titles = [e["title"] for e in self.embeds[1:]]
        self.assertTrue(titles[0].startswith("\U0001f534  Overdue · 2"))
        self.assertLess(
            next(i for i, t in enumerate(titles) if "Due today" in t),
            next(i for i, t in enumerate(titles) if "Coming up" in t),
        )

    def test_times_are_discord_timestamps(self):
        overdue = self.embeds[1]["description"]
        self.assertIn("was due <t:", overdue)
        self.assertIn(":R>", overdue)
        self.assertIn("`VIDEO-006`", overdue)
        self.assertIn("(https://discord.com/channels/900/1003)", overdue)

    def test_old_deliveries_are_left_off(self):
        # Both fixture deliveries are a few days old; a month later they drop off.
        later = digest_embeds(board(), now=NOW + timedelta(days=30))
        self.assertFalse(any("Delivered" in e["title"] for e in later[1:]))
        self.assertIn("older deliveries", later[0]["description"])

    def test_every_embed_fits_discord(self):
        for embed in self.embeds:
            self.assertLessEqual(len(embed.get("description", "")), 4096)
            self.assertLessEqual(len(embed["title"]), 256)


class TestAlertCards(unittest.TestCase):
    def test_overdue_card(self):
        deadline = NOW - timedelta(hours=3)
        embed = alert_embed(
            Alert(OVERDUE, "1", "A Script", "late", "https://x", deadline, "VIDEO-1", 5000)
        )
        self.assertEqual(embed["author"]["name"], "Deadline missed")
        self.assertEqual(embed["url"], "https://x")
        self.assertIn(ts(deadline, "R"), embed["description"])
        self.assertIn("5,000 words", embed["description"])

    def test_due_in_card_counts_down(self):
        deadline = NOW + timedelta(hours=2)
        embed = alert_embed(Alert(DUE_IN, "1", "A Script", "soon", deadline=deadline))
        self.assertIn(ts(deadline, "R"), embed["description"])
        self.assertNotIn("url", embed)


class TestBatching(unittest.TestCase):
    def test_at_most_ten_embeds_a_message(self):
        embeds = [{"title": str(i), "description": "x"} for i in range(23)]
        batches = batch_embeds(embeds)
        self.assertEqual([len(b) for b in batches], [10, 10, 3])
        self.assertTrue(all(len(b) <= MESSAGE_EMBED_LIMIT for b in batches))

    def test_large_embeds_split_by_size(self):
        embeds = [{"title": "t", "description": "x" * 3000} for _ in range(3)]
        self.assertEqual(len(batch_embeds(embeds)), 3)

    def test_ping_rides_on_the_first_message_only(self):
        embeds = [{"title": str(i), "description": "x"} for i in range(12)]
        payloads = build_payloads(embeds=embeds, mention_user_ids=["111"])
        self.assertEqual(payloads[0]["content"], "<@111>")
        self.assertNotIn("content", payloads[1])
        self.assertEqual(len(payloads[1]["embeds"]), 2)


if __name__ == "__main__":
    unittest.main()
