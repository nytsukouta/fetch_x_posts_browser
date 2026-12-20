import csv

import pytest

from build_event_cumulative import OUTPUT_FIELDS
from venue_resolution import VenueResolutionError, VenueResolver, load_venue_aliases


def _resolver(rows=None, aliases=()):
    return VenueResolver(
        rows
        or [
            {"venue_id": "venue-main", "venue_name": "小松市團十郎芸術劇場うらら"},
            {"venue_id": "venue-hall", "venue_name": "小松市團十郎芸術劇場うらら 大ホール"},
        ],
        aliases,
    )


def test_resolves_exact_normalized_canonical_name():
    resolver = _resolver()

    assert resolver.resolve_id(venue_name="小松市團十郎芸術劇場うらら") == "venue-main"
    assert resolver.resolve_id(venue_name="小松市團十郎芸術劇場うらら　大ホール") == "venue-hall"


def test_resolves_only_explicit_alias():
    resolver = _resolver(aliases=[("venue-main", "團十郎芸術劇場うらら")])

    assert resolver.resolve_id(venue_name="團十郎芸術劇場うらら") == "venue-main"
    assert resolver.resolve_id(venue_name="十郎芸術劇場うらら") == ""


def test_unknown_and_ambiguous_names_remain_unlinked():
    resolver = _resolver(
        rows=[
            {"venue_id": "venue-a", "venue_name": "同名ホール"},
            {"venue_id": "venue-b", "venue_name": "同名ホール"},
        ]
    )

    assert resolver.resolve(venue_name="未登録ホール") is None
    assert resolver.resolve_id(venue_name="同名ホール") == ""


def test_duplicate_venue_ids_are_rejected():
    with pytest.raises(VenueResolutionError, match="venue_id が重複"):
        VenueResolver(
            [
                {"venue_id": "venue-a", "venue_name": "会場A"},
                {"venue_id": "venue-a", "venue_name": "会場B"},
            ]
        )


def test_event_rows_get_internal_id_only_when_strictly_resolved():
    resolver = _resolver(aliases=[("venue-main", "旧表記")])
    from venue_resolution import resolve_event_venue_ids

    rows = resolve_event_venue_ids(
        [
            {"venue_name": "旧表記", "normalized_venue_name": "旧表記"},
            {"venue_name": "似た会場名", "normalized_venue_name": "似た会場名"},
        ],
        resolver,
    )

    assert rows[0]["venue_id"] == "venue-main"
    assert rows[1]["venue_id"] == ""
    assert "venue_id" in OUTPUT_FIELDS


def test_alias_csv_rejects_unknown_venue_id(tmp_path):
    path = tmp_path / "venue_aliases.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["venue_id", "alias"])
        writer.writeheader()
        writer.writerow({"venue_id": "venue-missing", "alias": "不明会場"})

    assert load_venue_aliases(path) == [("venue-missing", "不明会場")]
    with pytest.raises(VenueResolutionError):
        VenueResolver([{"venue_id": "venue-a", "venue_name": "会場A"}], load_venue_aliases(path))
