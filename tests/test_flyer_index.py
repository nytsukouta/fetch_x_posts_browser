from __future__ import annotations

import io

from PIL import Image

from event_cumulative_core import merge_records_by_flyer
from flyer_index import (
    ROW_FLYER,
    ROW_NONE,
    ROW_PENDING,
    compute_dhash,
    hash_distance,
    row_flyer_status,
    select_flyer_rows,
)
from update_flyer_index import parse_classification, posts_needing_classification, update_classifications
import update_flyer_index

HASH_A = "0" * 64
HASH_A_NEAR = "1" + "0" * 63
HASH_B = "f" * 64


def make_index(**entries):
    return {"version": 1, "images": {f"https://x/{name}": entry for name, entry in entries.items()}}


def ok(is_flyer, dhash=HASH_A):
    return {"status": "ok", "is_flyer": is_flyer, "dhash": dhash}


def test_row_flyer_status_variants():
    index = make_index(
        flyer=ok(True),
        photo=ok(False),
        unclassified=ok(None),
        quoted=ok(True, HASH_B),
        gone={"status": "unavailable", "is_flyer": False},
    )
    assert row_flyer_status({"source_media_image_urls": "https://x/photo | https://x/flyer"}, index) == (ROW_FLYER, [("https://x/flyer", HASH_A)])
    assert row_flyer_status({"source_media_image_urls": "https://x/photo | https://x/unclassified"}, index)[0] == ROW_PENDING
    assert row_flyer_status({"source_media_image_urls": "https://x/never_seen"}, index)[0] == ROW_PENDING
    assert row_flyer_status({"source_media_image_urls": "https://x/photo | https://x/gone"}, index)[0] == ROW_NONE
    assert row_flyer_status({"source_media_image_urls": ""}, index)[0] == ROW_NONE
    assert row_flyer_status(
        {"source_media_image_urls": "", "source_quoted_media_image_urls": "https://x/quoted"}, index
    ) == (ROW_FLYER, [("https://x/quoted", HASH_B)])


def test_select_flyer_rows_drops_pending_and_non_flyer_posts():
    index = make_index(flyer=ok(True), photo=ok(False), unclassified=ok(None))
    rows = [
        {"tweet_url": "t1", "source_media_image_urls": "https://x/flyer"},
        {"tweet_url": "t2", "source_media_image_urls": "https://x/photo"},
        {"tweet_url": "t3", "source_media_image_urls": "https://x/unclassified"},
        {"tweet_url": "t4", "source_media_image_urls": ""},
    ]
    kept, flyers_by_tweet, stats = select_flyer_rows(rows, index)
    assert [row["tweet_url"] for row in kept] == ["t1"]
    assert flyers_by_tweet == {"t1": [("https://x/flyer", HASH_A)]}
    assert stats == {ROW_FLYER: 1, ROW_PENDING: 1, ROW_NONE: 2}


def record(event_id, tweet_url, first_seen, start, end=""):
    return {
        "event_id": event_id,
        "event_name": event_id,
        "source_tweet_urls": tweet_url,
        "first_seen_created_at": first_seen,
        "start_date": start,
        "end_date": end,
    }


def test_merge_records_by_flyer_keeps_earliest_event_id():
    records = [
        record("event-late", "t2", "2026-09-02T00:00:00Z", "2026-10-10", "2026-10-11"),
        record("event-early", "t1", "2026-09-01T00:00:00Z", "2026-10-10", "2026-10-11"),
        record("event-other", "t3", "2026-09-01T00:00:00Z", "2026-10-10"),
    ]
    flyers_by_tweet = {"t1": [("a", HASH_A)], "t2": [("a2", HASH_A_NEAR)], "t3": [("b", HASH_B)]}
    merged = merge_records_by_flyer(records, flyers_by_tweet)
    assert sorted(item["event_id"] for item in merged) == ["event-early", "event-other"]
    survivor = next(item for item in merged if item["event_id"] == "event-early")
    assert set(survivor["source_tweet_urls"].split(" | ")) == {"t1", "t2"}


def test_merge_records_by_flyer_keeps_reruns_with_conflicting_dates_separate():
    records = [
        record("event-2025", "t1", "2025-09-01T00:00:00Z", "2025-10-10"),
        record("event-2026", "t2", "2026-09-01T00:00:00Z", "2026-10-10"),
    ]
    flyers_by_tweet = {"t1": [("a", HASH_A)], "t2": [("a2", HASH_A)]}
    merged = merge_records_by_flyer(records, flyers_by_tweet)
    assert sorted(item["event_id"] for item in merged) == ["event-2025", "event-2026"]


def test_compute_dhash_is_stable_across_resize_and_recompression():
    image = Image.new("L", (400, 560))
    for x in range(400):
        for y in range(560):
            image.putpixel((x, y), (x * 7 + y * 3 + (x * y) % 97) % 256)

    def encode(img, fmt, **kwargs):
        buffer = io.BytesIO()
        img.save(buffer, format=fmt, **kwargs)
        return buffer.getvalue()

    original = compute_dhash(encode(image, "PNG"))
    resized = compute_dhash(encode(image.resize((200, 280)).convert("RGB"), "JPEG", quality=70))
    different = compute_dhash(encode(image.transpose(Image.Transpose.FLIP_LEFT_RIGHT), "PNG"))
    assert hash_distance(original, resized) <= 28
    assert hash_distance(original, different) > 28


def test_parse_classification_ignores_invalid_items():
    payload = {
        "choices": [
            {
                "message": {
                    "content": '{"images":[{"index":1,"is_flyer":true},{"index":3,"is_flyer":false},'
                    '{"index":2,"is_flyer":"yes"}]}'
                }
            }
        ]
    }
    assert parse_classification(payload, 2) == {1: True}


def test_posts_needing_classification_newest_first_without_duplicate_images():
    index = make_index(shared=ok(None), old_only=ok(None), done=ok(True))
    rows = [
        {"tweet_url": "old", "created_at": "2026-01-01", "source_media_image_urls": "https://x/shared | https://x/old_only"},
        {"tweet_url": "new", "created_at": "2026-02-01", "source_media_image_urls": "https://x/shared | https://x/done"},
    ]
    posts = posts_needing_classification(rows, index)
    assert [(row["tweet_url"], urls) for row, urls in posts] == [("new", ["https://x/shared"]), ("old", ["https://x/old_only"])]


def test_update_classifications_stops_after_consecutive_failures(monkeypatch):
    names = [f"img{number}" for number in range(6)]
    index = make_index(**{name: ok(None) for name in names})
    rows = [
        {"tweet_url": name, "created_at": f"2026-01-0{9 - number}", "source_media_image_urls": f"https://x/{name}"}
        for number, name in enumerate(names)
    ]
    calls = []

    def fake_classify(row, urls, *args):
        calls.append(row["tweet_url"])
        if len(calls) == 1:
            return {urls[0]: True}
        raise RuntimeError("Azure OpenAI API error 429")

    monkeypatch.setattr(update_flyer_index, "classify_post", fake_classify)
    stats = update_classifications(rows, index, limit=10, api_key="k", api_version="v", model="m")
    assert calls == ["img0", "img1", "img2", "img3"]
    assert stats["classified_posts"] == 1 and stats["failed_posts"] == 3
    assert index["images"]["https://x/img0"]["is_flyer"] is True
    assert index["images"]["https://x/img4"]["is_flyer"] is None
