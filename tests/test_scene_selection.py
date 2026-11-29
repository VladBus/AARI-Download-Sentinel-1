"""Tests for Sentinel-1 scene overlap scoring and datatake grouping."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from catalogue.scene_selection import analyze_search_products


class SceneSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.region_path = Path(self.temp_dir.name) / "SMP.geojson"
        self.region_path.write_text(json.dumps({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[20, 70], [40, 70], [40, 75], [20, 75], [20, 70]]],
                },
            }],
        }), encoding="utf-8")

    def test_scores_scenes_and_groups_same_datatake(self) -> None:
        products = [
            {
                "name": "S1C_EW_GRDM_1SDH_20261124T030553_20261124T030653_010473_014EEB_635F.SAFE",
                "content_date_start": "2026-11-24T03:05:53Z",
                "content_date_end": "2026-11-24T03:06:53Z",
                "geo_footprint": {"type": "Polygon", "coordinates": [[[20, 70], [30, 70], [30, 75], [20, 75], [20, 70]]]},
            },
            {
                "name": "S1C_EW_GRDM_1SDH_20261124T030653_20261124T030753_010473_014EEB_C62A.SAFE",
                "content_date_start": "2026-11-24T03:06:53Z",
                "content_date_end": "2026-11-24T03:07:53Z",
                "geo_footprint": {"type": "Polygon", "coordinates": [[[30, 70], [40, 70], [40, 75], [30, 75], [30, 70]]]},
            },
        ]
        result = analyze_search_products(products, self.region_path)
        self.assertEqual(result["selection_analysis"]["products_with_footprint"], 2)
        self.assertEqual(result["selection_analysis"]["datatake_groups_total"], 1)
        self.assertEqual(result["groups"][0]["scenes_count"], 2)
        self.assertGreater(result["groups"][0]["aoi_coverage_percent"], 95.0)
        self.assertEqual(result["products"][0]["datatake_group_id"], "S1C_014EEB")
        self.assertEqual(result["products"][0]["scene_rank"], 1)
        self.assertFalse(result["selection_analysis"]["automatic_filtering_applied"])

    def test_same_group_union_does_not_double_count_overlapping_scenes(self) -> None:
        base_name = "S1C_EW_GRDM_1SDH_20261124T030553_20261124T030653_010473_014EEB_"
        footprint = {"type": "Polygon", "coordinates": [[[20, 70], [30, 70], [30, 75], [20, 75], [20, 70]]]}
        result = analyze_search_products([
            {"name": base_name + "635F.SAFE", "geo_footprint": footprint},
            {"name": base_name + "C62A.SAFE", "geo_footprint": footprint},
        ], self.region_path)
        first_scene_coverage = result["products"][0]["aoi_coverage_percent"]
        self.assertAlmostEqual(
            result["groups"][0]["aoi_coverage_percent"],
            first_scene_coverage,
            places=3,
        )

    def test_scene_outside_aoi_has_zero_group_coverage_not_missing(self) -> None:
        product = {
            "name": "S1C_EW_GRDM_1SDH_20261124T030553_20261124T030653_010473_014EEB_635F.SAFE",
            "geo_footprint": {
                "type": "Polygon",
                "coordinates": [[[50, 70], [60, 70], [60, 75], [50, 75], [50, 70]]],
            },
        }
        result = analyze_search_products([product], self.region_path)
        group = result["groups"][0]
        self.assertEqual(group["aoi_coverage_percent"], 0.0)
        self.assertEqual(group["scene_within_aoi_percent"], 0.0)
        self.assertEqual(result["products"][0]["aoi_coverage_percent"], 0.0)

    def test_antimeridian_footprint_is_scored_against_unwrapped_smp(self) -> None:
        dateline_region = Path(self.temp_dir.name) / "SMP_dateline.geojson"
        dateline_region.write_text(json.dumps({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[170, 70], [-170, 70], [-170, 75], [170, 75], [170, 70]]],
                },
            }],
        }), encoding="utf-8")
        products = [{
            "name": "S1C_EW_GRDM_1SDH_20261124T030553_20261124T030653_010473_014EEB_635F.SAFE",
            "geo_footprint": {
                "type": "Polygon",
                "coordinates": [[[175, 71], [-175, 71], [-175, 74], [175, 74], [175, 71]]],
            },
        }]

        result = analyze_search_products(products, dateline_region)
        scene = result["products"][0]
        self.assertGreater(scene["intersection_area_km2"], 0)
        self.assertGreater(scene["aoi_coverage_percent"], 0)
        self.assertAlmostEqual(scene["scene_within_aoi_percent"], 100.0, places=2)

    def test_cdse_dateline_split_multipolygon_keeps_both_halves(self) -> None:
        dateline_region = Path(self.temp_dir.name) / "SMP_dateline.geojson"
        dateline_region.write_text(json.dumps({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "properties": {},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[170, 70], [-170, 70], [-170, 75], [170, 75], [170, 70]]],
                },
            }],
        }), encoding="utf-8")

        # This is the split-MultiPolygon structure returned by CDSE for a
        # single scene crossing the antimeridian.
        split_footprint = {
            "type": "MultiPolygon",
            "coordinates": [
                [[
                    [175, 71], [180, 71], [180, 74], [175, 74], [175, 71]
                ]],
                [[
                    [-180, 71], [-175, 71], [-175, 74], [-180, 74], [-180, 71]
                ]],
            ],
        }
        result = analyze_search_products([{
            "name": "S1C_EW_GRDM_1SDH_20261124T030553_20261124T030653_010473_014EEB_635F.SAFE",
            "geo_footprint": split_footprint,
        }], dateline_region)

        scene = result["products"][0]
        self.assertGreater(scene["intersection_area_km2"], 0)
        self.assertAlmostEqual(scene["scene_within_aoi_percent"], 100.0, places=2)

    def test_missing_footprint_is_reported_without_dropping_product(self) -> None:
        result = analyze_search_products(
            [{"name": "unknown.SAFE", "geo_footprint": None}],
            self.region_path,
        )
        self.assertEqual(result["selection_analysis"]["products_total"], 1)
        self.assertEqual(result["products"][0]["coverage_status"], "missing_footprint")
        self.assertIsNone(result["products"][0]["aoi_coverage_percent"])

    def test_invalid_empty_products_rejected(self) -> None:
        with self.assertRaises(ValueError):
            analyze_search_products([], self.region_path)


if __name__ == "__main__":
    unittest.main()
