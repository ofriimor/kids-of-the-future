"""VOD / VOD Young: the classification rules and the libraries built from them."""

import json

from app.vod.classification import Classification, Classifier, add_new_series, normalize_title
from app.config import PROJECT_ROOT


def test_titles_compare_without_spelling_noise():
    assert normalize_title('פלמ"ח') == normalize_title("פלמ״ח") == normalize_title(" פלמח ")
    assert normalize_title("החולמים (סידרת המשך גאליס)") == "החולמים"
    assert normalize_title("שָׁלוֹם") == "שלום"


def test_only_confident_reviewed_series_reach_vod_young():
    sure = Classification(section="vod_young", confidence=0.9, needs_review=False)
    unsure = Classification(section="vod_young", confidence=0.7, needs_review=False)
    flagged = Classification(section="vod_young", confidence=0.95, needs_review=True)
    assert sure.effective_section == "vod_young"
    assert unsure.effective_section == "vod" and flagged.effective_section == "vod"
    assert Classification().effective_section == "vod"  # never classified: general library
    assert Classification(section="vod", override="vod_young").effective_section == "vod_young"  # a person decided
    assert sure.model_copy(update={"override": "vod"}).effective_section == "vod"


def test_lookup_by_source_id_then_title():
    c = Classifier({"channel": {"s1": Classification(title='פלמ"ח', alt_titles=["Palmach"], section="vod_young",
                                                      confidence=0.9, needs_review=False)}})
    assert c.lookup("channel", "s1", "whatever").effective_section == "vod_young"
    assert c.lookup("other", "x9", "פלמ״ח").effective_section == "vod_young"  # same series from another source
    assert c.lookup("other", "x9", "palmach").effective_section == "vod_young"
    assert c.lookup("channel", "s2", "סדרה חדשה").effective_section == "vod"


def test_sync_adds_new_series_and_keeps_overrides(tmp_path):
    path = tmp_path / "classification.json"
    path.write_text(json.dumps({"providers": {"channel": {"s1": {"title": "א", "section": "vod", "override": "vod_young",
                                                                   "confidence": 0.5}}}}), encoding="utf-8")
    added = add_new_series(path, "channel", [("s1", "א"), ("s2", "ב"), ("s3", "ב")])
    assert added == ["ב"]  # s1 known; s3 is the same title as s2
    data = json.loads(path.read_text(encoding="utf-8"))["providers"]["channel"]
    assert data["s1"]["override"] == "vod_young"  # untouched
    assert data["s2"]["needs_review"] is True and data["s2"]["section"] == "vod"


def test_shipped_classification_is_consistent():
    """Every series in the catalog has an entry, and nothing uncertain is in VOD Young."""
    from app.catalog import load_catalog_file

    cls = Classifier.load(PROJECT_ROOT / "config" / "classification.json")
    cat = load_catalog_file(PROJECT_ROOT / "config" / "catalog.json")
    have = {e.show_id for e in cat.episodes}
    for show in cat.shows:
        if show.id in have:
            assert show.id in cls.providers["channel"], show.title
    for c in cls.providers["channel"].values():
        if c.effective_section == "vod_young" and c.override != "vod_young":  # an override is the owner's decision
            assert c.confidence >= 0.8 and not c.needs_review and c.reasoning and c.sources
    sections = {c.effective_section for c in cls.providers["channel"].values()}
    assert sections == {"vod", "vod_young"}
