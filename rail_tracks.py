#!/usr/bin/env python3
"""Learn which passenger platform and track each CZPTT track is, from SŽ station boards.

CZPTT names a call's track by SŽ's operational track number. Station boards show passengers
their own numbering: a platform (`Nástupiště`), a track (`Kolej`) or both (`Nást./kolej`).
Both numberings are per station and can differ completely (Teplice v Čechách: CZPTT 2 is
track 3), so the map is learned per station from what boards showed for calls with a known
CZPTT track.

The inputs are two exports of the Oběhy database, taken for one timetable year (GVD) after
its start, while history still holds it (14 days):

```sh
docker compose exec -T db psql -X -q -U obehy -d obehy -v ON_ERROR_STOP=1 <<'SQL' \\
  | gzip > platform_evidence.csv.gz
SET TIME ZONE 'UTC';
COPY (
  WITH RECURSIVE ev AS (
    SELECT * FROM history.platform_evidence WHERE service_date >= '<GVD start>'
  ), sched AS (
    SELECT DISTINCT ON (feed, key_namespace, key, service_date)
           feed, key_namespace, key, service_date, trip_id, release_id
    FROM history.journey_schedule WHERE service_date >= '<GVD start>' AND feed = 'czptt'
    ORDER BY feed, key_namespace, key, service_date, revision DESC
  ), part AS (
    -- History names a train's first trip; the trips it goes on as under the same number.
    SELECT feed, key_namespace, key, service_date, trip_id FROM sched
    UNION
    SELECT p.feed, p.key_namespace, p.key, p.service_date, t.trip_id
    FROM part p
    JOIN active.trip_link l ON l.from_trip_id = p.trip_id AND l.kind = 'in_seat'
    JOIN active.trip t ON t.trip_id = l.to_trip_id
    WHERE EXISTS (SELECT 1 FROM active.service_date d
                  WHERE d.service_id = t.service_id AND d.service_date = p.service_date)
      AND EXISTS (SELECT 1 FROM active.source_key k
                  WHERE k.entity_kind = 'trip' AND k.namespace = p.key_namespace
                    AND k.identifier = p.key AND k.public_id = t.trip_id)
  ), timed AS (
    SELECT p.feed, p.key_namespace, p.key, p.service_date, c.location_id,
           c.boarding_point_id, c.subsidiary_code, c.sequence,
           coalesce(t.run_key, t.trip_id) AS path,
           min(coalesce(c.scheduled_departure, c.scheduled_arrival)) OVER (
             PARTITION BY p.feed, p.key_namespace, p.key, p.service_date,
                          coalesce(t.run_key, t.trip_id)) AS path_start
    FROM part p
    JOIN active.trip t USING (trip_id)
    JOIN active.trip_call c USING (trip_id)
    WHERE c.passenger_service OR c.scheduled_arrival IS NOT NULL
       OR c.scheduled_departure IS NOT NULL
  ), call AS (
    -- Numbered over the whole train. Two parts of one path share the call they meet at.
    SELECT feed, key_namespace, key, service_date, location_id, boarding_point_id,
           subsidiary_code, dense_rank() OVER (
             PARTITION BY feed, key_namespace, key, service_date
             ORDER BY path_start, path, sequence) AS sequence
    FROM timed
  )
  SELECT e.feed, e.key, e.service_date, e.location_id, e.visit_n, e.event_type,
         e.label, e.value, e.last_seen, c.sequence, c.subsidiary_code
  FROM ev e
  LEFT JOIN call c ON (c.feed, c.key_namespace, c.key, c.service_date)
     = (e.feed, e.key_namespace, e.key, e.service_date)
   AND (c.location_id = e.location_id OR c.boarding_point_id = e.location_id)
) TO STDOUT WITH CSV HEADER;
SQL
docker compose exec -T db psql -X -q -U obehy -d obehy -v ON_ERROR_STOP=1 <<'SQL' \\
  | gzip > stations.csv.gz
COPY (SELECT location_id, name FROM active.location
      WHERE kind = 'stop_place' AND location_id LIKE 'czptt:stop:CZ:%')
TO STDOUT WITH CSV HEADER;
SQL
```

then `python rail_tracks.py platform_evidence.csv.gz stations.csv.gz rail/czptt-tracks.csv`.

Evidence recorded before the database's migration 0035 kept one row per value whatever its column,
so a two-column board showing `2 / 2` left only the track. Pass `--merged-labels` for an export
with such rows: a track alone on a two-column board is then read as the platform of the same
number too. (Such boards never left a track alone whose number is not a platform's.)

Each output row is either a CZPTT track (`czptt_track` set) with the platform and track it
maps to, or a stub (`czptt_track` empty): a value boards showed that no confident CZPTT track
covers, published so realtime can still point at it. JrUtil reads `confident` and `stub`
rows; the other statuses are left for review, which promotes a row by setting its status to
`confident`.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

STATION_PREFIX = "czptt:stop:CZ:"
COLUMNS = (
    "sr70", "name", "czptt_track", "platform", "track", "board",
    "calls", "share", "status", "note",
)
# A CZPTT track is confident when at least this many calls showed it and this share of them
# showed its most common value. Above 0.7 the value held between the two halves of the 2027
# GVD's first week on 98–100 % of tracks; below 0.6 it fell to 70 % and less.
MIN_CALLS = 10
CONFIDENT_SHARE = 0.7
REVIEW_SHARE = 0.5
# A two-column board's platform for a track: the share of that track's calls showing it.
PLATFORM_SHARE = 0.9
# A station has a two-column board when this many calls showed both a platform and a track.
TWO_COLUMN_CALLS = 20
# A stub needs this many calls; fewer is a one-off.
MIN_STUB_CALLS = 3

SECTOR = re.compile(r"^([0-9]+[A-Za-z]?)[SJLPsj]$")
SECTOR_PLAIN = re.compile(r"^([0-9]+)[SJLPsj]$")


def fold(value: str) -> str:
    """The platform or track a board value names, without its sector or direction mark.

    `1J`/`1S` (Praha hl.n. sectors), `2s`, `4P`, `«10`/`»12` (Olomouc), `2 / B-D` and
    `5 C-D / C-D` (sector ranges) all name the platform or track before the mark.
    """
    value = value.replace("«", "").replace("»", "")
    value = value.split("/", 1)[0].strip().split(" ", 1)[0]
    value = SECTOR.sub(r"\1", value)
    return SECTOR_PLAIN.sub(r"\1", value)


@dataclass
class Call:
    code: str | None
    platform: str | None = None
    track: str | None = None
    platform_seen: str = ""
    track_seen: str = ""


def read_csv(path: Path) -> list[dict[str, str]]:
    raw = path.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))


def calls(evidence: list[dict[str, str]]) -> dict[tuple, Call]:
    """One entry per call and board column: its last value and its CZPTT track.

    An evidence row joins every static call of its train at the station; the `visit_n`-th of
    them, by sequence, is its call. Two rows of one sequence are one call: where the train's
    parts meet, each has it.
    """
    candidates: dict[tuple, list[dict[str, str]]] = defaultdict(list)
    for row in evidence:
        identity = tuple(
            row[k] for k in (
                "feed", "key", "service_date", "location_id", "visit_n", "event_type",
                "label", "value", "last_seen",
            )
        )
        candidates[identity].append(row)
    result: dict[tuple, Call] = {}
    for identity, rows in candidates.items():
        feed, key, day, location, visit, event, label, value, seen = identity
        codes: dict[int, str] = {}
        for row in rows:
            if row["sequence"]:
                sequence = int(row["sequence"])
                codes[sequence] = codes.get(sequence) or row["subsidiary_code"]
        static = [codes[sequence] for sequence in sorted(codes)]
        visit_n = int(visit)
        code = static[visit_n - 1] if len(static) >= visit_n else None
        call = result.setdefault((feed, key, day, location, visit, event), Call(code or None))
        if call.code is None and code:
            call.code = code
        if label == "platform" and seen >= call.platform_seen:
            call.platform, call.platform_seen = fold(value), seen
        elif label == "track" and seen >= call.track_seen:
            call.track, call.track_seen = fold(value), seen
    return result


def modal(counter: Counter) -> tuple[str, int, int]:
    """The most common value (ties: the smallest), its count and the total."""
    value, count = min(counter.items(), key=lambda item: (-item[1], item[0]))
    return value, count, sum(counter.values())


def learn(
    evidence: list[dict[str, str]], names: dict[str, str], *, merged_labels: bool = False
) -> list[dict[str, str]]:
    by_call = [
        (key[3], call) for key, call in calls(evidence).items()
        if call.platform != "BUS" and call.track != "BUS"
    ]
    two_column = Counter(
        location for location, call in by_call if call.platform and call.track
    )
    two_column = {location for location, n in two_column.items() if n >= TWO_COLUMN_CALLS}
    if merged_labels:
        for location, call in by_call:
            if location in two_column and call.track and not call.platform:
                call.platform = call.track

    tracks: dict[tuple[str, str], Counter] = defaultdict(Counter)
    platforms: dict[tuple[str, str], Counter] = defaultdict(Counter)
    pairs: dict[tuple[str, str], Counter] = defaultdict(Counter)
    shown: dict[str, Counter] = defaultdict(Counter)
    labels: dict[str, Counter] = defaultdict(Counter)
    for location, call in by_call:
        if location in two_column:
            shown[location][f"{call.platform or '-'}/{call.track or '-'}"] += 1
            if call.track:
                pairs[location, call.track][call.platform or ""] += 1
        else:
            if call.track:
                shown[location]["track", call.track] += 1
            if call.platform:
                shown[location]["platform", call.platform] += 1
        labels[location]["track" if call.track else "platform"] += 1
        if not call.code:
            continue
        if call.track:
            tracks[location, call.code][call.track] += 1
        if call.platform:
            platforms[location, call.code][call.platform] += 1

    def board_of(location: str) -> str:
        if location in two_column:
            return "platform+track"
        counts = labels[location]
        return "track" if counts["track"] >= counts["platform"] else "platform"

    rows: list[dict] = []
    for location, code in sorted(set(tracks) | set(platforms)):
        board = board_of(location)
        platform = track = None
        if board == "platform":
            if (location, code) not in platforms:
                continue
            platform, n_top, n = modal(platforms[location, code])
        else:
            if (location, code) not in tracks:
                continue
            track, n_top, n = modal(tracks[location, code])
            if board == "platform+track":
                seen = pairs[location, track]
                assigned = Counter({p: c for p, c in seen.items() if p})
                if assigned:
                    value, count, _ = modal(assigned)
                    if count / sum(seen.values()) >= PLATFORM_SHARE:
                        platform = value
        share = n_top / n
        if n < MIN_CALLS:
            status = "too_few"
        elif share >= CONFIDENT_SHARE:
            status = "confident"
        elif share >= REVIEW_SHARE:
            status = "review"
        else:
            status = "unclear"
        notes = []
        if track is not None and track.lower() == code.lower():
            notes.append("same number as CZPTT")
        if board == "platform+track" and platform is None:
            notes.append("board shows no fixed platform for this track")
        rows.append({
            "location": location, "czptt_track": code, "platform": platform, "track": track,
            "board": board, "calls": n, "share": share, "status": status, "notes": notes,
        })

    # Two CZPTT tracks on one passenger track is a layout no board shows: one of them is
    # probably a track without a platform whose trains board elsewhere.
    claims: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in rows:
        if row["status"] == "confident" and row["board"] != "platform":
            claims[row["location"], row["track"]].add(re.match(r"\d*", row["czptt_track"])[0])
    for row in rows:
        if row["board"] != "platform" and len(claims.get((row["location"], row["track"]), ())) > 1:
            row["notes"].append("another CZPTT track maps to the same board track")
            if row["status"] == "confident":
                row["status"] = "review"

    def shown_as(row: dict):
        if row["board"] == "platform+track":
            return f"{row['platform'] or '-'}/{row['track']}"
        return ("track", row["track"]) if row["board"] == "track" else ("platform", row["platform"])

    covered = {(row["location"], shown_as(row)) for row in rows if row["status"] == "confident"}
    for location, counter in sorted(shown.items()):
        board = board_of(location)
        for value, n in sorted(counter.items()):
            if n < MIN_STUB_CALLS or (location, value) in covered:
                continue
            if board == "platform+track":
                platform, track = (None if part == "-" else part for part in value.split("/", 1))
            elif value[0] != board:
                continue  # the other column, shown once in a while: not this board's numbering
            elif board == "track":
                platform, track = None, value[1]
            else:
                platform, track = value[1], None
            rows.append({
                "location": location, "czptt_track": None, "platform": platform, "track": track,
                "board": board, "calls": n, "share": None, "status": "stub",
                "notes": ["board value with no confident CZPTT track"],
            })

    out = []
    for row in rows:
        location = row["location"]
        if not location.startswith(STATION_PREFIX):
            continue
        out.append({
            "sr70": location[len(STATION_PREFIX):],
            "name": names.get(location, ""),
            "czptt_track": row["czptt_track"] or "",
            "platform": row["platform"] or "",
            "track": row["track"] or "",
            "board": row["board"],
            "calls": str(row["calls"]),
            "share": "" if row["share"] is None else f"{row['share']:.3f}",
            "status": row["status"],
            "note": "; ".join(row["notes"]),
        })
    out.sort(key=lambda r: (r["name"], r["sr70"], r["status"] == "stub", -int(r["calls"]),
                            r["czptt_track"], r["platform"], r["track"]))
    return out


def write(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("evidence", type=Path, help="platform evidence export (.csv or .csv.gz)")
    parser.add_argument("stations", type=Path, help="station names export (.csv or .csv.gz)")
    parser.add_argument("output", type=Path, help="the map, e.g. rail/czptt-tracks.csv")
    parser.add_argument(
        "--merged-labels", action="store_true",
        help="the evidence has rows from before migration 0035 (equal platform and track merged)",
    )
    args = parser.parse_args(argv)
    names = {row["location_id"]: row["name"] for row in read_csv(args.stations)}
    rows = learn(read_csv(args.evidence), names, merged_labels=args.merged_labels)
    write(args.output, rows)
    counts = Counter(row["status"] for row in rows)
    print(", ".join(f"{status} {n}" for status, n in sorted(counts.items())), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
