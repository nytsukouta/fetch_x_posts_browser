import csv

import pytest

from post_new_events_to_x import (
    append_post_log,
    build_post_log_row,
    build_post_text,
    build_schedule_batch_url,
    build_summary_post_text,
    count_tweet_length,
    has_posted_on_jst_date,
    post_candidates,
)
from datetime import date


SITE_URL = "https://example.github.io/repo/"


def _row(**overrides):
    base = {
        "event_id": "event-彼方の空から",
        "event_name": "彼方の空から",
    }
    base.update(overrides)
    return base


def test_post_text_wraps_event_name_with_brackets_and_blank_lines():
    text = build_post_text(_row(), hashtag="石川演劇", header_label="新しい公演が追加されましたジョキャ！", site_url=SITE_URL)
    assert "『彼方の空から』" in text
    assert "新しい公演が追加されましたジョキャ！\n\n『彼方の空から』" in text
    assert "『彼方の空から』\n\n詳しくはこちら↓\n" in text
    assert text.rstrip().endswith("#石川演劇")


def test_post_text_within_max_length():
    text = build_post_text(_row(), hashtag="石川演劇", header_label="新しい公演が追加されましたジョキャ！", site_url=SITE_URL)
    assert count_tweet_length(text) <= 280


def test_post_text_truncates_long_event_name():
    long_name = "あ" * 400
    text = build_post_text(_row(event_name=long_name), hashtag="石川演劇", header_label="新しい公演が追加されましたジョキャ！", site_url=SITE_URL)
    assert count_tweet_length(text) <= 280
    assert "『" in text and "』" in text


def test_post_text_without_event_name():
    text = build_post_text(_row(event_name=""), hashtag="石川演劇", header_label="新しい公演が追加されましたジョキャ！", site_url=SITE_URL)
    # 公演名がない時は『』を出さない
    assert "『』" not in text
    assert "詳しくはこちら↓" in text


def test_post_text_without_hashtag_omits_hashtag_section():
    text = build_post_text(_row(), hashtag="", header_label="新しい公演が追加されましたジョキャ！", site_url=SITE_URL)

    assert "#" not in text


def test_post_text_uses_default_header_when_header_is_empty():
    text = build_post_text(_row(), hashtag="", header_label="", site_url=SITE_URL)

    assert text.startswith("北陸＋αの演劇スケジュールに新しい公演が追加されましたジョキャ！\n\n")


def test_summary_post_text_lists_multiple_events_and_uses_one_batch_url():
    rows = [
        _row(event_id="event-a", event_name="公演A"),
        _row(event_id="event-b", event_name="公演B"),
    ]

    text = build_summary_post_text(rows, hashtag="石川演劇", header_label="新着", site_url=SITE_URL)

    assert "今回追加された公演（2件）" in text
    assert "・公演A" in text
    assert "・公演B" in text
    assert "events=event-a&events=event-b" in text
    assert count_tweet_length(text) <= 280


def test_summary_post_text_falls_back_to_count_when_names_do_not_fit():
    rows = [_row(event_id=f"event-{index}", event_name="あ" * 300) for index in range(10)]

    text = build_summary_post_text(rows, hashtag="石川演劇", header_label="新着", site_url=SITE_URL)

    assert "今回追加された公演（10件）" in text
    assert "・" not in text
    assert count_tweet_length(text) <= 280


def test_post_candidates_posts_one_summary_and_logs_every_event(tmp_path, monkeypatch):
    rows = [
        _row(event_id="event-a", event_name="公演A"),
        _row(event_id="event-b", event_name="公演B"),
    ]
    posted_texts = []

    def fake_post(text):
        posted_texts.append(text)
        return "tweet-1"

    monkeypatch.setattr("post_new_events_to_x.post_tweet", fake_post)
    log_path = tmp_path / "posted_events.csv"

    posted_count, duplicate_count = post_candidates(rows, "石川演劇", "新着", SITE_URL, log_path)

    assert (posted_count, duplicate_count) == (2, 0)
    assert len(posted_texts) == 1
    assert "・公演A" in posted_texts[0] and "・公演B" in posted_texts[0]
    assert "events=event-a&events=event-b" in posted_texts[0]
    with log_path.open("r", encoding="utf-8-sig", newline="") as handle:
        assert [(row["event_id"], row["posted_tweet_id"]) for row in csv.DictReader(handle)] == [
            ("event-a", "tweet-1"), ("event-b", "tweet-1"),
        ]


def test_post_candidates_logs_nothing_when_summary_post_fails(tmp_path, monkeypatch):
    rows = [_row(event_id="event-a"), _row(event_id="event-b")]

    def fake_post(text):
        raise RuntimeError("403: forbidden")

    monkeypatch.setattr("post_new_events_to_x.post_tweet", fake_post)
    log_path = tmp_path / "posted_events.csv"

    with pytest.raises(RuntimeError, match="403: forbidden"):
        post_candidates(rows, "石川演劇", "新着", SITE_URL, log_path)

    assert not log_path.exists()

def test_schedule_batch_url_replaces_existing_event_filters():
    rows = [_row(event_id="event-a"), _row(event_id="event-b")]

    url = build_schedule_batch_url(f"{SITE_URL}?event=old&events=stale", rows)

    assert url == f"{SITE_URL}?events=event-a&events=event-b"


def test_post_text_skips_outer_brackets_when_name_already_quoted():
    # 既に 『』 を含むタイトルは外側にさらに括弧を付けない (二重括弧回避)
    text = build_post_text(
        _row(event_name="七尾東雲高校演劇科 第17回 定期公演 『ドン・キホーテは故郷に帰り』"),
        hashtag="石川演劇",
        header_label="新しい公演が追加されましたジョキャ！",
        site_url=SITE_URL,
    )
    assert "『七尾東雲高校演劇科" not in text
    assert "ドン・キホーテは故郷に帰り』" in text


def test_post_text_skips_outer_brackets_for_kakkokakko_style():
    text = build_post_text(
        _row(event_name="0ME presents 第二回定期公演 【誰が為に】"),
        hashtag="石川演劇",
        header_label="新しい公演が追加されましたジョキャ！",
        site_url=SITE_URL,
    )
    assert "『0ME" not in text
    assert "【誰が為に】" in text


def test_append_post_log_is_idempotent_and_keeps_utf8_bom(tmp_path):
    path = tmp_path / "posted_events.csv"
    row = _row(
        organization="劇団A",
        venue_name="会場A",
        start_date="2026-08-01",
        end_date="2026-08-01",
    )

    append_post_log(path, [build_post_log_row(row, "tweet-1")])
    append_post_log(path, [build_post_log_row(row, "tweet-2")])

    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["posted_tweet_id"] == "tweet-2"


def test_daily_limit_uses_jst_day_and_ignores_duplicate_only_logs():
    # 2099-12-01 15:30Z は日本時間 12/02 00:30
    rows = [
        {"posted_at": "2099-12-01T15:30:00+00:00", "posted_tweet_id": "1"},
        {"posted_at": "2099-12-03T01:00:00+00:00", "posted_tweet_id": ""},
    ]
    assert has_posted_on_jst_date(rows, date(2099, 12, 2))
    assert not has_posted_on_jst_date(rows, date(2099, 12, 1))
    assert not has_posted_on_jst_date(rows, date(2099, 12, 3))
