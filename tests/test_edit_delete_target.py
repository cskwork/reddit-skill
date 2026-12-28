"""edit/delete must act on the thing the target names, never on a comment's parent post."""
from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import praw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from reddit_mcp import cli, reddit_ops  # noqa: E402

POST_URL = "https://www.reddit.com/r/test/comments/post1/my_post/"
COMMENT_TARGETS = (
    POST_URL + "comm1/",
    POST_URL + "comm1/?context=3",
    "https://www.reddit.com/r/test/comments/post1/comment/comm1/",
    "https://www.reddit.com/user/me/comments/post1/my_post/comm1/",
    "t1_comm1",
)
POST_TARGETS = (POST_URL, POST_URL + "?utm_source=share", "https://redd.it/post1", "t3_post1", "post1")


def _listing(*children: dict) -> dict:
    return {"kind": "Listing", "data": {"after": None, "before": None, "children": list(children)}}


class RecordingReddit(praw.Reddit):
    """Real PRAW objects over canned responses. Writes are recorded, nothing is sent."""

    def __init__(self, *, is_self: bool = True) -> None:
        super().__init__(client_id="x", client_secret="x", user_agent="test", check_for_updates=False)
        self.writes: list[tuple[str, str]] = []
        self.post_data = {
            "id": "post1", "name": "t3_post1", "title": "My post", "selftext": "original post",
            "is_self": is_self, "edited": False, "permalink": "/r/test/comments/post1/my_post/",
        }
        self.comment_data = {
            "id": "comm1", "name": "t1_comm1", "body": "original comment", "edited": False,
            "link_id": "t3_post1", "permalink": "/r/test/comments/post1/my_post/comm1/", "replies": "",
        }

    def request(self, *, method, path, data=None, params=None, **_):
        path = path.strip("/")
        post = {"kind": "t3", "data": dict(self.post_data)}
        comment = {"kind": "t1", "data": dict(self.comment_data)}
        if method == "GET" and path == "comments/post1":
            return [_listing(post), _listing()]
        if method == "GET" and path == "api/info" and params["id"] == "t1_comm1":
            return _listing(comment)
        if method == "POST" and path == "api/del":
            self.writes.append(("delete", data["id"]))
            return {}
        if method == "POST" and path == "api/editusertext":
            self.writes.append(("edit", data["thing_id"]))
            is_comment = data["thing_id"].startswith("t1_")
            stored, field = (self.comment_data, "body") if is_comment else (self.post_data, "selftext")
            stored.update({field: data["text"], "edited": 1.0})
            thing = {"kind": "t1" if is_comment else "t3", "data": dict(stored)}
            return {"json": {"errors": [], "data": {"things": [thing]}}}
        raise AssertionError(f"unexpected request: {method} {path} {params or data}")


class DeleteTargetTests(unittest.TestCase):
    def test_comment_target_deletes_only_the_comment(self):
        for target in COMMENT_TARGETS:
            with self.subTest(target=target):
                reddit = RecordingReddit()
                result = reddit_ops.delete_post(reddit, target)
                self.assertEqual(reddit.writes, [("delete", "t1_comm1")])
                self.assertEqual((result["id"], result["kind"]), ("comm1", "comment"))

    def test_post_target_deletes_the_post(self):
        for target in POST_TARGETS:
            with self.subTest(target=target):
                reddit = RecordingReddit()
                result = reddit_ops.delete_post(reddit, target)
                self.assertEqual(reddit.writes, [("delete", "t3_post1")])
                self.assertEqual((result["id"], result["kind"]), ("post1", "post"))


class EditTargetTests(unittest.TestCase):
    def test_comment_target_edits_only_the_comment(self):
        for target in COMMENT_TARGETS:
            with self.subTest(target=target):
                reddit = RecordingReddit()
                result = reddit_ops.edit_post(reddit, target, "shorter")
                self.assertEqual(reddit.writes, [("edit", "t1_comm1")])
                self.assertEqual(reddit.post_data["selftext"], "original post")
                self.assertEqual((result["kind"], result["body"], result["edited"]), ("comment", "shorter", True))

    def test_post_target_edits_the_post(self):
        for target in POST_TARGETS:
            with self.subTest(target=target):
                reddit = RecordingReddit()
                result = reddit_ops.edit_post(reddit, target, "new body")
                self.assertEqual(reddit.writes, [("edit", "t3_post1")])
                self.assertEqual((result["kind"], result["selftext"]), ("post", "new body"))

    def test_link_post_is_still_rejected(self):
        reddit = RecordingReddit(is_self=False)
        with self.assertRaises(ValueError):
            reddit_ops.edit_post(reddit, POST_URL, "new body")
        self.assertEqual(reddit.writes, [])


class DryRunKindTests(unittest.TestCase):
    def test_dry_run_reports_what_would_be_touched(self):
        for target, kind in ((COMMENT_TARGETS[0], "comment"), (POST_URL, "post")):
            for argv, key in ((["edit", target, "--body", "x"], "would_edit"), (["delete", target], "would_delete")):
                with self.subTest(argv=argv):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        self.assertEqual(cli.main([*argv, "--dry-run"]), 0)
                    self.assertEqual(json.loads(buf.getvalue())[key]["kind"], kind)


if __name__ == "__main__":
    unittest.main()
