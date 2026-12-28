"""Reddit operations shared by the MCP server and the CLI."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Optional

import praw
import prawcore


# Comment URL has the form /r/<sub>/comments/<post_id>/<slug>/<comment_id>
# (/user/<name>/comments/... for posts on a profile).
# Submission URL stops at /r/<sub>/comments/<post_id>[/<slug>].
_COMMENT_URL_RE = re.compile(r"/comments/[a-z0-9]+/[^/]+/[a-z0-9]+", re.IGNORECASE)


class FlairNotFoundError(LookupError):
    """Requested flair text didn't match any link template on the subreddit."""


@dataclass(frozen=True)
class Flair:
    id: str
    text: str
    editable: bool

    @classmethod
    def from_template(cls, t: dict) -> "Flair":
        # Reddit's JSON can HTML-escape flair text ('Memory &amp; Context'),
        # which otherwise breaks substring matching against what the user sees.
        return cls(
            id=t["id"],
            text=html.unescape(t.get("text") or ""),
            editable=bool(t.get("text_editable")),
        )


def list_flairs(reddit: praw.Reddit, subreddit: str) -> list[Flair]:
    """Return link-flair templates for a subreddit.

    Reddit gates `/api/link_flair_v2` to moderators on most subs, so a 403
    is the common case for non-mod accounts. Treat it as "no readable
    templates" and let callers degrade gracefully.
    """
    sub = reddit.subreddit(subreddit)
    try:
        return [Flair.from_template(t) for t in sub.flair.link_templates]
    except prawcore.exceptions.Forbidden:
        return []


def resolve_flair_id(reddit: praw.Reddit, subreddit: str, flair_text: str) -> str:
    """Case-insensitive substring match against subreddit flair templates."""
    needle = flair_text.strip().lower()
    flairs = list_flairs(reddit, subreddit)

    exact = [f for f in flairs if f.text.lower() == needle]
    if exact:
        return exact[0].id

    partial = [f for f in flairs if needle in f.text.lower()]
    if len(partial) == 1:
        return partial[0].id
    if len(partial) > 1:
        names = ", ".join(repr(f.text) for f in partial)
        raise FlairNotFoundError(f"Flair {flair_text!r} is ambiguous on r/{subreddit}. Matches: {names}")

    available = ", ".join(repr(f.text) for f in flairs) or "(none)"
    raise FlairNotFoundError(
        f"Flair {flair_text!r} not found on r/{subreddit}. Available: {available}"
    )


def create_post(
    reddit: praw.Reddit,
    *,
    subreddit: str,
    title: str,
    body: str,
    flair_text: Optional[str] = None,
    is_self: bool = True,
    send_replies: bool = True,
) -> dict:
    """Create a post. If flair_text is given, look up the matching flair_id first.

    On a subreddit that requires flair, omitting flair_text will fail with
    Reddit's SUBMIT_VALIDATION_FLAIR_REQUIRED error.
    """
    sub = reddit.subreddit(subreddit)

    flair_id: Optional[str] = None
    if flair_text:
        try:
            flair_id = resolve_flair_id(reddit, subreddit, flair_text)
        except FlairNotFoundError:
            # Templates not readable (mod-only) or no match. Pass flair_text
            # directly and let Reddit accept or reject it. Subs with
            # text-editable templates or self-assignable flair will accept;
            # strict subs return SUBMIT_VALIDATION_FLAIR_REQUIRED with a
            # clear API error.
            flair_id = None

    kwargs = {"title": title[:300], "send_replies": send_replies}
    if is_self:
        kwargs["selftext"] = body
    else:
        kwargs["url"] = body
    if flair_id:
        kwargs["flair_id"] = flair_id
    elif flair_text:
        kwargs["flair_text"] = flair_text

    try:
        submission = sub.submit(**kwargs)
    except prawcore.exceptions.PrawcoreException as e:
        raise RuntimeError(f"Reddit API error: {e}") from e

    return {
        "id": submission.id,
        "url": f"https://www.reddit.com{submission.permalink}",
        "title": submission.title,
        "subreddit": subreddit,
        "flair_id": flair_id,
        "flair_text": flair_text,
    }


def edit_post(reddit: praw.Reddit, url_or_id: str, new_body: str) -> dict:
    """Edit the body of a self post or a comment you own.

    A comment URL or `t1_` fullname edits that comment, never the post it sits under.
    Titles are immutable post-submit.
    """
    thing, kind = _resolve_target(reddit, url_or_id, None)
    if kind == "post" and not thing.is_self:
        raise ValueError(f"Submission {thing.id} is a link post; only self-post bodies are editable.")
    try:
        thing.edit(new_body)
    except prawcore.exceptions.PrawcoreException as e:
        raise RuntimeError(f"Reddit API error: {e}") from e
    if kind == "comment":
        comment = reddit.comment(id=thing.id)  # refresh
        return {
            "id": comment.id,
            "kind": kind,
            "url": f"https://www.reddit.com{comment.permalink}",
            "body": comment.body,
            "edited": bool(comment.edited),
        }
    sub = reddit.submission(id=thing.id)  # refresh
    return {
        "id": sub.id,
        "kind": kind,
        "url": f"https://www.reddit.com{sub.permalink}",
        "title": sub.title,
        "selftext": sub.selftext,
        "edited": bool(sub.edited),
    }


def delete_post(reddit: praw.Reddit, url_or_id: str) -> dict:
    """Delete one of your own posts or comments. Reddit replaces it with [deleted]/[removed].

    A comment URL or `t1_` fullname deletes that comment, never the post it sits under.
    """
    thing, kind = _resolve_target(reddit, url_or_id, None)
    thing_id = thing.id
    permalink = thing.permalink
    try:
        thing.delete()
    except prawcore.exceptions.PrawcoreException as e:
        raise RuntimeError(f"Reddit API error: {e}") from e
    return {"id": thing_id, "kind": kind, "url": f"https://www.reddit.com{permalink}", "deleted": True}


def _looks_like_comment_target(target: str) -> bool:
    """Best-effort: does this URL/fullname/ID refer to a comment vs. a submission?

    Reddit ID space overlaps (both 6-7 alnum chars), so a bare unprefixed ID is
    treated as a submission. Pass `kind` explicitly to override.
    """
    if target.startswith("t1_"):
        return True
    if target.startswith("t3_"):
        return False
    if "://" in target:
        return bool(_COMMENT_URL_RE.search(target))
    return False


def _resolve_target(reddit: praw.Reddit, target: str, kind: Optional[str]):
    """Return (thing, kind) where thing is a Submission or Comment."""
    if kind not in (None, "post", "comment"):
        raise ValueError("kind must be 'post', 'comment', or None")

    is_comment = (kind == "comment") if kind else _looks_like_comment_target(target)

    if is_comment:
        if "://" in target:
            return reddit.comment(url=target), "comment"
        bare = target.removeprefix("t1_")
        return reddit.comment(id=bare), "comment"

    if "://" in target:
        return reddit.submission(url=target), "post"
    bare = target.removeprefix("t3_")
    return reddit.submission(id=bare), "post"


def reply(
    reddit: praw.Reddit,
    target: str,
    body: str,
    *,
    kind: Optional[str] = None,
) -> dict:
    """Reply to a submission (top-level comment) or to a comment.

    Auto-detects from URL shape or `t1_`/`t3_` fullname. For bare IDs, defaults
    to submission; pass `kind="comment"` to force.
    """
    if not body or not body.strip():
        raise ValueError("Reply body cannot be empty.")

    parent, replied_to = _resolve_target(reddit, target, kind)

    try:
        new_comment = parent.reply(body)
    except prawcore.exceptions.PrawcoreException as e:
        raise RuntimeError(f"Reddit API error: {e}") from e

    if new_comment is None:
        # PRAW returns None when Reddit accepts the request but doesn't echo
        # the new comment back — most often rate-limit or shadow-block.
        raise RuntimeError(
            "Reddit accepted the request but returned no comment "
            "(rate-limited, shadow-blocked, or comment-restricted subreddit)."
        )

    parent_permalink = getattr(parent, "permalink", None)
    return {
        "id": new_comment.id,
        "fullname": new_comment.fullname,
        "url": f"https://www.reddit.com{new_comment.permalink}",
        "parent_id": new_comment.parent_id,
        "body": new_comment.body,
        "replied_to": replied_to,
        "parent_url": f"https://www.reddit.com{parent_permalink}" if parent_permalink else None,
    }


def get_post(reddit: praw.Reddit, url_or_id: str) -> dict:
    sub = reddit.submission(url=url_or_id) if "://" in url_or_id else reddit.submission(id=url_or_id)
    return {
        "id": sub.id,
        "title": sub.title,
        "author": str(sub.author) if sub.author else None,
        "subreddit": str(sub.subreddit),
        "url": f"https://www.reddit.com{sub.permalink}",
        "score": sub.score,
        "num_comments": sub.num_comments,
        "selftext": sub.selftext,
        "link_flair_text": sub.link_flair_text,
    }


SORT_CHOICES = ("relevance", "hot", "top", "new", "comments")
TIME_FILTER_CHOICES = ("all", "year", "month", "week", "day", "hour")


def search(
    reddit: praw.Reddit,
    query: str,
    *,
    subreddit: Optional[str] = None,
    limit: int = 10,
    sort: str = "relevance",
    time_filter: str = "all",
) -> list[dict]:
    """Search Reddit. For 'study the top recent posts on topic X', use sort='top', time_filter='month'.

    Reddit's API does not expose view counts via PRAW (mod-only); 'top' ranks by score.
    """
    if sort not in SORT_CHOICES:
        raise ValueError(f"sort must be one of {SORT_CHOICES}")
    if time_filter not in TIME_FILTER_CHOICES:
        raise ValueError(f"time_filter must be one of {TIME_FILTER_CHOICES}")
    target = reddit.subreddit(subreddit) if subreddit else reddit.subreddit("all")
    out = []
    for s in target.search(query, sort=sort, time_filter=time_filter, limit=limit):
        out.append({
            "id": s.id,
            "title": s.title,
            "subreddit": str(s.subreddit),
            "score": s.score,
            "num_comments": s.num_comments,
            "url": f"https://www.reddit.com{s.permalink}",
            "selftext": (s.selftext or "")[:1000],
            "is_self": s.is_self,
        })
    return out


def list_comments(
    reddit: praw.Reddit,
    ref: str,
    *,
    sort: str = "top",
    limit: int = 50,
    kind: Optional[str] = None,
) -> dict:
    """List a post's top-level comments (or a comment's replies) with ids for replying.

    Each entry includes `thing_id` (`t1_xxx`), which can be passed straight to `reply`.
    Auto-detects post vs. comment from `ref`; pass `kind` to force.
    """
    is_comment = (kind == "comment") if kind else _looks_like_comment_target(ref)
    if is_comment:
        target = reddit.comment(url=ref) if "://" in ref else reddit.comment(id=ref.removeprefix("t1_"))
        target.refresh()
        forest = target.replies
        parent = {"comment_id": target.id}
    else:
        target = reddit.submission(url=ref) if "://" in ref else reddit.submission(id=ref.removeprefix("t3_"))
        # Reddit's API exposes the "best" sort as "confidence".
        target.comment_sort = "confidence" if sort == "best" else sort
        forest = target.comments
        parent = {"post_id": target.id}
    forest.replace_more(limit=0)
    comments = []
    for c in forest:
        comments.append({
            "id": c.id,
            "thing_id": c.fullname,
            "author": str(c.author) if c.author else None,
            "score": c.score,
            "body": c.body[:280],
        })
        if len(comments) >= limit:
            break
    return {**parent, "sort": sort, "count": len(comments), "comments": comments}
