import csv

import pytest

from event_candidate_rules import is_site_update_notification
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


def test_weighted_length_at_standard_post_limit():
    text = "あ" * 128 + "\n" + SITE_URL

    assert count_tweet_length(text) == 280
    assert count_tweet_length("あ" + text) == 282


@pytest.mark.parametrize(
    ("organization", "organizer_line"), [("劇団A", "主催：劇団A"), (" ", ""), ("劇団" * 80, "")],
    ids=["known", "blank", "too-long"],
)
def test_single_post_adds_organizer_only_if_it_fits(organization, organizer_line):
    row = _row(organization=organization, start_date="2027-02-06", start_time="15:00")

    text = build_post_text(row, hashtag="", header_label="", site_url=SITE_URL)

    assert "『彼方の空から』\n2027-02-06 15:00" in text
    assert [line for line in text.splitlines() if line.startswith("主催：")] == (
        [organizer_line] if organizer_line else []
    )
    assert f"{SITE_URL}?event=" in text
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

    assert text.startswith("公演情報を追加しましたジョキャ！\n\n")
    assert is_site_update_notification({"author_username": "jokya_official", "text": text})


def test_summary_post_text_lists_multiple_events_and_uses_one_batch_url():
    rows = [
        _row(event_id="event-a", event_name="公演A"),
        _row(event_id="event-b", event_name="公演B"),
    ]

    text = build_summary_post_text(rows, hashtag="石川演劇", header_label="新着", site_url=SITE_URL)

    assert text.startswith("新着（2件）\n\n")
    assert "・公演A" in text
    assert "・公演B" in text
    assert "events=event-a&events=event-b" in text
    assert count_tweet_length(text) <= 280


def test_summary_post_prioritizes_other_titles_over_organizers():
    rows = [
        _row(event_id="event-a", event_name="公演A", organization="団" * 100),
        _row(event_id="event-b", event_name="舞" * 20, organization="劇団B"),
    ]

    text = build_summary_post_text(rows, hashtag="", header_label="新着", site_url=SITE_URL)

    assert "・公演A" in text
    assert f"・{'舞' * 20}\n　主催：劇団B" in text
    assert "主催：団団" not in text
    assert "events=event-a&events=event-b" in text
    assert count_tweet_length(text) <= 280


@pytest.mark.parametrize(
    ("venue", "flyer"), [("会場B", "https://example.com/a.jpg"), ("会場A", "https://example.com/b.jpg")]
)
def test_summary_post_text_keeps_same_title_separate_without_matching_venue_and_flyer(venue, flyer):
    rows = [
        _row(event_id="event-a", start_date="2027-02-06", venue_name="会場A", flyer_image_urls="https://example.com/a.jpg"),
        _row(event_id="event-b", start_date="2027-02-07", venue_name=venue, flyer_image_urls=flyer),
    ]

    text = build_summary_post_text(rows, hashtag="", header_label="新着", site_url=SITE_URL)

    assert text.startswith("新着（2件）\n\n")
    assert text.splitlines().count("・彼方の空から") == 2


def test_summary_post_text_falls_back_to_count_when_names_do_not_fit():
    rows = [_row(event_id=f"event-{index}", event_name="あ" * 300) for index in range(10)]

    text = build_summary_post_text(rows, hashtag="石川演劇", header_label="新着", site_url=SITE_URL)

    assert text.startswith("新着（10件）\n\n")
    assert "・ほか" in text
    assert count_tweet_length(text) <= 280


def test_summary_post_text_marks_unlisted_events_as_etc():
    rows = [
        _row(event_id=f"event-{index}", event_name=f"公演{index}・" + "あ" * 45)
        for index in range(4)
    ]

    text = build_summary_post_text(rows, hashtag="", header_label="新着", site_url=SITE_URL)

    assert text.startswith("新着（4件）\n\n")
    assert "・公演0・" in text
    assert "・公演3・" not in text
    assert "・ほか\n\n詳しくはこちら↓" in text
    assert count_tweet_length(text) <= 280


def test_post_candidates_lists_shared_flyer_dates_once_and_logs_both_events(tmp_path, monkeypatch):
    flyer = "https://example.com/a.jpg"
    rows = [
        _row(event_id="event-a", event_name="ラストダンス", venue_name="会場A",
             organization="石川近代文学館", start_date="2027-02-06", start_time="15:00", flyer_image_urls=flyer),
        _row(event_id="event-b", event_name="ラストダンス", venue_name="会場A",
             organization="石川近代文学館", start_date="2027-02-07", flyer_image_urls=f"{flyer} | https://example.com/b.jpg"),
    ]
    posted_texts = []

    def fake_post(text):
        posted_texts.append(text)
        return "tweet-1"

    monkeypatch.setattr("post_new_events_to_x.post_tweet", fake_post)
    log_path = tmp_path / "posted_events.csv"

    assert post_candidates(rows, "", "新着", SITE_URL, log_path) == (2, 0)
    text, = posted_texts
    assert text.startswith("新着（2日程）\n\n")
    assert "・ラストダンス（2027-02-06 15:00／2027-02-07）" in text
    assert text.count("ラストダンス") == 1
    assert text.count("主催：石川近代文学館") == 1
    assert "events=event-a&events=event-b" in text
    assert count_tweet_length(text) <= 280
    with log_path.open("r", encoding="utf-8-sig", newline="") as handle:
        assert [(row["event_id"], row["posted_tweet_id"]) for row in csv.DictReader(handle)] == [
            ("event-a", "tweet-1"), ("event-b", "tweet-1"),
        ]


def test_summary_post_omits_conflicting_organizers_for_shared_flyer():
    common = {"venue_name": "会場A", "flyer_image_urls": "https://example.com/a.jpg"}
    rows = [
        _row(event_id="event-a", organization="劇団A", start_date="2027-02-06", **common),
        _row(event_id="event-b", organization="劇団B", start_date="2027-02-07", **common),
    ]

    text = build_summary_post_text(rows, hashtag="", header_label="", site_url=SITE_URL)

    assert "・彼方の空から（2027-02-06／2027-02-07）" in text
    assert "主催：" not in text


def test_post_candidates_does_not_send_when_fixed_text_exceeds_limit(tmp_path, monkeypatch):
    def fake_post(text):
        pytest.fail("over-limit text was sent")

    monkeypatch.setattr("post_new_events_to_x.post_tweet", fake_post)
    log_path = tmp_path / "posted_events.csv"

    with pytest.raises(RuntimeError, match="280"):
        post_candidates([_row()], "", "あ" * 140, SITE_URL, log_path)

    assert not log_path.exists()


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
