#!/usr/bin/env python3
import io
import re
import ssl
import sys
import csv
import gzip
import json
import math
import time
import pathlib
import urllib3
import zipfile
from dataclasses import dataclass
import lxml.html
import pyproj
import shapely
import shapely.geometry
import requests
import requests.adapters
import shapefile


@dataclass
class Stop:
    name: str
    lat: float
    lon: float
    region: str | None = None
    country: str | None = None


# A coordinate that this many differently named stops of one source share is a
# placeholder, not a position (QRide gives 52 Ústí stops one point near Tallinn).
# Real shared points carry at most a handful of names: the same stop spelt twice.
PLACEHOLDER_MIN_NAMES = 10


# JDF country identifiers intentionally retain historical values. External
# sources generally publish ISO 3166-1 alpha-2 codes, so translate them once
# while materialising the geodata repository rather than changing JDF data.
COUNTRY_CODES_TO_JDF = {
    "AT": "A",
    "BE": "B",
    "BA": "BA",
    "BY": "BY",
    "CH": "CH",
    "CZ": "CZ",
    "DE": "D",
    "DK": "DK",
    "EE": "EST",
    "ES": "E",
    "FR": "F",
    "GB": "GB",
    "GR": "GR",
    "HR": "HR",
    "HU": "H",
    "IT": "I",
    "LI": "FL",
    "LT": "LT",
    "LU": "L",
    "LV": "LV",
    "MD": "MD",
    "ME": "MNE",
    "MK": "MK",
    "NL": "NL",
    "NO": "N",
    "PL": "PL",
    "RO": "RO",
    "RS": "SRB",
    "SE": "S",
    "SI": "SLO",
    "SK": "SK",
    "TR": "TR",
    "UA": "UA",
}
for jdf_country_code in tuple(COUNTRY_CODES_TO_JDF.values()):
    COUNTRY_CODES_TO_JDF.setdefault(jdf_country_code, jdf_country_code)


def normalize_country_code(country):
    if not country:
        return None
    country = country.strip().upper()
    normalized = COUNTRY_CODES_TO_JDF.get(country)
    if normalized is None:
        print(
            f"Unknown country code {country!r}; leaving it unchanged", file=sys.stderr
        )
        return country
    return normalized


JDF_COUNTRY_CODES_TO_ISO = {
    "A": "AT",
    "B": "BE",
    "D": "DE",
    "E": "ES",
    "EST": "EE",
    "F": "FR",
    "FL": "LI",
    "H": "HU",
    "I": "IT",
    "L": "LU",
    "MNE": "ME",
    "N": "NO",
    "S": "SE",
    "SLO": "SI",
    "SRB": "RS",
}


def iso_country_code(country):
    normalized = normalize_country_code(country)
    return JDF_COUNTRY_CODES_TO_ISO.get(normalized, normalized)


COUNTRY_OVERRIDES = {
    # These border crossing stops sometimes end up on the wrong side of a
    # simplified border line, for now just fix them manually.
    "Drasenhofen,,ZOLL": (None, "AT"),
    "Reitzenhain,Wendeschleife": (None, "DE"),
    "Reitzenhain,ZOLL": (None, "DE"),
    "Wullowitz,,ZOLL": (None, "AT"),
}


# See https://stackoverflow.com/a/73519818
class LegacyHttpAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, **kwargs):
        self.ssl_context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        self.ssl_context.options |= 0x4  # OP_LEGACY_SERVER_CONNECT
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False):
        self.poolmanager = urllib3.poolmanager.PoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            ssl_context=self.ssl_context,
        )


legacy_session = requests.session()
legacy_session.mount("https://", LegacyHttpAdapter())


# towns.json and regions.json are derived from data by ČÚZK:
# https://geoportal.cuzk.cz/Default.aspx?mode=TextMeta&side=dSady_RUIAN_vse&metadataID=CZ-00025712-CUZK_SERIES-MD_RUIAN-STATY-SHP&head_tab=sekce-02-gp&menu=3327
def load_towns():
    towns_file = pathlib.Path(__file__).parent / "data" / "towns.json.gz"
    towns = {}
    with gzip.open(towns_file) as f:
        for feat in json.load(f)["features"]:
            name = feat["properties"]["name"]
            shape = shapely.geometry.shape(feat["geometry"])
            towns[name] = shape
    return towns


towns = load_towns()


def load_polygon_tree(path, code_attr):
    features = []
    feature_codes = []
    with gzip.open(path) as f:
        for feat in json.load(f)["features"]:
            code = feat["properties"][code_attr]
            feature_codes.append(code)
            shape = shapely.geometry.shape(feat["geometry"])
            features.append(shape)
    return feature_codes, shapely.STRtree(features)


region_codes, regions = load_polygon_tree(
    pathlib.Path(__file__).parent / "data" / "regions.json.gz", "code"
)


def region_for_coordinates(latitude, longitude):
    point = shapely.Point(longitude, latitude)
    matches = regions.query(point, predicate="within").tolist()
    return region_codes[matches[0]] if len(matches) == 1 else None


# countries.json is derived from data by Natural Earth:
# https://www.naturalearthdata.com/downloads/10m-cultural-vectors/
country_codes, countries = load_polygon_tree(
    pathlib.Path(__file__).parent / "data" / "countries.json.gz", "code"
)


def add_missing_town(stops):
    for stop in stops:
        point = shapely.Point(stop.lon, stop.lat)
        town_added = False
        for town_name, town in towns.items():
            if point.within(town) and f"{town_name}," not in stop.name:
                town_added = True
                yield Stop(f"{town_name}," + stop.name, stop.lat, stop.lon)
        if not town_added:
            yield stop


def add_known_town(stops, town):
    prefix = f"{town},"
    for stop in stops:
        if stop.name.startswith(prefix):
            yield stop
        else:
            yield Stop(
                prefix + stop.name, stop.lat, stop.lon, stop.region, stop.country
            )


def add_missing_regions(stops):
    for stop in stops:
        if stop.region:
            yield stop
            continue
        region = region_for_coordinates(stop.lat, stop.lon)
        if region is not None:
            yield Stop(stop.name, stop.lat, stop.lon, region, "CZ")
        else:
            yield stop


def add_missing_countries(stops):
    for stop in stops:
        if stop.country:
            yield stop
            continue
        point = shapely.Point(stop.lon, stop.lat)
        countries_idx = countries.query(point, predicate="within").tolist()
        if len(countries_idx) == 1:
            yield Stop(
                stop.name,
                stop.lat,
                stop.lon,
                stop.region,
                country_codes[countries_idx[0]],
            )
        else:
            yield stop


def arcgis_download_stops(url, layer, name_fields, where="1=1"):
    if isinstance(layer, list):
        for l in layer:
            for stop in arcgis_download_stops(url, l, name_fields, where):
                yield stop
        return

    batch = 1000
    offset = 0
    while True:
        print("Downloading with offset", offset, file=sys.stderr)
        resp = requests.post(
            f"{url}/{layer}/query",
            data={
                "f": "json",
                "where": where,
                "outSR": "4326",  # WGS84
                "outFields": ",".join(name_fields),
                "resultRecordCount": batch,
                "resultOffset": offset,
            },
        )
        resp.raise_for_status()
        try:
            payload = resp.json()
            if "error" in payload:
                raise RuntimeError(
                    f"ArcGIS error for {url}/{layer}: {payload['error']}"
                )
            stops = payload["features"]
        except Exception:
            print("Failed decoding response:", resp.text)
            return

        for stop in stops:
            attrs = stop["attributes"]
            name = ",".join((attrs[nf] or "").strip() for nf in name_fields)
            geom = stop["geometry"]
            # Multipoint layers hold one point per stop post
            for x, y in geom.get("points") or [(geom["x"], geom["y"])]:
                yield Stop(name, y, x)

        print("Got", len(stops), "stops", file=sys.stderr)
        if len(stops) != batch:
            break
        offset += batch


def abirun_tim_download_stops(url):
    sess = requests.session()
    resp = sess.get(url)
    homepage = lxml.html.fromstring(resp.content)
    tariff_id = homepage.xpath("//select[@id='tarifValidity']/option/@value")[0]

    resp = sess.post(f"{url}/ZakladniDataMapy", json={"platnostTarifuId": tariff_id})
    zones = resp.json()["zones"]

    for zone in zones:
        time.sleep(0.1)
        resp = sess.post(
            f"{url}/Zastavky",
            json={"platnostTarifuId": tariff_id, "zonaId": zone["id"]},
        )
        for stop in resp.json():
            if not stop["isBus"]:
                continue
            yield Stop(stop["text"], stop["point"]["lat"], stop["point"]["lon"])


# QRide lists train platforms among the stops, mostly under the name of the village's bus stop, and
# tells them apart by post number (Kryry: posts 1 and 2 are the bus stop, 92 and 101 the station).
QRIDE_TRAIN_POSTS = range(81, 200)


def qride_download_stops():
    resp = requests.get("https://tabule.portabo.cz/api/v1-tabule/cis/GetStations")
    for stop in resp.json()["ItemList"]:
        if stop["Post"] in QRIDE_TRAIN_POSTS:
            continue
        if stop["Latitude"] is None or stop["Longitude"] is None:
            print(f"Skipping stop {stop['Name']} without position")
            continue
        yield Stop(stop["Name"], stop["Latitude"], stop["Longitude"])
        # JDF spells out the town for Ústí MHD stops, which QRide abbreviates
        if stop["Name"].startswith("Ústí n.L.,"):
            yield Stop(
                "Ústí nad Labem," + stop["Name"].removeprefix("Ústí n.L.,"),
                stop["Latitude"],
                stop["Longitude"],
            )


def iredo_mapa2_download_stops():
    resp = requests.post(
        "https://iredo.online/map/mapData",
        json={"w": 0, "s": 0, "e": 180, "n": 180, "zoom": 20},
    )
    for stop in resp.json()["stops"]:
        if stop["sourceType"] != "S":
            continue
        yield Stop(stop["name"], stop["lat"], stop["lon"])


def tmapy_download_stops(url):
    resp = requests.get(url + "/idspublicservices/api/station")
    stops = resp.json()

    for stop in stops:
        if "lat" not in stop:
            continue
        if all(st["vehicleType"] == "V" for st in stop["serviceTypes"]):
            # Skip train-only stops
            continue
        yield Stop(stop["name"], stop["lat"], stop["lon"])


def mpvnet_download_stops(instance):
    URL = "https://mpvnet.cz"
    # Whole Czech Rep.
    BBOX = [48.195, 12.000, 51.385, 18.951]

    resp = requests.post(
        f"{URL}/{instance}/map/mapData",
        json={
            "s": BBOX[0],
            "w": BBOX[1],
            "n": BBOX[2],
            "e": BBOX[3],
            "zoom": 20,
            "showStops": True,
        },
        headers={
            "Origin": "https://mpvnet.cz",
        },
    )
    for stop in resp.json()["stops"]:
        # Filter out train stops
        if stop["t"] == "T":
            continue
        yield Stop(stop["n"], stop["x"], stop["y"])


def zipped_geojson_download_stops(url, name_prop, pre_urls=[]):
    def geom_to_points(geom):
        if geom["type"] == "Polygon":
            shape = shapely.geometry.shape(geom)
            centre = shape.centroid
            yield (centre.y, centre.x)
        elif geom["type"] == "Point":
            yield (geom["coordinates"][1], geom["coordinates"][0])
        elif geom["type"] == "GeometryCollection":
            for g in geom["geometries"]:
                for p in geom_to_points(g):
                    yield p
        else:
            assert False, f"Unknown geometry type: {geom['type']}"

    sess = requests.session()
    for pre_url in pre_urls:
        sess.get(pre_url)
    resp = sess.get(url)
    zip_io = io.BytesIO(resp.content)
    zip = zipfile.ZipFile(zip_io)
    with zip.open(zip.namelist()[0]) as f:
        geojson = json.load(f)
        for feat in geojson["features"]:
            for lat, lon in geom_to_points(feat["geometry"]):
                yield Stop(feat["properties"][name_prop], lat, lon)


def jihocesky_kraj_download_stops():
    URL = "https://geoportal.kraj-jihocesky.gov.cz/portal/media/Soubory/opendata/zastavky_JCK_SHP.zip"
    zip_resp = requests.get(URL)
    zip_io = io.BytesIO(zip_resp.content)
    zip = zipfile.ZipFile(zip_io)

    shp_name = next(n for n in zip.namelist() if n.endswith(".shp"))
    dbf_name = next(n for n in zip.namelist() if n.endswith(".dbf"))

    transformer = pyproj.Transformer.from_crs(5514, 4326)  # Křovák -> WGS 84

    with (
        zip.open(shp_name) as shp_file,
        zip.open(dbf_name) as dbf_file,
        shapefile.Reader(shp=shp_file, dbf=dbf_file, encoding="UTF-8") as shp,
    ):
        stops = []
        for shrec in shp.shapeRecords():
            if shrec.record["TYP"] == "vlak":
                continue
            lat, lon = transformer.transform(*shrec.shape.points[0])
            name = shrec.record["POPIS_LONG"]
            stops.append(Stop(name, lat, lon))
        return stops


def liberecky_kraj_download_stops():
    URL = "https://dopravnimapy.kraj-lbc.cz/opendata/zastavky_shp_wgs84.zip"
    zip_resp = legacy_session.get(URL)
    zip_io = io.BytesIO(zip_resp.content)
    zip = zipfile.ZipFile(zip_io)

    shp_name = next(n for n in zip.namelist() if n.endswith(".shp"))
    dbf_name = next(n for n in zip.namelist() if n.endswith(".dbf"))

    with (
        zip.open(shp_name) as shp_file,
        zip.open(dbf_name) as dbf_file,
        shapefile.Reader(shp=shp_file, dbf=dbf_file, encoding="cp1250") as shp,
    ):
        stops = []
        for shrec in shp.shapeRecords():
            lon, lat = shrec.shape.points[0]
            name = shrec.record["NAZEV"]
            stops.append(Stop(name, lat, lon))
        return stops


def pid_download_stops():
    URL = "https://data.pid.cz/stops/json/stops.json"
    resp = requests.get(URL)
    for group in resp.json()["stopGroups"]:
        for stop in group["stops"]:
            if all(l["type"] == "train" for l in stop["lines"]):
                continue
            lat = stop["lat"]
            lon = stop["lon"]
            yield Stop(group["name"], lat, lon, group["districtCode"])
            if group["municipality"] not in group["name"]:
                yield Stop(
                    group["municipality"] + "," + group["name"],
                    lat,
                    lon,
                    group["districtCode"],
                )


def karlovarsky_kraj_download_stops():
    kv_stops = arcgis_download_stops(
        "https://geoportal.kr-karlovarsky.cz/arcgis/rest/services/UAP/UAP_Kompletni_obsah/MapServer",
        [296, 297, 298],
        ["PrvekNaz"],
    )
    kv_stops_nonum = []
    for stop in kv_stops:
        name = re.sub(r'^("?)[0-9x]* *', r"\1", stop.name)
        name = re.sub(r" *\(.+\)$", "", name)
        name = re.sub(r" +(NÁSTUP|VÝSTUP)$", "", name)
        if name == "":
            continue
        kv_stops_nonum.append(Stop(name, stop.lat, stop.lon))
    return kv_stops_nonum


def idsjmk_download_stops():
    stops = arcgis_download_stops(  # URL is backing service for https://data.brno.cz/datasets/747a824783044377b6d07a8060e7769d_0/explore
        "https://services6.arcgis.com/fUWVlHWZNxUvTUh8/ArcGIS/rest/services/stops/FeatureServer",
        0,
        ["stop_name"],
    )
    return add_missing_town(stops)


def most_download_stops():
    stops = arcgis_download_stops(
        # URL is backing service for https://opendata.mesto-most.cz/datasets/e91cb7afcf264116bbcb84d98d30580c_32/explore
        "https://mapy.mesto-most.cz/server/rest/services/Opendata/OpendataProjekty/FeatureServer",
        32,
        ["NAZEV"],
    )
    return add_missing_town(stops)


def ostrava_download_stops():
    return add_missing_town(
        zipped_geojson_download_stops(
            "https://mapy.ostrava.cz/opendata/data/opendata/zastavky_MHD_WGS84_gjson.zip",
            "zast_jm",
        )
    )


def plzen_download_stops():
    return add_missing_town(
        zipped_geojson_download_stops(
            "https://opendata.plzen.eu/public/opendata/detail/9?detail-fileId=18&do=detail-downloadFile",
            "NAZEV",
            # The website requires some cookies for downloading?
            pre_urls=["https://opendata.plzen.eu/public/opendata/detail/9"],
        )
    )


def zdarns_download_stops():
    # The endpoint answers 400 to the default python-requests User-Agent
    resp = requests.get(
        "https://mhdzdar.kdyprijede.cz/stops", headers={"User-Agent": "curl/8"}
    )
    resp.raise_for_status()
    for stop in resp.json()["stops"]:
        yield Stop(
            "Žďár n.Sáz.," + re.sub(r" *\[.*\]", "", stop[2]),
            stop[4] / 1000000,
            stop[3] / 1000000,
        )


def gtfs_download_stops(url, name_mapper=None):
    response = requests.get(url)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        with archive.open("stops.txt") as raw:
            rows = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"))
            for row in rows:
                lat = row.get("stop_lat", "").strip()
                lon = row.get("stop_lon", "").strip()
                name = row.get("stop_name", "").strip()
                if not name or not lat or not lon:
                    continue
                if name_mapper is not None:
                    name = name_mapper(row, name)
                yield Stop(name, float(lat), float(lon))


def dpmlj_stop_name(row, name):
    """Expand DPMLJ's tariff zones to the municipality components used by JDF."""
    zones = {part.strip() for part in row.get("zone_id", "").split(",")}
    if zones == {"1"}:
        return f"Liberec,,{name}"
    if zones == {"2"}:
        prefix = "Jablonec n.N.,"
        if name.startswith(prefix):
            name = name[len(prefix) :].strip()
        return f"Jablonec n.Nisou,,{name}"
    if zones == {"1", "2"}:
        if name.casefold() == "vratislavická kyselka":
            return f"Liberec,Vratislavice n.Nisou,{name}"
        return f"Jablonec n.Nisou,Proseč n.Nisou,{name}"
    raise ValueError(f"Unknown DPMLJ zone {row.get('zone_id')!r} for {name!r}")


# Reviewed points that sources give to the wrong stop: name, latitude, longitude, what is there.
MISPLACED_POINTS = [
    ("Kaceřov", 50.15204, 12.53240, "Hornická street in Chlum Svaté Maří"),
    ("Chyše,nám.", 50.11097, 13.24816, "the railway station"),
    ("Nezamyslice", 49.33607, 17.16193, "Nezamyslice,žel.st."),
    ("Pastuchovice", 50.07143, 13.39442, "700 m from both platforms, in no other source"),
    ("Polepy,stará škola", 50.50351, 14.25197, "Polepy,rozc."),
    ("Polepy,žel.st.", 50.50904, 14.27174, "Polepy,u přejezdu"),
    ("Chotěboř,zámek", 49.72589, 15.67258, "250 m from the stop, which has no sign"),
    ("Vlkoš,Lidový dům", 48.99018, 17.16412, "270 m from the stop"),
    ("Lipno,Lipenec,škola", 50.31519, 13.70467, "Lipno,Lipenec"),
    ("Lipno,Drahomyšl", 50.30933, 13.64425, "Lipno,Drahomyšl,kaplička"),
    ("Herálec,hájenka", 49.69484, 15.97395, "540 m from the stop"),
    ("Žlutice,zahradnictví", 50.08897, 13.16507, "by Žlutice,Nádražní; OSM has it there too"),
]
MISPLACED_RADIUS_M = 150


def is_misplaced(stop):
    name = re.sub(r"\s*,[\s,]*", ",", stop.name)
    return any(
        name == bad and distance_m(stop.lat, stop.lon, lat, lon) <= MISPLACED_RADIUS_M
        for bad, lat, lon, _ in MISPLACED_POINTS
    )


def distance_m(lat_a, lon_a, lat_b, lon_b):
    east = (lon_a - lon_b) * math.cos(math.radians(lat_a))
    return 111_195 * math.hypot(lat_a - lat_b, east)


def drop_placeholders(stops):
    """The stops whose coordinate is not a placeholder, and the placeholders."""
    names = {}
    for stop in stops:
        names.setdefault((stop.lat, stop.lon), set()).add(stop.name)
    placeholders = {
        point for point, named in names.items() if len(named) >= PLACEHOLDER_MIN_NAMES
    }
    kept = [stop for stop in stops if (stop.lat, stop.lon) not in placeholders]
    return kept, sorted(placeholders)


def write_stops_csv(outfile, stops):
    skipped_blank = 0
    raw_stops = stops

    def validated_stops():
        nonlocal skipped_blank
        for stop in raw_stops:
            stop.name = stop.name.strip()
            if not stop.name:
                skipped_blank += 1
                continue
            if (
                not math.isfinite(stop.lat)
                or not math.isfinite(stop.lon)
                or not -90 <= stop.lat <= 90
                or not -180 <= stop.lon <= 180
            ):
                raise ValueError(
                    f"Invalid coordinates for {stop.name!r}: {stop.lat}, {stop.lon}"
                )
            if stop.lat == 0 and stop.lon == 0:
                continue
            if is_misplaced(stop):
                continue
            yield stop

    stops, placeholders = drop_placeholders(list(validated_stops()))
    for lat, lon in placeholders:
        print(
            f"Dropped placeholder coordinate {lat}, {lon} shared by "
            f"{PLACEHOLDER_MIN_NAMES} or more stop names",
            file=sys.stderr,
        )
    stops = add_missing_regions(stops)
    stops = add_missing_countries(stops)
    with outfile.open("w", encoding="utf-8", newline="") as stream:
        w = csv.writer(stream, lineterminator="\n")
        row_count = 0
        seen = set()
        for stop in stops:
            override = COUNTRY_OVERRIDES.get(stop.name)
            if override:
                stop.region = override[0]
                stop.country = override[1]
            country = normalize_country_code(stop.country) or ""
            dedup_key = (
                " ".join(stop.name.casefold().split()),
                stop.region or "",
                country,
                round(stop.lat, 4),
                round(stop.lon, 4),
            )
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            w.writerow(
                [
                    stop.name,
                    stop.lat,
                    stop.lon,
                    stop.region or "",
                    country,
                ]
            )
            row_count += 1
    if row_count == 0:
        raise RuntimeError(f"Source produced no positioned stops: {outfile}")
    if skipped_blank:
        print(f"Skipped {skipped_blank} unnamed positioned rows", file=sys.stderr)
    return row_count


SOURCES = {
    "other/MoravskoslezskyKraj.csv": lambda: arcgis_download_stops(
        # Backing service for the data.msk.cz dataset "Zastávky veřejné
        # hromadné dopravy v Moravskoslezském kraji"; the former
        # cp_di_zastavky_vhd service now requires a token
        "https://services8.arcgis.com/jfWD14yYevYeDEj7/arcgis/rest/services/Zast%C3%A1vky_ve%C5%99ejn%C3%A9_hromadn%C3%A9_dopravy_v_Moravskoslezsk%C3%A9m_kraj/FeatureServer",
        0,
        ["NAZ_ZAS"],
    ),
    "other/UsteckyKraj.csv": lambda: arcgis_download_stops(
        "https://ags.kr-ustecky.cz/arcgis/rest/services/Doprava/zastavky/MapServer",
        0,
        ["NAZEV"],
    ),
    "other/IDSJMK.csv": idsjmk_download_stops,
    "other/PlzenskyKraj.csv": lambda: arcgis_download_stops(
        "https://mapy.plzensky-kraj.cz/ArcGIS/rest/services/zastavky/MapServer",
        1,
        ["OZNACENI"],
    ),
    "other/MapaVDV.csv": lambda: abirun_tim_download_stops(
        "https://tim.abirun.eu/KrajVysocina/TarifniPocitadlo/Mapa"
    ),
    "other/QRideDUK.csv": qride_download_stops,
    "other/MapaIREDO2.csv": iredo_mapa2_download_stops,
    "other/MapaIDSOK.csv": lambda: tmapy_download_stops("https://cestujok.cz"),
    "other/MPVNet_PID.csv": lambda: mpvnet_download_stops("pid"),
    "other/MPVNet_ODIS.csv": lambda: mpvnet_download_stops("odis"),
    "other/MPVNet_Zlin.csv": lambda: mpvnet_download_stops("zlin"),
    "other/MPVNet_IDOL.csv": lambda: mpvnet_download_stops("idol"),
    "other/MPVNet_JIKORD.csv": lambda: mpvnet_download_stops("jikord"),
    "other/JihoceskyKraj.csv": jihocesky_kraj_download_stops,
    "other/LibereckyKraj.csv": liberecky_kraj_download_stops,
    "other/PID.csv": pid_download_stops,
    "other/Most.csv": most_download_stops,
    "other/Ostrava.csv": ostrava_download_stops,
    "other/Plzen.csv": plzen_download_stops,
    "other/ZdarNS.csv": zdarns_download_stops,
    "other/KralovehradeckyKraj.csv": lambda: arcgis_download_stops(
        "https://services6.arcgis.com/ogJAiK65nXL1mXAW/arcgis/rest/services/Autobusov%C3%A9_zast%C3%A1vky_IREDO/FeatureServer",
        0,
        ["nazev"],
    ),
    "other/DPMLJ.csv": lambda: gtfs_download_stops(
        "https://www.dpmlj.cz/gtfs.zip", dpmlj_stop_name
    ),
    "other/DPMO.csv": lambda: add_known_town(
        gtfs_download_stops("https://www.dpmo.cz/doc/dpmo-olomouc-cz.zip"), "Olomouc"
    ),
}


def download_all(outdir):
    outdir.mkdir(parents=True, exist_ok=True)
    failures = []
    for name, fun in SOURCES.items():
        print(f"-- Downloading {name}", file=sys.stderr)
        out = outdir / name
        out.parent.mkdir(parents=True, exist_ok=True)
        temporary = out.with_suffix(out.suffix + ".tmp")
        try:
            row_count = write_stops_csv(temporary, fun())
            temporary.replace(out)
            print(f"-- Wrote {row_count} rows to {name}", file=sys.stderr)
        except Exception as error:
            temporary.unlink(missing_ok=True)
            failures.append((name, error))
            print(f"-- Failed {name}: {error}", file=sys.stderr)
    if failures:
        names = ", ".join(name for name, _ in failures)
        raise RuntimeError(f"Failed geodata sources: {names}")


if __name__ == "__main__":
    outdir = pathlib.Path(sys.argv[1])
    outdir.mkdir(parents=True, exist_ok=True)
    if len(sys.argv) == 3:
        name = sys.argv[2]
        fun = SOURCES[name]
        out = outdir / name
        out.parent.mkdir(parents=True, exist_ok=True)
        temporary = out.with_suffix(out.suffix + ".tmp")
        try:
            write_stops_csv(temporary, fun())
            temporary.replace(out)
        finally:
            temporary.unlink(missing_ok=True)
    else:
        download_all(outdir)
