import extract_events_github_models as extractor


def test_system_prompt_excludes_booking_dates_from_event_dates() -> None:
    assert "予約開始日時" in extractor.SYSTEM_PROMPT
    assert "それらしか分からない場合は null" in extractor.SYSTEM_PROMPT
    assert "「ご予約開始」などの表現に付随する日時を公演日時として扱わない" in extractor.SYSTEM_PROMPT


def test_flyer_prompt_transcribes_only_explicit_venue_location() -> None:
    from update_flyer_index import FLYER_SYSTEM_PROMPT

    assert "会場住所・所在地・アクセス欄" in FLYER_SYSTEM_PROMPT
    assert "画像にない都道府県・市区町村・住所" in FLYER_SYSTEM_PROMPT
    assert "会場名、主催者、投稿本文、一般知識から推測" in FLYER_SYSTEM_PROMPT
