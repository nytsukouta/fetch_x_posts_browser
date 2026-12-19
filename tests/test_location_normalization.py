from location_normalization import extract_prefecture


def test_extracts_prefecture_from_normalized_locations():
    assert extract_prefecture("石川県金沢市 / 石川県") == "石川県"
    assert extract_prefecture("石川県七尾市 / 石川県能登地方 / 石川県") == "石川県"


def test_extracts_prefecture_from_full_address_and_other_regions():
    assert extract_prefecture("〒926-0021 石川県七尾市本府中町") == "石川県"
    assert extract_prefecture("富山県富山市") == "富山県"
    assert extract_prefecture("福井県") == "福井県"
    assert extract_prefecture("東京都新宿区") == "東京都"
    assert extract_prefecture("北海道札幌市") == "北海道"
    assert extract_prefecture("京都府京都市") == "京都府"


def test_infers_hokuriku_prefecture_from_unambiguous_city():
    assert extract_prefecture("金沢市") == "石川県"
    assert extract_prefecture("富山市") == "富山県"
    assert extract_prefecture("福井市") == "福井県"


def test_infers_prefecture_from_short_names_and_major_cities():
    assert extract_prefecture("富山") == "富山県"
    assert extract_prefecture("徳島大学常三島キャンパス（徳島市）") == "徳島県"
    assert extract_prefecture("岐阜市六条北2-8-16") == "岐阜県"
    assert extract_prefecture("盛岡") == "岩手県"
    assert extract_prefecture("盛岡、岩手") == "岩手県"
    assert extract_prefecture("札幌") == "北海道"
    assert extract_prefecture("高松市田町7-3") == "香川県"
    assert extract_prefecture("福山市神辺町") == "広島県"
    assert extract_prefecture("東温市見奈良1125") == "愛媛県"
    assert extract_prefecture("京都市") == "京都府"
    assert extract_prefecture("東京") == "東京都"


def test_does_not_guess_ambiguous_or_multiple_regions():
    assert extract_prefecture("北陸地方") == ""
    assert extract_prefecture("石川県 / 富山県") == ""
    assert extract_prefecture("富山 / 金沢") == ""
    assert extract_prefecture("中国ブロック") == ""
    assert extract_prefecture("") == ""
    assert extract_prefecture(None) == ""
