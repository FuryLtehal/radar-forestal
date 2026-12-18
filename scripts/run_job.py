#!/usr/bin/env python3
"""Run one parcel analysis and publish its status JSON to the repository."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
JOBS_DIR = ROOT / "jobs"
CNIG_BASE = "https://centrodedescargas.cnig.es/CentroDescargas/"
CNIG_SEARCH = CNIG_BASE + "buscadorCatalogo.do?codFamilia=LIDAR"
CNIG_RESULTS = CNIG_BASE + "resultados-busqueda-visor"
CNIG_FILES = CNIG_BASE + "archivosTotalesSerieVisor"
CNIG_CATALOG = "https://pnoa.ign.es/web/portal/pnoa-lidar/presentacion"
SPAIN_LIDAR_MIRROR = "https://open-lidar-data.s3.eu-central-1.amazonaws.com"
SPAIN_LIDAR_PREFIX = "/data/ES/CNIG/Lidar_2008-2015_epsg258{zone}/copc/"
IGN_LIDAR_HD = "https://cartes.gouv.fr/rechercher-une-donnee/dataset/IGNF_NUAGES-DE-POINTS-LIDAR-HD"
IGN_WFS = "https://data.geopf.fr/wfs/ows"
IGN_LIDAR_LAYER = "IGNF_LIDAR-HD_METADONNEE:metadata"
STAC_SEARCH = "https://earth-search.aws.element84.com/v1/search"
STAC_COLLECTION = "sentinel-2-l2a"
USER_AGENT = "RadarForestal/1.0 (public open-data pre-diagnostic)"
MAX_GEOJSON_BYTES = 60_000
MAX_VERTICES = 1_000
MAX_AREA_HA = 5_000
MAX_NDVI_PIXELS = 4_000_000
MAX_LIDAR_TILES = 8
MAX_LIDAR_CATALOG_CANDIDATES = 100
MAX_LIDAR_AREA_HA = 50
MAX_LIDAR_BBOX_HA = 200
MAX_LIDAR_POINTS = 5_000_000


class JobError(Exception):
    """A validation or processing error that should be visible in job status."""


class VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignored = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._ignored += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._ignored:
            self._ignored -= 1

    def handle_data(self, data: str) -> None:
        if not self._ignored and data.strip():
            self.parts.append(data.strip())


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def require_job_inputs() -> tuple[str, str, dict]:
    country = os.environ.get("COUNTRY", "").lower()
    job_id = os.environ.get("JOB_ID", "")
    raw_geojson = os.environ.get("PARCEL_GEOJSON", "")
    if country not in {"es", "fr"}:
        raise JobError("COUNTRY must be 'es' or 'fr'.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", job_id):
        raise JobError("JOB_ID must contain only lowercase letters, digits, and hyphens.")
    if not raw_geojson or len(raw_geojson.encode("utf-8")) > MAX_GEOJSON_BYTES:
        raise JobError(f"GeoJSON is missing or exceeds {MAX_GEOJSON_BYTES} bytes.")
    try:
        payload = json.loads(raw_geojson)
    except json.JSONDecodeError as exc:
        raise JobError(f"Invalid GeoJSON: {exc.msg}.") from exc
    if not isinstance(payload, dict):
        raise JobError("GeoJSON must be an object.")

    if payload.get("type") == "Feature":
        geometry = payload.get("geometry")
    elif payload.get("type") == "FeatureCollection":
        features = payload.get("features", [])
        if not isinstance(features, list) or len(features) != 1 or not isinstance(features[0], dict):
            raise JobError("GeoJSON must contain exactly one parcel feature.")
        geometry = features[0].get("geometry")
    else:
        geometry = payload

    if not isinstance(geometry, dict) or geometry.get("type") != "Polygon":
        raise JobError("The parcel must be a GeoJSON Polygon.")
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list) or not coordinates or not isinstance(coordinates[0], list):
        raise JobError("The parcel must contain one exterior coordinate ring.")
    if len(coordinates) != 1:
        raise JobError("Parcel holes are not supported; provide one exterior ring.")
    if len(coordinates[0]) > MAX_VERTICES + 1:
        raise JobError(f"The polygon exceeds the {MAX_VERTICES}-vertex limit.")
    if not coordinates[0] or not isinstance(coordinates[0][0], (list, tuple)):
        raise JobError("Polygon coordinates must be longitude/latitude pairs.")

    try:
        from shapely.geometry import shape
    except ImportError as exc:
        raise JobError("Missing Shapely dependency; install scripts/requirements.txt.") from exc

    try:
        polygon = shape(geometry)
    except (TypeError, ValueError) as exc:
        raise JobError("GeoJSON coordinates do not define a valid polygon.") from exc
    ring = coordinates[0]
    if len(ring) < 4 or ring[0] != ring[-1]:
        raise JobError("The polygon ring must be closed and have at least three vertices.")
    if len(ring) - 1 > MAX_VERTICES:
        raise JobError(f"The polygon exceeds the {MAX_VERTICES}-vertex limit.")
    for point in ring:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            raise JobError("Each polygon coordinate must contain longitude and latitude.")
        lon, lat = point[:2]
        if (
            isinstance(lon, bool) or isinstance(lat, bool)
            or not isinstance(lon, (int, float)) or not isinstance(lat, (int, float))
            or not math.isfinite(lon) or not math.isfinite(lat)
            or not (-180 <= lon <= 180 and -90 <= lat <= 90)
        ):
            raise JobError("Polygon coordinates must be finite WGS84 longitude/latitude values.")
    if polygon.is_empty or not polygon.is_valid or polygon.area == 0:
        raise JobError("The parcel polygon is empty, self-intersecting, or has zero area.")
    if polygon.bounds[2] - polygon.bounds[0] > 1 or polygon.bounds[3] - polygon.bounds[1] > 1:
        raise JobError("The parcel cannot span more than one degree in either direction.")
    return country, job_id, geometry


def parcel_metrics(geometry: dict) -> dict:
    from shapely import transform as transform_coordinates
    from pyproj import Geod, Transformer
    from shapely.geometry import shape

    polygon = shape(geometry)
    geod = Geod(ellps="WGS84")
    area_m2, _ = geod.geometry_area_perimeter(polygon)
    area_ha = abs(area_m2) / 10_000
    if area_ha <= 0 or area_ha > MAX_AREA_HA:
        raise JobError(f"Parcel area must be between 0 and {MAX_AREA_HA:,} hectares.")

    lon, lat = polygon.centroid.x, polygon.centroid.y
    zone = max(1, min(60, int((lon + 180) // 6) + 1))
    utm_epsg = (32600 if lat >= 0 else 32700) + zone
    to_utm = Transformer.from_crs("EPSG:4326", f"EPSG:{utm_epsg}", always_xy=True).transform
    to_wgs84 = Transformer.from_crs(f"EPSG:{utm_epsg}", "EPSG:4326", always_xy=True).transform
    projected = transform_coordinates(polygon, to_utm, interleaved=False)

    buffers = {}
    for distance in (50, 250):
        buffered = transform_coordinates(projected.buffer(distance), to_wgs84, interleaved=False)
        bounds = [round(value, 7) for value in buffered.bounds]
        buffer_area, _ = geod.geometry_area_perimeter(buffered)
        buffers[str(distance)] = {
            "radius_m": distance,
            "area_ha": round(abs(buffer_area) / 10_000, 4),
            "bbox": bounds,
        }

    return {
        "area_ha": round(area_ha, 4),
        "bbox": [round(value, 7) for value in polygon.bounds],
        "centroid": {"lon": round(lon, 7), "lat": round(lat, 7)},
        "buffers": buffers,
    }


def request_json(url: str, payload: dict, timeout: int = 45) -> dict:
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = Request(
        url,
        data=data,
        headers={
            "Accept": "application/geo+json, application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with build_opener().open(request, timeout=timeout) as response:
        return json.load(response)


def request_json_get(url: str, params: dict, timeout: int = 45) -> dict:
    request = Request(
        f"{url}?{urlencode(params)}",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with build_opener().open(request, timeout=timeout) as response:
        return json.load(response)


def query_sentinel_scene(geometry: dict) -> dict | None:
    start = (datetime.now(timezone.utc) - timedelta(days=180)).strftime("%Y-%m-%dT00:00:00Z")
    payload = {
        "collections": [STAC_COLLECTION],
        "intersects": geometry,
        "datetime": f"{start}/..",
        "limit": 30,
        "sortby": [{"field": "properties.datetime", "direction": "desc"}],
        "query": {"eo:cloud_cover": {"lt": 36}},
    }
    catalog = request_json(STAC_SEARCH, payload)
    items = catalog.get("features", [])
    usable = [
        item
        for item in items
        if isinstance(item.get("assets"), dict)
        and "red" in item["assets"]
        and "nir" in item["assets"]
        and float(item.get("properties", {}).get("eo:cloud_cover", 100)) <= 35
    ]
    usable.sort(key=lambda item: item.get("properties", {}).get("datetime", ""), reverse=True)
    return usable[0] if usable else None


def calculate_ndvi(item: dict, geometry: dict) -> dict:
    import numpy as np
    import rasterio
    from shapely.geometry import shape
    from rasterio.mask import mask
    from rasterio.windows import from_bounds
    from rasterio.warp import transform_geom

    assets = item["assets"]
    with rasterio.Env(GDAL_HTTP_TIMEOUT=60, GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
        with rasterio.open(assets["red"]["href"]) as red_src, rasterio.open(assets["nir"]["href"]) as nir_src:
            if red_src.crs is None or nir_src.crs != red_src.crs or red_src.transform != nir_src.transform:
                raise JobError("Sentinel-2 red and near-infrared bands do not align.")
            raster_geometry = transform_geom("EPSG:4326", red_src.crs, geometry)
            projected_bounds = shape(raster_geometry).bounds
            window = from_bounds(*projected_bounds, transform=red_src.transform)
            if max(1, math.ceil(window.width)) * max(1, math.ceil(window.height)) > MAX_NDVI_PIXELS:
                raise JobError(f"Sentinel-2 crop exceeds the {MAX_NDVI_PIXELS:,}-pixel processing limit.")
            red, _ = mask(red_src, [raster_geometry], crop=True, filled=False, indexes=1)
            nir, _ = mask(nir_src, [raster_geometry], crop=True, filled=False, indexes=1)
    if red.size > MAX_NDVI_PIXELS:
        raise JobError(f"Sentinel-2 crop exceeds the {MAX_NDVI_PIXELS:,}-pixel processing limit.")
    red_data = np.ma.asarray(red, dtype="float32").filled(np.nan)
    nir_data = np.ma.asarray(nir, dtype="float32").filled(np.nan)
    denominator = nir_data + red_data
    valid = np.isfinite(red_data) & np.isfinite(nir_data) & (red_data > 0) & (nir_data > 0) & (denominator != 0)
    if not np.any(valid):
        raise JobError("The selected Sentinel-2 scene has no valid pixels inside the parcel.")
    values = (nir_data[valid] - red_data[valid]) / denominator[valid]
    return {
        "status": "available",
        "mean": round(float(np.mean(values)), 4),
        "median": round(float(np.median(values)), 4),
        "valid_pixels": int(values.size),
        "scene_id": item.get("id"),
        "scene_date": item.get("properties", {}).get("datetime"),
        "cloud_cover_percent": round(float(item.get("properties", {}).get("eo:cloud_cover", 0)), 2),
        "source": "Copernicus Sentinel-2 L2A via Earth Search STAC",
    }


def spain_copc_url(filename: str, epsg: int) -> str | None:
    match = re.fullmatch(
        r"PNOA-(20\d{2})-(LOTE\d+)-(.+?)-(\d{3}-\d{4})-ORT-CLA-COL\.LAZ",
        filename,
        re.IGNORECASE,
    )
    zone = epsg - 25800
    if not match or not 28 <= zone <= 31 or not 2008 <= int(match.group(1)) <= 2015:
        return None

    year, lot, region, tile = match.groups()
    key = f"PNOA_{year}_{lot}_{region}_{tile}_ORT-CLA-COL.copc.laz"
    path = SPAIN_LIDAR_PREFIX.format(zone=zone) + quote(key, safe="")
    return f"{SPAIN_LIDAR_MIRROR}{path}"


def is_spain_copc_url(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    parsed_url = urlsplit(value)
    return (
        parsed_url.scheme == "https"
        and parsed_url.hostname == "open-lidar-data.s3.eu-central-1.amazonaws.com"
        and re.match(r"^/data/ES/CNIG/Lidar_2008-2015_epsg258(?:28|29|30|31)/copc/", parsed_url.path)
        is not None
        and parsed_url.path.endswith(".copc.laz")
    )


def check_spain_lidar(geometry: dict) -> dict:
    from shapely.geometry import shape

    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    headers = {"User-Agent": USER_AGENT}
    parcel = shape(geometry)
    zone = max(1, min(60, int((parcel.centroid.x + 180) // 6) + 1))
    epsg = 25800 + zone
    try:
        with opener.open(Request(CNIG_SEARCH, headers=headers), timeout=30):
            pass
        feature_collection = {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "geometry": geometry, "properties": {}}],
        }
        coordinates = json.dumps(feature_collection, separators=(",", ":"))
        results_form = urlencode({
            "series": "LIDAR",
            "codSerie": "LIDAR",
            "codAgr": "MOMDT",
            "coordenadas": coordinates,
            "unProducto": "",
        }).encode("utf-8")
        results_request = Request(
            CNIG_RESULTS,
            data=results_form,
            headers={
                **headers,
                "Referer": CNIG_SEARCH,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with opener.open(results_request, timeout=45):
            pass

        listing_form = urlencode({
            "numPagina": "",
            "codAgr": "MOMDT",
            "codSerie": "LIDAR",
            "coordenadas": coordinates,
            "series": "LIDAR",
            "codComAutonoma": "",
            "nomComAutonoma": "",
            "codProvincia": "",
            "nomProvincia": "",
            "codIne": "",
            "nomPoblacion": "",
            "codTipoArchivo": "",
            "codIdiomaInf": "",
            "todaEspania": "",
            "todoMundo": "",
            "idProductor": "",
            "rutaNombre": "",
            "numHoja": "",
            "totalArchivos": "0",
            "codSubSerie": "",
            "contieneArc": "",
            "keySearch": "",
            "referCatastral": "",
            "idProcShp": "",
            "orderBy": "",
        }).encode("utf-8")
        listing_request = Request(
            CNIG_FILES,
            data=listing_form,
            headers={
                **headers,
                "Referer": CNIG_RESULTS,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with opener.open(listing_request, timeout=45) as response:
            html = response.read().decode("utf-8", "replace")

        parser = VisibleText()
        parser.feed(html)
        text = " ".join(parser.parts)
        count_matches = re.findall(r"(?i)(\d[\d.,]*)\s*ficheros", text)
        if not count_matches:
            raise JobError("CNIG returned no readable LiDAR file count for this parcel.")
        count = int(count_matches[0].replace(".", "").replace(",", ""))
        filenames = set(re.findall(r"(?i)\bPNOA-[A-Z0-9_-]+\.LAZ\b", html))
        if count > MAX_LIDAR_CATALOG_CANDIDATES:
            return {
                "status": "too_large",
                "processing": "not_processed",
                "catalog_file_count": count,
                "source": CNIG_CATALOG,
                "message": f"CNIG reports more than {MAX_LIDAR_CATALOG_CANDIDATES} matching files.",
            }
        if count != len(filenames):
            return {
                "status": "unknown",
                "processing": "unverified",
                "catalog_file_count": count,
                "source": CNIG_CATALOG,
                "message": "CNIG's LiDAR listing was incomplete; no partial tile set was processed.",
            }

        tiles_by_url = {}
        for filename in filenames:
            url = spain_copc_url(filename, epsg)
            if url:
                tiles_by_url[url] = {
                    "filename": urlsplit(url).path.rsplit("/", 1)[-1],
                    "catalog_filename": filename,
                    "url": url,
                    "date": filename[5:9],
                    "planimetric_system": f"EPSG:{epsg}",
                }

        tiles = list(tiles_by_url.values())
        if not tiles:
            return {
                "status": "unknown",
                "processing": "unverified",
                "catalog_file_count": count,
                "source": CNIG_CATALOG,
                "message": (
                    "CNIG reports first-coverage files, but no matching COPC tiles were found "
                    "in the public mirror."
                ),
            }
        if len(tiles) > MAX_LIDAR_TILES:
            return {
                "status": "too_large",
                "processing": "not_processed",
                "catalog_file_count": count,
                "tile_count": len(tiles),
                "source": CNIG_CATALOG,
                "message": f"The parcel intersects more than {MAX_LIDAR_TILES} mirrored PNOA tiles.",
            }
        return {
            "status": "available",
            "processing": "pending",
            "catalog_file_count": count,
            "tile_count": len(tiles),
            "tiles": tiles,
            "epsg": epsg,
            "source": "PNOA / IGN-CNIG first coverage (2008–2015) via Flai Open LiDAR Data",
            "attribution": (
                "PNOA LiDAR first coverage, IGN/CNIG, 2008–2015; mirror by Flai Open LiDAR Data; "
                "CC BY 4.0."
            ),
            "license": "CC BY 4.0",
            "message": (
                f"CNIG reports {count} first-coverage file(s); {len(tiles)} public COPC tile(s) "
                "will be clipped from the mirror."
            ),
        }
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        return {
            "status": "unknown",
            "source": CNIG_CATALOG,
            "message": f"CNIG coverage query failed: {exc}",
        }


def is_ign_copc_url(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    parsed_url = urlsplit(value or "")
    return (
        parsed_url.scheme == "https"
        and parsed_url.hostname == "data.geopf.fr"
        and parsed_url.path.startswith("/telechargement/download/LiDARHD-NUALID/")
        and parsed_url.path.endswith(".copc.laz")
    )


def check_france_lidar(geometry: dict) -> dict:
    from shapely.geometry import shape

    parcel = shape(geometry)
    min_lon, min_lat, max_lon, max_lat = parcel.bounds
    params = {
        "SERVICE": "WFS",
        "VERSION": "2.0.0",
        "REQUEST": "GetFeature",
        "TYPENAMES": IGN_LIDAR_LAYER,
        "COUNT": MAX_LIDAR_CATALOG_CANDIDATES,
        "BBOX": f"{min_lon},{min_lat},{max_lon},{max_lat},EPSG:4326",
        "OUTPUTFORMAT": "application/json",
        "SRSNAME": "EPSG:4326",
    }
    try:
        catalog = request_json_get(IGN_WFS, params)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        return {
            "status": "unknown",
            "processing": "unverified",
            "source": IGN_LIDAR_HD,
            "message": f"The IGN LiDAR HD coverage service could not be reached: {exc}",
        }

    if not isinstance(catalog, dict):
        return {
            "status": "unknown",
            "processing": "unverified",
            "source": IGN_LIDAR_HD,
            "message": "The IGN LiDAR HD service returned an invalid response.",
        }
    features = catalog.get("features")
    if not isinstance(features, list):
        return {
            "status": "unknown",
            "processing": "unverified",
            "source": IGN_LIDAR_HD,
            "message": "The IGN LiDAR HD service returned an invalid tile list.",
        }
    matched = catalog.get("numberMatched")
    if len(features) >= MAX_LIDAR_CATALOG_CANDIDATES or (
        isinstance(matched, int) and matched > len(features)
    ):
        return {
            "status": "too_large",
            "processing": "not_processed",
            "source": IGN_LIDAR_HD,
            "message": (
                f"The IGN LiDAR catalog matched at least {MAX_LIDAR_CATALOG_CANDIDATES} "
                "candidate tiles; the result is incomplete."
            ),
        }

    tiles_by_url = {}
    invalid_downloads = 0
    for feature in features:
        if not isinstance(feature, dict) or not isinstance(feature.get("geometry"), dict):
            continue
        properties = feature.get("properties")
        if not isinstance(properties, dict):
            continue
        if not parcel.intersects(shape(feature["geometry"])):
            continue
        tile_url = properties.get("url_npl")
        if not is_ign_copc_url(tile_url):
            invalid_downloads += 1
            continue
        parsed_url = urlsplit(tile_url)
        tiles_by_url[tile_url] = {
            "id": feature.get("id"),
            "url": tile_url,
            "filename": parsed_url.path.rsplit("/", 1)[-1],
            "point_count": properties.get("nombre_points"),
            "date": properties.get("date_edition"),
            "planimetric_system": properties.get("systeme_planimetrique"),
        }

    tiles = list(tiles_by_url.values())
    if invalid_downloads:
        return {
            "status": "unknown",
            "processing": "unverified",
            "source": IGN_LIDAR_HD,
            "message": "IGN reports intersecting tiles without a supported public COPC download URL.",
        }
    if len(tiles) > MAX_LIDAR_TILES:
        return {
            "status": "too_large",
            "processing": "not_processed",
            "tile_count": len(tiles),
            "source": IGN_LIDAR_HD,
            "message": f"The parcel intersects more than {MAX_LIDAR_TILES} IGN LiDAR tiles.",
        }
    if not tiles:
        return {
            "status": "none",
            "processing": "no_public_lidar",
            "tile_count": 0,
            "source": IGN_LIDAR_HD,
            "message": "No public IGN LiDAR HD tiles intersect the parcel.",
        }
    return {
        "status": "available",
        "processing": "pending",
        "tile_count": len(tiles),
        "tiles": tiles,
        "source": IGN_LIDAR_HD,
        "message": f"IGN reports {len(tiles)} public LiDAR HD tile(s) intersecting the parcel.",
    }


def clip_lidar_points(points, parcel):
    import numpy as np
    from shapely import contains_xy

    mask = contains_xy(parcel, points.x, points.y)
    return (
        np.asarray(points.z[mask], dtype="float64"),
        np.asarray(points.classification[mask], dtype="uint8"),
    )


def spain_tile_bounds_match(tile: dict, minimums, maximums) -> bool:
    match = re.search(r"_(\d{3})-(\d{4})_ORT-CLA-COL\.copc\.laz$", tile.get("filename", ""))
    if not match:
        return False
    expected_x = int(match.group(1)) * 1_000
    expected_y = int(match.group(2)) * 1_000 - 2_000
    return (
        expected_x - 100 <= minimums[0] <= expected_x + 100
        and expected_y - 100 <= minimums[1] <= expected_y + 100
        and expected_x + 1_900 <= maximums[0] <= expected_x + 2_100
        and expected_y + 1_900 <= maximums[1] <= expected_y + 2_100
    )


def process_lidar_tiles(
    lidar: dict,
    geometry: dict,
    area_ha: float,
    *,
    target_epsg: int,
    supported_systems: set[str | None],
    url_validator: Callable[[str | None], bool],
    source_name: str,
    allow_missing_crs: bool = False,
) -> dict:
    import laspy
    import numpy as np
    import requests
    from laspy.copc import Bounds, CopcReader
    from pyproj import CRS, Geod, Transformer
    from shapely import transform as transform_coordinates
    from shapely.geometry import shape

    if area_ha > MAX_LIDAR_AREA_HA:
        raise JobError(f"LiDAR clipping is limited to {MAX_LIDAR_AREA_HA} hectares per job.")
    if lidar.get("status") != "available" or not lidar.get("tiles"):
        raise JobError(f"No {source_name} LiDAR tiles are available to process.")

    parcel = shape(geometry)
    area_m2, _ = Geod(ellps="WGS84").geometry_area_perimeter(parcel)
    if not area_m2:
        raise JobError("The parcel has zero geodesic area.")
    target_crs = f"EPSG:{target_epsg}"
    to_target = Transformer.from_crs("EPSG:4326", target_crs, always_xy=True).transform
    projected_parcel = transform_coordinates(parcel, to_target, interleaved=False)
    min_x, min_y, max_x, max_y = projected_parcel.bounds
    bbox_area_ha = (max_x - min_x) * (max_y - min_y) / 10_000
    if bbox_area_ha > MAX_LIDAR_BBOX_HA:
        raise JobError(f"LiDAR clipping is limited to a {MAX_LIDAR_BBOX_HA}-hectare bounding box.")
    elevations = []
    classifications = []
    point_count = 0

    for tile in lidar["tiles"]:
        if tile.get("planimetric_system") not in supported_systems:
            raise JobError(f"Unsupported {source_name} LiDAR tile CRS: {tile.get('planimetric_system')}.")
        if not url_validator(tile.get("url")):
            raise JobError(f"{source_name} returned a LiDAR URL outside its supported public COPC service.")
        try:
            with CopcReader.open(tile["url"], http_num_threads=2) as reader:
                tile_crs = reader.header.parse_crs()
                if tile_crs is None and allow_missing_crs:
                    if not spain_tile_bounds_match(tile, reader.header.mins, reader.header.maxs):
                        raise JobError(
                            f"{source_name} LiDAR tile {tile['filename']} has no CRS and "
                            "its bounds do not match the PNOA tile grid."
                        )
                elif tile_crs is None or CRS.from_user_input(tile_crs).to_epsg() != target_epsg:
                    raise JobError(f"{source_name} LiDAR tile {tile['filename']} is not in {target_crs}.")
                points = reader.query(
                    bounds=Bounds(
                        np.asarray([min_x, min_y]),
                        np.asarray([max_x, max_y]),
                    )
                )
                tile_elevations, tile_classes = clip_lidar_points(points, projected_parcel)
        except (JobError, OSError, ValueError, RuntimeError, requests.RequestException, laspy.errors.LaspyException) as exc:
            raise JobError(f"Unable to process {source_name} LiDAR tile {tile['filename']}: {exc}") from exc

        point_count += int(tile_elevations.size)
        if point_count > MAX_LIDAR_POINTS:
            raise JobError(f"LiDAR clip exceeds the {MAX_LIDAR_POINTS:,}-point processing limit.")
        if tile_elevations.size:
            elevations.append(tile_elevations)
            classifications.append(tile_classes)

    if not point_count:
        raise JobError(f"The intersecting {source_name} LiDAR tiles contain no points inside the parcel.")

    z_values = np.concatenate(elevations)
    class_values = np.concatenate(classifications)
    ground_count = int(np.count_nonzero(class_values == 2))
    vegetation_count = int(np.count_nonzero(np.isin(class_values, [3, 4, 5])))
    lidar.update({
        "processing": "processed",
        "point_count": point_count,
        "density_points_m2": round(point_count / abs(area_m2), 3),
        "ground_point_count": ground_count,
        "vegetation_point_count": vegetation_count,
        "vegetation_fraction_percent": round(100 * vegetation_count / point_count, 2),
        "elevation_min_m": round(float(np.min(z_values)), 2),
        "elevation_median_m": round(float(np.median(z_values)), 2),
        "elevation_p95_m": round(float(np.percentile(z_values, 95)), 2),
        "elevation_max_m": round(float(np.max(z_values)), 2),
        "message": (
            f"Clipped {point_count:,} classified LiDAR points from {len(lidar['tiles'])} {source_name} tile(s). "
            "Elevations are absolute; no calibrated fire-risk score is derived."
        ),
    })
    return lidar


def process_france_lidar(lidar: dict, geometry: dict, area_ha: float) -> dict:
    return process_lidar_tiles(
        lidar,
        geometry,
        area_ha,
        target_epsg=2154,
        supported_systems={"LAMB93", None},
        url_validator=is_ign_copc_url,
        source_name="IGN",
    )


def process_spain_lidar(lidar: dict, geometry: dict, area_ha: float) -> dict:
    epsg = lidar.get("epsg")
    if not isinstance(epsg, int) or epsg not in {25828, 25829, 25830, 25831}:
        raise JobError("The Spanish PNOA tile set has an unsupported ETRS89 / UTM zone.")
    return process_lidar_tiles(
        lidar,
        geometry,
        area_ha,
        target_epsg=epsg,
        supported_systems={f"EPSG:{epsg}"},
        url_validator=is_spain_copc_url,
        source_name="PNOA",
        allow_missing_crs=True,
    )


def publish_state(state: dict, job_id: str) -> None:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    targets = [JOBS_DIR / f"{job_id}.json", JOBS_DIR / "latest.json"]
    for target in targets:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=JOBS_DIR, delete=False) as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            temporary = Path(handle.name)
        temporary.replace(target)

    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    relative_paths = [str(path.relative_to(ROOT)) for path in targets]
    subprocess.run(["git", "add", "--", *relative_paths], cwd=ROOT, check=True)
    changed = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT, check=False)
    if changed.returncode == 0:
        return
    if changed.returncode != 1:
        raise JobError("Unable to inspect staged job status changes.")
    subprocess.run(
        ["git", "commit", "-m", f"Update LiDAR job {job_id}: {state['status']}"],
        cwd=ROOT,
        check=True,
    )
    for attempt in range(3):
        pushed = subprocess.run(
            ["git", "push", "origin", "HEAD:main"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        if pushed.returncode == 0:
            return
        subprocess.run(["git", "fetch", "origin", "main"], cwd=ROOT, check=True)
        subprocess.run(["git", "rebase", "origin/main"], cwd=ROOT, check=True)
        time.sleep(attempt + 1)
    raise JobError(f"Unable to publish job status to main: {pushed.stderr.strip()}")


def set_status(state: dict, status: str, progress: int, message: str) -> None:
    stage = "complete" if progress == 100 else status
    state.update(status=status, stage=stage, progress=progress, message=message, updated_at=now())
    publish_state(state, state["job_id"])


def run() -> int:
    country, job_id, geometry = require_job_inputs()
    metrics = parcel_metrics(geometry)
    state = {
        "job_id": job_id,
        "country": country,
        "status": "queued",
        "stage": "queued",
        "progress": 0,
        "message": "Job accepted.",
        "updated_at": now(),
        "metrics": metrics,
        "lidar": {"status": "pending"},
        "ndvi": {"status": "pending"},
        "error": None,
    }
    publish_state(state, job_id)
    set_status(state, "checking_coverage", 15, "Checking the official LiDAR catalog.")
    lidar = check_spain_lidar(geometry) if country == "es" else check_france_lidar(geometry)
    state["lidar"] = lidar

    set_status(state, "fetching_ndvi", 40, "Searching recent Sentinel-2 L2A scenes.")
    try:
        scene = query_sentinel_scene(geometry)
        if scene is None:
            state["ndvi"] = {
                "status": "no_data",
                "message": "No Sentinel-2 scene with at most 35% cloud cover was found in the last 180 days.",
            }
        else:
            state["ndvi"] = calculate_ndvi(scene, geometry)
    except (HTTPError, URLError, TimeoutError, OSError, JobError, ValueError) as exc:
        state["ndvi"] = {"status": "unavailable", "message": str(exc)}

    set_status(state, "lidar_clip", 75, "Clipping public LiDAR tiles.")
    coverage = state["lidar"].get("status")
    if coverage == "none":
        state["lidar"]["processing"] = "no_public_lidar"
        terminal_status = "no_public_lidar"
        terminal_message = "No public LiDAR catalog files matched the parcel."
    elif coverage == "too_large":
        terminal_status = "partial"
        terminal_message = state["lidar"]["message"]
    elif coverage == "available":
        processor = process_spain_lidar if country == "es" else process_france_lidar
        try:
            state["lidar"] = processor(state["lidar"], geometry, metrics["area_ha"])
        except JobError as exc:
            state["lidar"]["processing"] = "failed"
            state["lidar"]["message"] = str(exc)
            state["lidar"]["error"] = str(exc)
        if state["lidar"].get("processing") == "processed":
            terminal_status = "done"
            terminal_message = state["lidar"]["message"]
        else:
            terminal_status = "partial"
            terminal_message = state["lidar"]["message"]
    else:
        state["lidar"]["processing"] = "unverified"
        terminal_status = "partial"
        terminal_message = state["lidar"].get(
            "message",
            "LiDAR coverage could not be verified for this country.",
        )

    state["stage"] = "complete"
    state["result_available"] = state["ndvi"].get("status") == "available"
    set_status(state, terminal_status, 100, terminal_message)
    return 0


def main() -> int:
    job_id = os.environ.get("JOB_ID", "invalid-job")
    state = {
        "job_id": job_id,
        "status": "failed",
        "stage": "failed",
        "progress": 100,
        "message": "The job failed.",
        "updated_at": now(),
        "error": None,
    }
    try:
        return run()
    except Exception as exc:
        state["error"] = f"{type(exc).__name__}: {exc}"
        state["message"] = state["error"]
        try:
            if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", job_id):
                publish_state(state, job_id)
        except (JobError, OSError, subprocess.SubprocessError, ValueError) as publish_error:
            print(f"Also failed to publish job error: {publish_error}", file=sys.stderr)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
