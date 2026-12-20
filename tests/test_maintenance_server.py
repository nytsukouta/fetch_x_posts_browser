import csv
import json

import pytest

from maintenance_server import ApiError, MaintenanceService


def _write_csv(path, fieldnames, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def service(tmp_path):
    fields = [
        "event_id", "event_key", "tweet_url", "source_tweet_urls", "event_name",
        "normalized_event_name", "organization", "venue_name", "normalized_venue_name",
        "location", "normalized_location", "start_date", "end_date", "start_time",
        "category", "source_text", "posting_recommendation", "is_event_announcement",
        "has_actionable_schedule_info",
    ]
    row = {field: "" for field in fields}
    row.update(
        {
            "event_id": "event-a",
            "event_name": "抽出名",
            "normalized_event_name": "抽出名",
            "organization": "劇団A",
            "venue_name": "会場A",
            "normalized_venue_name": "会場A",
            "start_date": "2026-08-01",
            "end_date": "2026-08-01",
            "category": "公演",
            "source_text": "劇団A 演劇公演 8月1日",
            "posting_recommendation": "post",
            "is_event_announcement": "true",
            "has_actionable_schedule_info": "true",
            "tweet_url": "https://x.com/test/status/1",
            "source_tweet_urls": "https://x.com/test/status/1",
        }
    )
    _write_csv(tmp_path / "data/output/event_cumulative_base.csv", fields, [row])
    _write_csv(tmp_path / "data/output/event_cumulative.csv", fields, [row])
    _write_csv(tmp_path / "data/output/organization_master.csv", ["organization_name_normalized"], [])
    _write_csv(tmp_path / "data/output/venue_master.csv", ["venue_name_normalized"], [])
    overrides = tmp_path / "config/manual_event_overrides.json"
    overrides.parent.mkdir(parents=True)
    overrides.write_text('{"version":1,"overrides":[]}\n', encoding="utf-8")
    return MaintenanceService(tmp_path)


def test_list_save_and_delete_override(service):
    listing = service.events({})
    assert listing["count"] == 1
    revision = listing["revision"]

    saved = service.save_override(
        "event-a",
        {"revision": revision, "set": {"event_name": "正式名"}, "note": "確認済み"},
    )
    assert saved["event"]["effective"]["event_name"] == "正式名"
    assert saved["event"]["schedule"] is None

    new_revision = saved["event"]["revision"]
    deleted = service.delete_override("event-a", {"revision": new_revision})
    assert deleted["event"]["effective"]["event_name"] == "抽出名"


def test_stale_revision_is_rejected(service):
    with pytest.raises(ApiError) as exc_info:
        service.save_override("event-a", {"revision": "stale", "set": {"event_name": "x"}})
    assert exc_info.value.status == 409


def test_unregistered_manual_organization_is_reported(service):
    revision = service.events({})["revision"]

    saved = service.save_override(
        "event-a",
        {"revision": revision, "set": {"organization": "未登録の主催団体"}},
    )

    assert saved["event"]["organization_master"] is None
    assert saved["event"]["schedule"] is None
    assert service.status()["counts"]["organization_unregistered"] == 1
    issue = service.status()["correction_issues"][0]
    assert issue["type"] == "organization_unregistered"
    assert issue["event_id"] == "event-a"
    assert "未登録の主催団体" in issue["message"]


def test_orphan_override_is_explained_and_can_be_removed(service):
    overrides = service.overrides_json
    overrides.write_text(
        json.dumps(
            {
                "version": 1,
                "overrides": [
                    {
                        "target_event_id": "event-old",
                        "target_source_tweet_urls": ["https://x.com/test/status/old"],
                        "set": {"event_name": "古い公演"},
                        "note": "過去の補正",
                        "updated_at": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    status = service.status()
    issue = status["correction_issues"][0]
    assert issue["type"] == "orphan"
    assert issue["title"] == "古い公演"
    assert issue["source_tweet_urls"] == ["https://x.com/test/status/old"]

    result = service.delete_override(
        "event-old",
        {"revision": status["revision"]},
    )

    assert result["event"] is None
    assert service.status()["counts"]["orphan"] == 0


def test_review_candidates_are_listed_and_counted(service):
    revision = service.events({})["revision"]

    saved = service.save_override(
        "event-a",
        {"revision": revision, "set": {"posting_recommendation": "review"}},
    )

    assert saved["event"]["publication_status"] == "review"
    assert service.events({"publication": ["review"]})["count"] == 1
    assert service.status()["counts"]["review"] == 1
    assert saved["event"]["schedule"] is None


def test_unknown_event_is_404(service):
    with pytest.raises(ApiError) as exc_info:
        service.event("event-missing")
    assert exc_info.value.status == 404


def test_venue_options_are_exposed_and_venue_link_can_be_saved(service):
    _write_csv(
        service.venue_master,
        ["venue_id", "venue_name", "location"],
        [{"venue_id": "venue-a", "venue_name": "会場A", "location": "石川県金沢市"}],
    )
    revision = service.events({})["revision"]
    status = service.status()

    assert status["venue_options"] == [
        {"venue_id": "venue-a", "venue_name": "会場A", "location": "石川県金沢市"}
    ]

    saved = service.save_override(
        "event-a",
        {"revision": revision, "set": {"venue_id": "venue-a"}},
    )

    assert saved["event"]["effective"]["venue_id"] == "venue-a"
