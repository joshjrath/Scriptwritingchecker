"""The daemon's HTTP surface and state store, exercised without Discord."""

import asyncio
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from scriptcheck.config import Config
from scriptcheck.live import LiveBoard
from scriptcheck.models import Status, Thread
from scriptcheck.sources.export_json import load_threads
from scriptcheck.state import BoardState

FIXTURE = Path(__file__).parent / "fixtures" / "sample_threads.json"
NOW = datetime(2026, 9, 20, 19, 30, tzinfo=timezone.utc)
CONFIG = Config(
    my_user_ids=["111111111111111111"],
    my_roles=["SCRIPT"],
    display_timezone="America/New_York",
    overrides_file="/nonexistent-overrides.json",
)


class TestBoardState(unittest.TestCase):
    def setUp(self):
        self.state = BoardState(CONFIG)
        self.state.replace_all(load_threads(FIXTURE))

    def test_replace_all_records_a_sync_time(self):
        self.assertIsNotNone(self.state.last_sync)
        self.assertEqual(len(self.state.threads), 8)

    def test_assignments_are_derived_fresh(self):
        items = self.state.assignments(NOW)
        self.assertEqual(len(items), 7)
        self.assertEqual(items[0].status, Status.OVERDUE)

    def test_upsert_replaces_a_thread_and_changes_the_verdict(self):
        before = self.state.by_id(NOW)["1003"]
        self.assertEqual(before.status, Status.OVERDUE)

        thread = self.state.get("1003")
        thread.messages.append(
            type(thread.messages[0]).from_dict(
                {
                    "id": "7777",
                    "author": {"id": "111111111111111111", "display_name": "Josh"},
                    "content": "done: https://docs.google.com/document/d/x/edit",
                    "created_at": "2026-09-18T10:00:00+00:00",
                }
            )
        )
        self.state.upsert(thread)

        after = self.state.by_id(NOW)["1003"]
        self.assertEqual(after.status, Status.SUBMITTED)
        self.assertIsNotNone(self.state.last_event)

    def test_remove(self):
        self.assertTrue(self.state.remove("1001"))
        self.assertFalse(self.state.remove("1001"))
        self.assertFalse(self.state.knows("1001"))

    def test_payload_is_marked_live(self):
        payload = self.state.payload(NOW)
        self.assertTrue(payload["live"])
        self.assertEqual(payload["thread_count"], 8)
        self.assertTrue(payload["fetched_at"])

    def test_a_broken_overrides_file_does_not_take_the_board_down(self):
        config = Config(overrides_file=str(FIXTURE))  # valid JSON, wrong shape
        state = BoardState(config)
        self.assertEqual(state.overrides, {})


class TestHttpSurface(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.board = LiveBoard(CONFIG, token="x", host="127.0.0.1", port=0)
        self.client = TestClient(TestServer(self.board.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_health_is_503_until_the_first_sync(self):
        response = await self.client.get("/healthz")
        self.assertEqual(response.status, 503)
        body = await response.json()
        self.assertFalse(body["ok"])
        self.assertFalse(body["gateway_connected"])

    async def test_health_is_200_once_synced(self):
        self.board.state.replace_all(load_threads(FIXTURE))
        # is_ready() is what the gateway would provide; stand in for it.
        self.board.client = type("C", (), {"is_ready": staticmethod(lambda: True)})()
        response = await self.client.get("/healthz")
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["threads"], 8)

    async def test_report_json_carries_the_assignments(self):
        self.board.state.replace_all(load_threads(FIXTURE))
        response = await self.client.get("/report.json")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(len(payload["assignments"]), 7)
        self.assertTrue(payload["live"])

    async def test_index_serves_the_board_in_live_mode(self):
        self.board.state.replace_all(load_threads(FIXTURE))
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        html = await response.text()
        self.assertIn("<title>Script Board</title>", html)
        self.assertIn('"live": true', html.replace('"live":true', '"live": true'))

    async def test_the_event_stream_opens_with_the_current_board(self):
        self.board.state.replace_all(load_threads(FIXTURE))
        response = await self.client.get("/events")
        self.assertEqual(response.status, 200)
        self.assertIn("text/event-stream", response.headers["Content-Type"])

        chunk = await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)
        text = chunk.decode()
        self.assertTrue(text.startswith("event: board\ndata: "))
        payload = json.loads(text.split("data: ", 1)[1].strip())
        self.assertEqual(len(payload["assignments"]), 7)
        response.close()

    async def test_a_publish_reaches_an_open_stream(self):
        self.board.state.replace_all(load_threads(FIXTURE))
        response = await self.client.get("/events")
        await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)

        # Drop a thread, then push: the stream should carry the new board.
        self.board.state.remove("1001")
        await self.board.publish()

        chunk = await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)
        payload = json.loads(chunk.decode().split("data: ", 1)[1].strip())
        self.assertEqual(len(payload["assignments"]), 6)
        response.close()

    async def test_subscribers_are_released_when_a_client_leaves(self):
        response = await self.client.get("/events")
        await asyncio.wait_for(response.content.readuntil(b"\n\n"), timeout=5)
        self.assertEqual(len(self.board.subscribers), 1)
        response.close()
        await asyncio.sleep(0.1)
        await self.board.publish()
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.board.subscribers), 0)


if __name__ == "__main__":
    unittest.main()


class TestAlertMentions(unittest.IsolatedAsyncioTestCase):
    """What the daemon actually posts to the webhook."""

    async def asyncSetUp(self):
        from aiohttp import web

        self.posts = []
        self.uploads = []
        self.refuse_pictures = False

        async def hook(request):
            if request.content_type.startswith("multipart/"):
                if self.refuse_pictures:
                    return web.Response(status=400)
                form = await request.post()
                self.posts.append(json.loads(form["payload_json"]))
                self.uploads.append(form["files[0]"].file.read())
            else:
                self.posts.append(await request.json())
            return web.Response(status=204)

        app = web.Application()
        app.router.add_post("/hook", hook)
        self.hook = TestServer(app)
        await self.hook.start_server()
        config = Config(
            my_user_ids=["111111111111111111"],
            overrides_file="/nonexistent-overrides.json",
            webhook_url=str(self.hook.make_url("/hook")),
        )
        self.board = LiveBoard(config, token="x", host="127.0.0.1", port=0)

    async def asyncTearDown(self):
        await self.hook.close()

    async def test_overdue_pings_you(self):
        from scriptcheck.alerts import OVERDUE, Alert

        await self.board.send_alerts([Alert(OVERDUE, "1", "A Script", "late")])
        post = self.posts[0]
        self.assertEqual(post["content"], "@everyone")
        self.assertEqual(post["allowed_mentions"], {"parse": ["everyone"]})
        self.assertEqual(post["embeds"][0]["author"]["name"], "Deadline missed")
        self.assertEqual(post["embeds"][0]["title"], "A Script")

    async def test_mention_me_pings_only_you(self):
        from scriptcheck.alerts import OVERDUE, Alert

        self.board.config.mention = "me"
        await self.board.send_alerts([Alert(OVERDUE, "1", "A Script", "late")])
        post = self.posts[0]
        self.assertEqual(post["content"], "<@111111111111111111>")
        self.assertEqual(post["allowed_mentions"]["users"], ["111111111111111111"])

    async def test_the_alert_carries_its_countdown_card(self):
        from scriptcheck.alerts import OVERDUE, Alert

        await self.board.send_alerts([Alert(OVERDUE, "1", "A Script", "late")])
        self.assertEqual(self.posts[0]["embeds"][0]["image"]["url"], "attachment://alert-0.png")
        self.assertTrue(self.uploads[0].startswith(b"\x89PNG"))

    async def test_a_refused_picture_still_delivers_the_alert(self):
        from scriptcheck.alerts import OVERDUE, Alert

        self.refuse_pictures = True
        await self.board.send_alerts([Alert(OVERDUE, "1", "A Script", "late")])
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["content"], "@everyone")
        self.assertNotIn("image", self.posts[0]["embeds"][0])

    async def test_other_alerts_stay_quiet(self):
        from scriptcheck.alerts import DUE_IN, Alert

        await self.board.send_alerts([Alert(DUE_IN, "1", "A Script", "soon")])
        post = self.posts[0]
        self.assertNotIn("content", post)
        self.assertEqual(post["allowed_mentions"], {"parse": []})
        self.assertEqual(len(post["embeds"]), 1)


class TestAccessToken(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = Config(
            my_user_ids=["111111111111111111"],
            my_roles=["SCRIPT"],
            access_token="s3cret",
            overrides_file="/nonexistent-overrides.json",
        )
        self.board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        self.board.state.replace_all(load_threads(FIXTURE))
        self.client = TestClient(TestServer(self.board.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_no_token_looks_like_nothing_is_there(self):
        response = await self.client.get("/")
        self.assertEqual(response.status, 404)

    async def test_a_wrong_token_is_refused(self):
        self.assertEqual((await self.client.get("/?k=nope")).status, 404)
        self.assertEqual((await self.client.get("/report.json?k=nope")).status, 404)

    async def test_the_right_token_opens_it_and_is_remembered(self):
        response = await self.client.get("/?k=s3cret")
        self.assertEqual(response.status, 200)
        self.assertIn("scriptcheck", response.cookies)
        # The cookie carries the later requests, including the event stream.
        self.assertEqual((await self.client.get("/report.json")).status, 200)
        stream = await self.client.get("/events")
        self.assertEqual(stream.status, 200)
        stream.close()

    async def test_health_probes_stay_open(self):
        self.assertIn((await self.client.get("/healthz")).status, (200, 503))


class TestDiagnosticRoutes(unittest.IsolatedAsyncioTestCase):
    """Calibration has to be possible from a phone, not just a terminal."""

    async def asyncSetUp(self):
        self.board = LiveBoard(CONFIG, token="x", host="127.0.0.1", port=0)
        self.board.state.replace_all(load_threads(FIXTURE))
        self.client = TestClient(TestServer(self.board.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_audit_renders_as_plain_text(self):
        response = await self.client.get("/audit")
        self.assertEqual(response.status, 200)
        self.assertIn("text/plain", response.headers["Content-Type"])
        text = await response.text()
        self.assertIn("PARSE AUDIT", text)
        self.assertIn("Needs a human look", text)

    async def test_explain_without_a_query_lists_the_threads(self):
        text = await (await self.client.get("/explain")).text()
        self.assertIn("1001", text)
        self.assertIn("What If Sans Remembered Every RESET?", text)

    async def test_explain_traces_a_thread_by_title(self):
        text = await (await self.client.get("/explain?q=Sans")).text()
        self.assertIn("9/20/2026 @ 11:59 PM ET", text)
        self.assertIn("OPENING POST AS FETCHED", text)

    async def test_explain_traces_a_thread_by_id(self):
        text = await (await self.client.get("/explain?q=1007")).text()
        self.assertIn("Gojo", text)
        self.assertIn("NOT FOUND", text)

    async def test_a_miss_says_so(self):
        response = await self.client.get("/explain?q=nothing-like-this")
        self.assertEqual(response.status, 404)
        self.assertIn("No thread matches", await response.text())

    async def test_the_diagnostics_are_behind_the_access_token(self):
        config = Config(access_token="s3cret", overrides_file="/nonexistent-overrides.json")
        board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        board.state.replace_all(load_threads(FIXTURE))
        client = TestClient(TestServer(board.build_app()))
        await client.start_server()
        try:
            self.assertEqual((await client.get("/audit")).status, 404)
            self.assertEqual((await client.get("/explain?q=Sans")).status, 404)
            self.assertEqual((await client.get("/audit?k=s3cret")).status, 200)
        finally:
            await client.close()


class TestMarkDelivered(unittest.IsolatedAsyncioTestCase):
    """Drop-box mode delivers where the bot cannot see, so you say so here."""

    async def asyncSetUp(self):
        import tempfile

        self.overrides = Path(tempfile.mkdtemp()) / "overrides.json"
        config = Config(
            my_user_ids=["111111111111111111"],
            my_roles=["SCRIPT"],
            display_timezone="America/New_York",
            overrides_file=str(self.overrides),
        )
        self.board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        self.board.state.replace_all(load_threads(FIXTURE))
        self.client = TestClient(TestServer(self.board.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    def status_of(self, thread_id):
        return self.board.state.by_id(NOW)[thread_id].status

    async def test_marking_flips_the_status_and_persists(self):
        self.assertEqual(self.status_of("1003"), Status.OVERDUE)

        response = await self.client.post("/mark", json={"thread_id": "1003"})
        self.assertEqual(response.status, 200)
        self.assertTrue((await response.json())["ok"])

        self.assertTrue(self.board.state.by_id(NOW)["1003"].status.is_submitted)
        # Written to disk, so a restart keeps it.
        self.assertIn("1003", json.loads(self.overrides.read_text()))

    async def test_a_link_can_be_recorded_with_it(self):
        await self.client.post(
            "/mark", json={"thread_id": "1003", "link": "https://drive.google.com/x"}
        )
        assignment = self.board.state.by_id(NOW)["1003"]
        self.assertEqual(assignment.submissions[0].links, ["https://drive.google.com/x"])

    async def test_undo_puts_it_back(self):
        await self.client.post("/mark", json={"thread_id": "1003"})
        self.assertTrue(self.board.state.by_id(NOW)["1003"].status.is_submitted)

        response = await self.client.post("/mark", json={"thread_id": "1003", "undo": True})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.status_of("1003"), Status.OVERDUE)
        self.assertEqual(json.loads(self.overrides.read_text()), {})

    async def test_marking_is_visible_as_a_hand_correction(self):
        await self.client.post("/mark", json={"thread_id": "1003"})
        assignment = self.board.state.by_id(NOW)["1003"]
        self.assertIn("delivered_at", assignment.overridden)
        self.assertTrue(any("Corrected by hand" in w for w in assignment.warnings))

    async def test_an_unknown_thread_is_refused(self):
        response = await self.client.post("/mark", json={"thread_id": "does-not-exist"})
        self.assertEqual(response.status, 404)

    async def test_a_missing_thread_id_is_refused(self):
        self.assertEqual((await self.client.post("/mark", json={})).status, 400)

    async def test_junk_is_refused(self):
        response = await self.client.post(
            "/mark", data=b"not json", headers={"Content-Type": "application/json"}
        )
        self.assertEqual(response.status, 400)

    async def test_an_unwritable_path_explains_itself(self):
        self.board.config.overrides_file = "/proc/cannot/write/here.json"
        response = await self.client.post("/mark", json={"thread_id": "1003"})
        self.assertEqual(response.status, 500)
        self.assertIn("volume", (await response.json())["error"])

    async def test_marking_pushes_the_new_board_to_open_clients(self):
        stream = await self.client.get("/events")
        await asyncio.wait_for(stream.content.readuntil(b"\n\n"), timeout=5)

        await self.client.post("/mark", json={"thread_id": "1003"})

        chunk = await asyncio.wait_for(stream.content.readuntil(b"\n\n"), timeout=5)
        payload = json.loads(chunk.decode().split("data: ", 1)[1].strip())
        row = [a for a in payload["assignments"] if a["thread_id"] == "1003"][0]
        self.assertIn("delivered_at", row["overridden"])
        stream.close()

    async def test_marking_needs_the_access_token_too(self):
        config = Config(access_token="s3cret", overrides_file=str(self.overrides))
        board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        board.state.replace_all(load_threads(FIXTURE))
        client = TestClient(TestServer(board.build_app()))
        await client.start_server()
        try:
            self.assertEqual((await client.post("/mark", json={"thread_id": "1003"})).status, 404)
        finally:
            await client.close()


class TestBatchAndArchive(unittest.IsolatedAsyncioTestCase):
    """Several scripts at once, and scrapping one from the board."""

    async def asyncSetUp(self):
        import tempfile

        self.overrides = Path(tempfile.mkdtemp()) / "overrides.json"
        config = Config(
            my_user_ids=["111111111111111111"],
            my_roles=["SCRIPT"],
            display_timezone="America/New_York",
            overrides_file=str(self.overrides),
        )
        self.board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        self.board.state.replace_all(load_threads(FIXTURE))
        self.client = TestClient(TestServer(self.board.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    def status_of(self, thread_id):
        return self.board.state.by_id(NOW)[thread_id].status

    def board_ids(self, payload):
        return {a["thread_id"] for a in payload["assignments"]}

    async def test_marking_several_delivered_at_once(self):
        response = await self.client.post("/mark", json={"thread_ids": ["1001", "1003"]})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["thread_ids"], ["1001", "1003"])
        for thread_id in ("1001", "1003"):
            self.assertTrue(self.status_of(thread_id).is_submitted)

    async def test_one_unknown_id_marks_nothing(self):
        response = await self.client.post("/mark", json={"thread_ids": ["1003", "nope"]})
        self.assertEqual(response.status, 404)
        self.assertEqual(self.status_of("1003"), Status.OVERDUE)

    async def test_thread_ids_must_be_a_list(self):
        response = await self.client.post("/mark", json={"thread_ids": "1003"})
        self.assertEqual(response.status, 400)

    async def test_archiving_takes_it_off_the_board_and_lists_it(self):
        response = await self.client.post("/archive", json={"thread_ids": ["1001", "1003"]})
        self.assertEqual(response.status, 200)
        board = (await response.json())["board"]
        self.assertNotIn("1003", self.board_ids(board))
        self.assertEqual({a["thread_id"] for a in board["archived"]}, {"1001", "1003"})
        self.assertEqual(self.status_of("1003"), Status.IGNORED)
        self.assertTrue(json.loads(self.overrides.read_text())["1003"]["archived"])

    async def test_restoring_brings_it_back(self):
        await self.client.post("/archive", json={"thread_id": "1003"})
        response = await self.client.post("/archive", json={"thread_id": "1003", "undo": True})
        board = (await response.json())["board"]
        self.assertIn("1003", self.board_ids(board))
        self.assertEqual(board["archived"], [])
        self.assertFalse(self.overrides.exists() and "1003" in json.loads(self.overrides.read_text()))

    async def test_restoring_outvotes_an_archive_typed_in_discord(self):
        from copy import deepcopy

        from scriptcheck.models import Message

        thread = deepcopy(self.board.state.get("1003"))
        thread.messages.append(Message(id="99", content="archive", created_at=NOW))
        self.board.state.upsert(thread)
        self.assertEqual(self.status_of("1003"), Status.IGNORED)

        await self.client.post("/archive", json={"thread_id": "1003", "undo": True})
        self.assertEqual(self.status_of("1003"), Status.OVERDUE)
        self.assertFalse(json.loads(self.overrides.read_text())["1003"]["archived"])

    async def test_a_viewer_never_sees_the_archive(self):
        await self.client.post("/archive", json={"thread_id": "1003"})
        payload = await (await self.client.get("/report.json")).json()
        self.assertEqual(payload["archived"], [])  # a feed reader, not the board
        board = await (await self.client.get("/report.json?view=board")).json()
        self.assertEqual([a["thread_id"] for a in board["archived"]], ["1003"])


class TestShareLink(unittest.IsolatedAsyncioTestCase):
    """A view token lets the team look without touching anything."""

    async def asyncSetUp(self):
        import tempfile

        self.overrides = Path(tempfile.mkdtemp()) / "overrides.json"
        config = Config(
            my_user_ids=["111111111111111111"],
            my_roles=["SCRIPT"],
            access_token="owner-secret",
            view_token="team-link",
            overrides_file=str(self.overrides),
        )
        self.board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        self.board.state.replace_all(load_threads(FIXTURE))
        self.client = TestClient(TestServer(self.board.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_the_view_token_opens_the_board(self):
        response = await self.client.get("/?k=team-link")
        self.assertEqual(response.status, 200)
        self.assertIn("Script Board", await response.text())

    async def test_a_viewer_cannot_mark_anything_delivered(self):
        response = await self.client.post(
            "/mark?k=team-link", json={"thread_id": "1003"}
        )
        self.assertEqual(response.status, 404)
        self.assertFalse(self.overrides.exists())

    async def test_a_viewer_cannot_read_the_briefs_back_in_full(self):
        # /audit and /explain quote the whole opening post.
        self.assertEqual((await self.client.get("/audit?k=team-link")).status, 404)
        self.assertEqual((await self.client.get("/explain?k=team-link&q=Sans")).status, 404)

    async def test_the_owner_keeps_everything(self):
        self.assertEqual((await self.client.get("/audit?k=owner-secret")).status, 200)
        response = await self.client.post(
            "/mark?k=owner-secret", json={"thread_id": "1003"}
        )
        self.assertEqual(response.status, 200)

    async def test_the_payload_says_which_role_it_is_for(self):
        owner = await (await self.client.get("/report.json?k=owner-secret")).json()
        self.assertTrue(owner["can_edit"])
        viewer = await (await self.client.get("/report.json?k=team-link")).json()
        self.assertFalse(viewer["can_edit"])
        # Same assignments either way; only the permissions differ.
        self.assertEqual(len(owner["assignments"]), len(viewer["assignments"]))

    async def test_a_pushed_update_keeps_each_stream_in_its_own_role(self):
        viewer = await self.client.get("/events?k=team-link")
        first = await asyncio.wait_for(viewer.content.readuntil(b"\n\n"), timeout=5)
        self.assertFalse(json.loads(first.decode().split("data: ", 1)[1])["can_edit"])

        self.board.state.remove("1001")
        await self.board.publish()

        pushed = await asyncio.wait_for(viewer.content.readuntil(b"\n\n"), timeout=5)
        payload = json.loads(pushed.decode().split("data: ", 1)[1])
        self.assertFalse(payload["can_edit"], "a viewer must not be handed edit rights")
        self.assertEqual(len(payload["assignments"]), 6)
        viewer.close()

    async def test_a_wrong_token_still_reveals_nothing(self):
        self.assertEqual((await self.client.get("/?k=guessing")).status, 404)
        self.assertEqual((await self.client.get("/")).status, 404)


class TestFavicon(unittest.IsolatedAsyncioTestCase):
    async def test_the_tab_icon_does_not_log_a_404(self):
        board = LiveBoard(CONFIG, token="x", host="127.0.0.1", port=0)
        client = TestClient(TestServer(board.build_app()))
        await client.start_server()
        try:
            self.assertEqual((await client.get("/favicon.ico")).status, 204)
        finally:
            await client.close()

    async def test_it_is_answered_even_behind_a_token(self):
        config = Config(access_token="s3cret", overrides_file="/nonexistent-overrides.json")
        board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        client = TestClient(TestServer(board.build_app()))
        await client.start_server()
        try:
            # The browser asks for it without the token in the URL.
            self.assertEqual((await client.get("/favicon.ico")).status, 204)
            self.assertEqual((await client.get("/")).status, 404)
        finally:
            await client.close()


class TestMarkResponseCarriesTheBoard(unittest.IsolatedAsyncioTestCase):
    """The clicking page must update from the reply, not from the stream."""

    async def asyncSetUp(self):
        import tempfile

        config = Config(
            my_user_ids=["111111111111111111"],
            my_roles=["SCRIPT"],
            overrides_file=str(Path(tempfile.mkdtemp()) / "overrides.json"),
        )
        self.board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        self.board.state.replace_all(load_threads(FIXTURE))
        self.client = TestClient(TestServer(self.board.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_the_reply_contains_the_updated_row(self):
        response = await self.client.post("/mark", json={"thread_id": "1003"})
        body = await response.json()
        self.assertIn("board", body)
        row = [a for a in body["board"]["assignments"] if a["thread_id"] == "1003"][0]
        self.assertIn("delivered_at", row["overridden"])
        self.assertTrue(row["submissions"])

    async def test_undo_is_reflected_in_its_own_reply(self):
        await self.client.post("/mark", json={"thread_id": "1003"})
        body = await (await self.client.post(
            "/mark", json={"thread_id": "1003", "undo": True}
        )).json()
        row = [a for a in body["board"]["assignments"] if a["thread_id"] == "1003"][0]
        self.assertEqual(row["overridden"], [])
        self.assertEqual(row["submissions"], [])
        self.assertEqual(row["status"], "OVERDUE")

    async def test_the_reply_respects_the_viewer_role(self):
        config = Config(
            access_token="mine",
            view_token="theirs",
            my_roles=["SCRIPT"],
            overrides_file=self.board.config.overrides_file,
        )
        board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        board.state.replace_all(load_threads(FIXTURE))
        client = TestClient(TestServer(board.build_app()))
        await client.start_server()
        try:
            body = await (await client.post(
                "/mark?k=mine", json={"thread_id": "1003"}
            )).json()
            self.assertTrue(body["board"]["can_edit"])
        finally:
            await client.close()


class TestWrittenNotSent(unittest.IsolatedAsyncioTestCase):
    """A private mark: written, not yet sent. Only the owner's own board sees it.

    Not a view link, and not any other reader of the feeds either - another
    dashboard pulling /report.json gets whatever the token it holds allows, so
    the mark has to be missing from the plain feed even for the owner token.
    """

    async def asyncSetUp(self):
        import tempfile

        self.overrides = Path(tempfile.mkdtemp()) / "overrides.json"
        config = Config(
            my_user_ids=["111111111111111111"],
            my_roles=["SCRIPT"],
            access_token="owner-secret",
            view_token="team-link",
            overrides_file=str(self.overrides),
        )
        self.board = LiveBoard(config, token="x", host="127.0.0.1", port=0)
        self.board.state.replace_all(load_threads(FIXTURE))
        self.client = TestClient(TestServer(self.board.build_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def mark(self, token="owner-secret", undo=False, thread_id="1003"):
        return await self.client.post(
            "/written?k=" + token, json={"thread_id": thread_id, "undo": undo}
        )

    async def rows(self, query):
        payload = await (await self.client.get("/report.json?" + query)).json()
        return {row["thread_id"]: row for row in payload["assignments"]}

    # --- the mark itself -----------------------------------------------------

    async def test_it_persists_and_leaves_the_status_alone(self):
        self.assertEqual((await self.mark()).status, 200)
        assignment = self.board.state.by_id(NOW)["1003"]
        self.assertIsNotNone(assignment.written_at)
        # `status` is what every other reader sees; it must not move.
        self.assertEqual(assignment.status, Status.OVERDUE)
        self.assertIn("written_at", json.loads(self.overrides.read_text())["1003"])

    async def test_undo_takes_it_back_out(self):
        await self.mark()
        self.assertEqual((await self.mark(undo=True)).status, 200)
        self.assertIsNone(self.board.state.by_id(NOW)["1003"].written_at)
        self.assertEqual(json.loads(self.overrides.read_text()), {})

    async def test_undo_leaves_a_delivery_alone(self):
        await self.client.post("/mark?k=owner-secret", json={"thread_id": "1003"})
        await self.mark()
        await self.mark(undo=True)
        entry = json.loads(self.overrides.read_text())["1003"]
        self.assertIn("delivered_at", entry)
        self.assertNotIn("written_at", entry)

    async def test_it_announces_nothing_in_the_shared_fields(self):
        # Warnings and the hand-correction list go to every reader, so a
        # private mark must not add to either.
        before = self.board.state.by_id(NOW)["1003"]
        await self.mark()
        after = self.board.state.by_id(NOW)["1003"]
        self.assertEqual(after.warnings, before.warnings)
        self.assertEqual(after.overridden, before.overridden)

    # --- who gets to see it --------------------------------------------------

    async def test_the_owners_board_sees_it(self):
        await self.mark()
        rows = await self.rows("k=owner-secret&view=board")
        self.assertTrue(rows["1003"]["written_at"])

    async def test_the_plain_feed_never_carries_it_even_with_the_owner_token(self):
        # This is the one another dashboard would read.
        await self.mark()
        for row in (await self.rows("k=owner-secret")).values():
            self.assertNotIn("written_at", row)

    async def test_a_view_link_never_carries_it_even_asking_as_the_board(self):
        await self.mark()
        for query in ("k=team-link", "k=team-link&view=board"):
            for row in (await self.rows(query)).values():
                self.assertNotIn("written_at", row)

    async def test_the_owners_page_has_it_and_the_view_page_does_not(self):
        await self.mark()
        stamp = self.board.state.by_id(NOW)["1003"].written_at.isoformat()
        self.assertIn(stamp, await (await self.client.get("/?k=owner-secret")).text())
        self.assertNotIn(stamp, await (await self.client.get("/?k=team-link")).text())

    async def test_the_reply_to_the_click_carries_it(self):
        payload = await (await self.mark()).json()
        rows = {r["thread_id"]: r for r in payload["board"]["assignments"]}
        self.assertTrue(rows["1003"]["written_at"])

    async def test_each_open_stream_gets_only_its_own_shape(self):
        async def open_stream(query):
            stream = await self.client.get("/events?" + query)
            await asyncio.wait_for(stream.content.readuntil(b"\n\n"), timeout=5)
            return stream

        async def next_rows(stream):
            chunk = await asyncio.wait_for(stream.content.readuntil(b"\n\n"), timeout=5)
            payload = json.loads(chunk.decode().split("data: ", 1)[1])
            return {row["thread_id"]: row for row in payload["assignments"]}

        board = await open_stream("k=owner-secret&view=board")
        feed = await open_stream("k=owner-secret")
        viewer = await open_stream("k=team-link&view=board")

        await self.mark()  # publishes to every open stream

        self.assertTrue((await next_rows(board))["1003"]["written_at"])
        self.assertNotIn("written_at", (await next_rows(feed))["1003"])
        self.assertNotIn("written_at", (await next_rows(viewer))["1003"])
        for stream in (board, feed, viewer):
            stream.close()

    # --- who gets to set it --------------------------------------------------

    async def test_a_viewer_cannot_mark_it(self):
        self.assertEqual((await self.mark(token="team-link")).status, 404)
        self.assertFalse(self.overrides.exists())

    async def test_an_unknown_thread_is_refused(self):
        self.assertEqual((await self.mark(thread_id="nope")).status, 404)

    async def test_a_missing_thread_id_is_refused(self):
        response = await self.client.post("/written?k=owner-secret", json={})
        self.assertEqual(response.status, 400)
