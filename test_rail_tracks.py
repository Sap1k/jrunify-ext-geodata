import rail_tracks


def evidence(station, code, label, value, n, *, key_offset=0, sequence="1"):
    rows = []
    for i in range(n):
        rows.append({
            "feed": "czptt", "key": str(key_offset + i), "service_date": "2026-12-14",
            "location_id": f"czptt:stop:CZ:{station}", "visit_n": "1", "event_type": "departure",
            "label": label, "value": value, "last_seen": "2026-12-14 10:00:00+00",
            "sequence": sequence if code else "", "subsidiary_code": code or "",
        })
    return rows


def by(rows, **match):
    return [r for r in rows if all(r[k] == v for k, v in match.items())]


def test_fold_drops_sectors_and_direction_marks():
    assert rail_tracks.fold("1J") == "1"
    assert rail_tracks.fold("2s") == "2"
    assert rail_tracks.fold("«10") == "10"
    assert rail_tracks.fold("2 / B-D") == "2"
    assert rail_tracks.fold("5 C-D / C-D") == "5"
    assert rail_tracks.fold("1a") == "1a"
    assert rail_tracks.fold("1A") == "1A"


def test_renumbered_track_board():
    # Teplice: CZPTT 2 is shown as track 3; the plan is ignored now and then.
    rows = evidence("53289", "2", "track", "3", 18) + evidence("53289", "2", "track", "1", 2, key_offset=100)
    out = rail_tracks.learn(rows, {"czptt:stop:CZ:53289": "Teplice v Čechách"})
    [row] = by(out, czptt_track="2")
    assert (row["track"], row["platform"], row["status"], row["board"]) == ("3", "", "confident", "track")
    assert row["share"] == "0.900"
    assert by(out, status="stub") == []  # track 1 was seen twice only


def test_two_column_platform_comes_from_the_board_pairing():
    rows = []
    for i in range(25):
        rows += evidence("33295", "1", "track", "1", 1, key_offset=i)
        rows += evidence("33295", "1", "platform", "2", 1, key_offset=i)
    # Track 6 is shown with platform 3 but no CZPTT track is ever planned there.
    for i in range(5):
        rows += evidence("33295", None, "track", "6", 1, key_offset=200 + i)
        rows += evidence("33295", None, "platform", "3", 1, key_offset=200 + i)
    out = rail_tracks.learn(rows, {})
    [row] = by(out, czptt_track="1")
    assert (row["platform"], row["track"], row["board"], row["status"]) == ("2", "1", "platform+track", "confident")
    assert row["note"] == "same number as CZPTT"
    [stub] = by(out, status="stub")
    assert (stub["platform"], stub["track"], stub["czptt_track"]) == ("3", "6", "")


def test_two_czptt_tracks_on_one_board_track_go_to_review():
    rows = evidence("71000", "1", "track", "1", 12) + evidence("71000", "3", "track", "1", 12, key_offset=50)
    out = rail_tracks.learn(rows, {})
    assert {r["status"] for r in out if r["czptt_track"]} == {"review"}
    # Its value is then covered by no confident track: a stub keeps it reachable.
    [stub] = by(out, status="stub")
    assert stub["track"] == "1"


def test_a_platform_merged_into_an_equal_track_is_read_back_only_when_asked():
    # Before migration 0035 a board's `2 / 2` was kept as its track alone.
    rows = []
    for i in range(25):
        rows += evidence("33295", "1", "track", "1", 1, key_offset=i)
        rows += evidence("33295", "1", "platform", "3", 1, key_offset=i)
    rows += evidence("33295", "2", "track", "2", 20, key_offset=100)
    [row] = by(rail_tracks.learn(rows, {}, merged_labels=True), czptt_track="2")
    assert (row["platform"], row["track"], row["status"]) == ("2", "2", "confident")
    [row] = by(rail_tracks.learn(rows, {}), czptt_track="2")
    assert (row["platform"], row["track"]) == ("", "2")
    # A one-column board shows no platform, merged or not.
    out = rail_tracks.learn(evidence("53289", "2", "track", "3", 18), {}, merged_labels=True)
    assert by(out, czptt_track="2")[0]["platform"] == ""


def test_a_call_two_parts_share_is_one_visit():
    # Both parts have the call they meet at (sequence 5); the train is back there at 9.
    def seen(visit):
        rows = []
        for sequence, code in (("5", ""), ("5", "1"), ("9", "2")):
            [row] = evidence("71000", "x", "track", "3", 1, sequence=sequence)
            rows.append(row | {"visit_n": visit, "subsidiary_code": code})
        [call] = rail_tracks.calls(rows).values()
        return call.code

    assert (seen("1"), seen("2"), seen("3")) == ("1", "2", None)
