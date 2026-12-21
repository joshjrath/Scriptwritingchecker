"""Drop-box mode: tracking assignments with no access to their server."""

import unittest
from datetime import datetime, timedelta, timezone

from scriptcheck.config import Config
from scriptcheck.dropbox import (
    brief_title,
    collect_from_messages,
    looks_like_brief,
    synthesize_thread,
)
from scriptcheck.engine import build_assignment, build_assignments
from scriptcheck.models import Author, Message, Status
from scriptcheck.sources.discord_bot import message_attachments, message_text

NOW = datetime(2026, 9, 20, 19, 30, tzinfo=timezone.utc)
CONFIG = Config(
    my_user_ids=["111111111111111111"],
    my_names=["Josh"],
    my_roles=["SCRIPT"],
    default_timezone="America/New_York",
    preferred_timezones=["America/New_York"],
    dropbox_channel_patterns=["my-assignments"],
    overrides_file="/nonexistent-overrides.json",
)

ME = Author(id="111111111111111111", name="joshjrath", display_name="Josh")

BRIEF = """09-25-26 | VIDEO-001 | What If Sans Remembered Every RESET?

\U0001f4dd SCRIPT <@111111111111111111>

• Deadline:
  • \U0001f1fa\U0001f1f8 9/20/2026 @ 11:59 PM ET
    ◦ \U0001f1ee\U0001f1f3 9/21/2026 @ 9:29 AM IST
• Word Count: 5000 Words

Story Brief
Sans remembers every reset.
"""

DRIVE = "https://docs.google.com/document/d/abc/edit"


def msg(mid, content, minutes=0, author=ME):
    return Message(
        id=mid,
        author=author,
        content=content,
        created_at=NOW - timedelta(days=2) + timedelta(minutes=minutes),
        jump_url=f"https://discord.com/channels/9/9/{mid}",
    )


# --- stand-ins for discord.py objects ---------------------------------------


class FakeSnapshot:
    def __init__(self, content="", attachments=None, embeds=None):
        self.content = content
        self.attachments = attachments or []
        self.embeds = embeds or []


class FakeAttachment:
    def __init__(self, filename, url):
        self.filename = filename
        self.url = url


class FakeEmbed:
    def __init__(self, title="", description="", fields=()):
        self.title = title
        self.description = description
        self.fields = list(fields)


class FakeMessage:
    def __init__(self, content="", snapshots=(), embeds=(), attachments=()):
        self.content = content
        self.message_snapshots = list(snapshots)
        self.embeds = list(embeds)
        self.attachments = list(attachments)


class TestForwardedMessages(unittest.TestCase):
    """A forwarded message carries empty content; the text is in a snapshot."""

    def test_a_plain_message_reads_normally(self):
        self.assertEqual(message_text(FakeMessage(content="hello")), "hello")

    def test_a_forwarded_brief_is_not_blank(self):
        forwarded = FakeMessage(content="", snapshots=[FakeSnapshot(content=BRIEF)])
        text = message_text(forwarded)
        self.assertIn("SCRIPT", text)
        self.assertIn("9/20/2026 @ 11:59 PM ET", text)

    def test_a_comment_added_to_a_forward_is_kept_too(self):
        forwarded = FakeMessage(
            content="this one's mine", snapshots=[FakeSnapshot(content=BRIEF)]
        )
        text = message_text(forwarded)
        self.assertIn("this one's mine", text)
        self.assertIn("VIDEO-001", text)

    def test_embedded_text_is_read(self):
        message = FakeMessage(
            embeds=[FakeEmbed(title="Deadline", description="9/20/2026 @ 11:59 PM ET")]
        )
        self.assertIn("11:59 PM ET", message_text(message))

    def test_attachments_come_along_with_a_forward(self):
        forwarded = FakeMessage(
            snapshots=[
                FakeSnapshot(attachments=[FakeAttachment("s.docx", "https://drive.google.com/x")])
            ],
            attachments=[FakeAttachment("own.png", "https://example.com/own.png")],
        )
        urls = [a.url for a in message_attachments(forwarded)]
        self.assertIn("https://drive.google.com/x", urls)
        self.assertIn("https://example.com/own.png", urls)

    def test_nothing_at_all_is_empty_not_an_error(self):
        self.assertEqual(message_text(FakeMessage()), "")


class TestBriefDetection(unittest.TestCase):
    def test_a_real_brief_is_recognised(self):
        self.assertTrue(looks_like_brief(BRIEF, CONFIG))

    def test_a_brief_without_a_role_header_but_with_a_deadline_counts(self):
        text = "VIDEO-004 | Something\nDeadline: 9/25/2026 @ 11:59 PM ET\n5000 words"
        self.assertTrue(looks_like_brief(text, CONFIG))

    def test_chatter_is_not_an_assignment(self):
        for text in [
            "thanks!",
            "",
            "   ",
            "can you look at this when you get a sec",
            "https://docs.google.com/document/d/abc/edit",
        ]:
            self.assertFalse(looks_like_brief(text, CONFIG), text)

    def test_someone_elses_role_section_is_still_a_brief(self):
        # It parses as an assignment; the engine decides it is not mine.
        text = BRIEF.replace("111111111111111111", "999999999999999999")
        self.assertTrue(looks_like_brief(text, CONFIG))


class TestTitles(unittest.TestCase):
    def test_the_title_line_becomes_the_thread_name(self):
        self.assertEqual(
            brief_title(BRIEF, CONFIG),
            "09-25-26 | VIDEO-001 | What If Sans Remembered Every RESET?",
        )

    def test_a_brief_without_a_title_line_uses_its_first_line(self):
        self.assertEqual(brief_title("Some Notes\n\nDeadline: tbd", CONFIG), "Some Notes")

    def test_decoration_is_stripped(self):
        self.assertEqual(brief_title("### **Heading**", CONFIG), "**Heading**")

    def test_thread_names_stay_within_discord_limits(self):
        self.assertLessEqual(len(brief_title("x" * 400, CONFIG)), 100)

    def test_an_empty_brief_falls_back(self):
        self.assertEqual(brief_title("", CONFIG, fallback="Assignment"), "Assignment")


class TestCollecting(unittest.TestCase):
    def test_a_brief_plus_a_threaded_delivery_becomes_one_assignment(self):
        brief = msg("100", BRIEF)
        delivery = msg("200", f"done - {DRIVE}", minutes=30)
        threads = collect_from_messages(
            [brief],
            CONFIG,
            thread_messages={"100": [delivery]},
            thread_names={"100": "09-25-26 | VIDEO-001 | What If Sans..."},
            channel_name="my-assignments",
        )
        self.assertEqual(len(threads), 1)
        assignment = build_assignment(threads[0], CONFIG, NOW)
        self.assertEqual(assignment.status, Status.SUBMITTED)
        self.assertEqual(assignment.word_count, 5000)
        self.assertEqual(
            assignment.deadline, datetime(2026, 9, 21, 3, 59, tzinfo=timezone.utc)
        )

    def test_a_delivery_posted_as_a_reply_counts_too(self):
        brief = msg("100", BRIEF)
        reply = msg("201", f"here you go {DRIVE}", minutes=40)
        threads = collect_from_messages(
            [brief, reply], CONFIG, replies_to={"201": "100"}, channel_name="my-assignments"
        )
        assignment = build_assignment(threads[0], CONFIG, NOW)
        self.assertEqual(assignment.status, Status.SUBMITTED)

    def test_replying_archive_to_the_brief_scraps_it(self):
        brief = msg("100", BRIEF)
        reply = msg("203", "archive", minutes=40)
        threads = collect_from_messages(
            [brief, reply], CONFIG, replies_to={"203": "100"}, channel_name="my-assignments"
        )
        self.assertEqual(len(threads), 1)
        self.assertEqual(build_assignment(threads[0], CONFIG, NOW).status, Status.IGNORED)

    def test_an_unrelated_link_does_not_attach_itself(self):
        brief = msg("100", BRIEF)
        loose = msg("202", f"unrelated {DRIVE}", minutes=50)  # replies to nothing
        threads = collect_from_messages([brief, loose], CONFIG, channel_name="my-assignments")
        self.assertEqual(len(threads), 1)
        assignment = build_assignment(threads[0], CONFIG, NOW)
        self.assertEqual(assignment.submissions, [])
        self.assertEqual(assignment.status, Status.DUE_TODAY)

    def test_several_briefs_become_several_assignments(self):
        # A different script, so a different title - sharing a title would
        # (correctly) be read as the same brief forwarded twice.
        second = BRIEF.replace(
            "VIDEO-001 | What If Sans Remembered Every RESET?",
            "VIDEO-002 | How Do Spider-Man's Webs Work?",
        ).replace(
            "9/20/2026 @ 11:59 PM ET", "9/28/2026 @ 11:59 PM ET"
        ).replace("9/21/2026 @ 9:29 AM IST", "9/29/2026 @ 9:29 AM IST")
        threads = collect_from_messages(
            [msg("100", BRIEF), msg("101", second, minutes=5), msg("102", "thanks!", minutes=6)],
            CONFIG,
            channel_name="my-assignments",
        )
        self.assertEqual(len(threads), 2)
        items = build_assignments(threads, CONFIG, now=NOW, overrides={})
        self.assertEqual(
            sorted(a.status.value for a in items), ["DUE_TODAY", "PENDING"]
        )

    def test_a_forwarded_brief_survives_the_whole_pipeline(self):
        # What actually happens: forward the brief, then post the link.
        forwarded = FakeMessage(content="", snapshots=[FakeSnapshot(content=BRIEF)])
        brief = msg("100", message_text(forwarded))
        threads = collect_from_messages(
            [brief], CONFIG, thread_messages={"100": [msg("200", DRIVE, minutes=10)]}
        )
        assignment = build_assignment(threads[0], CONFIG, NOW)
        self.assertEqual(assignment.status, Status.SUBMITTED)
        self.assertEqual(assignment.slot, "VIDEO-001")

    def test_the_brief_itself_is_never_counted_as_a_delivery(self):
        brief = msg("100", BRIEF + f"\nreference doc: {DRIVE}")
        threads = collect_from_messages([brief], CONFIG)
        assignment = build_assignment(threads[0], CONFIG, NOW)
        self.assertEqual(assignment.submissions, [])

    def test_synthesized_threads_order_followups_by_time(self):
        brief = msg("100", BRIEF)
        thread = synthesize_thread(
            brief, [msg("b", "second", minutes=20), msg("a", "first", minutes=10)], CONFIG
        )
        self.assertEqual([m.id for m in thread.messages], ["100", "a", "b"])


if __name__ == "__main__":
    unittest.main()


class TestChannelScoping(unittest.TestCase):
    def test_dropbox_mode_does_not_also_scan_every_other_channel(self):
        config = Config(dropbox_channel_patterns=["my-assignments"])
        self.assertTrue(config.dropbox_matches("my-assignments", "1"))
        # Personal servers have other channels; none of them are assignments.
        self.assertFalse(config.channel_matches("general", "2"))
        self.assertFalse(config.channel_matches("random", "3"))

    def test_an_explicit_thread_filter_still_wins(self):
        config = Config(
            dropbox_channel_patterns=["my-assignments"],
            channel_name_patterns=["workflow"],
        )
        self.assertTrue(config.channel_matches("their-workflow", "2"))
        self.assertFalse(config.channel_matches("general", "3"))

    def test_without_dropbox_an_empty_filter_still_means_everything(self):
        self.assertTrue(Config().channel_matches("anything", "1"))


class TestProjectParsing(unittest.TestCase):
    """Video numbers restart per channel, so the project is the identifier."""

    def test_the_show_tag_is_picked_up(self):
        from scriptcheck.parsing import parse_project

        self.assertEqual(parse_project("\U0001f4c1 Project\nTBD\n\n@ UTDR\n"), "UTDR")

    def test_a_decorated_tag_line_still_counts(self):
        from scriptcheck.parsing import parse_project

        # These briefs prefix everything with an emoji.
        self.assertEqual(parse_project("\U0001f4fa @ UTDR\n"), "UTDR")

    def test_a_person_mention_is_not_a_project(self):
        from scriptcheck.parsing import parse_project

        self.assertEqual(parse_project("@Josh\n"), "")
        self.assertEqual(parse_project("\u2022 @Maria\n"), "")

    def test_a_named_project_beats_the_tag(self):
        from scriptcheck.parsing import parse_project

        text = "Project: Undertale Deep Dives\n\n@ UTDR\n"
        self.assertEqual(parse_project(text), "Undertale Deep Dives")

    def test_a_label_on_its_own_line_takes_the_next_line(self):
        from scriptcheck.parsing import parse_project

        self.assertEqual(parse_project("\U0001f4c1 Project\nMarvel Explained\n"), "Marvel Explained")

    def test_placeholders_are_not_a_project(self):
        from scriptcheck.parsing import parse_project

        self.assertEqual(parse_project("Project\nTBD\n"), "")
        self.assertEqual(parse_project("Channel: N/A"), "")

    def test_other_labels_work_too(self):
        from scriptcheck.parsing import parse_project

        for text in ["Show: Sci Explained", "Channel - Sci Explained", "Series: Sci Explained"]:
            self.assertEqual(parse_project(text), "Sci Explained")

    def test_nothing_found_is_empty(self):
        from scriptcheck.parsing import parse_project

        self.assertEqual(parse_project("just a note about the script"), "")
        self.assertEqual(parse_project(""), "")

    def test_the_assignment_carries_project_and_start(self):
        brief = msg("100", "\U0001f4c1 Project\nUndertale\n\n" + BRIEF)
        threads = collect_from_messages([brief], CONFIG)
        assignment = build_assignment(threads[0], CONFIG, NOW)
        self.assertEqual(assignment.project, "Undertale")
        self.assertEqual(assignment.assigned_at, brief.created_at)


class TestDuplicateForwards(unittest.TestCase):
    """Forwarding the same brief twice must not become two assignments."""

    def two_forwards(self, second_text=None, delivered_in=None, minutes=60):
        first = msg("100", BRIEF)
        second = msg("200", second_text or BRIEF, minutes=minutes)
        threads = collect_from_messages([first], CONFIG) + collect_from_messages(
            [second], CONFIG
        )
        if delivered_in is not None:
            threads[delivered_in].messages.append(
                msg("900", "done " + DRIVE, minutes=minutes + 5)
            )
        return build_assignments(threads, CONFIG, now=NOW, include_all=True, overrides={})

    def test_the_second_copy_is_flagged_not_counted(self):
        items = self.two_forwards()
        statuses = sorted(a.status.value for a in items)
        self.assertEqual(statuses, ["DUE_TODAY", "DUPLICATE"])

    def test_the_duplicate_points_at_the_copy_being_tracked(self):
        items = self.two_forwards()
        dupe = next(a for a in items if a.status is Status.DUPLICATE)
        kept = next(a for a in items if a.status is not Status.DUPLICATE)
        self.assertEqual(dupe.duplicate_of, kept.thread_id)
        self.assertTrue(any("Same script as" in w for w in dupe.warnings))
        self.assertTrue(any("Forwarded 2 times" in w for w in kept.warnings))

    def test_the_newest_forward_wins_when_neither_is_delivered(self):
        items = self.two_forwards()
        kept = next(a for a in items if a.status is not Status.DUPLICATE)
        self.assertEqual(kept.thread_id, "200")

    def test_the_copy_holding_the_delivery_wins(self):
        # The older forward has the Drive link in its thread, so it is the one
        # that matters even though a newer copy exists.
        items = self.two_forwards(delivered_in=0)
        kept = next(a for a in items if a.status is not Status.DUPLICATE)
        self.assertEqual(kept.thread_id, "100")
        self.assertTrue(kept.status.is_submitted)

    def test_a_changed_deadline_is_called_out_loudly(self):
        revised = BRIEF.replace("9/20/2026 @ 11:59 PM ET", "9/24/2026 @ 11:59 PM ET")
        items = self.two_forwards(second_text=revised)
        dupe = next(a for a in items if a.status is Status.DUPLICATE)
        self.assertTrue(any("different deadlines" in w for w in dupe.warnings))
        self.assertTrue(dupe.needs_review)

    def test_different_scripts_are_left_alone(self):
        other = BRIEF.replace(
            "VIDEO-001 | What If Sans Remembered Every RESET?",
            "VIDEO-002 | How Do Spider-Man's Webs Work?",
        )
        items = self.two_forwards(second_text=other)
        self.assertFalse([a for a in items if a.status is Status.DUPLICATE])

    def test_the_same_title_on_a_different_show_is_not_a_duplicate(self):
        other_show = BRIEF.replace("@ UTDR", "@ MARVEL")
        items = self.two_forwards(second_text="\U0001f4c1 Project\nMarvel\n\n" + other_show)
        self.assertFalse([a for a in items if a.status is Status.DUPLICATE])

    def test_case_and_punctuation_do_not_defeat_it(self):
        shouty = BRIEF.replace(
            "What If Sans Remembered Every RESET?", "WHAT IF SANS REMEMBERED EVERY RESET"
        )
        items = self.two_forwards(second_text=shouty)
        self.assertEqual(len([a for a in items if a.status is Status.DUPLICATE]), 1)

    def test_three_forwards_leave_one_live(self):
        threads = []
        for i, mid in enumerate(["100", "200", "300"]):
            threads += collect_from_messages([msg(mid, BRIEF, minutes=i * 30)], CONFIG)
        items = build_assignments(threads, CONFIG, now=NOW, include_all=True, overrides={})
        live = [a for a in items if a.status is not Status.DUPLICATE]
        self.assertEqual(len(live), 1)
        self.assertEqual(len(items) - len(live), 2)
        self.assertTrue(any("Forwarded 3 times" in w for w in live[0].warnings))

    def test_duplicates_do_not_raise_their_own_alerts(self):
        from scriptcheck.alerts import AlertTracker

        items = self.two_forwards()
        tracker = AlertTracker()
        tracker.prime([], NOW)
        alerts = tracker.scan(items, NOW)
        # One new assignment announced, not two.
        self.assertEqual(len(alerts), 1)


class TestShowCatalog(unittest.TestCase):
    """The studio's channel list: named any way a brief names it, filed once."""

    def setUp(self):
        from scriptcheck.parsing import DEFAULT_SHOW_CATALOG, ShowCatalog

        self.catalog = ShowCatalog(DEFAULT_SHOW_CATALOG)

    def show(self, text):
        from scriptcheck.parsing import parse_project

        return parse_project(text, self.catalog)

    def test_the_default_is_the_fourteen_stories_channels(self):
        from scriptcheck.parsing import DEFAULT_SHOW_CATALOG

        stories = DEFAULT_SHOW_CATALOG["Stories"]
        self.assertEqual(len(stories), 14)
        self.assertEqual(stories[0], "Specular Studios")
        self.assertEqual(stories[-1], "Specular Documentaries")

    def test_every_form_lands_on_the_proper_name(self):
        for text, want in [
            ("@ Specular Anime\n", "Specular Anime"),
            ("Channel: specular horror\n", "Specular Horror"),
            ("\U0001f4c1 Project\nSpecular Law\n", "Specular Law"),
            ("#specular-documentaries\n", "Specular Documentaries"),
            ("@Specular YOU\n", "Specular YOU"),
            ("• Specular Battles\n", "Specular Battles"),
            ("**Specular Manga**\n", "Specular Manga"),
        ]:
            self.assertEqual(self.show(text), want, text)

    def test_a_short_form_counts_where_the_brief_says_it_is_the_show(self):
        self.assertEqual(self.show("@ FNAF\n"), "Specular FNAF")
        self.assertEqual(self.show("Show: Anime\n"), "Specular Anime")

    def test_a_short_form_on_a_bare_line_does_not(self):
        # "Horror" alone could be a genre note; only a label or a tag has said
        # "this is the channel".
        self.assertEqual(self.show("Genre\nHorror\n"), "")

    def test_a_passing_mention_is_not_a_filing(self):
        self.assertEqual(self.show("Tone like our Specular Anime video.\n"), "")

    def test_two_channels_decide_nothing(self):
        self.assertEqual(self.show("Specular Anime\nSpecular Manga\n"), "")

    def test_a_label_or_tag_naming_a_channel_beats_a_line(self):
        self.assertEqual(self.show("Channel: Specular Law\nSpecular Anime\n"), "Specular Law")

    def test_a_channel_on_a_line_beats_an_unknown_tag(self):
        self.assertEqual(self.show("@ UTDR\nSpecular Anime\n"), "Specular Anime")

    def test_an_unknown_show_is_still_kept_as_written(self):
        self.assertEqual(self.show("\U0001f4c1 Project\nTBD\n\n@ UTDR\n"), "UTDR")

    def test_a_person_is_still_not_a_show(self):
        self.assertEqual(self.show("@Josh\n"), "")

    def test_without_a_catalog_nothing_changes(self):
        from scriptcheck.parsing import parse_project

        self.assertEqual(parse_project("@ FNAF\n"), "FNAF")

    def test_config_carries_it_and_can_replace_it(self):
        from scriptcheck.config import Config

        self.assertIn("Specular Anime", Config().show_catalog["Stories"])
        custom = Config.from_dict({"show_catalog": {"Gaming": ["Specular Minecraft"]}})
        self.assertEqual(custom.show_catalog, {"Gaming": ["Specular Minecraft"]})

    def test_the_engine_files_a_brief_under_its_channel(self):
        from scriptcheck.config import Config
        from scriptcheck.engine import build_assignment
        from scriptcheck.models import Author, Message, Thread

        me = Author(id="111", name="Josh")
        body = (
            "10-03-26 | VIDEO-008 | Test\n\n@ Specular Anime\n\n"
            "\U0001f4dd SCRIPT <@111>\n• Deadline: 9/28/2026 @ 11:59 PM ET\n"
        )
        thread = Thread(
            id="9", name="10-03-26 | VIDEO-008 | Test",
            messages=[Message(id="1", author=me, content=body)],
        )
        config = Config(my_user_ids=["111"], my_roles=["SCRIPT"])
        self.assertEqual(build_assignment(thread, config).project, "Specular Anime")


class TestChannelNamesAndDuplicates(unittest.TestCase):
    def test_two_spellings_of_one_channel_are_one_video(self):
        # Duplicates are matched on show + title. Before the catalog, "@ FNAF"
        # and "@ Specular FNAF" were two different shows, so a re-forward
        # tagged the other way slipped through as a second assignment.
        from datetime import datetime, timezone

        from scriptcheck.config import Config
        from scriptcheck.engine import build_assignments
        from scriptcheck.models import Author, Message, Status, Thread

        me = Author(id="111111111111111111", name="Josh")

        def brief(tid, tag, when):
            body = (
                "10-03-26 | VIDEO-008 | Same Video\n\n" + tag + "\n\n"
                "\U0001f4dd SCRIPT <@111111111111111111>\n• Deadline: 9/28/2026 @ 11:59 PM ET\n"
            )
            return Thread(
                id=tid, name="10-03-26 | VIDEO-008 | Same Video",
                messages=[Message(id=tid + "m", author=me, content=body,
                                  created_at=when)],
                created_at=when,
            )

        threads = [
            brief("1", "@ FNAF", datetime(2026, 9, 18, tzinfo=timezone.utc)),
            brief("2", "@ Specular FNAF", datetime(2026, 9, 19, tzinfo=timezone.utc)),
        ]
        config = Config(my_user_ids=["111111111111111111"], my_roles=["SCRIPT"])
        items = build_assignments(
            threads, config, now=datetime(2026, 9, 20, tzinfo=timezone.utc)
        )
        self.assertEqual({i.project for i in items}, {"Specular FNAF"})
        self.assertEqual(sum(1 for i in items if i.status == Status.DUPLICATE), 1)


class TestShowInTheAudit(unittest.TestCase):
    """What the parser filed each brief under is checkable without a terminal."""

    def test_the_audit_counts_it_and_explain_names_it(self):
        from pathlib import Path

        from scriptcheck.audit import render_audit, render_explain
        from scriptcheck.config import Config
        from scriptcheck.engine import build_assignments
        from scriptcheck.sources.export_json import load_threads

        threads = load_threads(Path(__file__).parent / "fixtures" / "sample_threads.json")
        config = Config(my_user_ids=["111111111111111111"], my_roles=["SCRIPT"])
        items = build_assignments(threads, config)
        audit = render_audit(threads, items, config)
        self.assertRegex(audit, r"show found\s+\d+ / \d+")
        trace = render_explain(threads[0], config)
        self.assertRegex(trace, r"\n  show       : ")
        # distinct from the Discord channel line the trace already carries
        self.assertNotIn("  channel    :", trace)


try:
    from discord.abc import Messageable
except ImportError:  # discord.py is optional; only the live pull needs it
    Messageable = None


@unittest.skipIf(Messageable is None, "discord.py is not installed")
class TestReadingALongChannel(unittest.IsolatedAsyncioTestCase):
    """A busy drop-box channel must still show its newest briefs.

    Driven through discord.py's own `history()` so the paging and ordering are
    the real ones: `oldest_first=True` starts at the channel's first message,
    which means any limit drops the newest messages, not the oldest.
    """

    TOTAL = 400  # past max_messages_per_thread (300)

    def _channel(self):
        from types import SimpleNamespace

        total = self.TOTAL
        rows = [{"id": str(i)} for i in range(1, total + 1)]

        async def logs_from(channel_id, limit, before=None, after=None, around=None):
            if after is not None:  # newest-first, like Discord's REST API
                found = [r for r in rows if int(r["id"]) > int(after)][:limit]
                return list(reversed(found))
            found = [r for r in rows if before is None or int(r["id"]) < int(before)]
            return list(reversed(found[-limit:]))

        def create_message(channel, data):
            mid = int(data["id"])
            # The newest message is the brief; everything before it is chatter.
            content = BRIEF if mid == total else "thanks!"
            return SimpleNamespace(
                id=mid,
                author=SimpleNamespace(
                    id=int(ME.id), name=ME.name, display_name=ME.display_name, bot=False
                ),
                content=content,
                created_at=NOW - timedelta(days=2) + timedelta(minutes=mid),
                edited_at=None,
                attachments=[],
                embeds=[],
                message_snapshots=[],
                reference=None,
                jump_url=f"https://discord.com/channels/9/9/{mid}",
            )

        class Thread:
            id = total  # a thread opened on a message shares that message's id
            name = "09-25-26 | VIDEO-001 | What If Sans Remembered Every RESET?"

            async def history(self, **kwargs):
                return
                yield  # pragma: no cover - makes this an async generator

        class Channel(Messageable):
            id = 5
            name = "my-assignments"
            threads = [Thread()]

            def __init__(self):
                self._state = SimpleNamespace(
                    http=SimpleNamespace(logs_from=logs_from),
                    create_message=create_message,
                )

            async def _get_channel(self):
                return self

            async def archived_threads(self, **kwargs):
                return
                yield  # pragma: no cover

        return Channel()

    async def test_a_brief_past_the_300th_message_still_arrives(self):
        from types import SimpleNamespace

        from scriptcheck.sources.discord_bot import collect_dropbox

        guild = SimpleNamespace(id=9, name="My Server")
        found = await collect_dropbox(guild, self._channel(), CONFIG)

        self.assertEqual([t.id for t in found], [str(self.TOTAL)])
        self.assertIn("What If Sans", found[0].name)
