"""Stage 8: persistence - items, revisions, stories, analyses, source state - and point-in-time reads.
SQLite always, PostgreSQL when AFA_TEST_DATABASE_URL is set. SYNTHETIC items unless stated."""

from datetime import timedelta

import pytest

from app.news.analysis import analyze
from app.news.repository import NewsRepository, QueryTooLarge
from app.news.sources import SOURCES
from tests.news_helpers import T0, item

H = timedelta(hours=1)
WINDOW = timedelta(hours=48)


@pytest.fixture
def repo(engine):
    return NewsRepository(engine)


def ingest(repo, source_id, items, at):
    return repo.ingest(SOURCES[source_id], items, seen_at=at, story_window=WINDOW)


def analyse_all(repo, result, at):
    for revision_id, it in result.new_revisions:
        repo.save_analysis(revision_id, analyze(SOURCES[it.source], title=it.title, summary=it.summary,
                                                tags=it.source_tags), at)


def test_insert_unchanged_and_new_revision_keep_history(repo):
    a = item("cftc_press_general", "CFTC Charges Firm", link="https://www.cftc.gov/PressRoom/PressReleases/1")
    first = ingest(repo, "cftc_press_general", [a], T0)
    assert (first.inserted, first.revised, first.unchanged, len(first.new_revisions)) == (1, 0, 0, 1)
    again = ingest(repo, "cftc_press_general", [a], T0 + H)
    assert (again.inserted, again.revised, again.unchanged, again.new_revisions) == (0, 0, 1, [])
    edited = item("cftc_press_general", "CFTC Charges Firm and Two Executives",
                  link="https://www.cftc.gov/PressRoom/PressReleases/1")
    rev = ingest(repo, "cftc_press_general", [edited], T0 + 2 * H)
    assert (rev.revised, len(rev.new_revisions)) == (1, 1)
    [snap] = repo.snapshot(as_of=T0 + 3 * H)
    assert (snap.revision.revision, snap.revision.title, snap.revisions_known) == (2, edited.title, 2)
    assert [r.title for r in repo.revisions_known(snap.item.id, T0 + 3 * H)] == [a.title, edited.title]  # nothing lost
    assert snap.item.first_seen_at == T0 and snap.item.last_seen_at == T0 + 2 * H


def test_duplicates_within_one_response_are_counted_once(repo):
    a = item("cftc_press_general", "CFTC Charges Firm", link="https://www.cftc.gov/x/1")
    res = ingest(repo, "cftc_press_general", [a, a], T0)
    assert (res.inserted, res.duplicates_in_response) == (1, 1)


def test_the_same_release_in_two_feeds_of_one_publisher_is_one_story(repo):
    url = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261124a.htm"
    title = "Minutes of the Board's discount rate meetings"
    ingest(repo, "fed_press_all", [item("fed_press_all", title, link=url, published=T0 - H)], T0)
    ingest(repo, "fed_press_monetary", [item("fed_press_monetary", title, link=url, published=T0 - H)], T0)
    snaps = repo.snapshot(as_of=T0)
    assert len(snaps) == 2 and len({s.item.story_id for s in snaps}) == 1
    assert all(s.story_publishers == {"federal_reserve"} for s in snaps)  # one publisher: no corroboration


def test_stories_never_merge_on_a_title_or_url_alone(repo):
    url = "https://www.cftc.gov/PressRoom/PressReleases/7"
    ingest(repo, "cftc_press_general", [
        item("cftc_press_general", "CFTC Announces Roundtable", link="https://www.cftc.gov/a", published=T0 - H),
        item("cftc_press_general", "CFTC Announces Roundtable", link="https://www.cftc.gov/b", published=T0 - H),
        item("cftc_press_general", "A Different Title", link=url, published=T0 - H, guid="g1")], T0)
    ingest(repo, "cftc_press_enforcement",
           [item("cftc_press_enforcement", "Yet Another Title", link=url, published=T0 - H, guid="g2")], T0)
    assert len({s.item.story_id for s in repo.snapshot(as_of=T0)}) == 4  # same publisher, different URLs / titles


def test_other_publishers_with_the_same_title_corroborate_within_the_window_only(repo):
    title = "OKX to list ABC/USDT for spot trading"
    ingest(repo, "okx_announcements", [item("okx_announcements", title, link="https://www.okx.com/help/abc",
                                            published=T0 - H)], T0)
    ingest(repo, "cftc_press_general", [item("cftc_press_general", title, link="https://www.cftc.gov/abc",
                                             published=T0 - 2 * H)], T0 + H)
    ingest(repo, "fed_press_all", [item("fed_press_all", title, link="https://www.federalreserve.gov/abc",
                                        published=T0 - 72 * H)], T0 + H)  # outside the 48 h window
    snaps = {s.item.source: s for s in repo.snapshot(as_of=T0 + 2 * H, start=T0 - 100 * H)}
    assert snaps["okx_announcements"].item.story_id == snaps["cftc_press_general"].item.story_id
    assert snaps["fed_press_all"].item.story_id != snaps["okx_announcements"].item.story_id
    assert snaps["okx_announcements"].story_publishers == {"okx", "cftc"}
    early = {s.item.source: s for s in repo.snapshot(as_of=T0)}  # the corroborating item was not known yet
    assert early["okx_announcements"].story_publishers == {"okx"}


def test_timestamps_are_handled_conservatively(repo):
    ingest(repo, "cftc_press_general", [
        item("cftc_press_general", "Published earlier", link="https://www.cftc.gov/1", published=T0 - 5 * H),
        item("cftc_press_general", "Dated in the future", link="https://www.cftc.gov/2", published=T0 + 9 * H),
        item("cftc_press_general", "No date", link="https://www.cftc.gov/3")], T0)
    got = {s.revision.title: s.item for s in repo.snapshot(as_of=T0, start=T0 - 24 * H)}
    assert (got["Published earlier"].effective_at, got["Published earlier"].timestamp_quality) == (T0 - 5 * H, "source")
    assert (got["Dated in the future"].effective_at, got["Dated in the future"].timestamp_quality) == (T0, "future")
    assert got["Dated in the future"].published_at == T0 + 9 * H  # the claim is kept as a fact
    assert (got["No date"].effective_at, got["No date"].timestamp_quality) == (T0, "missing")


# ------------------------------------------------------------------ point-in-time


def test_items_revisions_and_analyses_unknown_at_as_of_are_never_returned(repo):
    a = item("cftc_press_general", "CFTC Charges Firm", link="https://www.cftc.gov/1", published=T0 - 3 * H)
    first = ingest(repo, "cftc_press_general", [a], T0)
    analyse_all(repo, first, T0 + 10 * timedelta(minutes=1))  # analysed 10 min after first sight
    b = item("cftc_press_general", "CFTC Charges Firm (updated)", link="https://www.cftc.gov/1", published=T0 - 3 * H)
    second = ingest(repo, "cftc_press_general", [b], T0 + 2 * H)
    analyse_all(repo, second, T0 + 2 * H)
    assert repo.snapshot(as_of=T0 - timedelta(seconds=1)) == []  # published earlier, but not yet seen by this bot
    at_sight = repo.snapshot(as_of=T0)[0]
    assert at_sight.revision.revision == 1 and at_sight.analysis is None  # the analysis did not exist yet
    before_edit = repo.snapshot(as_of=T0 + H)[0]
    assert (before_edit.revision.title, before_edit.revisions_known) == (a.title, 1)
    assert before_edit.analysis is not None and before_edit.analysis.revision_id == first.new_revisions[0][0]
    after_edit = repo.snapshot(as_of=T0 + 3 * H)[0]
    assert (after_edit.revision.title, after_edit.analysis.revision_id) == (b.title, second.new_revisions[0][0])


def test_historical_answers_are_stable_when_more_is_collected_later(repo):
    first = ingest(repo, "cftc_press_general", [item("cftc_press_general", "One", link="https://www.cftc.gov/1",
                                                     published=T0 - H)], T0)
    analyse_all(repo, first, T0)

    def view(as_of):
        return [(s.item.id, s.revision.revision, s.revision.title, s.analysis and s.analysis.id,
                 s.story_publishers) for s in repo.snapshot(as_of=as_of, start=T0 - 48 * H)]

    before = view(T0 + H)
    later = ingest(repo, "cftc_press_general", [
        item("cftc_press_general", "One (edited)", link="https://www.cftc.gov/1", published=T0 - H),
        item("cftc_press_general", "Published before as_of but seen later", link="https://www.cftc.gov/2",
             published=T0 - 30 * timedelta(minutes=1))], T0 + 5 * H)
    analyse_all(repo, later, T0 + 5 * H)
    assert view(T0 + H) == before


def test_a_new_rules_version_does_not_change_earlier_answers(repo):
    from dataclasses import replace as dc_replace

    res = ingest(repo, "cftc_press_general", [item("cftc_press_general", "CFTC Charges Firm",
                                                   link="https://www.cftc.gov/1")], T0)
    rev_id, it = res.new_revisions[0]
    v1 = analyze(SOURCES["cftc_press_general"], title=it.title, summary="", tags={})
    assert repo.save_analysis(rev_id, v1, T0) is True and repo.save_analysis(rev_id, v1, T0) is False  # idempotent
    repo.save_analysis(rev_id, dc_replace(v1, rules_version="news-rules-2", category="other"), T0 + 24 * H)
    assert repo.snapshot(as_of=T0 + H)[0].analysis.rules_version == v1.rules_version
    assert repo.snapshot(as_of=T0 + 25 * H)[0].analysis.rules_version == "news-rules-2"


def test_window_sources_and_query_limit(repo):
    ingest(repo, "cftc_press_general", [item("cftc_press_general", f"N{i}", link=f"https://www.cftc.gov/{i}",
                                             published=T0 - i * H) for i in range(5)], T0)
    assert len(repo.snapshot(as_of=T0, start=T0 - 2 * H)) == 3
    assert repo.snapshot(as_of=T0, sources=["fed_press_all"]) == []
    with pytest.raises(QueryTooLarge):
        repo.snapshot(as_of=T0, start=T0 - 10 * H, max_items=4)
    newest_first = [s.revision.title for s in repo.snapshot(as_of=T0, start=T0 - 10 * H)]
    assert newest_first == ["N0", "N1", "N2", "N3", "N4"]


# ------------------------------------------------------------------ analysis status and source state


def test_failed_and_pending_analyses_are_tracked(repo):
    res = ingest(repo, "cftc_press_general", [item("cftc_press_general", "A", link="https://www.cftc.gov/1"),
                                              item("cftc_press_general", "B", link="https://www.cftc.gov/2")], T0)
    (r1, _), (r2, _) = res.new_revisions
    repo.mark_analysis_failed(r1, "ValueError")
    assert [row[0] for row in repo.revisions_to_analyze("news-rules-1")] == [r1, r2]
    assert repo.revisions_to_analyze("news-rules-1", since=T0 + H) == []


def test_source_state_round_trip(repo):
    assert repo.state("fed_press_all") == {}
    repo.save_state("fed_press_all", last_attempt_at=T0, etag='W/"1"', consecutive_failures=2)
    repo.save_state("fed_press_all", last_status="ok")
    st = repo.state("fed_press_all")
    assert (st["last_attempt_at"], st["etag"], st["consecutive_failures"], st["last_status"]) == (T0, 'W/"1"', 2, "ok")
    with pytest.raises(ValueError, match="unknown state fields"):
        repo.save_state("fed_press_all", password="x")


def test_items_not_yet_known_do_not_even_count_toward_the_query_limit(repo):
    # published long before as_of, but first seen after it: invisible, and never examined (no QueryTooLarge)
    ingest(repo, "cftc_press_general", [item("cftc_press_general", f"Late {i}", link=f"https://www.cftc.gov/l{i}",
                                             published=T0 - 10 * H) for i in range(5)], T0 + H)
    assert repo.snapshot(as_of=T0, start=T0 - 24 * H, max_items=2) == []
