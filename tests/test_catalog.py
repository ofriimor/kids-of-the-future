from app.catalog import CatalogEpisode
def test_sync_reports_changes_and_drops_duplicates():
    from scripts.build_catalog import dedupe, diff

    def ep(n, msg, doc):
        return CatalogEpisode(id=f"s1:d{doc}", show_id="s1", season=1, episode=n, duration_seconds=60,
                              message_id=msg, doc_id=doc, size=10, mime_type="video/mp4")

    fresh, dropped = dedupe([ep(1, 10, 1), ep(1, 11, 1), ep(2, 12, 2), ep(4, 14, 4)])
    assert dropped == 1 and [e.episode for e in fresh] == [1, 2, 4]
    old = [ep(1, 10, 1), ep(2, 9, 2), ep(3, 13, 3)]
    assert diff(old, fresh) == {"added": 1, "removed": 1, "moved": 1, "same": 1}
