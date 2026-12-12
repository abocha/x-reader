import json
import logging

import pytest
from mcp import Client
from mcp.types import TextContent

from x_reader.errors import AccountUnavailable, EndpointBusy, UpstreamTimeout
from x_reader.mcp_server import create_mcp_server

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def post(post_id=123, author_id=1, *, reply_to=None):
    return {
        "id": post_id, "date": "2026-09-03T19:00:00Z", "rawContent": f"post {post_id}",
        "user": {"id": author_id, "username": "alice" if author_id == 1 else "bob"},
        "conversationId": 123, "inReplyToTweetId": reply_to,
    }


class FakeReader:
    def __init__(self):
        self.profile = {"id": 1, "username": "alice", "pinnedIds": []}
        self.search_items = [post()]
        self.timeline = [post()]
        self.posts = {123: post()}
        self.conversation_items = [post(), post(124, reply_to=123), post(125, 2, reply_to=123)]
        self.calls = []

    async def user(self, username):
        self.calls.append(("user", username))
        return self.profile if username == self.profile["username"] else None

    async def user_posts_by_id(self, user_id, limit):
        self.calls.append(("user_posts_by_id", user_id, limit))
        return self.timeline

    async def user_posts_and_replies_by_id(self, user_id, limit):
        self.calls.append(("user_posts_and_replies_by_id", user_id, limit))
        return self.timeline

    async def user_about(self, username):
        return {"account_based_in": "US"}

    async def search(self, query, limit, *, ranking="recent"):
        self.calls.append(("search", query, limit) if ranking == "recent" else ("search", query, limit, ranking))
        return self.search_items

    async def tweet(self, tweet_id):
        self.calls.append(("tweet", tweet_id))
        return self.posts.get(tweet_id)

    async def conversation(self, tweet_id, limit):
        self.calls.append(("conversation", tweet_id, limit))
        return self.conversation_items

    async def tweet_replies(self, tweet_id, limit):
        return [post(125, 2, reply_to=123)]


async def test_lists_compatibility_and_rich_read_only_tools():
    async with Client(create_mcp_server(FakeReader())) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(tools) == {"search_x", "get_x_user_posts", "get_x_post", "get_x_thread", "read_x_user", "read_x_post"}
    for tool in tools.values():
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
    user_description = tools["read_x_user"].description or ""
    post_description = tools["read_x_post"].description or ""
    assert "@handle" in user_description
    assert "quoted_post.text" in user_description
    assert "read_x_user" in (tools["search_x"].description or "")
    for field in ("since", "until"):
        bound = tools["search_x"].input_schema["properties"][field]
        assert {"date", "date-time"} <= {option.get("format") for option in bound["anyOf"]}
        assert "midnight UTC" in bound["description"]
    assert "post URL" in post_description
    assert "decimal string" in (tools["get_x_post"].description or "")
    assert "decimal string" in (tools["get_x_thread"].description or "")
    assert "decimal string" in post_description
    assert "parent" in post_description
    for name in ("get_x_post", "get_x_thread"):
        tweet_id_schema = tools[name].input_schema["properties"]["tweet_id"]
        assert tweet_id_schema["type"] == "string"
        assert tweet_id_schema["pattern"] == r"^[0-9]{1,20}$"
    post_schema = tools["read_x_post"].input_schema["properties"]["post"]
    assert post_schema["type"] == "string"
    assert "anyOf" not in post_schema
    for name, default in (("search_x", "minimal"), ("read_x_user", "minimal"), ("read_x_post", "full")):
        schema = tools[name].input_schema["properties"]["detail"]
        assert schema["enum"] == ["minimal", "compact", "full"]
        assert schema["default"] == default
        description = tools[name].description or ""
        assert all(level in description.lower() for level in ("minimal", "compact", "full"))
        assert "provenance" in description.lower()
    context_schema = tools["read_x_post"].input_schema["properties"]["context"]
    assert "parent" in context_schema["enum"]


async def test_compatibility_tools_delegate_and_preserve_response_shapes():
    reader = FakeReader()
    async with Client(create_mcp_server(reader)) as client:
        search = await client.call_tool("search_x", {"query": "topic", "authors": ["@alice"]})
        user = await client.call_tool("get_x_user_posts", {"username": "alice"})
        single = await client.call_tool("get_x_post", {"tweet_id": "123"})
        thread = await client.call_tool("get_x_thread", {"tweet_id": "123"})
    assert search.is_error is user.is_error is single.is_error is thread.is_error is False
    assert list(search.structured_content) == ["posts"]
    assert [item["id"] for item in search.structured_content["posts"]] == ["123"]
    assert [item["id"] for item in user.structured_content["posts"]] == ["123"]
    assert list(single.structured_content) == ["post"]
    assert single.structured_content["post"]["id"] == "123"
    assert [item["id"] for item in thread.structured_content["posts"]] == ["123", "124"]
    assert ("conversation", 123, 60) in reader.calls
    assert "metrics" not in search.structured_content["posts"][0]
    for item in [user.structured_content["posts"][0],
                 single.structured_content["post"], thread.structured_content["posts"][0]]:
        assert "metrics" in item


async def test_mcp_detail_defaults_and_explicit_projection():
    reader = FakeReader()
    reader.posts[124] = post(124, reply_to=123)
    async with Client(create_mcp_server(reader)) as client:
        search_minimal = await client.call_tool("search_x", {"query": "topic"})
        search_compact = await client.call_tool("search_x", {"query": "topic", "detail": "compact"})
        search_full = await client.call_tool("search_x", {"query": "topic", "detail": "full"})
        user_minimal = await client.call_tool("read_x_user", {"user": "alice"})
        user_compact = await client.call_tool("read_x_user", {"user": "alice", "detail": "compact"})
        user_full = await client.call_tool("read_x_user", {"user": "alice", "detail": "full"})
        post_full = await client.call_tool("read_x_post", {"post": "124", "context": "parent"})
        post_compact = await client.call_tool("read_x_post", {"post": "124", "context": "parent", "detail": "compact"})
        post_minimal = await client.call_tool("read_x_post", {"post": "124", "context": "parent", "detail": "minimal"})
    assert all(not result.is_error for result in (
        search_minimal, search_compact, search_full,
        user_minimal, user_compact, user_full, post_full, post_compact, post_minimal,
    ))
    assert set(search_minimal.structured_content["posts"][0]) == {
        "id", "url", "created_at", "text", "author",
    }
    assert "metrics" in search_full.structured_content["posts"][0]
    assert "metrics" not in search_compact.structured_content["posts"][0]
    assert "timeline_item_type" not in user_minimal.structured_content["posts"][0]
    assert "metrics" not in user_compact.structured_content["posts"][0]
    assert "metrics" in user_full.structured_content["posts"][0]
    assert "metrics" in post_full.structured_content["post"]
    assert "metrics" not in post_compact.structured_content["post"]
    assert "metrics" in post_full.structured_content["context"]["posts"][0]
    assert "metrics" not in post_compact.structured_content["context"]["posts"][0]
    assert "metrics" not in post_minimal.structured_content["post"]
    assert "metrics" not in post_minimal.structured_content["context"]["posts"][0]
    assert reader.calls == [
        ("search", "topic", 60), ("search", "topic", 60), ("search", "topic", 60),
        ("user", "alice"), ("user_posts_by_id", 1, 60),
        ("user", "alice"), ("user_posts_by_id", 1, 60),
        ("user", "alice"), ("user_posts_by_id", 1, 60),
        ("tweet", 124), ("tweet", 123),
        ("tweet", 124), ("tweet", 123),
        ("tweet", 124), ("tweet", 123),
    ]


async def test_rich_tools_support_locators_profile_and_context():
    reader = FakeReader()
    async with Client(create_mcp_server(reader)) as client:
        user = await client.call_tool("read_x_user", {"user": "https://x.com/alice", "include_about": True})
        single = await client.call_tool("read_x_post", {"post": "https://twitter.com/alice/status/123", "context": "conversation"})
    assert user.is_error is single.is_error is False
    assert user.structured_content["user"]["id"] == "1"
    assert user.structured_content["about"]["account_based_in"] == "US"
    assert single.structured_content["post"]["id"] == "123"
    assert single.structured_content["context"]["type"] == "conversation"
    assert [item["id"] for item in single.structured_content["context"]["posts"]] == ["124", "125"]
    assert single.structured_content["post"]["id"] not in [
        item["id"] for item in single.structured_content["context"]["posts"]
    ]


async def test_read_x_post_supports_parent_context():
    reader = FakeReader()
    reader.posts[124] = post(124, reply_to=123)

    async with Client(create_mcp_server(reader)) as client:
        result = await client.call_tool(
            "read_x_post", {"post": "124", "context": "parent"}
        )

    assert result.is_error is False
    assert result.structured_content["post"]["id"] == "124"
    assert result.structured_content["context"]["type"] == "parent"
    assert [item["id"] for item in result.structured_content["context"]["posts"]] == ["123"]
    assert reader.calls == [("tweet", 124), ("tweet", 123)]


async def test_profile_first_quote_discovery():
    # “Find the desktop update Tibo shared yesterday.” Assume Dec 11, 2026 and a known handle.
    reader = FakeReader()
    reader.profile["username"] = "thsottiaux"
    original = {
        "id": 2131080065643667891, "user": {"id": 2, "username": "edbayes"},
        "rawContent": "New desktop update", "date": "2026-12-09T23:00:00Z",
    }
    quote = {
        "id": 2131157105940038072, "user": reader.profile,
        "rawContent": "What else should we improve?", "date": "2026-12-10T09:00:00Z",
        "quotedTweet": original,
    }
    repost = {**post(456), "user": reader.profile, "retweetedTweet": original}
    reader.timeline = [original, repost, quote]
    async with Client(create_mcp_server(reader)) as client:
        result = await client.call_tool("read_x_user", {"user": "thsottiaux", "limit": 12})

    assert reader.calls == [("user", "thsottiaux"), ("user_posts_by_id", 1, 40)]
    shared, = result.structured_content["posts"]
    assert shared["id"] == "2131157105940038072"
    assert shared["author"]["username"] == "thsottiaux"
    assert shared["created_at"].startswith("2026-12-10")
    assert "desktop" not in shared["text"].casefold()
    assert "reposted_post" not in shared
    assert shared["quoted_post"]["author"]["username"] == "edbayes"
    assert "desktop" in shared["quoted_post"]["text"].casefold()


async def test_search_calendar_dates_bound_a_utc_day():
    reader = FakeReader()
    reader.search_items = [
        {**post(1), "date": "2026-12-09T23:59:59Z"},
        {**post(2), "date": "2026-12-10T00:00:00Z"},
        {**post(3), "date": "2026-12-11T00:00:00Z"},
    ]
    async with Client(create_mcp_server(reader)) as client:
        result = await client.call_tool("search_x", {
            "query": "desktop", "since": "2026-12-10", "until": "2026-12-11",
        })
    assert [item["id"] for item in result.structured_content["posts"]] == ["2"]


async def test_search_x_accepts_authors_without_query():
    reader = FakeReader()
    async with Client(create_mcp_server(reader)) as client:
        result = await client.call_tool("search_x", {"authors": ["https://x.com/alice"]})
    assert result.is_error is False
    assert [item["id"] for item in result.structured_content["posts"]] == ["123"]


@pytest.mark.parametrize("tool,arguments,message,expected_calls", [
    ("search_x", {}, "query or authors", []),
    ("search_x", {"query": "topic", "since": "2026-12-10T12:00:00"}, "2026-12-10T00:00:00Z", []),
    ("search_x", {"query": "topic", "until": "2026-12-11T00:00:00"}, "2026-12-10T00:00:00Z", []),
    ("search_x", {"query": "topic", "authors": ["bad)name"]}, "Invalid X username", []),
    ("get_x_user_posts", {"username": "missing"}, "not found", [("user", "missing")]),
    ("get_x_post", {"tweet_id": "999"}, "not found", [("tweet", 999)]),
    ("get_x_post", {"tweet_id": "0"}, "Invalid X post", []),
    ("read_x_user", {"user": "alice", "limit": 0}, "limit", []),
    ("read_x_user", {"user": "alice", "limit": 51}, "limit", []),
])
async def test_mcp_validation_and_domain_errors(tool, arguments, message, expected_calls):
    reader = FakeReader()
    async with Client(create_mcp_server(reader)) as client:
        result = await client.call_tool(tool, arguments)

    assert result.is_error is True
    assert isinstance(result.content[0], TextContent)
    assert message in result.content[0].text
    assert reader.calls == expected_calls


async def test_legacy_thread_returns_empty_posts_for_missing_anchor():
    async with Client(create_mcp_server(FakeReader())) as client:
        result = await client.call_tool("get_x_thread", {"tweet_id": "999"})
    assert result.is_error is False
    assert result.structured_content == {"posts": []}


@pytest.mark.parametrize("tool,arguments", [
    ("get_x_thread", {"tweet_id": "123"}),
    ("read_x_user", {"user": "alice"}),
    ("search_x", {"query": "topic"}),
])
async def test_mcp_request_budget_is_shared_across_tools(tool, arguments):
    reader = FakeReader()
    async with Client(create_mcp_server(reader, rate_limit=1)) as client:
        first = await client.call_tool("get_x_post", {"tweet_id": "123"})
        second = await client.call_tool(tool, arguments)
    assert first.is_error is False
    assert second.is_error is True
    assert isinstance(second.content[0], TextContent)
    assert "rate limit" in second.content[0].text.lower()
    assert reader.calls == [("tweet", 123)]


async def test_legacy_thread_uses_requested_author_and_restores_missing_anchor():
    reader = FakeReader()
    reader.posts[124] = post(124, reply_to=123)
    reader.conversation_items = [post(125, 2, reply_to=123), post()]

    async with Client(create_mcp_server(reader)) as client:
        result = await client.call_tool("get_x_thread", {"tweet_id": "124"})

    assert result.is_error is False
    assert [item["id"] for item in result.structured_content["posts"]] == ["123", "124"]
    assert reader.calls == [("tweet", 124), ("conversation", 123, 60)]


async def test_mcp_post_ids_preserve_large_strings_and_reject_numbers():
    reader = FakeReader()
    large_id = "2096055605538799675"
    reader.posts[int(large_id)] = post(int(large_id))

    async with Client(create_mcp_server(reader)) as client:
        valid = await client.call_tool("get_x_post", {"tweet_id": large_id})
        valid_read = await client.call_tool("read_x_post", {"post": large_id})
        numeric_get = await client.call_tool("get_x_post", {"tweet_id": int(large_id)})
        numeric_thread = await client.call_tool("get_x_thread", {"tweet_id": int(large_id)})
        numeric_read = await client.call_tool("read_x_post", {"post": int(large_id)})

    assert valid.is_error is False
    assert valid.structured_content["post"]["id"] == large_id
    assert valid_read.is_error is False
    assert valid_read.structured_content["post"]["id"] == large_id
    assert numeric_get.is_error is numeric_thread.is_error is numeric_read.is_error is True
    assert reader.calls == [("tweet", int(large_id)), ("tweet", int(large_id))]


@pytest.mark.parametrize("tool,arguments,count,outcome", [
    ("search_x", {"query": "private query"}, 1, "success"),
    ("get_x_thread", {"tweet_id": "123"}, 2, "success"),
    ("read_x_post", {"post": "123", "context": "conversation"}, 3, "success"),
    ("get_x_post", {"tweet_id": "999"}, 0, "not_found"),
])
async def test_request_diagnostics_report_counts_without_inputs(caplog, tool, arguments, count, outcome):
    caplog.set_level(logging.INFO, logger="x_reader.mcp_server")
    async with Client(create_mcp_server(FakeReader())) as client:
        await client.call_tool(tool, arguments)
    records = [json.loads(record.message) for record in caplog.records if record.name == "x_reader.mcp_server"]
    assert len(records) == 1
    assert set(records[0]) == {"event", "tool", "result_count", "outcome", "elapsed_ms"}
    assert records[0]["event"] == "x_reader_request"
    assert records[0]["tool"] == tool
    assert records[0]["result_count"] == count
    assert records[0]["outcome"] == outcome
    assert records[0]["elapsed_ms"] >= 0
    assert "private query" not in json.dumps(records)


@pytest.mark.parametrize("error,category,message", [
    (AccountUnavailable("No X account is available."), "account_unavailable", "No X account"),
    (UpstreamTimeout("X request timed out."), "timeout", "timed out"),
    (RuntimeError("private upstream details"), "internal_error", "unexpectedly"),
])
@pytest.mark.parametrize("tool", ["get_x_post", "get_x_thread"])
async def test_upstream_failures_are_errors_even_for_legacy_threads(caplog, error, category, message, tool):
    caplog.set_level(logging.INFO, logger="x_reader.mcp_server")

    class FailingReader(FakeReader):
        async def tweet(self, tweet_id):
            raise error

    async with Client(create_mcp_server(FailingReader())) as client:
        result = await client.call_tool(tool, {"tweet_id": "123"})
    assert result.is_error is True
    assert isinstance(result.content[0], TextContent)
    assert message in result.content[0].text
    assert "private" not in result.content[0].text
    records = [json.loads(record.message) for record in caplog.records if record.name == "x_reader.mcp_server"]
    assert len(records) == 1
    assert records[0]["outcome"] == category
    assert records[0]["result_count"] == 0
    assert "private" not in json.dumps(records)


async def test_endpoint_exhaustion_is_a_machine_readable_execution_error():
    class BusyReader(FakeReader):
        async def search(self, query, limit, *, ranking="recent"):
            raise EndpointBusy(
                "X accounts are temporarily locked for this endpoint.",
                retry_after_seconds=120, endpoint="SearchTimeline",
            )

    async with Client(create_mcp_server(BusyReader())) as client:
        result = await client.call_tool("search_x", {"query": "topic"})
    assert result.is_error is True
    assert result.structured_content == {"error": {
        "code": "ENDPOINT_BUSY", "category": "endpoint_busy",
        "message": "X accounts are temporarily locked for this endpoint.",
        "retryable": True, "retry_after_seconds": 120, "endpoint": "SearchTimeline",
    }}
    assert isinstance(result.content[0], TextContent)
    assert json.loads(result.content[0].text) == result.structured_content


async def test_mcp_research_controls_and_lightweight_context_metrics():
    reader = FakeReader()
    reader.search_items = [post(123), post(124)]
    reader.search_items[1]["rawContent"] = "firsthand TEST"
    reader.search_items[1]["likeCount"] = 5
    async with Client(create_mcp_server(reader)) as client:
        sample = await client.call_tool("search_x", {
            "query": "topic", "ranking": "top", "required_terms": ["test"],
            "since": "2026-09-01T00:00:00Z", "until": "2026-09-04T00:00:00Z",
            "include_sampling": True, "include_metrics": True,
        })
        context = await client.call_tool("read_x_post", {
            "post": "123", "context": "replies", "detail": "minimal", "include_metrics": True,
            "include_sampling": True,
        })
        user = await client.call_tool("read_x_user", {"user": "alice", "include_metrics": True})
    assert not sample.is_error and not context.is_error and not user.is_error
    assert [item["id"] for item in sample.structured_content["posts"]] == ["124"]
    assert sample.structured_content["posts"][0]["metrics"]["likes"] == 5
    assert "media" not in sample.structured_content["posts"][0]
    assert sample.structured_content["sampling"]["exclusions"] == [{"id": "123", "reason": "required_terms"}]
    assert "metrics" in context.structured_content["post"]
    assert "metrics" in context.structured_content["context"]["posts"][0]
    assert context.structured_content["sampling"]["context"] == "replies"
    assert context.structured_content["sampling"]["has_more"] is None
    assert "metrics" in user.structured_content["posts"][0]
