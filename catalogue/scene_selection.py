"""Spatial scoring and datatake grouping for Sentinel-1 search reports."""

from __future__ import annotations

from collections import defaultdict
import re
from pathlib import Path
from typing import Any

from pyproj import Transformer
from shapely import transform as shapely_transform
from shapely.affinity import translate
from shapely.geometry import shape
from shapely.ops import unary_union
from shapely.validation import make_valid

from geometry.region_manager import load_source_geometry, unwrap_polygonal_geometry

AREA_CRS = "EPSG:6931"
_DATATAKE_RE = re.compile(
    r"^(?P<platform>S1[ABCD])_(?:EW|IW)_GRDM_1S(?:DH|DV|SH|SV)_"
    r"\d{8}T\d{6}_\d{8}T\d{6}_\d+_"
    r"(?P<datatake>[0-9A-F]{6})_",
    re.IGNORECASE,
)


def _datatake_group(product_name: str) -> tuple[str | None, str | None, str | None]:
    match = _DATATAKE_RE.match(product_name)
    if match is None:
        return None, None, None
    platform = match.group("platform").upper()
    datatake_id = match.group("datatake").upper()
    return f"{platform}_{datatake_id}", platform, datatake_id


def _project_area(geometry: Any, transformer: Transformer) -> Any:
    projected = shapely_transform(
        geometry, transformer.transform, interleaved=False
    )
    if not projected.is_valid:
        projected = make_valid(projected)
    if projected.is_empty:
        raise ValueError("Геометрия стала пустой после проецирования в равновеликую CRS.")
    return projected


def analyze_search_products(
    products: list[dict[str, Any]], source_geojson: str | Path
) -> dict[str, Any]:
    """Score product footprints against the original SMP AOI and group by datatake.

    The AOI and scene intersection areas are calculated in EPSG:6931, a
    Northern Hemisphere equal-area CRS. The input search report is not modified.
    """
    if not products:
        raise ValueError("В отчёте нет продуктов для пространственного анализа.")

    source_geographic = load_source_geometry(source_geojson)
    source_center_lon = source_geographic.centroid.x
    transformer = Transformer.from_crs(
        "EPSG:4326", AREA_CRS, always_xy=True, force_over=True
    )
    aoi_projected = _project_area(source_geographic, transformer)
    aoi_area_m2 = float(aoi_projected.area)
    if aoi_area_m2 <= 0:
        raise ValueError("Площадь исходной геометрии СМП должна быть положительной.")

    enriched_products: list[dict[str, Any]] = []
    group_shapes: dict[str, list[Any]] = defaultdict(list)
    group_names: dict[str, list[str]] = defaultdict(list)
    group_times: dict[str, list[tuple[str, str]]] = defaultdict(list)
    group_platforms: dict[str, str] = {}
    group_datatakes: dict[str, str] = {}

    for raw_product in products:
        product = dict(raw_product)
        product_name = str(product.get("name") or "")
        group_id, platform, datatake_id = _datatake_group(product_name)
        product["datatake_group_id"] = group_id

        if group_id is not None:
            group_names[group_id].append(product_name)
            group_platforms[group_id] = str(platform)
            group_datatakes[group_id] = str(datatake_id)
            group_times[group_id].append((
                str(product.get("content_date_start") or ""),
                str(product.get("content_date_end") or ""),
            ))

        footprint = product.get("geo_footprint")
        if not isinstance(footprint, dict):
            product.update({
                "intersection_area_km2": None,
                "aoi_coverage_percent": None,
                "scene_within_aoi_percent": None,
                "coverage_status": "missing_footprint",
            })
            enriched_products.append(product)
            continue

        try:
            scene_geographic = unwrap_polygonal_geometry(shape(footprint))
        except Exception as exc:
            raise ValueError(
                f"Не удалось разобрать GeoFootprint продукта {product_name!r}: {exc}"
            ) from exc

        # CDSE may split a dateline-crossing footprint into separate polygons
        # at +180 and -180 degrees. Align each polygon independently with the
        # longitude branch used by the source SMP geometry.
        aligned_parts = []
        for part in scene_geographic.geoms:
            representative_longitude = part.representative_point().x
            longitude_shift = 360.0 * round(
                (source_center_lon - representative_longitude) / 360.0
            )
            aligned_parts.append(
                translate(part, xoff=longitude_shift) if longitude_shift else part
            )
        scene_geographic = unary_union(aligned_parts)

        scene_projected = _project_area(scene_geographic, transformer)
        scene_area_m2 = float(scene_projected.area)
        if scene_area_m2 <= 0:
            raise ValueError(f"Нулевая площадь GeoFootprint у {product_name!r}.")

        intersection = scene_projected.intersection(aoi_projected)
        intersection_area_m2 = float(intersection.area)
        aoi_coverage = min(100.0, max(0.0, intersection_area_m2 / aoi_area_m2 * 100.0))
        scene_within_aoi = min(
            100.0, max(0.0, intersection_area_m2 / scene_area_m2 * 100.0)
        )
        product.update({
            "intersection_area_km2": round(intersection_area_m2 / 1_000_000.0, 3),
            "aoi_coverage_percent": round(aoi_coverage, 4),
            "scene_within_aoi_percent": round(scene_within_aoi, 4),
            "coverage_status": "scored",
        })
        enriched_products.append(product)

        if group_id is not None:
            group_shapes[group_id].append(scene_projected)

    groups: list[dict[str, Any]] = []
    for group_id, names in group_names.items():
        shapes = group_shapes.get(group_id, [])
        group_union = unary_union(shapes) if shapes else None
        group_intersection_area = (
            float(group_union.intersection(aoi_projected).area)
            if group_union is not None else None
        )
        group_area = float(group_union.area) if group_union is not None else None
        times = [pair for pair in group_times[group_id] if pair[0] or pair[1]]
        starts = [pair[0] for pair in times if pair[0]]
        ends = [pair[1] for pair in times if pair[1]]
        groups.append({
            "group_id": group_id,
            "platform": group_platforms[group_id],
            "datatake_id": group_datatakes[group_id],
            "scenes_count": len(names),
            "aoi_coverage_percent": round(
                min(100.0, max(0.0, group_intersection_area / aoi_area_m2 * 100.0)), 4
            ) if group_intersection_area is not None else None,
            "scene_within_aoi_percent": round(
                min(100.0, max(0.0, group_intersection_area / group_area * 100.0)), 4
            ) if group_intersection_area is not None and group_area and group_area > 0 else None,
            "intersection_area_km2": round(group_intersection_area / 1_000_000.0, 3)
            if group_intersection_area is not None else None,
            "content_date_start": min(starts) if starts else None,
            "content_date_end": max(ends) if ends else None,
            "products": sorted(names),
        })

    groups.sort(
        key=lambda group: (
            group["aoi_coverage_percent"] is None,
            -(group["aoi_coverage_percent"] or 0.0),
            group["content_date_start"] or "",
            group["group_id"],
        )
    )
    group_ranks = {group["group_id"]: rank for rank, group in enumerate(groups, 1)}
    group_coverage = {
        group["group_id"]: group["aoi_coverage_percent"] for group in groups
    }
    for product in enriched_products:
        group_id = product.get("datatake_group_id")
        product["datatake_group_rank"] = group_ranks.get(group_id)
        product["datatake_group_coverage_percent"] = group_coverage.get(group_id)

    ranked_products = sorted(
        enriched_products,
        key=lambda product: (
            product.get("aoi_coverage_percent") is None,
            -(product.get("aoi_coverage_percent") or 0.0),
            str(product.get("content_date_start") or ""),
            str(product.get("name") or ""),
        ),
    )
    for rank, product in enumerate(ranked_products, 1):
        product["scene_rank"] = rank

    return {
        "selection_analysis": {
            "method": "per-scene and per-datatake footprint intersection with source SMP AOI",
            "area_crs": AREA_CRS,
            "source_geojson": str(Path(source_geojson).expanduser().resolve()),
            "aoi_area_km2": round(aoi_area_m2 / 1_000_000.0, 3),
            "products_total": len(enriched_products),
            "products_with_footprint": sum(
                product["coverage_status"] == "scored" for product in enriched_products
            ),
            "datatake_groups_total": len(groups),
            "automatic_filtering_applied": False,
        },
        "groups": groups,
        "products": ranked_products,
    }
