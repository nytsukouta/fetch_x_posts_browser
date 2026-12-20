from build_schedule_list import (
    build_json_payload,
    build_schedule_rows,
    choose_reference_url,
    index_master,
    serialize_json_payload,
)
from venue_resolution import VenueResolver


def _event(**overrides):
    row = {
        "event_id": "event-a",
        "event_name": "公演A",
        "organization": "劇団A",
        "venue_name": "会場A",
        "normalized_venue_name": "会場A",
        "normalized_location": "石川県金沢市 / 石川県",
        "start_date": "2026-08-01",
        "end_date": "2026-08-01",
        "start_time": "19:00",
        "category": "公演",
        "source_text": "劇団A 演劇公演 8月1日",
        "posting_recommendation": "post",
        "is_event_announcement": "true",
        "has_actionable_schedule_info": "true",
        "tweet_url": "https://x.com/test/status/1",
    }
    row.update(overrides)
    return row


def test_manual_reference_url_has_highest_priority():
    url, source = choose_reference_url(
        _event(manual_reference_url="https://example.com/event"),
        {"official_website": "https://example.com/org"},
        {"official_website": "https://example.com/venue"},
    )
    assert url == "https://example.com/event"
    assert source == "manual_reference_url"


def test_manual_excluded_is_not_in_schedule():
    rows = build_schedule_rows([_event(manual_publish_status="excluded")], {}, {})
    assert rows == []


def test_review_recommendation_is_held_until_manually_published():
    event = _event(posting_recommendation="review")

    assert build_schedule_rows([event], {}, {}) == []
    rows = build_schedule_rows(
        [{**event, "manual_publish_status": "published"}],
        {},
        {},
    )
    assert len(rows) == 1


def test_manual_published_is_in_schedule_without_auto_signal():
    event = _event(
        event_name="地域イベント",
        organization="主催者",
        category="その他",
        source_text="",
        posting_recommendation="skip",
        manual_publish_status="published",
    )
    rows = build_schedule_rows([event], {}, {})
    assert len(rows) == 1


def test_organization_display_name_resolves_master_id():
    organization_index = index_master(
        [
            {
                "organization_id": "org-a",
                "organization_name": "表示用劇団A",
                "organization_name_normalized": "劇団A",
                "location": "岐阜県岐阜市",
                "official_website": "https://example.com/a",
            }
        ],
        "organization_name_normalized",
    )

    rows = build_schedule_rows([_event(organization="表示用劇団A")], organization_index, {})

    assert rows[0]["organization_id"] == "org-a"
    assert rows[0]["organization_location"] == "岐阜県岐阜市"
    assert rows[0]["normalized_location"] == "石川県金沢市 / 石川県"
    assert rows[0]["official_reference_url"] == "https://example.com/a"


def test_venue_id_is_first_choice_over_legacy_name():
    venue_resolver = VenueResolver(
        [
            {
                "venue_id": "venue-a",
                "venue_name": "会場A",
                "location": "石川県金沢市A",
                "official_website": "https://example.com/a",
            },
            {
                "venue_id": "venue-b",
                "venue_name": "会場B",
                "location": "富山県富山市B",
                "official_website": "https://example.com/b",
            },
        ]
    )

    rows = build_schedule_rows(
        [_event(venue_id="venue-b", venue_name="会場A", normalized_venue_name="会場A")],
        {},
        venue_resolver,
    )

    assert rows[0]["venue_location"] == "富山県富山市B"
    assert rows[0]["official_reference_url"] == "https://example.com/b"
    assert "venue_id" not in rows[0]


def test_organization_location_does_not_fill_missing_event_location():
    organization_index = index_master(
        [
            {
                "organization_id": "org-a",
                "organization_name": "劇団A",
                "organization_name_normalized": "劇団A",
                "location": "岐阜県岐阜市",
            }
        ],
        "organization_name_normalized",
    )

    rows = build_schedule_rows([_event(normalized_location="")], organization_index, {})
    payload = build_json_payload(rows, generated_at="2026-07-17T12:00:00+09:00")

    assert rows[0]["organization_location"] == "岐阜県岐阜市"
    assert rows[0]["normalized_location"] == ""
    assert payload["items"][0]["prefecture"] == ""


def test_venue_master_location_fills_missing_event_prefecture():
    venue_index = index_master(
        [
            {"venue_name": "にぎわいの里ののいち カミーノ", "location": "石川県野々市市本町二丁目1番20号"},
            {"venue_name": "金沢市民芸術村", "location": "石川県金沢市大和町1-1"},
        ],
        "venue_name_normalized",
    )
    events = [
        _event(event_id="partial", event_name="公演P", organization="劇団P", venue_name="ののいちカミーノ", normalized_venue_name="ののいちカミーノ", normalized_location=""),
        _event(event_id="event-first", event_name="公演E", organization="劇団E", venue_name="金沢市民芸術村 PIT2", normalized_venue_name="金沢市民芸術村 PIT2", normalized_location="富山"),
        _event(event_id="unknown", event_name="公演U", organization="劇団U", venue_name="桐の間", normalized_venue_name="桐の間", normalized_location=""),
    ]

    payload = build_json_payload(build_schedule_rows(events, {}, venue_index), generated_at="2026-07-17T12:00:00+09:00")
    items = {item["event_id"]: item for item in payload["items"]}

    assert items["partial"]["venue_location"] == "石川県野々市市本町二丁目1番20号"
    assert items["partial"]["normalized_location"] == ""
    assert items["partial"]["prefecture"] == "石川県"
    assert items["event-first"]["prefecture"] == "富山県"
    assert items["unknown"]["venue_location"] == ""
    assert items["unknown"]["prefecture"] == ""


def test_public_json_keeps_schedule_field_set_without_internal_venue_id():
    rows = build_schedule_rows([_event(venue_id="venue-a")], {}, {})
    payload = build_json_payload(rows, generated_at="2026-07-17T12:00:00+09:00")

    assert set(payload["items"][0]) == {
        "event_id",
        "event_name",
        "organization_id",
        "organization_name",
        "venue_name",
        "performance_schedule",
        "official_reference_url",
        "official_reference_type",
        "normalized_location",
        "organization_location",
        "venue_location",
        "source_tweet_url",
        "flyer_image_url",
        "prefecture",
    }


def test_schedule_json_payload_can_be_serialized_once_for_multiple_outputs():
    rows = build_schedule_rows([_event()], {}, {})
    payload = build_json_payload(rows, generated_at="2026-07-17T12:00:00+09:00")
    first = serialize_json_payload(payload)
    second = serialize_json_payload(payload)

    assert first == second
    assert payload["generated_at"] == "2026-07-17T12:00:00+09:00"
    assert payload["count"] == 1


def test_verified_schedule_row_exposes_x_flyer_image_url():
    flyer_urls = "https://example.com/flyer.jpg | https://pbs.twimg.com/media/FLYER.jpg"
    verified = _event(flyer_verified="true", flyer_image_urls=flyer_urls)
    unverified = _event(event_id="event-b", flyer_image_urls=flyer_urls)

    rows = build_schedule_rows([verified, unverified], {}, {})
    by_id = {row["event_id"]: row for row in rows}

    assert by_id["event-a"]["flyer_image_url"] == "https://pbs.twimg.com/media/FLYER.jpg"
    assert by_id["event-b"]["flyer_image_url"] == ""
