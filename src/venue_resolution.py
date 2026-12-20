"""会場マスターへの安全なリンク解決を共有する。

会場名から会場 ID を推測する処理はここだけに置く。名前の部分一致は
会場 ID の解決には使わず、明示的な別名 CSV も完全一致で扱う。
"""
from __future__ import annotations

import csv
import re
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Mapping


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_VENUE_MASTER_CSV = ROOT_DIR / "data" / "output" / "venue_master.csv"
DEFAULT_VENUE_ALIASES_CSV = ROOT_DIR / "config" / "venue_aliases.csv"
NON_ALNUM_RE = re.compile(r"[^0-9a-zA-Z\u3040-\u30ff\u3400-\u9fff]+")


class VenueResolutionError(ValueError):
    """会場マスターまたは会場別名が不正な場合のエラー。"""


def normalize_venue_name(value: Any) -> str:
    """会場名を完全一致用に正規化する。

    文字幅、空白、記号、大文字小文字だけを正規化し、語の包含や
    類似度による推測は行わない。
    """
    text = unicodedata.normalize("NFKC", str(value or "")).strip().casefold()
    return NON_ALNUM_RE.sub("", text)


def load_venue_master_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_venue_aliases(path: Path) -> list[tuple[str, str]]:
    """`venue_id,alias` CSV を読み、(venue_id, alias) の順で返す。"""
    if not path.exists():
        return []
    aliases: list[tuple[str, str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            venue_id = str(row.get("venue_id") or "").strip()
            alias = str(row.get("alias") or "").strip()
            if not venue_id and not alias:
                continue
            if not venue_id or not alias:
                raise VenueResolutionError(f"会場別名の venue_id と alias は必須です: {path}")
            aliases.append((venue_id, alias))
    return aliases


def _venue_id_from_row(row: Mapping[str, Any]) -> str:
    return str(row.get("venue_id") or "").strip()


def _venue_name_from_row(row: Mapping[str, Any]) -> str:
    return str(row.get("venue_name") or "").strip()


def _canonical_name_from_row(row: Mapping[str, Any]) -> str:
    return (
        str(row.get("venue_name_normalized") or "").strip()
        or _venue_name_from_row(row)
    )


def _alias_pair(alias: Any) -> tuple[str, str]:
    if isinstance(alias, Mapping):
        return (
            str(alias.get("venue_id") or "").strip(),
            str(alias.get("alias") or alias.get("venue_alias") or "").strip(),
        )
    try:
        venue_id, name = alias
    except (TypeError, ValueError) as exc:
        raise VenueResolutionError("会場別名は venue_id と alias の組で指定してください") from exc
    return str(venue_id or "").strip(), str(name or "").strip()


class VenueResolver:
    """会場 ID、正式名、明示別名だけで会場マスターを解決する。"""

    def __init__(
        self,
        master_rows: Iterable[Mapping[str, Any]],
        aliases: Iterable[tuple[str, str] | Mapping[str, Any]] = (),
    ):
        self.rows: list[dict[str, str]] = [
            {str(key): str(value or "") for key, value in row.items()}
            for row in master_rows
        ]
        self._by_id: dict[str, dict[str, str]] = {}
        self._canonical_to_ids: dict[str, set[str]] = {}
        self._alias_to_ids: dict[str, set[str]] = {}

        for row in self.rows:
            venue_id = _venue_id_from_row(row)
            canonical_name = _canonical_name_from_row(row)
            if venue_id:
                if venue_id in self._by_id:
                    raise VenueResolutionError(f"会場マスターの venue_id が重複しています: {venue_id}")
                self._by_id[venue_id] = row
            normalized_name = normalize_venue_name(canonical_name)
            if venue_id and normalized_name:
                self._canonical_to_ids.setdefault(normalized_name, set()).add(venue_id)

        for raw_alias in aliases:
            venue_id, alias = _alias_pair(raw_alias)
            if not venue_id and not alias:
                continue
            if not venue_id or not alias:
                raise VenueResolutionError("会場別名の venue_id と alias は必須です")
            if venue_id not in self._by_id:
                raise VenueResolutionError(f"会場別名の venue_id がマスターにありません: {venue_id}")
            normalized_alias = normalize_venue_name(alias)
            if normalized_alias:
                self._alias_to_ids.setdefault(normalized_alias, set()).add(venue_id)

    @property
    def venue_ids(self) -> frozenset[str]:
        return frozenset(self._by_id)

    @property
    def options(self) -> list[dict[str, str]]:
        return [
            {
                "venue_id": venue_id,
                "venue_name": _venue_name_from_row(row),
                "location": str(row.get("location") or "").strip(),
            }
            for venue_id, row in sorted(
                self._by_id.items(),
                key=lambda item: (_venue_name_from_row(item[1]), item[0]),
            )
        ]

    def resolve_id(self, venue_id: Any = "", venue_name: Any = "") -> str:
        """会場 ID を返す。未知・曖昧・空欄は空文字にする。

        明示された既知 ID を最優先し、次に正式名の完全一致、最後に
        `venue_aliases.csv` の完全一致を試す。未知の ID でも、旧行の
        名前が正式名なら名前へ安全にフォールバックする。
        """
        explicit_id = str(venue_id or "").strip()
        if explicit_id in self._by_id:
            return explicit_id

        normalized_name = normalize_venue_name(venue_name)
        if not normalized_name:
            return ""

        canonical_ids = self._canonical_to_ids.get(normalized_name, set())
        if len(canonical_ids) == 1:
            return next(iter(canonical_ids))
        if len(canonical_ids) > 1:
            return ""

        alias_ids = self._alias_to_ids.get(normalized_name, set())
        return next(iter(alias_ids)) if len(alias_ids) == 1 else ""

    def resolve(self, venue_id: Any = "", venue_name: Any = "") -> dict[str, str] | None:
        resolved_id = self.resolve_id(venue_id, venue_name)
        return self._by_id.get(resolved_id)

    def resolve_record(self, record: Mapping[str, Any]) -> dict[str, str] | None:
        return self.resolve(
            record.get("venue_id"),
            record.get("normalized_venue_name") or record.get("venue_name"),
        )


def load_venue_resolver(
    master_path: Path = DEFAULT_VENUE_MASTER_CSV,
    aliases_path: Path = DEFAULT_VENUE_ALIASES_CSV,
) -> VenueResolver:
    return VenueResolver(load_venue_master_rows(master_path), load_venue_aliases(aliases_path))


def resolve_event_venue_ids(
    records: Iterable[Mapping[str, Any]],
    resolver: VenueResolver,
) -> list[dict[str, Any]]:
    """イベント内部行へ、解決できた場合だけ venue_id を付与する。"""
    resolved_records: list[dict[str, Any]] = []
    for record in records:
        updated = dict(record)
        updated["venue_id"] = resolver.resolve_id(
            record.get("venue_id"),
            record.get("normalized_venue_name") or record.get("venue_name"),
        )
        resolved_records.append(updated)
    return resolved_records
