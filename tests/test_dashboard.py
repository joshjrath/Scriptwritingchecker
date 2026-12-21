import json
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scriptcheck.config import Config
from scriptcheck.dashboard import build_payload, render_dashboard
from scriptcheck.engine import build_assignments
from scriptcheck.sources.export_json import load_threads

FIXTURE = Path(__file__).parent / "fixtures" / "sample_threads.json"
NOW = datetime(2026, 9, 20, 19, 30, tzinfo=timezone.utc)
CONFIG = Config(
    my_user_ids=["111111111111111111"],
    my_roles=["SCRIPT"],
    display_timezone="America/New_York",
)


class TestDashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.items = build_assignments(load_threads(FIXTURE), CONFIG, now=NOW)

    def embedded(self, html):
        match = re.search(
            r'<script id="report-data" type="application/json">(.*?)</script>',
            html,
            re.S,
        )
        self.assertIsNotNone(match, "data block missing")
        return json.loads(match.group(1).replace("<\\/", "</"))

    def test_standalone_page_is_a_whole_document(self):
        html = render_dashboard(self.items, CONFIG, now=NOW)
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertIn("</html>", html)
        self.assertIn("<title>Script Board</title>", html)

    def test_fragment_has_no_document_wrapper(self):
        html = render_dashboard(self.items, CONFIG, now=NOW, fragment=True)
        self.assertNotIn("<!doctype", html.lower())
        self.assertNotIn("<body", html.lower())
        self.assertTrue(html.startswith("<title>"))

    def test_every_assignment_is_embedded(self):
        payload = self.embedded(render_dashboard(self.items, CONFIG, now=NOW))
        self.assertEqual(len(payload["assignments"]), len(self.items))
        self.assertEqual(payload["timezone"], "America/New_York")
        self.assertEqual(payload["due_soon_hours"], CONFIG.due_soon_hours)

    def test_closing_script_tag_in_data_cannot_break_out(self):
        items = list(self.items)
        items[0].thread_name = 'x </script><script>alert(1)</script>'
        html = render_dashboard(items, CONFIG, now=NOW)
        self.assertNotIn("</script><script>alert(1)", html)
        payload = self.embedded(html)
        self.assertIn("alert(1)", payload["assignments"][0]["thread_name"])

    def test_redaction_hides_urls_but_keeps_the_delivery(self):
        payload = build_payload(self.items, CONFIG, NOW, redact_links=True)
        delivered = [a for a in payload["assignments"] if a["submissions"]]
        self.assertTrue(delivered)
        for row in delivered:
            self.assertEqual(row["jump_url"], "")
            for submission in row["submissions"]:
                self.assertTrue(submission["posted_at"])
                self.assertTrue(all("google.com" not in l for l in submission["links"]))

    def test_banner_is_carried_through(self):
        payload = build_payload(self.items, CONFIG, NOW, banner="Sample data")
        self.assertEqual(payload["banner"], "Sample data")



class TestBranding(unittest.TestCase):
    """A logo and a name can be set without touching the code."""

    def test_defaults_carry_the_drawn_mark(self):
        payload = build_payload([], CONFIG)
        self.assertEqual(payload["logo_url"], "")
        self.assertEqual(payload["board_title"], "Script Board")

    def test_a_logo_and_title_reach_the_page(self):
        config = Config(logo_url="https://cdn.example/logo.png", board_title="Specular Scripts")
        html = render_dashboard([], config)
        self.assertIn("https://cdn.example/logo.png", html)
        self.assertIn("Specular Scripts", html)

    def test_environment_variables_set_them(self):
        import os

        saved = {k: os.environ.get(k) for k in ("SCRIPTCHECK_LOGO_URL", "SCRIPTCHECK_BOARD_TITLE")}
        os.environ["SCRIPTCHECK_LOGO_URL"] = "https://cdn.example/x.png"
        os.environ["SCRIPTCHECK_BOARD_TITLE"] = "My Board"
        try:
            config = Config.load()
            self.assertEqual(config.logo_url, "https://cdn.example/x.png")
            self.assertEqual(config.board_title, "My Board")
        finally:
            for key, value in saved.items():
                os.environ.pop(key, None)
                if value is not None:
                    os.environ[key] = value

    def test_a_title_with_markup_cannot_break_out_of_the_data_block(self):
        config = Config(board_title='</script><script>alert(1)</script>')
        html = render_dashboard([], config)
        self.assertNotIn("</script><script>alert(1)", html)


class TestTimezonePicker(unittest.TestCase):
    """Viewers pick their own zone, so nothing may be formatted server-side."""

    @classmethod
    def setUpClass(cls):
        cls.items = build_assignments(load_threads(FIXTURE), CONFIG, now=NOW)
        cls.html = render_dashboard(cls.items, CONFIG, now=NOW)

    def test_the_picker_is_in_the_subline(self):
        self.assertIn('id="tzpick"', self.html)
        self.assertIn('id="sub-roles"', self.html)

    def test_no_stale_subline_element_remains(self):
        # The picker replaced a single text node; a leftover write to the old
        # id throws and takes the whole render down with it.
        self.assertNotIn('getElementById("subline")', self.html)

    def test_the_board_zone_is_offered_and_preselected(self):
        payload = build_payload(self.items, CONFIG, now=NOW)
        self.assertEqual(payload["timezone"], "America/New_York")

    def test_the_choice_is_remembered_per_viewer(self):
        self.assertIn("scriptcheck.tz", self.html)
        self.assertIn("localStorage", self.html)

    def test_switching_zones_rebuilds_every_formatter(self):
        # Each of these renders a visible time; one left out of the rebuild
        # would silently keep showing the old zone.
        for name in ("dateFmt", "numDateFmt", "timeFmt", "dayKeyFmt"):
            self.assertRegex(self.html, r"\b%s\s*=" % name)

    def test_deadlines_reach_the_page_as_instants(self):
        payload = build_payload(self.items, CONFIG, now=NOW)
        deadlines = [i["deadline"] for i in payload["assignments"] if i.get("deadline")]
        self.assertTrue(deadlines, "fixture should carry deadlines")
        for value in deadlines:
            # An ISO instant can be re-zoned in the browser; "Sep 18, 11:59 PM
            # EDT" cannot.
            self.assertRegex(value, r"(Z|[+\-]\d{2}:\d{2})$")
            datetime.fromisoformat(value.replace("Z", "+00:00"))




class TestPostingDate(unittest.TestCase):
    """The first date in the brief title: when the video actually goes out."""

    @classmethod
    def setUpClass(cls):
        cls.items = build_assignments(load_threads(FIXTURE), CONFIG, now=NOW)
        cls.html = render_dashboard(cls.items, CONFIG, now=NOW)

    def test_it_reaches_the_payload_as_a_plain_calendar_date(self):
        payload = build_payload(self.items, CONFIG, now=NOW)
        dates = [i["slate_date"] for i in payload["assignments"] if i.get("slate_date")]
        self.assertTrue(dates, "fixture should carry posting dates")
        for value in dates:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            # Midnight UTC, because a posting date is a day, not a moment.
            self.assertEqual((parsed.hour, parsed.minute), (0, 0))

    def test_it_is_parsed_from_the_leading_date_in_the_title(self):
        for item in self.items:
            if item.slate_date and "|" in item.thread_name:
                lead = item.thread_name.split("|")[0].strip()
                month, day, _ = lead.split("-")
                self.assertEqual(item.slate_date.month, int(month))
                self.assertEqual(item.slate_date.day, int(day))


    def test_it_is_formatted_in_utc_so_the_day_never_slips(self):
        # Rendering a midnight-UTC date in a behind-UTC zone would show the
        # previous day, which is the whole reason this formatter is pinned.
        decl = re.search(r"slateFmt = new Intl\.DateTimeFormat\([^)]*\)", self.html, re.S)
        self.assertIsNotNone(decl)
        self.assertIn('timeZone: "UTC"', decl.group(0))

    def test_each_row_says_when_it_airs(self):
        self.assertIn('"airs " + fmt(item.slate_date, slateFmt)', self.html)


class TestBriefs(unittest.TestCase):
    """The forwarded brief, shown as received - and only to the owner."""

    @classmethod
    def setUpClass(cls):
        cls.items = build_assignments(load_threads(FIXTURE), CONFIG, now=NOW)

    def test_the_forwarded_text_is_captured(self):
        texts = [i.brief_text for i in self.items if i.brief_text]
        self.assertTrue(texts, "no brief text captured at all")
        # It is the opening message verbatim, so the title line is still in it.
        item = next(i for i in self.items if i.brief_text and i.thread_name)
        self.assertIn(item.thread_name.strip(), item.brief_text)

    def test_the_owner_payload_carries_it(self):
        payload = build_payload(self.items, CONFIG, now=NOW, can_edit=True)
        self.assertTrue(any(r.get("brief_text") for r in payload["assignments"]))

    def test_a_read_only_viewer_never_receives_it(self):
        # Absent from the JSON, not merely hidden in the UI: /audit and
        # /explain are owner-only for the same reason.
        payload = build_payload(self.items, CONFIG, now=NOW, can_edit=False)
        for row in payload["assignments"]:
            self.assertNotIn("brief_text", row)

    def test_it_is_absent_from_the_html_a_viewer_is_served(self):
        body = next(i.brief_text for i in self.items if i.brief_text)
        needle = max((line.strip() for line in body.splitlines()), key=len)
        self.assertGreater(len(needle), 20, "need a distinctive probe line")
        self.assertIn(needle, render_dashboard(self.items, CONFIG, now=NOW, can_edit=True))
        self.assertNotIn(needle, render_dashboard(self.items, CONFIG, now=NOW, can_edit=False))

    def test_stripping_does_not_mutate_the_original(self):
        from scriptcheck.dashboard import for_audience

        payload = build_payload(self.items, CONFIG, now=NOW, can_edit=True)
        stripped = for_audience(payload, owner=False)
        self.assertFalse(any("brief_text" in r for r in stripped["assignments"]))
        self.assertTrue(any("brief_text" in r for r in payload["assignments"]))

    def test_a_brief_cannot_break_out_of_the_data_block(self):
        from scriptcheck.models import Assignment

        hostile = Assignment(
            thread_id="1",
            thread_name="09-25-26 | VIDEO-001 | Test",
            brief_text='</script><script>alert("x")</script>',
        )
        html = render_dashboard([hostile], CONFIG, now=NOW, can_edit=True)
        self.assertNotIn('</script><script>alert("x")', html)


class TestWrittenStaysOffEveryFeed(unittest.TestCase):
    """The written-not-sent mark leaves nowhere but the owner's board."""

    def setUp(self):
        self.items = build_assignments(load_threads(FIXTURE), CONFIG, now=NOW)
        self.items[0].written_at = NOW

    def test_the_json_report_never_carries_it(self):
        from scriptcheck.report import render_json

        rows = json.loads(render_json(self.items, CONFIG, now=NOW))["assignments"]
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("written_at", row)

    def test_it_does_not_move_the_reported_status(self):
        from scriptcheck.report import render_json

        before = [a.status.value for a in self.items]
        rows = json.loads(render_json(self.items, CONFIG, now=NOW))["assignments"]
        self.assertEqual([r["status"] for r in rows], before)

    def test_the_owners_page_carries_it_and_a_viewers_does_not(self):
        stamp = NOW.isoformat()
        owner = build_payload(self.items, CONFIG, now=NOW, can_edit=True)
        viewer = build_payload(self.items, CONFIG, now=NOW, can_edit=False)
        self.assertEqual(owner["assignments"][0]["written_at"], stamp)
        self.assertNotIn("written_at", viewer["assignments"][0])

    def test_one_list_decides_it_for_every_serialiser(self):
        from scriptcheck import dashboard, models, report

        self.assertIs(dashboard.BOARD_ONLY_FIELDS, models.BOARD_ONLY_FIELDS)
        self.assertIs(report.BOARD_ONLY_FIELDS, models.BOARD_ONLY_FIELDS)



def _html(**kw):
    items = build_assignments(load_threads(FIXTURE), CONFIG, now=NOW)
    return render_dashboard(items, CONFIG, now=NOW, **kw)


def _block(html, name):
    return html.split("function " + name, 1)[1].split("\n  }", 1)[0]


class TestGroupedList(unittest.TestCase):
    """One list, grouped by what is owed, most urgent first."""

    @classmethod
    def setUpClass(cls):
        cls.html = _html(can_edit=True, live=True)

    def test_groups_run_from_overdue_to_delivered(self):
        spec = self.html.split("var GROUPS = [", 1)[1].split("];", 1)[0]
        order = re.findall(r'key: "(\w+)"', spec)
        self.assertEqual(order, ["OVERDUE", "DUE_TODAY", "DUE_SOON", "NO_DEADLINE",
                                 "PENDING", "WRITTEN", "DELIVERED"])

    def test_delivered_starts_folded(self):
        self.assertIn("folded: { DELIVERED: true }", self.html)

    def test_hidden_statuses_never_reach_the_board(self):
        self.assertIn('var HIDDEN = ["NOT_MINE", "IGNORED", "DUPLICATE"];', self.html)
        self.assertIn("var pool = active();", _block(self.html, "grouped"))

    def test_pending_means_written_and_the_far_bucket_is_upcoming(self):
        self.assertIn('PENDING:        { label: "Upcoming"', self.html)
        self.assertIn('WRITTEN:        { label: "Pending"', self.html)

    def test_the_due_pill_keeps_the_clocks_colour(self):
        self.assertIn("item.due = clockStatus(item, now);", self.html)
        self.assertIn("META[item.due || item.live].tone", _block(self.html, "duePill"))

    def test_a_delivery_always_beats_the_mark(self):
        self.assertIn('item.written_at && s !== "SUBMITTED" && s !== "SUBMITTED_LATE"',
                      _block(self.html, "liveStatus"))


class TestBriefDropdown(unittest.TestCase):
    """Every row opens its brief right underneath it."""

    @classmethod
    def setUpClass(cls):
        cls.html = _html(can_edit=True, live=True)

    def test_the_toggle_says_whether_it_is_open(self):
        row = _block(self.html, "renderRow")
        self.assertIn('"aria-expanded"', row)
        self.assertIn('"aria-controls", "brief-" + item.thread_id', row)
        self.assertIn('panel.id = "brief-" + item.thread_id;', self.html)

    def test_open_briefs_survive_a_rebuild(self):
        self.assertIn("open: Object.create(null)", self.html)
        self.assertIn("var open = !!state.open[item.thread_id];", _block(self.html, "renderRow"))

    def test_the_text_is_never_parsed_as_markup(self):
        self.assertIn('el("pre", "btext", item.brief_text)', _block(self.html, "briefPanel"))

    def test_the_brief_comes_with_copy_and_mark_controls(self):
        panel = _block(self.html, "briefPanel")
        self.assertIn("copyButton(item)", panel)
        self.assertIn("markButton(item)", panel)


class TestBatchCopy(unittest.TestCase):
    """Briefs can be ticked and copied together."""

    @classmethod
    def setUpClass(cls):
        cls.html = _html(can_edit=True)

    def test_a_brief_or_the_owners_board_gets_a_checkbox(self):
        self.assertIn("pickable(item) ? pickBox(item, titleOf(item))", self.html)
        self.assertIn("return !!item.brief_text || canEdit();", _block(self.html, "pickable"))

    def test_the_batch_bar_can_mark_delivered_and_archive(self):
        bar = _block(self.html, "renderBatchBar")
        self.assertIn('path: "mark"', bar)
        self.assertIn('path: "archive"', bar)
        self.assertIn("thread_ids: undelivered", bar)
        self.assertIn("if (!canEdit()) return;", bar)

    def test_archived_scripts_can_be_restored(self):
        archived = _block(self.html, "renderArchived")
        self.assertIn("undo: true", archived)
        self.assertIn("if (!items.length || !canEdit()) return;", archived)

    def test_briefs_are_joined_in_board_order(self):
        text = _block(self.html, "batchText")
        self.assertIn("return i.brief_text;", text)
        self.assertIn(".join(BATCH_RULE)", text)
        self.assertIn("grouped().forEach", _block(self.html, "pickedItems"))

    def test_a_group_can_be_selected_or_copied_whole(self):
        tools = _block(self.html, "groupTools")
        self.assertIn("all.indeterminate", tools)
        self.assertIn("batchText(withBrief)", tools)

    def test_the_bar_appears_only_with_a_selection(self):
        self.assertIn('id="batchbar"', self.html)
        self.assertIn("bar.hidden = !picked.length;", _block(self.html, "renderBatchBar"))

    def test_a_selection_drops_scripts_that_left_the_board(self):
        self.assertIn("prunePicked();", _block(self.html, "renderGroups"))


class TestCopying(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _html(can_edit=True)

    def test_it_copies_the_whole_brief(self):
        self.assertIn("return item.brief_text;", _block(self.html, "copyButton"))

    def test_the_control_is_labelled(self):
        self.assertIn('setAttribute("aria-label", label)', _block(self.html, "copyControl"))
        self.assertIn('"Copy brief"', _block(self.html, "copyButton"))

    def test_there_is_a_fallback_outside_a_secure_context(self):
        self.assertIn("navigator.clipboard && navigator.clipboard.writeText", self.html)
        self.assertIn('document.execCommand("copy")', self.html)
        block = _block(self.html, "copyText")
        self.assertEqual(block.count("document.body.removeChild(area)"), 1)
        self.assertLess(block.index("document.body.removeChild(area)"),
                        block.index("if (ok) resolve()"))

    def test_the_outcome_is_announced_not_only_coloured(self):
        self.assertIn('id="live-note"', self.html)
        self.assertIn('aria-live="polite"', self.html)
        self.assertIn("announce(message)", self.html)

    def test_the_page_never_assigns_innerhtml(self):
        # This page renders brief text it did not write.
        for pattern in (r"\.innerHTML\s*=", r"\.outerHTML\s*=", r"insertAdjacentHTML"):
            self.assertIsNone(re.search(pattern, self.html), pattern)
        self.assertIn("createElementNS", self.html)


class TestMarks(unittest.TestCase):
    """Delivered / done-not-sent buttons, and who gets them."""

    def test_a_read_only_viewer_gets_no_button(self):
        viewer = _html(can_edit=False, live=True)
        self.assertIn("if (DATA.can_edit === false) return null;", viewer)

    def test_done_not_sent_inherits_the_mark_buttons_guards(self):
        block = _block(_html(can_edit=True, live=True), "markButton")
        self.assertLess(block.index("if (DATA.can_edit === false) return null;"),
                        block.index('path: "written"'))
        self.assertIn("if (!undo) {", block)
        self.assertEqual(_html().count("function markButton"), 1)

    def test_the_board_asks_for_its_own_shape_on_both_feeds(self):
        html = _html(live=True)
        self.assertIn('fetch("report.json?view=board"', html)
        self.assertIn('new EventSource("events?view=board")', html)


class TestChannelsOnTheBoard(unittest.TestCase):
    """The show filter and chips follow the studio's channel list."""

    @classmethod
    def setUpClass(cls):
        items = build_assignments(load_threads(FIXTURE), CONFIG, now=NOW)
        cls.payload = build_payload(items, CONFIG, now=NOW)
        cls.html = render_dashboard(items, CONFIG, now=NOW)

    def test_the_page_is_given_the_catalog(self):
        self.assertEqual(self.payload["show_catalog"], CONFIG.show_catalog)
        self.assertIn("Specular Documentaries", self.payload["show_catalog"]["Stories"])

    def test_the_filter_lists_every_channel_by_category(self):
        picker = _block(self.html, "renderShowPicker")
        self.assertIn('el("optgroup")', picker)
        self.assertIn("box.label = group;", picker)
        self.assertIn("opt.disabled = !n;", picker)

    def test_shows_run_in_the_studios_order_not_alphabetically(self):
        self.assertIn("showRank(a) - showRank(b)", _block(self.html, "showsAvailable"))

    def test_a_chip_drops_the_shared_brand_but_keeps_the_full_name_on_hover(self):
        meta = _block(self.html, "metaLine")
        self.assertIn("showShortName(item.project)", meta)
        self.assertIn("show.title = item.project;", meta)


class TestMotion(unittest.TestCase):
    def test_reduced_motion_switches_everything_off(self):
        html = _html()
        self.assertRegex(html, r"@media \(prefers-reduced-motion: reduce\) \{\s*\*, \*::before, \*::after "
                               r"\{ animation: none !important; transition: none !important; \}")


if __name__ == "__main__":
    unittest.main()
