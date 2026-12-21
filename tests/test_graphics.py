"""The drawn pictures: they render, at the right size, for every case."""

import io
import json
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from PIL import Image

from scriptcheck import notify
from scriptcheck.alerts import ALL_KINDS, Alert
from scriptcheck.config import Config
from scriptcheck.discord_format import digest_embeds
from scriptcheck.engine import build_assignments
from scriptcheck.graphics import WIDTH, render_alert_card, render_runway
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


def image(data):
    return Image.open(io.BytesIO(data))


class TestRunway(unittest.TestCase):
    def test_draws_the_board(self):
        picture = image(render_runway(board(), now=NOW))
        self.assertEqual(picture.format, "PNG")
        self.assertEqual(picture.width, WIDTH)

    def test_an_empty_board_still_draws(self):
        self.assertEqual(image(render_runway([], now=NOW)).width, WIDTH)

    def test_far_deadlines_do_not_break_the_scale(self):
        items = board()
        items[0].deadline = NOW + timedelta(days=90)
        items[1].deadline = NOW - timedelta(days=60)
        self.assertEqual(image(render_runway(items, now=NOW)).width, WIDTH)


class TestAlertCards(unittest.TestCase):
    def test_every_kind_draws(self):
        for kind in ALL_KINDS:
            for deadline in (None, NOW - timedelta(hours=3), NOW + timedelta(hours=3)):
                alert = Alert(
                    kind, "1", "A Rather Long Script Title That Has To Wrap Onto Two Lines Or More",
                    "text", deadline=deadline, slot="VIDEO-1", word_count=5000,
                    assigned_at=NOW - timedelta(days=4), delivered_at=NOW,
                )
                with self.subTest(kind=kind, deadline=deadline):
                    self.assertEqual(image(render_alert_card(alert, now=NOW)).width, WIDTH)


class TestDigestWithPicture(unittest.TestCase):
    def setUp(self):
        self.embeds = digest_embeds(board(), now=NOW, picture=True)
        self.payloads = notify.build_payloads(embeds=self.embeds, mention_user_ids=["111"])

    def test_the_header_carries_the_runway(self):
        first = self.payloads[0]
        self.assertEqual(first["embeds"][0]["image"]["url"], "attachment://runway.png")
        name, data = first["_files"][0]
        self.assertEqual(name, "runway.png")
        self.assertTrue(data.startswith(b"\x89PNG"))

    def test_only_what_needs_you_gets_a_card(self):
        titles = " ".join(e["title"] for e in self.embeds[1:])
        self.assertIn("Overdue", titles)
        self.assertNotIn("Coming up", titles)
        self.assertNotIn("Delivered", titles)

    def test_without_the_picture_every_section_is_listed(self):
        titles = " ".join(e["title"] for e in digest_embeds(board(), now=NOW)[1:])
        self.assertIn("Coming up", titles)


class TestUpload(unittest.TestCase):
    def test_multipart_shape(self):
        payload = notify.build_payloads(
            embeds=[notify.with_image({"title": "t"}, "a.png", b"\x89PNGdata")]
        )[0]
        body, kind = notify.encode_multipart(payload)
        self.assertTrue(kind.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="payload_json"', body)
        self.assertIn(b'name="files[0]"; filename="a.png"', body)
        self.assertIn(b"\x89PNGdata", body)
        self.assertIn(b'"attachments": [{"id": 0, "filename": "a.png"}]', body)
        self.assertNotIn(b"_files", body)

    def test_a_refused_upload_falls_back_to_text(self):
        sent = []

        class Ok:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(request, timeout=0):
            kind = request.headers["Content-type"]
            if kind.startswith("multipart/"):
                raise urllib.error.HTTPError(request.full_url, 400, "bad", {}, None)
            sent.append(json.loads(request.data))
            return Ok()

        with mock.patch.object(notify.urllib.request, "urlopen", urlopen):
            notify.send_webhook(
                "https://hook",
                embeds=[notify.with_image({"title": "t"}, "a.png", b"x")],
                mention_user_ids=["111"],
            )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["content"], "<@111>")
        self.assertNotIn("image", sent[0]["embeds"][0])


if __name__ == "__main__":
    unittest.main()
