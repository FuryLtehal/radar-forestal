import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from pyproj import CRS, Transformer
from shapely import transform as transform_coordinates
from shapely.geometry import box

from run_job import (
    JobError,
    check_france_lidar,
    check_spain_lidar,
    clip_lidar_points,
    is_spain_copc_url,
    parcel_metrics,
    process_france_lidar,
    process_spain_lidar,
    require_job_inputs,
    spain_copc_url,
)


SQUARE = {
    "type": "Polygon",
    "coordinates": [[
        [-1.0, 41.0],
        [-0.999, 41.0],
        [-0.999, 41.001],
        [-1.0, 41.001],
        [-1.0, 41.0],
    ]],
}

FRANCE_PARCEL = {
    "type": "Polygon",
    "coordinates": [[
        [0.25775, 43.54425],
        [0.25825, 43.54425],
        [0.25825, 43.54375],
        [0.25775, 43.54375],
        [0.25775, 43.54425],
    ]],
}

SPAIN_PARCEL = {
    "type": "Polygon",
    "coordinates": [[
        [-0.892, 41.652],
        [-0.885, 41.652],
        [-0.884, 41.648],
        [-0.891, 41.647],
        [-0.892, 41.652],
    ]],
}


class JobInputTests(unittest.TestCase):
    def test_accepts_closed_wgs84_polygon(self):
        with patch.dict(os.environ, {
            "COUNTRY": "es",
            "JOB_ID": "job-20261218-a1b2c3d4",
            "PARCEL_GEOJSON": json.dumps(SQUARE),
        }):
            country, job_id, geometry = require_job_inputs()

        self.assertEqual(country, "es")
        self.assertEqual(job_id, "job-20261218-a1b2c3d4")
        self.assertEqual(geometry["type"], "Polygon")

    def test_rejects_job_id_path_traversal(self):
        with patch.dict(os.environ, {
            "COUNTRY": "es",
            "JOB_ID": "../latest",
            "PARCEL_GEOJSON": json.dumps(SQUARE),
        }):
            with self.assertRaisesRegex(JobError, "JOB_ID"):
                require_job_inputs()

    def test_rejects_self_intersecting_polygon(self):
        invalid = {
            "type": "Polygon",
            "coordinates": [[
                [-1.0, 41.0],
                [-0.999, 41.001],
                [-1.0, 41.001],
                [-0.999, 41.0],
                [-1.0, 41.0],
            ]],
        }
        with patch.dict(os.environ, {
            "COUNTRY": "es",
            "JOB_ID": "job-valid",
            "PARCEL_GEOJSON": json.dumps(invalid),
        }):
            with self.assertRaisesRegex(JobError, "self-intersecting"):
                require_job_inputs()

    def test_buffer_areas_grow_with_distance(self):
        metrics = parcel_metrics(SQUARE)

        self.assertGreater(metrics["area_ha"], 0)
        self.assertGreater(metrics["buffers"]["50"]["area_ha"], metrics["area_ha"])
        self.assertGreater(metrics["buffers"]["250"]["area_ha"], metrics["buffers"]["50"]["area_ha"])
        self.assertEqual(len(metrics["bbox"]), 4)

    @patch("run_job.request_json_get")
    def test_france_catalog_returns_only_intersecting_public_copc_tiles(self, request):
        tile_geometry = {
            "type": "Polygon",
            "coordinates": [[
                [0.257, 43.543],
                [0.259, 43.543],
                [0.259, 43.545],
                [0.257, 43.545],
                [0.257, 43.543],
            ]],
        }
        request.return_value = {
            "features": [{
                "id": "metadata.1",
                "geometry": tile_geometry,
                "properties": {
                    "url_npl": (
                        "https://data.geopf.fr/telechargement/download/LiDARHD-NUALID/"
                        "mission/tile.copc.laz"
                    ),
                    "nombre_points": 1000,
                    "date_edition": "2026-03-20Z",
                    "systeme_planimetrique": "LAMB93",
                },
            }],
        }

        result = check_france_lidar(FRANCE_PARCEL)

        self.assertEqual(result["status"], "available")
        self.assertEqual(result["tile_count"], 1)
        self.assertEqual(result["tiles"][0]["filename"], "tile.copc.laz")

    @patch("run_job.request_json_get")
    def test_france_catalog_reports_intersecting_tiles_without_public_urls_as_unknown(self, request):
        tile_geometry = {
            "type": "Polygon",
            "coordinates": [[
                [0.257, 43.543],
                [0.259, 43.543],
                [0.259, 43.545],
                [0.257, 43.545],
                [0.257, 43.543],
            ]],
        }
        request.return_value = {
            "features": [{
                "id": "metadata.1",
                "geometry": tile_geometry,
                "properties": {"url_npl": "https://example.invalid/tile.copc.laz"},
            }],
            "numberMatched": 1,
        }

        result = check_france_lidar(FRANCE_PARCEL)

        self.assertEqual(result["status"], "unknown")
        self.assertIn("without a supported public COPC", result["message"])

    def test_spain_catalog_maps_only_colored_first_coverage_tiles_to_public_copc(self):
        tile_names = (
            "PNOA-2010-LOTE1-ARA-NORTE-674-4614-ORT-CLA-CIR.LAZ",
            "PNOA-2010-LOTE1-ARA-NORTE-674-4614-ORT-CLA-COL.LAZ",
        )
        html = (
            "<div>2&nbsp;ficheros</div>"
            + "".join(f"<span>{name}</span>" for name in tile_names)
        )

        class FakeResponse:
            def __init__(self, content=b""):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return self.content

        class FakeOpener:
            def __init__(self):
                self.calls = 0

            def open(self, *_args, **_kwargs):
                self.calls += 1
                return FakeResponse(html.encode() if self.calls == 3 else b"")

        opener = FakeOpener()
        with patch("run_job.build_opener", return_value=opener):
            result = check_spain_lidar(SPAIN_PARCEL)

        expected_url = (
            "https://open-lidar-data.s3.eu-central-1.amazonaws.com/data/ES/CNIG/"
            "Lidar_2008-2015_epsg25830/copc/"
            "PNOA_2010_LOTE1_ARA-NORTE_674-4614_ORT-CLA-COL.copc.laz"
        )
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["tile_count"], 1)
        self.assertEqual(result["tiles"][0]["url"], expected_url)
        self.assertEqual(result["license"], "CC BY 4.0")
        self.assertTrue(is_spain_copc_url(expected_url))
        self.assertFalse(is_spain_copc_url("https://example.invalid/tile.copc.laz"))
        self.assertIsNone(spain_copc_url(tile_names[0], 25830))

    def test_lidar_clip_filters_points_to_the_parcel(self):
        points = SimpleNamespace(
            x=np.array([1.0, 5.0, 11.0]),
            y=np.array([1.0, 5.0, 5.0]),
            z=np.array([10.0, 20.0, 30.0]),
            classification=np.array([2, 3, 5], dtype="uint8"),
        )

        elevations, classes = clip_lidar_points(points, box(0, 0, 10, 10))

        np.testing.assert_array_equal(elevations, [10, 20])
        np.testing.assert_array_equal(classes, [2, 3])

    def test_france_copc_processing_computes_clipped_point_metrics(self):
        to_l93 = Transformer.from_crs("EPSG:4326", "EPSG:2154", always_xy=True).transform
        parcel_l93 = transform_coordinates(
            box(0.25775, 43.54375, 0.25825, 43.54425),
            to_l93,
            interleaved=False,
        )
        inside_x, inside_y = parcel_l93.centroid.x, parcel_l93.centroid.y
        outside_x, outside_y = inside_x + 100, inside_y + 100
        points = SimpleNamespace(
            x=np.array([inside_x, inside_x + 1, outside_x]),
            y=np.array([inside_y, inside_y + 1, outside_y]),
            z=np.array([100.0, 110.0, 120.0]),
            classification=np.array([2, 3, 5], dtype="uint8"),
        )

        class FakeReader:
            header = SimpleNamespace(parse_crs=lambda: CRS.from_epsg(2154))

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def query(self, *, bounds):
                return points

        lidar = {
            "status": "available",
            "tiles": [{
                "filename": "tile.copc.laz",
                "url": "https://data.geopf.fr/telechargement/download/LiDARHD-NUALID/tile.copc.laz",
                "planimetric_system": "LAMB93",
            }],
        }
        with patch("laspy.copc.CopcReader.open", return_value=FakeReader()):
            result = process_france_lidar(lidar, FRANCE_PARCEL, area_ha=0.1)

        self.assertEqual(result["processing"], "processed")
        self.assertEqual(result["point_count"], 2)
        self.assertEqual(result["ground_point_count"], 1)
        self.assertEqual(result["vegetation_point_count"], 1)
        self.assertEqual(result["elevation_median_m"], 105)

    def test_france_copc_processing_rejects_large_parcels(self):
        with self.assertRaisesRegex(JobError, "limited to 50 hectares"):
            process_france_lidar(
                {"status": "available", "tiles": []},
                FRANCE_PARCEL,
                area_ha=51,
            )

    def test_spain_copc_processing_computes_clipped_point_metrics(self):
        to_utm = Transformer.from_crs("EPSG:4326", "EPSG:25830", always_xy=True).transform
        parcel_utm = transform_coordinates(
            box(-0.892, 41.647, -0.884, 41.652),
            to_utm,
            interleaved=False,
        )
        inside_x, inside_y = parcel_utm.centroid.x, parcel_utm.centroid.y
        points = SimpleNamespace(
            x=np.array([inside_x, inside_x + 1]),
            y=np.array([inside_y, inside_y + 1]),
            z=np.array([200.0, 210.0]),
            classification=np.array([2, 5], dtype="uint8"),
        )

        class FakeReader:
            header = SimpleNamespace(
                parse_crs=lambda: None,
                mins=np.array([674_000, 4_612_000, 166]),
                maxs=np.array([676_000, 4_614_000, 313]),
            )

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def query(self, *, bounds):
                return points

        lidar = {
            "status": "available",
            "epsg": 25830,
            "tiles": [{
                "filename": "PNOA_2010_LOTE1_ARA-NORTE_674-4614_ORT-CLA-COL.copc.laz",
                "url": spain_copc_url(
                    "PNOA-2010-LOTE1-ARA-NORTE-674-4614-ORT-CLA-COL.LAZ",
                    25830,
                ),
                "planimetric_system": "EPSG:25830",
            }],
        }
        with patch("laspy.copc.CopcReader.open", return_value=FakeReader()):
            result = process_spain_lidar(lidar, SPAIN_PARCEL, area_ha=0.1)

        self.assertEqual(result["processing"], "processed")
        self.assertEqual(result["point_count"], 2)
        self.assertEqual(result["ground_point_count"], 1)
        self.assertEqual(result["vegetation_point_count"], 1)
        self.assertEqual(result["elevation_median_m"], 205)


if __name__ == "__main__":
    unittest.main()
