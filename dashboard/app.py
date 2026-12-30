"""Streamlit dashboard for exploring The Walking Fed's France survivability model."""

from contextlib import closing
import base64
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import struct
import unicodedata
import zlib

import numpy as np
import pandas as pd
from PIL import Image
import psycopg2
import pydeck as pdk
import streamlit as st
import streamlit.components.v1 as components
from pydeck.types import String

# ---------------------------------------------------------------------------
# GHSL grid (Mollweide, ESRI:54009): tile_id = grid_row * 1,000,000 + grid_col
# ---------------------------------------------------------------------------
EARTH_RADIUS_M = 6_378_137.0
GRID_X0, GRID_Y0, CELL_M = -18_041_000.0, 9_000_000.0, 1_000.0
COARSE_FACTOR = 10            # gold_map_coarse groups 10 x 10 tiles
ZONE_RADIUS_KM = 30           # clickable 1 km tiles are drawn within this distance of the selected point
OVERLAY_PIXEL_M = 500.0       # France-wide image: one pixel per 500 m (about 3 x 3 pixels per tile)
MAP_HEIGHT = 720
NO_TILE = 65535               # "no tile here" in the browser map's uint16 planes

# Map B: deck.gl + MapLibre running in the browser (dashboard/survival_map). Its data is written
# as files next to the component, so that a rerun does not send the tiles to the browser again.
BROWSER_MAP_DIR = Path(__file__).parent / "survival_map"
BROWSER_DATA_DIR = BROWSER_MAP_DIR / "data"
browser_map = components.declare_component("survival_map", path=str(BROWSER_MAP_DIR))

READY_SQL = """
SELECT to_regclass('gold.dim_tiles') IS NOT NULL
   AND to_regclass('silver.silver_tiles') IS NOT NULL
   AND to_regclass('gold.gold_tile_scores') IS NOT NULL
   AND to_regclass('gold.gold_map_coarse') IS NOT NULL
   AND to_regclass('gold.gold_map_communes') IS NOT NULL AS ready
"""

OVERVIEW_SQL = """
SELECT
    COUNT(*) AS tile_count,
    COUNT(*) FILTER (WHERE survivability_score > 0) AS tiles_with_score,
    ROUND(AVG(survivability_score)::numeric, 2)::double precision AS average_score,
    ROUND(AVG(population)::numeric)::bigint AS average_population
FROM gold.dim_tiles
WHERE country = 'France'
"""

COMMUNE_RANKINGS_SQL = """
SELECT
    city AS commune,
    COUNT(*) AS tile_count,
    ROUND(SUM(population)::numeric)::bigint AS population,
    ROUND(AVG(survivability_score)::numeric, 2)::double precision AS average_score
FROM gold.dim_tiles
WHERE country = 'France'
GROUP BY city
HAVING COUNT(*) >= %s
   AND AVG(survivability_score) >= %s
ORDER BY average_score DESC, commune
LIMIT 20
"""

SCORE_GRID_SQL = """
SELECT grid_row, grid_col, survivability_score, longitude, latitude
FROM gold.gold_tile_scores
WHERE country = 'France'
"""

BROWSER_GRID_SQL = """
SELECT grid_row, grid_col, survivability_score, water_score, food_score, population, commune_code
FROM gold.gold_tile_scores
WHERE country = 'France'
"""

TILE_SQL = """
SELECT tile_id, grid_row, grid_col, city, departement_code, population, survivability_score,
       food_score, water_score, zombie_threat, nearest_food_km, nearest_water_km,
       has_fruit_data_nearby, longitude, latitude
FROM gold.gold_tile_scores
WHERE grid_row = %s AND grid_col = %s
"""

ZONE_TILES_SQL = """
SELECT tile_id, grid_row, grid_col, city, departement_code, population, survivability_score,
       food_score, water_score, zombie_threat, nearest_food_km, nearest_water_km,
       has_fruit_data_nearby, longitude, latitude
FROM gold.gold_tile_scores
WHERE grid_row BETWEEN %s AND %s
  AND grid_col BETWEEN %s AND %s
"""

COARSE_SQL = """
SELECT coarse_row, coarse_col, tile_count, population, average_score, best_score,
       longitude, latitude, main_city
FROM gold.gold_map_coarse
"""

COMMUNES_SQL = """
SELECT commune_code, commune_name, departement_code, longitude, latitude,
       tile_count, population, average_score, best_score
FROM gold.gold_map_communes
"""

RADIUS_NEIGHBORHOOD_SQL = """
WITH location AS (
    SELECT ST_SetSRID(ST_MakePoint(%s, %s), 4326) AS point
),
projected_location AS (
    SELECT ST_Transform(point, 54009) AS point
    FROM location
),
origin_grid AS (
    -- Pad the projected-grid prefilter; the final radius check uses geodesic center distances.
    SELECT
        FLOOR((9000000 - ST_Y(point)) / 1000)::integer AS grid_row,
        FLOOR((ST_X(point) + 18041000) / 1000)::integer AS grid_col,
        %s::double precision AS radius_km,
        CEIL(%s::double precision * 1.25)::integer AS span_cells
    FROM projected_location
),
origin AS (
    SELECT
        *,
        ST_Transform(
            ST_SetSRID(
                ST_MakePoint(
                    -18041000 + grid_col * 1000 + 500,
                    9000000 - grid_row * 1000 - 500
                ),
                54009
            ),
            4326
        ) AS center
    FROM origin_grid
),
candidate_tiles AS (
    SELECT
        score.tile_id,
        score.city,
        score.latitude,
        score.longitude,
        score.population,
        score.survivability_score,
        ST_Distance(
            origin.center::geography,
            ST_SetSRID(ST_MakePoint(score.longitude, score.latitude), 4326)::geography
        ) / 1000.0 AS distance_km,
        ST_X(origin.center) AS selected_longitude,
        ST_Y(origin.center) AS selected_latitude,
        score.tile_id = origin.grid_row::bigint * 1000000 + origin.grid_col AS is_current_tile,
        origin.radius_km AS search_radius_km
    FROM origin
    JOIN silver.silver_tiles AS tile
      ON tile.grid_row BETWEEN origin.grid_row - origin.span_cells
                           AND origin.grid_row + origin.span_cells
     AND tile.grid_col BETWEEN origin.grid_col - origin.span_cells
                           AND origin.grid_col + origin.span_cells
    JOIN gold.dim_tiles AS score
      ON score.tile_id = tile.tile_id
     AND score.country = 'France'
)
SELECT
    tile_id,
    city,
    latitude,
    longitude,
    population,
    survivability_score,
    distance_km,
    selected_longitude,
    selected_latitude,
    is_current_tile,
    search_radius_km
FROM candidate_tiles
WHERE distance_km <= search_radius_km
ORDER BY is_current_tile DESC, survivability_score DESC, distance_km
"""


# ---------------------------------------------------------------------------
# Projections, done in NumPy so that the map never waits on PostGIS
# ---------------------------------------------------------------------------
def mollweide_forward(longitude, latitude):
    """WGS 84 degrees -> Mollweide metres (ESRI:54009, sphere of radius a, as PROJ does)."""
    lam = np.radians(np.asarray(longitude, dtype=np.float64))
    phi = np.radians(np.asarray(latitude, dtype=np.float64))
    target = np.pi * np.sin(phi)
    theta = phi.copy()
    for _ in range(12):   # Newton: 2 theta + sin(2 theta) = pi sin(phi)
        theta -= (2 * theta + np.sin(2 * theta) - target) / (2 + 2 * np.cos(2 * theta))
    x = 2 * math.sqrt(2) / math.pi * EARTH_RADIUS_M * lam * np.cos(theta)
    y = math.sqrt(2) * EARTH_RADIUS_M * np.sin(theta)
    return x, y


def mollweide_inverse(x, y):
    """Mollweide metres -> WGS 84 degrees."""
    theta = np.arcsin(np.asarray(y, dtype=np.float64) / (math.sqrt(2) * EARTH_RADIUS_M))
    phi = np.arcsin((2 * theta + np.sin(2 * theta)) / math.pi)
    lam = math.pi * np.asarray(x, dtype=np.float64) / (2 * math.sqrt(2) * EARTH_RADIUS_M * np.cos(theta))
    return np.degrees(lam), np.degrees(phi)


def grid_cell(longitude: float, latitude: float) -> tuple[int, int]:
    """Row and column of the 1 km tile containing a point (same formula as the dbt macro tile_id)."""
    x, y = mollweide_forward(longitude, latitude)
    return int(math.floor((GRID_Y0 - float(y)) / CELL_M)), int(math.floor((float(x) - GRID_X0) / CELL_M))


def cell_polygons(rows, cols, size_m: float) -> list[list[list[float]]]:
    """Exact corners (lon, lat) of grid cells: they are squares in Mollweide, not in Web Mercator."""
    rows = np.asarray(rows, dtype=np.float64)
    cols = np.asarray(cols, dtype=np.float64)
    x_min = GRID_X0 + cols * size_m
    y_max = GRID_Y0 - rows * size_m
    xs = np.stack([x_min, x_min + size_m, x_min + size_m, x_min], axis=1)
    ys = np.stack([y_max, y_max, y_max - size_m, y_max - size_m], axis=1)
    lon, lat = mollweide_inverse(xs, ys)
    return np.round(np.stack([lon, lat], axis=2), 6).tolist()


# ---------------------------------------------------------------------------
# Colours: slate for 0, red to green for positive scores
# ---------------------------------------------------------------------------
PALETTE = np.array(
    [[64, 82, 102], [215, 48, 39], [252, 141, 89], [254, 224, 139], [145, 207, 96], [26, 152, 80]],
    dtype=np.float32,
)


def score_colors(scores: np.ndarray, color_limit: float) -> np.ndarray:
    """RGB (uint8) for scores: slate at 0, then red to green, green from color_limit upwards."""
    scores = np.nan_to_num(np.asarray(scores, dtype=np.float32), nan=0.0)
    positive = scores > 0
    intensity = np.where(positive, 0.2 + 0.8 * np.clip(scores / max(color_limit, 1e-6), 0, 1), 0.0)
    scale = intensity * (len(PALETTE) - 1)
    lower = np.floor(scale).astype(np.int32)
    upper = np.minimum(lower + 1, len(PALETTE) - 1)
    fraction = (scale - lower)[..., np.newaxis]
    return (PALETTE[lower] * (1 - fraction) + PALETTE[upper] * fraction).astype(np.uint8)


# ---------------------------------------------------------------------------
# Data access
# ---------------------------------------------------------------------------
@st.cache_data(ttl=60, show_spinner=False)
def query_frame(query: str, parameters: tuple[object, ...] = ()) -> pd.DataFrame:
    """Run a parameterized, read-only query and return its rows as a DataFrame."""
    with closing(
        psycopg2.connect(
            host=os.environ["POSTGRES_HOST"],
            port=int(os.environ["POSTGRES_PORT"]),
            dbname=os.environ["POSTGRES_DB"],
            user=os.environ["DASHBOARD_DB_USER"],
            password=os.environ["DASHBOARD_DB_PASSWORD"],
            connect_timeout=5,
            application_name="walking-fed-dashboard",
        )
    ) as connection:
        connection.set_session(readonly=True)
        with connection.cursor() as cursor:
            cursor.execute(query, parameters)
            if cursor.description is None:
                return pd.DataFrame()
            columns = [description[0] for description in cursor.description]
            return pd.DataFrame.from_records(cursor.fetchall(), columns=columns)


@st.cache_data(ttl=3600, show_spinner="Drawing the France-wide score map...")
def france_score_overlay() -> tuple[str, list[float], int, int, float]:
    """Sharp France-wide image: every pixel takes the score of the exact 1 km tile under it.

    For each pixel of a Web Mercator image, compute its longitude and latitude, project that
    point to Mollweide and read the tile it falls in: tile edges stay exact, with no blur.
    """
    tiles = query_frame(SCORE_GRID_SQL)
    if tiles.empty:
        raise ValueError("No France tile scores are available for the map overlay.")

    rows = tiles["grid_row"].to_numpy(dtype=np.int64)
    cols = tiles["grid_col"].to_numpy(dtype=np.int64)
    row0, col0 = rows.min(), cols.min()
    grid = np.full((rows.max() - row0 + 1, cols.max() - col0 + 1), np.nan, dtype=np.float32)
    grid[rows - row0, cols - col0] = tiles["survivability_score"].to_numpy(dtype=np.float32)

    scores = tiles["survivability_score"].to_numpy(dtype=np.float64)
    positive = scores[scores > 0]
    color_limit = float(np.percentile(positive, 95)) if positive.size else 1.0

    margin = 0.05
    lon_min, lon_max = tiles["longitude"].min() - margin, tiles["longitude"].max() + margin
    lat_min, lat_max = tiles["latitude"].min() - margin, tiles["latitude"].max() + margin
    x_min, x_max = EARTH_RADIUS_M * math.radians(lon_min), EARTH_RADIUS_M * math.radians(lon_max)
    y_min = EARTH_RADIUS_M * math.log(math.tan(math.pi / 4 + math.radians(lat_min) / 2))
    y_max = EARTH_RADIUS_M * math.log(math.tan(math.pi / 4 + math.radians(lat_max) / 2))
    width = int(math.ceil((x_max - x_min) / OVERLAY_PIXEL_M))
    height = int(math.ceil((y_max - y_min) / OVERLAY_PIXEL_M))
    x_max, y_min = x_min + width * OVERLAY_PIXEL_M, y_max - height * OVERLAY_PIXEL_M

    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    pixel_lon = np.degrees((x_min + (np.arange(width) + 0.5) * OVERLAY_PIXEL_M) / EARTH_RADIUS_M)
    for start in range(0, height, 256):        # in bands, to keep memory low
        band = np.arange(start, min(start + 256, height))
        pixel_y = y_max - (band + 0.5) * OVERLAY_PIXEL_M
        pixel_lat = np.degrees(2 * np.arctan(np.exp(pixel_y / EARTH_RADIUS_M)) - math.pi / 2)
        lon2d, lat2d = np.meshgrid(pixel_lon, pixel_lat)
        mx, my = mollweide_forward(lon2d, lat2d)
        r = np.floor((GRID_Y0 - my) / CELL_M).astype(np.int64) - row0
        c = np.floor((mx - GRID_X0) / CELL_M).astype(np.int64) - col0
        inside = (r >= 0) & (r < grid.shape[0]) & (c >= 0) & (c < grid.shape[1])
        values = np.full(r.shape, np.nan, dtype=np.float32)
        values[inside] = grid[r[inside], c[inside]]
        has_tile = ~np.isnan(values)
        rgba[band[0]:band[-1] + 1, :, :3] = score_colors(values, color_limit)
        rgba[band[0]:band[-1] + 1, :, 3] = np.where(has_tile, 215, 0).astype(np.uint8)

    buffer = BytesIO()
    Image.fromarray(rgba).save(buffer, format="PNG", optimize=True)
    image_uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    bounds = [lon_min, math.degrees(2 * math.atan(math.exp(y_min / EARTH_RADIUS_M)) - math.pi / 2),
              math.degrees(x_max / EARTH_RADIUS_M), lat_max]
    return image_uri, bounds, len(tiles), int((scores == 0).sum()), color_limit


@st.cache_data(ttl=3600, show_spinner=False)
def coarse_cells() -> pd.DataFrame:
    """10 km cells with their exact corners, for clicking anywhere on the France-wide map."""
    cells = query_frame(COARSE_SQL)
    cells["polygon"] = cell_polygons(cells["coarse_row"], cells["coarse_col"], CELL_M * COARSE_FACTOR)
    cells["label"] = "Around " + cells["main_city"].astype(str)
    cells["detail"] = (
        "10 km area, average score " + cells["average_score"].map("{:.1f}".format)
        + " · click to zoom here"
    )
    return cells


@st.cache_data(ttl=3600, show_spinner=False)
def communes() -> pd.DataFrame:
    frame = query_frame(COMMUNES_SQL)
    frame["search_key"] = frame["commune_name"].map(normalize_name)
    return frame


def zone_tiles(center_row: int, center_col: int) -> pd.DataFrame:
    """Clickable 1 km tiles within ZONE_RADIUS_KM of the selected tile."""
    span = ZONE_RADIUS_KM
    tiles = query_frame(
        ZONE_TILES_SQL,
        (center_row - span, center_row + span, center_col - span, center_col + span),
    )
    if tiles.empty:
        return tiles
    in_disc = (tiles["grid_row"] - center_row) ** 2 + (tiles["grid_col"] - center_col) ** 2 <= span ** 2
    return tiles.loc[in_disc].reset_index(drop=True)


def tile_details(row: int, col: int) -> pd.Series | None:
    tiles = query_frame(TILE_SQL, (row, col))
    return None if tiles.empty else tiles.iloc[0]


def write_browser_file(prefix: str, suffix: str, content: bytes) -> str:
    """Write content as survival_map/data/<prefix>-<hash><suffix> (once) and return its URL in the component."""
    name = f"{prefix}-{hashlib.sha1(content).hexdigest()[:16]}{suffix}"
    BROWSER_DATA_DIR.mkdir(exist_ok=True)
    target = BROWSER_DATA_DIR / name
    if not target.exists():
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(content)
        temporary.replace(target)
        for old in BROWSER_DATA_DIR.glob(f"{prefix}-*{suffix}"):   # older versions of the data
            if old != target:
                old.unlink(missing_ok=True)
    return f"data/{name}"


@st.cache_data(ttl=3600, show_spinner="Packing the 1 km tiles for the browser map...")
def browser_map_data() -> dict:
    """Every France tile in one compressed file, so that map B can hover and draw without Python.

    Layout (read by survival_map/survival-map.js), zlib-compressed: uint32 header length, header
    JSON, padding to 2 bytes, then one plane per field over the grid's bounding box (rows x cols
    cells): score x 10 (uint16, 65535 = no tile), commune index (uint16), population (uint16),
    water % (uint8), food % (uint8).
    """
    tiles = query_frame(BROWSER_GRID_SQL)
    names = communes()
    image_uri, bounds, _, _, color_limit = france_score_overlay()

    rows = tiles["grid_row"].to_numpy(dtype=np.int64)
    cols = tiles["grid_col"].to_numpy(dtype=np.int64)
    row0, col0 = int(rows.min()), int(cols.min())
    height, width = int(rows.max()) - row0 + 1, int(cols.max()) - col0 + 1
    cell = (rows - row0) * width + (cols - col0)

    def plane(values, dtype, fill):
        out = np.full(height * width, fill, dtype=dtype)
        out[cell] = values
        return out

    commune_index = pd.Index(names["commune_code"]).get_indexer(tiles["commune_code"])
    commune_index = np.where(commune_index < 0, NO_TILE, commune_index)
    planes = [
        plane(np.round(tiles["survivability_score"].to_numpy(dtype=np.float64) * 10), np.uint16, NO_TILE),
        plane(commune_index, np.uint16, NO_TILE),
        plane(np.clip(np.round(tiles["population"].to_numpy(dtype=np.float64)), 0, NO_TILE), np.uint16, 0),
        plane(np.round(tiles["water_score"].to_numpy(dtype=np.float64) * 100), np.uint8, 0),
        plane(np.round(tiles["food_score"].to_numpy(dtype=np.float64) * 100), np.uint8, 0),
    ]
    header = json.dumps({
        "row0": row0, "col0": col0, "rows": height, "cols": width, "color_limit": color_limit,
        "names": names["commune_name"].astype(str).tolist(),
        "deps": names["departement_code"].astype(str).tolist(),
    }, separators=(",", ":")).encode("utf-8")
    blob = struct.pack("<I", len(header)) + header
    blob += b"\0" * (len(blob) % 2)
    blob += b"".join(p.astype(p.dtype.newbyteorder("<")).tobytes() for p in planes)
    image = base64.b64decode(image_uri.split(",", 1)[1])
    return {
        "tiles_url": write_browser_file("tiles", ".bin", zlib.compress(blob, 6)),
        "overlay": {"url": write_browser_file("overlay", ".png", image), "bounds": bounds},
    }


# ---------------------------------------------------------------------------
# City search: accents, case, hyphens and "St" are ignored
# ---------------------------------------------------------------------------
def normalize_name(name: str) -> str:
    text = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode("ascii").lower()
    for char in "-'’.":
        text = text.replace(char, " ")
    words = ["saint" if w == "st" else "sainte" if w == "ste" else w for w in text.split()]
    return " ".join(words)


def search_communes(query: str, limit: int = 15) -> pd.DataFrame:
    key = normalize_name(query)
    if not key:
        return pd.DataFrame()
    table = communes()
    starts = table["search_key"].str.startswith(key)
    contains = table["search_key"].str.contains(key, regex=False)
    found = table.loc[starts | contains].copy()
    found["rank"] = (~found["search_key"].str.startswith(key)).astype(int)
    found["exact"] = (found["search_key"] != key).astype(int)
    return found.sort_values(["exact", "rank", "tile_count", "commune_name"],
                             ascending=[True, True, False, True]).head(limit)




# ---------------------------------------------------------------------------
# Map selection state
# ---------------------------------------------------------------------------
DEFAULT_CENTER = (4.8357, 45.7640)   # Lyon, place Bellecour
FRANCE_VIEW = {"longitude": 2.3, "latitude": 46.3, "zoom": 5.1}   # all of metropolitan France and Corsica
MAP_VERSIONS = {
    "a": "A · Streamlit map (pydeck)",
    "b": "B · In-browser map (deck.gl + MapLibre)",
}


def set_center(longitude: float, latitude: float, fly: bool = True) -> None:
    """Move the selected point. Map A zooms on it; map B flies there when fly is True."""
    st.session_state["center"] = (float(longitude), float(latitude))
    st.session_state["show_france"] = False
    if fly:
        st.session_state["fly_nonce"] = st.session_state.get("fly_nonce", 0) + 1


def apply_map_click() -> None:
    """Map A: read the last click (kept by Streamlit under the chart's key) and act on it once."""
    event = st.session_state.get("survival_map")
    objects = {}
    if event is not None:
        selection = event.get("selection", {}) if isinstance(event, dict) else getattr(event, "selection", {})
        objects = selection.get("objects", {}) or {}
    for layer_id in ("tiles", "coarse"):
        picked = objects.get(layer_id) or []
        if not picked:
            continue
        obj = picked[0]
        signature = (layer_id, obj.get("tile_id", obj.get("coarse_key")))
        if signature != st.session_state.get("last_click"):
            st.session_state["last_click"] = signature
            set_center(obj["longitude"], obj["latitude"])
        return


def apply_browser_click() -> None:
    """Map B: the component returns the clicked tile; the map itself does not move."""
    clicked = st.session_state.get("survival_map_b")
    if clicked and clicked.get("click") != st.session_state.get("last_browser_click"):
        st.session_state["last_browser_click"] = clicked["click"]
        set_center(clicked["longitude"], clicked["latitude"], fly=False)


def fmt_km(value) -> str:
    return "more than 5 km" if value is None or pd.isna(value) else f"≈ {value:.0f} km"


def render_tile_card(tile: pd.Series) -> None:
    st.subheader(f"{tile['city']} ({tile['departement_code']})")
    st.caption(f"1 km tile {int(tile['tile_id'])} · {tile['latitude']:.4f}, {tile['longitude']:.4f}")
    st.metric("Survivability score", f"{tile['survivability_score']:.1f} / 100")
    columns = st.columns(3)
    columns[0].metric("Water", f"{tile['water_score'] * 100:.0f} %")
    columns[1].metric("Food", f"{tile['food_score'] * 100:.0f} %")
    columns[2].metric("Zombie threat", f"{tile['zombie_threat'] * 100:.0f} %")
    st.write(
        f"Population: **{tile['population']:,.0f}** · nearest water: **{fmt_km(tile['nearest_water_km'])}** · "
        f"nearest fruit: **{fmt_km(tile['nearest_food_km'])}**"
    )
    if not tile["has_fruit_data_nearby"]:
        st.warning("No Falling Fruit record within 5 km: this is often missing data, not a lack of fruit.")


def render_recommendation(longitude: float, latitude: float, radius_km: int) -> pd.DataFrame:
    search_tiles = query_frame(RADIUS_NEIGHBORHOOD_SQL, (longitude, latitude, radius_km, radius_km))
    if search_tiles.empty:
        st.info(f"No modeled tile centers were found within {radius_km} km.")
        return search_tiles
    current_tile = search_tiles.loc[search_tiles["is_current_tile"]]
    best_tile = search_tiles.sort_values(["survivability_score", "distance_km"], ascending=[False, True]).iloc[0]
    if current_tile.empty:
        st.info("The selected point has no score in the France dataset.")
        st.write(
            f"Best modeled tile within {radius_km} km: **{best_tile['city']}**, "
            f"{best_tile['distance_km']:.1f} km away (score {best_tile['survivability_score']:.2f}/100)."
        )
    elif best_tile["survivability_score"] <= current_tile.iloc[0]["survivability_score"]:
        st.success(f"Stay: this tile has the highest score within {radius_km} km.")
    else:
        st.info(
            f"Flee to **{best_tile['city']}**, {best_tile['distance_km']:.1f} km away "
            f"(score {best_tile['survivability_score']:.2f}/100, the best within {radius_km} km)."
        )
    return search_tiles


def render_legend(color_limit: float, france_tile_count: int, zero_score_tiles: int) -> None:
    """One colour key for both maps (same colours as score_colors)."""
    stops = ", ".join(f"rgb({r:.0f},{g:.0f},{b:.0f})" for r, g, b in PALETTE[1:])
    slate = "rgb({:.0f},{:.0f},{:.0f})".format(*PALETTE[0])
    st.markdown(
        f"""<div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;font-size:0.85rem;margin:0 0 6px">
<span style="display:inline-flex;align-items:center;gap:6px">
<span style="width:16px;height:12px;border-radius:2px;background:{slate}"></span>0 ({zero_score_tiles:,} tiles)</span>
<span style="display:inline-flex;align-items:center;gap:6px">just above 0
<span style="width:180px;height:12px;border-radius:2px;background:linear-gradient(90deg,{stops})"></span>
{color_limit:.0f}+ / 100</span>
<span style="opacity:0.7">{france_tile_count:,} tiles of 1 km · green from the 95th percentile of positive scores</span>
</div>""",
        unsafe_allow_html=True,
    )


def render_map_a(center: tuple[float, float]) -> None:
    """Map A: pydeck inside Streamlit. Every click reruns the script and redraws the map."""
    image_uri, bounds, _, _, color_limit = france_score_overlay()
    center_row, center_col = grid_cell(*center)

    national = st.session_state.get("show_france", False)
    tiles = zone_tiles(center_row, center_col)
    layers = [
        pdk.Layer(
            "BitmapLayer",
            id="overlay",
            image=String(image_uri),
            bounds=bounds,
            opacity=0.85,
            # Smooth when zoomed out (the default mipmaps), sharp pixels when zoomed in
            textureParameters={"magFilter": "nearest"},
        ),
    ]

    coarse = coarse_cells()
    coarse = coarse.assign(coarse_key=coarse["coarse_row"] * 100000 + coarse["coarse_col"])
    layers.append(
        pdk.Layer(
            "PolygonLayer",
            id="coarse",
            data=coarse[["polygon", "coarse_key", "longitude", "latitude", "label", "detail"]],
            get_polygon="polygon",
            get_fill_color=[0, 0, 0, 1],      # invisible, but clickable
            stroked=False,
            pickable=True,
            auto_highlight=True,
            highlight_color=[255, 255, 255, 50],
        )
    )

    # The clickable 1 km tiles are only drawn when zoomed on the selected point
    if not tiles.empty and not national:
        colors = score_colors(tiles["survivability_score"].to_numpy(), color_limit)
        tiles = tiles.assign(
            polygon=cell_polygons(tiles["grid_row"], tiles["grid_col"], CELL_M),
            color=[[int(r), int(g), int(b), 235] for r, g, b in colors],
            label=tiles["city"] + " (" + tiles["departement_code"].astype(str) + ")",
            detail="Score " + tiles["survivability_score"].map("{:.1f}".format) + " · population "
            + tiles["population"].map("{:,.0f}".format),
        )
        is_selected = (tiles["grid_row"] == center_row) & (tiles["grid_col"] == center_col)
        layers.append(
            pdk.Layer(
                "PolygonLayer",
                id="tiles",
                data=tiles[["polygon", "color", "tile_id", "longitude", "latitude", "label", "detail"]],
                get_polygon="polygon",
                get_fill_color="color",
                get_line_color=[255, 255, 255, 70],
                line_width_min_pixels=0.5,
                pickable=True,
                auto_highlight=True,
                highlight_color=[255, 255, 255, 110],
            )
        )
        if is_selected.any():
            layers.append(
                pdk.Layer(
                    "PolygonLayer",
                    id="selected",
                    data=tiles.loc[is_selected, ["polygon"]],
                    get_polygon="polygon",
                    filled=False,
                    get_line_color=[25, 80, 220, 255],
                    line_width_min_pixels=3,
                )
            )

    view = pdk.ViewState(**FRANCE_VIEW) if national else pdk.ViewState(
        longitude=center[0], latitude=center[1], zoom=10.0
    )
    st.pydeck_chart(
        pdk.Deck(
            layers=layers,
            initial_view_state=view,
            # CARTO base map: needs no access token (Streamlit's default Mapbox style does)
            map_provider="carto",
            map_style=pdk.map_styles.CARTO_LIGHT,
            tooltip={"html": "<b>{label}</b><br/>{detail}"},
        ),
        use_container_width=True,
        height=MAP_HEIGHT,
        on_select="rerun",
        selection_mode="single-object",
        key="survival_map",
    )
    st.caption(
        f"Click a tile within {ZONE_RADIUS_KM} km of the selected point for its details, "
        "or anywhere else to move there. Each click reloads the map."
    )


def render_map_b(center: tuple[float, float]) -> None:
    """Map B: deck.gl + MapLibre in the browser. Hover and zoom never call Python; a click does."""
    files = browser_map_data()
    row, col = grid_cell(*center)
    nonce = st.session_state.get("fly_nonce", 0)
    browser_map(
        tiles_url=files["tiles_url"],
        overlay=files["overlay"],
        height=MAP_HEIGHT,
        selected={"row": row, "col": col},
        fly_to={"longitude": center[0], "latitude": center[1], "zoom": 10, "nonce": nonce} if nonce else None,
        key="survival_map_b",
        default=None,
    )
    st.caption(
        "Hover any 1 km tile for its score, scroll to zoom (exact squares from zoom 8.5), "
        "click a tile for its details below. FR button: back to all of France."
    )


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
st.set_page_config(page_title="The Walking Fed", layout="wide")

st.session_state.setdefault("center", DEFAULT_CENTER)
st.session_state.setdefault("show_france", False)
if "map_version" not in st.session_state:
    wanted = str(st.query_params.get("map", "a")).lower()
    st.session_state["map_version"] = MAP_VERSIONS.get(wanted, MAP_VERSIONS["a"])
# Clicks are applied before any widget is drawn, so that they can update the widgets below
apply_map_click()
apply_browser_click()

with st.sidebar:
    st.header("Find a place")
    query = st.text_input("Search a city", placeholder="e.g. Lyon, Béziers, St-Étienne")
    matches = search_communes(query) if query else pd.DataFrame()
    if query and matches.empty:
        st.caption("No commune matches this name.")
    elif not matches.empty:
        labels = [
            f"{row.commune_name} ({row.departement_code})"
            + ("" if pd.isna(row.average_score) else f" · average score {row.average_score:.1f}")
            for row in matches.itertuples()
        ]
        choice = st.selectbox("Matching communes", range(len(labels)), format_func=lambda i: labels[i])
        if st.button("Go to this commune", type="primary"):
            picked = matches.iloc[choice]
            set_center(picked["longitude"], picked["latitude"])
            st.session_state["last_click"] = None
            st.rerun()
    with st.expander("Coordinates"):
        with st.form("location-form"):
            longitude = st.number_input(
                "Longitude", min_value=-180.0, max_value=180.0,
                value=float(st.session_state["center"][0]), step=0.01, format="%.4f",
            )
            latitude = st.number_input(
                "Latitude", min_value=-90.0, max_value=90.0,
                value=float(st.session_state["center"][1]), step=0.01, format="%.4f",
            )
            if st.form_submit_button("Check this location"):
                set_center(longitude, latitude)
                st.session_state["last_click"] = None
                st.rerun()

    st.header("Map")
    version = st.radio("Map version", list(MAP_VERSIONS.values()), key="map_version")
    is_browser_map = version == MAP_VERSIONS["b"]
    st.query_params["map"] = "b" if is_browser_map else "a"
    if not is_browser_map:
        st.toggle("Show all of France", key="show_france")
    radius_km = st.slider("Search radius for the stay-or-flee advice (km)", min_value=1, max_value=100, value=10)

    st.header("Commune rankings")
    minimum_commune_tiles = st.slider("Minimum 1 km tiles in commune", min_value=1, max_value=25, value=5)
    minimum_commune_score = st.slider("Minimum average score", min_value=0.0, max_value=100.0, value=0.0, step=1.0)
    st.caption("Rankings show the 20 highest-scoring communes that match these filters.")
    if st.button("Refresh dashboard data"):
        query_frame.clear()
        france_score_overlay.clear()
        coarse_cells.clear()
        communes.clear()
        browser_map_data.clear()
        st.rerun()

st.title("The Walking Fed")
st.caption(
    "Explore the modelled forageable food, public drinking water, and population "
    "scores for metropolitan France. The survivability score is a heuristic, not "
    "a probability of survival."
)

try:
    ready = bool(query_frame(READY_SQL).iloc[0]["ready"])
except psycopg2.Error as error:
    st.error(f"Could not read dashboard data from PostgreSQL: {error}")
    st.stop()

if not ready:
    st.info("The dashboard tables are not ready yet. Run `walking_fed_pipeline` in Airflow first.")
    st.stop()

try:
    overview = query_frame(OVERVIEW_SQL).iloc[0]
except psycopg2.Error as error:
    st.error(f"Could not load the dashboard overview: {error}")
    st.stop()

if overview["tile_count"] == 0:
    st.info("No France tiles are available yet. Run `walking_fed_pipeline` in Airflow.")
    st.stop()

metric_columns = st.columns(3)
metric_columns[0].metric("Modeled tiles", f"{int(overview['tile_count']):,}")
metric_columns[1].metric("Average score", f"{overview['average_score']:.2f} / 100")
metric_columns[2].metric(
    "Tiles with a positive score",
    f"{int(overview['tiles_with_score']):,} ({overview['tiles_with_score'] / overview['tile_count']:.0%})",
)

location_tab, overview_tab = st.tabs(["Map", "Commune rankings"])

with location_tab:
    center = st.session_state["center"]
    try:
        _, _, france_tile_count, zero_score_tiles, color_limit = france_score_overlay()
        render_legend(color_limit, france_tile_count, zero_score_tiles)
        if is_browser_map:
            render_map_b(center)
        else:
            render_map_a(center)
    except psycopg2.Error as error:
        st.error(f"Could not load the map: {error}")

    card_column, advice_column = st.columns(2, gap="large")
    with card_column:
        row, col = grid_cell(*center)
        try:
            selected = tile_details(row, col)
        except psycopg2.Error as error:
            st.error(f"Could not load the selected tile: {error}")
            selected = None
        if selected is None:
            st.info("The selected point is not on a French 1 km tile (sea or abroad).")
        else:
            render_tile_card(selected)
    with advice_column:
        st.subheader("Stay or flee?")
        try:
            search_tiles = render_recommendation(center[0], center[1], radius_km)
        except psycopg2.Error as error:
            st.error(f"Could not load nearby tiles: {error}")
            search_tiles = pd.DataFrame()

    if not search_tiles.empty:
        top_tiles = search_tiles.sort_values(["survivability_score", "distance_km"], ascending=[False, True]).head(10)
        st.dataframe(
            top_tiles[["is_current_tile", "city", "population", "survivability_score", "distance_km",
                       "latitude", "longitude"]].rename(columns={
                "is_current_tile": "Selected tile",
                "city": "Commune",
                "population": "Population",
                "survivability_score": "Score / 100",
                "distance_km": "Center distance (km)",
                "latitude": "Latitude",
                "longitude": "Longitude",
            }),
            hide_index=True,
            use_container_width=True,
        )

with overview_tab:
    try:
        rankings = query_frame(COMMUNE_RANKINGS_SQL, (minimum_commune_tiles, minimum_commune_score))
    except psycopg2.Error as error:
        st.error(f"Could not load commune rankings: {error}")
        st.stop()
    if rankings.empty:
        st.info("No communes match the selected filters.")
    else:
        st.dataframe(
            rankings,
            hide_index=True,
            use_container_width=True,
            column_config={
                "commune": "Commune",
                "tile_count": st.column_config.NumberColumn("1 km tiles", format="%d"),
                "population": st.column_config.NumberColumn("Population", format="%d"),
                "average_score": st.column_config.NumberColumn("Average score", format="%.2f"),
            },
        )
