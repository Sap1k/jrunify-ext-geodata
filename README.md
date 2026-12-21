This data is used by [JrUnify-cloud](https://gitlab.com/dvdkon/jrunify-cloud)

CSV rows use the stop-only contract
`name,latitude,longitude,okres,country`. Approximate town coordinates are not
valid geodata. External ISO country codes are normalized to the historical JDF
identifiers by `download.py`.

Run a complete refresh into staging before replacing checked-in files:

```sh
python download.py /path/to/empty-staging-directory
```

The updater validates rows, drops placeholder coordinates (one point that ten or more
differently named stops of a source share), removes spatially coincident duplicates, stages
each source atomically, and reports every failed source after attempting the
full inventory. See [SOURCE_AUDIT.md](SOURCE_AUDIT.md) for the DADOF audit and
known retired endpoints. Pass the repository's `other` directory to JrUtil;
the `rail` directory uses the separate SR70 four-column contract.

`other/delfi.csv` is a hand-reviewed gap-fill like `other/gapfill.csv` (both
listed as such in jrutil-rs `policy/jdf_fix.toml`, so they only fill stops no
catalogue places): German stops of national lines, each at the mean of the DELFI
platforms the same buses call at in DELFI's timetable (line 398, run on as VVO
line 360: `Possendorf,Hauptstr.` is DELFI's `Possendorf Kastanienallee`, matched
by the running times).

For residual coordinates, `gapfill.py osm` accepts one or more Overpass
bounding boxes and caches the batched extracts. OSM candidates without
municipality tags may match through the preloaded okres index. `gapfill.py mapy`
is the final fallback and reads its credential only from `MAPY_API_KEY`. Both commands accept an input CSV
with `stop_id,name,municipality,region,country`, write accepted stop coordinates
to the geodata CSV, and put all ambiguous/missing rows in a review CSV. Mapy raw
responses are never stored.

For a small residual, prefer `gapfill.py osm-search`: it performs one cached,
rate-limited Nominatim search per stop instead of serial Overpass boxes. Nearby
platforms with the same exact identity are emitted as one stop-place centroid;
distant or competing clusters remain in review. Mapy can additionally write a
structured `--candidate-review` CSV containing candidate labels and
coordinates, but no raw responses or credential. Regenerated stop IDs are not
used as matching configuration; exact locality suffixes and route context
handle incorrect source municipalities without run-specific overrides.

`gapfill.py audit GTFS_DIRECTORY MERGED_JDF_ZIP OUTPUT.csv` builds that input
from an existing bundle, so refreshing coordinates does not require another
JrUtil conversion. Its default is `--coordinate-status missing`. Use
`--coordinate-status estimated` to reconsider route-derived coordinates, or
`all` for both. These modes read `source_stop_metadata.parquet` (override with
`--metadata`) rather than relying on the rendered GTFS name suffix and therefore
require PyArrow. The audit embeds deduplicated preceding/following timed anchors
and ignores degenerate trips with fewer than two distinct stop places.
Use `--minimum-run-length 5 --include-unresolved-termini` to produce a focused
quality work list. Its additional columns identify the longest consecutive
unresolved run, terminal involvement, affected trips and routes. These fields
prioritize review; they do not weaken candidate validation.

For example, refine estimated coordinates without making Mapy a live build
dependency:

```sh
uv run --with pyarrow --with requests --with lxml --with pyproj \
  --with shapely --with pyshp python gapfill.py audit \
  BUNDLE/gtfs-intermediate MERGED_JDF.zip estimated.csv \
  --coordinate-status estimated
MAPY_API_KEY=... uv run --with requests --with lxml --with pyproj \
  --with shapely --with pyshp python gapfill.py mapy \
  estimated.csv accepted.csv --review review.csv \
  --candidate-review candidates.csv \
  --gtfs BUNDLE/gtfs-intermediate --jdf MERGED_JDF.zip
python gapfill.py merge other/gapfill.csv accepted.csv merged.csv
```

Mapy searches only POIs, hard-restricts the country, and prefers the current
estimate. Full names, expanded JDF abbreviations, and locality-qualified name
variants are tried. Foreign OSM/Nominatim searches additionally try localized
stop/station terminology and retain `name:de`, `name:pl` and `name:sk` aliases.
Exact and fuzzy matches (default threshold `0.70`, with a
`0.10` winner margin) may be accepted, but a candidate for an estimated stop
must satisfy the same 2 km plus 150 km/h scheduled-time ceiling as JrUtil.
When normal name selection remains ambiguous, an estimated stop may use one
clearly dominant route-supported candidate within 10 km; it requires at least
`0.55` name similarity and a `0.12` combined name/distance margin.
Exact locality suffixes may repair a bad JDF municipality only when that route
check succeeds. Town/address/unrelated POIs and distant same-name stops remain
in review. Accepted rows use the five-column stop contract; merge them into the
checked supplement so ordinary feed generation remains offline and deterministic.

After enabling JrUtil's `regional-adjacent` route policy, build the actionable
post-filter work list without another conversion or a JrUtil cache:

```sh
python residual_plan.py GTFS_DIRECTORY MERGED_JDF_ZIP AUDIT.csv WORKLIST.csv \
  --external-geodata other
```

The utility uses the emitted GTFS trip set for service validity, applies the
same international-route distance rules to the merged JDF, and removes only
exact refreshed-source matches with compatible geography and a candidate
cluster under one kilometre. The resulting CSV includes source stop IDs, route
distinctions, route names and the recommended next matching stage.

# Stop ID registry

`registry/` pins public stop IDs so that they stay the same between exports.
JrUtil reads it with `--stop-registry=registry` (in `merge-jdf`, `jdf-to-bundle`
and `regional-gtfs-overlay`). All three files are append-only:

- **`stops.csv`** (`id,town,district,nearby_place,okres,country,lat,lon,status,note`)
  pins the merged-JDF stop number `N`, published as `jdf:stop:N`.
  - Rows that share an `id` are aliases. Record a rename by adding a row, not
    by editing one.
  - A stop that is no longer served gets `status=retired`. Its row stays.
  - A `merged_into:<id>` note marks a duplicate; JrUtil uses the target number.
  - An `id` is never reused.
  - `lat`/`lon` are optional reference coordinates, not geodata. They only tell
    apart stops whose identity is the same. Such stops must be at least 75 m
    apart, the distance at which JrUtil stops merging same-named stops.
- **`posts.csv`** (`stop_id,post_key,lat,lon,status,note`) pins inferred post
  ordinals (`est:<k>`). An inferred post within 25 m of a registered one reuses
  its ordinal, so the ID survives changes in the evidence behind it.
- **`overlay_places.csv`** (`source_id,group_key,place_id,status,note`) pins
  regional-overlay stop places that match no national stop. Their default ID is
  the source's own (`pid:stop:1040`, PID's node), with a stop ID behind it where stops of
  several names share a node; a pin keeps it when such a name comes or goes.

Stops the registry does not know get a provisional number of at least
`1000000000`. With `--stop-registry-candidates=FILE`, each JrUtil command writes
what is missing: unregistered stops and new spellings of registered ones
(`merge-jdf`), new post ordinals (`jdf-to-bundle`) and unpinned places
(`regional-gtfs-overlay`). To register them, fill a `decision` column with `new`
or `alias` (with `alias_of`, unless `alias_of_suggestion` names a single
value), then run:

```sh
python registry.py promote stop-candidates.csv
python registry.py validate
```

`promote --accept-new` treats every undecided row with `reason=new` as `new`.
Running it on the first build's candidates numbers every stop from 1, which is
the one planned stop-ID break.

Do not pass the repository root to `fix-jdf -g`. It loads `*.csv`
recursively, and the registry files are not geodata.

# Route rules

`routes/` holds reviewed corrections of JDF lines. JrUtil reads them in
`jdf-to-bundle` (`--transport-mode-rules`, `--route-presentation-rules`); the
presentation rules are applied again after `regional-gtfs-overlay`
(`--route-presentation-rules`), so they win over regional feed values. Every
row needs a `reason`.

Rows select routes by `licence` and an optional `agency_id` (IČO):

- `915003`: one licence
- `915001-915019`: an inclusive range of equally long licences
- `915*`: a licence prefix; `*` alone matches every licence

The most specific rule wins: a single licence, then a range (narrower first),
then a prefix (longer first). At equal specificity a rule naming an agency wins.
Two equally specific rules that can set the same field of one route are an
error.

- **`transport-modes.csv`**
  (`agency_id,licence,public_line,expected_mode,effective_mode,reason`) replaces
  the JDF mode (`A` bus, `E` tram, `T` trolleybus, `L` cable car, `M` metro, `P`
  ferry). The rule applies only while the source still has `expected_mode` and,
  when `public_line` (`11` or `1-19`) is given, a numeric public line in it.
- **`presentation.csv`**
  (`agency_id,licence,route_short_name,route_color,route_text_color,reason`)
  overrides the published line marking and colours (six hex digits, no `#`). An
  empty field keeps the computed value, and each field is resolved on its own,
  so `915*` can set colours while `915003` renames one line. Regional-overlay
  route matching still uses the source line marking.

Check changes with `python routes.py`.

# Regional overlay overrides

`overlay/` holds reviewed stop identities for jrutil-rs's regional overlay (OVL-R040), one file
per source (`pid-stop-overrides.csv`, `delfi-stop-overrides.csv`), which Oběhy's build passes as
the source's `overrides`:
`source_namespace,source_id,target_namespace,target_id,valid_from,valid_to,review_note`.
A row binds a source stop group to the national place it names (`jdf-stop-place-name`, the
place's name as the national data writes it). The dates are optional and empty means open: a
station's identity does not change with the timetable year, so leave them empty unless a stop
really moves. A row whose dates miss the build's is reported (`stop_override_out_of_horizon`).

# Filtered JDF rules

`filtered-jdf/rules-v1.json` lists the operators, integrated-system codes and
line prefixes whose CIS lines the filtered national JDF feed omits because
regional feeds already publish them.

# Through runs

`through-runs/through-runs-v1.toml` lists cross-border lines whose buses change their public
line at a stop abroad (`[jdf.through_runs] runs`). For each, jrutil-rs cuts the national trip at
the join stop, takes the foreign part from DELFI's GTFS (Mobility Database `mdb-3215`) and links
the two in seat. The foreign agency, line and join stop are given by name, as both timetables
print them: DELFI's trip IDs last a timetable release at best. The national join stop is given
by its published name.

# DELFI cross-border buses

`delfi/cross-border-v1.toml` lists the German and Polish lines whose DELFI trips into Czechia
enter the Oběhy package (jrutil-rs OVL-R137): `[[line]] agency, route, reason`, the agency and
short name as DELFI writes them, and optionally `operator`, the name to publish the agency under
where DELFI's says nothing (`Nahreisezug`, `Bus`), and `name`, the line number to publish instead
of DELFI's (U28 as `xU28`). A line goes in only once it is checked against the
CIS export: DELFI also carries the Czech licences, FlixBus and rail replacement buses, which are the national
data's and never listed, except replacement buses checked to be missing from CZPTT (U28, line
083). Of a listed line, the trips that call at a Czech stop are taken, with
all their calls; a stop is Czech by its DHID (`cz:`), or by lying over 2 km inside the country
polygon of `gazetteer/eur_countries.json.gz`.

`overlay/delfi-stop-overrides.csv` (see Regional overlay overrides) binds the DELFI stops the
overlay cannot place on their national place itself, such as a truncated or differently named
stop beyond the automatic distances. Its `source_id` is the stop group as the overlay's
`stop_group_matches.csv` names it, less its `group:delfi-gtfs:` prefix.

# Curated JDF batches

`jdf-curated/<licence>/` holds JDF 1.11 batches written by hand from a published timetable, for
lines the CIS export does not carry. The files are UTF-8 with LF here; Oběhy packs each
directory into a CP1250 batch ZIP for the build and skips one whose licence the national export
has.

- **`001398`** (Dresden – Altenberg – Zinnwald – Teplice, RVSOE, DÚK 398 / VVO 360): from the
  line timetable `JR_001398_Ustecky-kraj_398Ln-261213.pdf` (valid 13.12.2026). Kilometres from
  IDOS (trip 230). The operator has no Czech IČO, so it is given the pseudo-IČ `99000001`, as
  CIS gives foreign operators (FlixBus DACH is `00000001`). German stops carry the zone `x` and
  the country `D`; the border crossing (`Zinnwald,,ZOLL`, `Cínovec,,CLO`) is passed. One
  deliberate difference from the PDF: the Saturday trips (6xx, 8xx) do not run on 26.12.2026.
  That day is a Saturday and a holiday; the PDF lets both the Saturday and the holiday trips
  run, which doubles the bus, and RVSOE runs its holiday timetable (DELFI).

# Gazetteers

`gazetteer/` holds the place-name data jrutil-rs matches JDF stops with (`[jdf] gazetteer`;
Oběhy's `[paths] gazetteer_dir` defaults to this directory). The files are byte-for-byte the
ones the F# JrUtil shipped in `jrutil/data` (added there in 2023, `d134a30`), moved here so the
build no longer needs that checkout. `.gitattributes` keeps them out of line-ending conversion.

- **`cz_regions.json.gz`**: simplified boundaries of the Czech okresy (GeoJSON, CRS84),
  `code` the okres code JDF uses.
- **`eur_countries.json.gz`**: simplified European country boundaries (GeoJSON, CRS84),
  `code` the ISO 3166-1 alpha-2 code; a copy of `data/countries.json.gz`. jrutil-rs gives a
  foreign OSM stop the country it lies in (JDF-R011).
- **`cz_towns.json.gz`**: Czech municipality boundaries (GeoJSON, EPSG:3035) with `name` and
  `region` (okres code).
- **`eur_towns_countries.csv`**: European town names to country and position
  (`name,country,lat,lon`, no header; empty position where one name is far apart in two
  places), from the osmnames.org OSM export (ODbL, © OpenStreetMap contributors). The script
  that made it is in JrUtil's `src/GeoData/EurTowns.fs`.

# Vehicles

`vehicles/` is Oběhy's vehicle registry (`obehy ref import`; see Oběhy's README): which vehicle a
source's report is, and what it is. Every file has the same columns, one row per key of a
vehicle:

```text
vehicle_id,source,source_vehicle_id,licence_plate,valid_from,valid_to,
manufacturer,model,mode,<attribute>,...
```

- `vehicle_id` is opaque and never reused. Several rows with one ID give a vehicle several keys:
  a source's vehicle ID (`source` + `source_vehicle_id`) and identifiers (`licence_plate`, `evn`,
  `series_number`). `valid_from` defaults to 2000-01-01; an empty `valid_to` is open.
- Every other column is an attribute from Oběhy's vocabulary
  (`src/obehy/data/vehicles/attributes.toml`): `fleet_number`, `operator`, `year`, `low_floor`,
  `air_conditioning`, `usb` and so on, flags as `true`/`false`. A vehicle's rows may repeat a
  value but never contradict it.
- `model` is the model without its maker, `manufacturer` the maker; a maker is only filled in
  where it is known, never guessed.

Files:

- **`vehicles.csv`** — our own list (priority 0, not started yet): wins over every seed.
- **`duk.csv`** — the DÚK vehicle register (seed, priority 10): 522 buses of the operators in
  DÚK, keyed by the vehicle ID DÚK's feed sends (`duk:<id>`). Normalised from DÚK's export
  (`vhc_id, model, agency, …`); makers split off where the model name starts with one.

# Railway sources

## SR70.csv

Extract from [official
SR70](https://provoz.spravazeleznic.cz/Portal/ViewArticle.aspx?oid=34462) made with
`sr70_download.py`. The current checked snapshot was generated from
`Číselník SR70 od 15. srpna 2026.xlsx`, effective 2026-08-15, with source
SHA-256
`6adac3d1ebce48ee09f6cf75032d09c43ad9a957cf938c37a59872499971c6f0`.

Regenerate both rail snapshots atomically from the same downloaded workbook:

```sh
python sr70_download.py --output-dir rail "/path/to/Číselník SR70.xlsx"
```

## SR70\_Nazev20.csv

Variant of `SR70.csv` with names from column `NÁZEV20`. Intended for matching
GRAPP names and for compact passenger-facing CZPTT fallback route endpoints.
Official values are retained verbatim; presentation-specific cleanup such as
removing the standalone terminal ` z` or ` nz` happens in the consumer.

## czptt-tracks.csv

Which passenger platform and track each CZPTT track is, per station
(`sr70,name,czptt_track,platform,track,board,calls,share,status,note`). CZPTT
names tracks by SŽ's operational numbering; station boards show passengers their
own, which can differ completely (Teplice v Čechách: CZPTT 2 is track 3). The
map is learned from what boards showed for calls with a known CZPTT track, made
with `rail_tracks.py` from two exports of the Oběhy database (the commands are
in its docstring). The checked file was learned from the 2027 timetable's first
week (13–21 December 2026). Regenerate it after each timetable change.

That evidence had lost a platform whose number equals the track's (`2 / 2` was
kept as track 2). Where the counts prove it, the platform was filled in
afterwards (`platform read from the equal track number` in `note`); rows still
noted `board shows no fixed platform` may lack one. Evidence recorded after the
database's migration 0035 has both; for older evidence pass `--merged-labels`.
The same export also covered only the first part of a train published as several
trips, so tracks used mostly by later parts are missing or `too_few` here until
the map is regenerated.

- `board` is the station's board: `track` (`Kolej`), `platform`
  (`Nástupiště`) or `platform+track` (`Nást./kolej`, both are published).
- Values are what the board shows without sectors (`1J` is `1`) and direction
  marks (`«10` is `10`).
- `confident`: at least 10 calls, 70 % of them on this value. Above that share
  the value held between the two halves of the week on 98–100 % of tracks.
- `review` (50–70 %, or two CZPTT tracks on one board track), `unclear` (under
  50 %) and `too_few` (under 10 calls) rows are not used. Promote one by
  setting its status to `confident`.
- `stub` rows (no `czptt_track`) are values the boards showed at least three
  times that no confident CZPTT track covers. JrUtil publishes them as
  stops without calls, so realtime can still point at them.

JrUtil publishes every `confident` and `stub` value as a stop
`czptt:stop:CZ:<sr70>:board:<platform>:<track>` (`-` for a missing side) and
sends the calls of confident CZPTT tracks to it.

# Other sources

This includes anything other than railways. Buses, trams, funiculars...

TODO: Some of these sources include CIS JŘ IDs and distinguish stop posts. We
should make use of them, but that requires CIS JŘ IDs in JDF.

## LibereckyKraj.csv

Open data: https://dopravnimapy.kraj-lbc.cz/opendata/?id=584a7ad7-1680-4d8d-a20b-7068c371c416

## JihoceskyKraj.csv

Open data: https://geoportal.kraj-jihocesky.gov.cz/gs/zastavky-verejne-dopravy/

## PID.csv

Open data: http://opendata.praha.eu/dataset/zastavky-pid-jednotlive-oznacniky-geodata/resource/8c912738-d4cb-41ca-b223-a8e455cd4c80

## MPVNet\_PID.csv

Scraped: https://mpvnet.cz/pid/map

## MPVNet\_ODIS.csv

Scraped: https://mpvnet.cz/odis/map

## MPVNet\_Zlin.csv

Scraped: https://mpvnet.cz/zlin/map

## MPVNet\_IDOL.csv

Scraped: https://mpvnet.cz/idol/map

## IDSJMK\_Map.csv

Scraped: https://mapa.idsjmk.cz/

## QRideDUK.csv

Scraped: https://tabule.portabo.cz/ (DÚK). Abbreviated `Ústí n.L.,` names are
additionally emitted as `Ústí nad Labem,` to match JDF MHD naming; this replaced
the former `MapaDUK.csv`, whose stop positions were identical.

Train platforms (post numbers 81–199) are skipped: most carry the name of the
village's bus stop. Single points that any source gives to the wrong
stop are listed in `MISPLACED_POINTS` in `download.py`.

## MapaIREDO.csv

Scraped: https://tabule.oredo.cz/idspublic/

## MapaIDSOK.csv

Scraped: https://cestujok.cz/idspublic/

## UsteckyKraj.csv

From ArcGIS: https://ags.kr-ustecky.cz/arcgis/rest/services/Doprava/zastavky/MapServer

## PlzenskyKraj.csv

From ArcGIS: http://mapy.plzensky-kraj.cz/ArcGIS/rest/services/zastavky/MapServer/1

## MoravskoslezskyKraj.csv

From ArcGIS (data.msk.cz): https://services8.arcgis.com/jfWD14yYevYeDEj7/arcgis/rest/services/Zast%C3%A1vky\_ve%C5%99ejn%C3%A9\_hromadn%C3%A9\_dopravy\_v\_Moravskoslezsk%C3%A9m\_kraj/FeatureServer/0

## KrajVysocina.csv

From ArcGIS: http://geoportal.kr-vysocina.cz/arcgis/rest/services/Trasy\_dopravy/zastavky/MapServer

## KarlovarskyKraj.csv

From ArcGIS: http://geoportal.kr-karlovarsky.cz/arcgis/rest/services/UAP/UAP\_msd/MapServer

## Retained.csv

Rows that a refreshed catalogue no longer publishes but whose names the current
feed still references, copied verbatim from the previous snapshot of their
source. This keeps a refresh from silently dropping coverage when an upstream
catalogue shrinks (MPVNet, 2026-10) or renames a stop. Drop a row once the JDF
stops using that name.
