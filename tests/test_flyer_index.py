from __future__ import annotations

import io
import csv
import json
import sys

from PIL import Image
import pytest

import build_schedule_list
import github_models_client
import post_new_events_to_x
from build_event_cumulative import build_verified_flyer_records, write_csv
from event_cumulative_core import merge_records_by_flyer
from flyer_index import (
    ROW_FLYER,
    ROW_NONE,
    ROW_PENDING,
    compute_dhash,
    hash_distance,
    independently_verified_events,
    load_flyer_approvals,
    row_flyer_status,
    select_flyer_rows,
)
from update_flyer_index import classify_post, parse_classification, posts_needing_classification, update_classifications
import update_flyer_index

HASH_A = "0" * 64
HASH_A_NEAR = "1" + "0" * 63
HASH_B = "f" * 64


def make_index(**entries):
    return {"version": 1, "images": {f"https://x/{name}": entry for name, entry in entries.items()}}


def ok(is_flyer, dhash=HASH_A):
    entry = {"status": "ok", "is_flyer": is_flyer, "dhash": dhash}
    if is_flyer:
        entry["events"] = []
    return entry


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
    event = {"event_name": "A", "start_date": "2026-07-01", "venue_name": "Hall"}
    payload = {
        "choices": [
            {
                "message": {
                    "content": json.dumps({"images": [
                        {"index": 1, "is_flyer": True, "events": [
                            event | {"venue_name": ""},
                            event | {"start_date": "2026-02-31"},
                            event | {"start_date": "7/1"},
                            event | {"start_time": "25:00"},
                        ]},
                        {"index": 3, "is_flyer": False, "events": [event]},
                        {"index": 2, "is_flyer": True},
                    ]})
                }
            }
        ]
    }
    decisions = parse_classification(payload, 2)
    assert set(decisions) == {1}
    assert len(decisions[1]["events"]) == 1
    assert decisions[1]["events"][0]["venue_name"] == "Hall"
    assert decisions[1]["events"][0]["start_time"] == ""


def test_classification_requests_use_only_one_image_at_a_time(monkeypatch):
    seen = []

    def fake_completion(**kwargs):
        items = kwargs["messages"][1]["content"]
        assert len(items) == 1 and items[0]["type"] == "image_url"
        seen.append(items[0]["image_url"]["url"])
        return {"choices": [{"message": {"content": '{"images":[{"index":1,"is_flyer":true,"events":[]}]}'}}]}

    monkeypatch.setattr(update_flyer_index, "call_chat_completion", fake_completion)
    urls = ["https://example.test/a", "https://example.test/b"]
    assert set(classify_post(urls, "token", "version", "model")) == set(urls)
    assert seen == urls


def test_sol_request_uses_completion_limit_without_temperature_or_retries(monkeypatch):
    requests = []

    def fake_open(req, *, timeout):
        requests.append(json.loads(req.data))
        return io.BytesIO(json.dumps({"choices": [{"message": {
            "content": '{"images":[{"index":1,"is_flyer":true,"events":[]}]}'
        }}]}).encode())

    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.test")
    monkeypatch.setattr(github_models_client.request, "urlopen", fake_open)
    classify_post(["https://pbs.twimg.com/media/a.jpg"], "token", "version", "gpt-6-2-sol-pilot")
    assert len(requests) == 1
    assert requests[0]["max_completion_tokens"] == 2048
    assert "temperature" not in requests[0] and "max_tokens" not in requests[0]

    attempts = []

    def rate_limited(req, *, timeout):
        attempts.append(req)
        raise github_models_client.error.HTTPError(req.full_url, 429, "limited", {}, io.BytesIO(b""))

    monkeypatch.setattr(github_models_client.request, "urlopen", rate_limited)
    assert list(classify_post(["https://pbs.twimg.com/media/a.jpg"], "token", "version", "gpt-6-2-sol-pilot").values()) == [None]
    assert len(attempts) == 1


def test_image_budget_caps_calls_across_multiple_posts(monkeypatch):
    names = [str(number) for number in range(12)]
    index = make_index(**{name: ok(None) for name in names})
    rows = [{"tweet_url": group[0], "source_media_image_urls": "|".join(f"https://x/{name}" for name in group)}
            for group in (names[:6], names[6:])]
    calls = []

    def classify(urls, *_):
        calls.extend(urls)
        return {url: {"is_flyer": True, "events": []} for url in urls}

    monkeypatch.setattr(update_flyer_index, "classify_post", classify)
    update_classifications(rows, index, limit=150, image_limit=10, api_key="k", api_version="v", model="m")
    assert calls == [f"https://x/{name}" for name in names[:10]]
    assert index["images"]["https://x/10"]["is_flyer"] is None


def test_posts_needing_classification_newest_first_without_duplicate_images():
    legacy = ok(True)
    del legacy["events"]
    index = make_index(shared=ok(None), old_only=legacy, done=ok(True))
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

    def fake_classify(urls, *args):
        calls.append(urls[0].rsplit("/", 1)[-1])
        if len(calls) == 1:
            return {urls[0]: {"is_flyer": True, "events": []}}
        return {urls[0]: None}

    monkeypatch.setattr(update_flyer_index, "classify_post", fake_classify)
    stats = update_classifications(rows, index, limit=10, api_key="k", api_version="v", model="m")
    assert calls == ["img0", "img1", "img2", "img3"]
    assert stats["classified_posts"] == 1 and stats["failed_posts"] == 3
    assert index["images"]["https://x/img0"]["is_flyer"] is True
    assert index["images"]["https://x/img4"]["is_flyer"] is None


def test_verified_records_use_only_flyer_details_and_keep_tour_venues_separate():
    event = {"event_name": "Tour", "start_date": "2026-09-11", "venue_name": "Gifu", "start_time": "19:00"}
    legacy = ok(True)
    del legacy["events"]
    index = make_index(
        legacy=legacy,
        tour=ok(True) | {"events": [
            event,
            event | {"start_date": "2020-11-06", "venue_name": "Tokyo"},
            event | {"event_name": "Uncertain", "venue_name": ""},
        ]},
        extra=ok(True) | {"events": [event | {"start_time": "17:00"}]},
        candidate=ok(True) | {"events": [event | {"event_name": "Not approved"}]},
    )
    rows = [
        {
            "tweet_url": "old",
            "source_media_image_urls": "https://x/legacy",
            "event_name": "Unverified",
            "venue_name": "Guessed venue",
            "start_date": "2026-09-01",
        },
        {
            "tweet_url": "flyer",
            "source_quoted_media_image_urls": "https://x/tour",
            "organization": "Guessed organizer",
            "end_date": "2026-11-08",
            "source_text": "Guessed details",
        },
        {"tweet_url": "second", "source_media_image_urls": "https://x/extra"},
        {"tweet_url": "candidate", "source_media_image_urls": "https://x/candidate"},
    ]
    assert build_verified_flyer_records(rows, index, {}, approvals={})[0] == []
    approvals = {
        "https://x/tour": [event, event | {"start_date": "2026-11-06", "venue_name": "Tokyo"}],
        "https://x/extra": [event | {"start_time": "17:00"}],
    }
    records, stats = build_verified_flyer_records(rows, index, {}, approvals=approvals)
    assert stats["pending_images"] == 1
    assert stats["unreviewed_images"] == 1
    assert len({record["event_id"] for record in records}) == 2
    facts = {record["venue_name"]: record for record in records}
    assert set(facts) == {"Gifu", "Tokyo"}
    assert facts["Gifu"]["start_date"] == "2026-09-11"
    assert facts["Gifu"]["start_time"] == ""
    assert facts["Gifu"]["source_tweet_count"] == 2
    assert facts["Tokyo"]["start_date"] == "2026-11-06"
    assert facts["Tokyo"]["start_time"] == "19:00"
    assert all(not record["organization"] and not record["end_date"] for record in records)


def test_approval_file_validates_transcribed_values(tmp_path):
    path = tmp_path / "approvals.json"
    url = "https://pbs.twimg.com/media/a.jpg"
    event = {"event_name": "Verified", "start_date": "2026-07-01", "venue_name": "Hall"}
    path.write_text(json.dumps({"images": {url: [event]}}), encoding="utf-8")
    assert load_flyer_approvals(path)[url][0]["venue_name"] == "Hall"
    path.write_text(json.dumps({"images": {url: [event | {"start_time": "25:00"}]}}), encoding="utf-8")
    with pytest.raises(ValueError, match="#1"):
        load_flyer_approvals(path)


def test_independent_reviews_limit_calls_and_leave_failed_images_pending(monkeypatch):
    urls = [f"https://pbs.twimg.com/media/{n}.jpg" for n in range(5)]
    event = {"event_name": "Play", "start_date": "2099-12-01", "venue_name": "Hall"}
    index = {"images": {
        url: ok(True) | {"events": [event], "classification_model": "sol"} for url in urls
    }}
    index["images"][urls[1]]["independent_review"] = {"model": "luna", "events": []}
    rows = [{"source_media_image_urls": "|".join(urls)}]
    calls = []

    def classify(images, key, version, model, *, verification):
        assert model == "luna" and verification
        url, = images
        calls.append(url)
        return {url: None if url == urls[2] else {"is_flyer": True, "events": [event]}}

    monkeypatch.setattr(update_flyer_index, "classify_post", classify)
    stats = update_flyer_index.update_independent_reviews(
        rows, index, image_limit=2, api_key="key", api_version="v", model="sol", verifier="luna",
        approvals={urls[0]: []},
    )
    assert calls == urls[2:4]
    assert stats == {"reviewed": 1, "failed": 1}
    assert "independent_review" not in index["images"][urls[2]]
    assert index["images"][urls[3]]["independent_review"] == {"model": "luna", "events": [event]}


def test_automatic_records_require_agreement_and_manual_review_takes_priority():
    event = {"event_name": "Play", "start_date": "2099-12-01", "venue_name": "Hall", "organization": "A"}
    index = make_index(play=ok(True) | {
        "classification_model": "sol", "events": [event, event | {"start_date": "2099-12-02"}],
        "independent_review": {"model": "luna", "events": [event | {"organization": "B"}]},
    })
    rows = [{"tweet_url": "tweet", "source_media_image_urls": "https://x/play"}]
    records, _ = build_verified_flyer_records(rows, index, {}, approvals={})
    assert [(r["start_date"], r["organization"], r["flyer_verified"]) for r in records] == [
        ("2099-12-01", "", "auto"),
    ]
    assert build_verified_flyer_records(rows, index, {}, approvals={"https://x/play": []})[0] == []
    records, _ = build_verified_flyer_records(rows, index, {}, approvals={"https://x/play": [event]})
    assert [(r["organization"], r["flyer_verified"]) for r in records] == [("A", "true")]
    manual = {"https://x/later": [event | {"start_date": "2099-12-03"}]}
    later = {"tweet_url": "later", "source_media_image_urls": "https://x/later", "created_at": "2099-12-02"}
    before, _ = build_verified_flyer_records([later], index, {}, approvals=manual)
    after, _ = build_verified_flyer_records([*rows, later], index, {}, approvals=manual)
    assert next(r["event_id"] for r in after if r["flyer_verified"] == "true") == before[0]["event_id"]


def test_automatic_verification_accepts_title_prefix_only_with_same_date_and_venue():
    sol = {"event_name": "「イル・トロヴァトーレ」", "start_date": "2099-10-18", "venue_name": "Hall"}
    entry = ok(True) | {
        "classification_model": "sol",
        "events": [sol, sol | {"event_name": "Op"}, sol | {"start_date": "2099-10-19"}],
        "independent_review": {"model": "terra", "events": [sol | {"event_name": "ヴェルディ／歌劇「イル・トロヴァトーレ」"}]},
    }
    assert [e["event_name"] for e in independently_verified_events(entry)] == ["「イル・トロヴァトーレ」"]
    entry["independent_review"]["events"] = [sol | {"event_name": "Op Gala"}]
    entry["events"] = [sol | {"event_name": "Op"}]
    assert independently_verified_events(entry) == []


def test_independent_verification_keeps_equivalent_location_formatting_only():
    event = {
        "event_name": "Play",
        "start_date": "2099-12-01",
        "venue_name": "Hall",
        "location": "〒730-0812　広島県広島市中区加古町4-17",
    }
    entry = ok(True) | {
        "classification_model": "sol",
        "events": [event],
        "independent_review": {
            "model": "terra",
            "events": [event | {"location": "〒730-0812 広島県広島市中区加古町4-17"}],
        },
    }

    verified = independently_verified_events(entry)
    assert len(verified) == 1
    assert verified[0]["location"] == event["location"]

    entry["independent_review"]["events"] = [event | {"location": "石川県金沢市"}]
    verified = independently_verified_events(entry)
    assert len(verified) == 1
    assert verified[0]["location"] == ""


def test_public_schedule_and_x_dry_run_exclude_legacy_and_invalid_records(tmp_path, monkeypatch):
    events_csv = tmp_path / "events.csv"
    public_json = tmp_path / "schedule.json"
    posted_csv = tmp_path / "posted.csv"
    future = {
        "event_name": "Verified", "venue_name": "Hall",
        "start_date": "2099-12-01", "flyer_verified": "true", "event_id": "verified",
        "flyer_image_urls": "https://x/image",
    }
    write_csv([
        future,
        future | {"event_id": "auto", "event_name": "Auto", "flyer_verified": "auto"},
        future | {"event_id": "legacy", "flyer_verified": "", "manual_publish_status": "published"},
        future | {"event_id": "invalid", "venue_name": "", "manual_publish_status": "published"},
        future | {"event_id": "renamed", "source_tweet_urls": "https://x.com/a/status/1 | https://x.com/a/status/2"},
    ], events_csv)
    with posted_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        csv.DictWriter(handle, fieldnames=["event_id", "source_tweet_url"]).writeheader()
        csv.DictWriter(handle, fieldnames=["event_id", "source_tweet_url"]).writerow({
            "event_id": "old-id", "source_tweet_url": "https://x.com/a/status/2",
        })
    monkeypatch.setattr(sys, "argv", [
        "build_schedule_list", "--events-csv", str(events_csv), "--output-json", str(public_json),
        "--pages-json", str(public_json), "--output-csv", str(tmp_path / "schedule.csv"),
    ])
    assert build_schedule_list.main() == 0
    assert {item["event_id"] for item in json.loads(public_json.read_text(encoding="utf-8"))["items"]} == {
        "verified", "renamed", "auto",
    }
    ids = []
    monkeypatch.setattr(post_new_events_to_x, "load_dotenv", lambda _: None)
    monkeypatch.setattr(post_new_events_to_x, "run_dry", lambda rows, *_: ids.extend(row["event_id"] for row in rows) or 0)
    monkeypatch.setattr(sys, "argv", [
        "post_new_events_to_x", "--events-csv", str(events_csv), "--posted-log-csv", str(posted_csv), "--dry-run",
    ])
    assert post_new_events_to_x.main() == 0
    assert ids == ["auto", "verified"]
