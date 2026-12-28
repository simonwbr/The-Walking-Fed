"""Streamlit dashboard for exploring The Walking Fed's France survivability model."""

from contextlib import closing
import base64
from io import BytesIO
import math
import os

import numpy as np
import pandas as pd
from PIL import Image, ImageFilter
import psycopg2
import pydeck as pdk
import streamlit as st
from pydeck.types import String

READY_SQL = """
SELECT to_regclass('gold.dim_tiles') IS NOT NULL
   AND to_regclass('silver.silver_tiles') IS NOT NULL AS ready
"""

OVERVIEW_SQL = """
SELECT
    COUNT(*) AS tile_count,
    COUNT(*) FILTER (WHERE survivability_score > 0) AS tiles_with_food_and_water,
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

FRANCE_SCORE_TILES_SQL = """
SELECT
    ST_XMin(mercator.geom) AS min_x,
    ST_XMax(mercator.geom) AS max_x,
    ST_YMin(mercator.geom) AS min_y,
    ST_YMax(mercator.geom) AS max_y,
    score.survivability_score
FROM silver.silver_tiles AS tile
JOIN gold.dim_tiles AS score
  ON score.tile_id = tile.tile_id
CROSS JOIN LATERAL (
    SELECT ST_Transform(tile.geom, 3857) AS geom
) AS mercator
WHERE score.country = 'France'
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


@st.cache_data(ttl=3600, show_spinner="Preparing the France-wide score overlay...")
def france_score_raster() -> tuple[str, list[float], int, int, float]:
    tiles = query_frame(FRANCE_SCORE_TILES_SQL)
    if tiles.empty:
        raise ValueError("No France tile scores are available for the map overlay.")

    earth_radius_m = 6_378_137.0
    pixel_size_m = 1_000.0
    tile_min_x = tiles["min_x"].to_numpy(dtype=np.float64)
    tile_max_x = tiles["max_x"].to_numpy(dtype=np.float64)
    tile_min_y = tiles["min_y"].to_numpy(dtype=np.float64)
    tile_max_y = tiles["max_y"].to_numpy(dtype=np.float64)
    min_x = math.floor(tile_min_x.min() / pixel_size_m) * pixel_size_m
    max_x = math.ceil(tile_max_x.max() / pixel_size_m) * pixel_size_m
    min_y = math.floor(tile_min_y.min() / pixel_size_m) * pixel_size_m
    max_y = math.ceil(tile_max_y.max() / pixel_size_m) * pixel_size_m
    width = max(1, int((max_x - min_x) / pixel_size_m))
    height = max(1, int((max_y - min_y) / pixel_size_m))

    column_starts = np.floor((tile_min_x - min_x) / pixel_size_m).astype(np.int32)
    column_ends = (
        np.ceil((tile_max_x - min_x) / pixel_size_m).astype(np.int32) - 1
    )
    row_starts = np.floor((max_y - tile_max_y) / pixel_size_m).astype(np.int32)
    row_ends = (
        np.ceil((max_y - tile_min_y) / pixel_size_m).astype(np.int32) - 1
    )
    column_starts = np.clip(column_starts, 0, width - 1)
    column_ends = np.clip(column_ends, 0, width - 1)
    row_starts = np.clip(row_starts, 0, height - 1)
    row_ends = np.clip(row_ends, 0, height - 1)
    flat_size = width * height
    scores = np.clip(tiles["survivability_score"].to_numpy(dtype=np.float64), 0, 100)
    positive_scores = scores[scores > 0]
    color_limit = (
        float(np.percentile(positive_scores, 95))
        if positive_scores.size
        else 1.0
    )
    score_sums = np.zeros(flat_size, dtype=np.float64)
    tile_counts = np.zeros(flat_size, dtype=np.uint16)
    max_row_span = int((row_ends - row_starts).max()) + 1
    max_column_span = int((column_ends - column_starts).max()) + 1
    for row_offset in range(max_row_span):
        rows = row_starts + row_offset
        for column_offset in range(max_column_span):
            columns = column_starts + column_offset
            included = (rows <= row_ends) & (columns <= column_ends)
            flat_indices = rows[included] * width + columns[included]
            score_sums += np.bincount(
                flat_indices,
                weights=scores[included],
                minlength=flat_size,
            )
            tile_counts += np.bincount(
                flat_indices,
                minlength=flat_size,
            ).astype(np.uint16)
    score_grid = np.divide(
        score_sums,
        tile_counts,
        out=np.zeros(flat_size, dtype=np.float64),
        where=tile_counts > 0,
    ).reshape(height, width)
    occupied = (tile_counts > 0).reshape(height, width)

    score_pixels = np.rint(
        np.clip(score_grid / color_limit, 0, 1) * 255
    ).astype(np.uint8)
    score_blur = np.asarray(
        Image.fromarray(score_pixels).filter(ImageFilter.GaussianBlur(radius=1.5)),
        dtype=np.float32,
    )
    coverage_alpha = np.asarray(
        Image.fromarray(occupied.astype(np.uint8) * 255).filter(
            ImageFilter.GaussianBlur(radius=1.5)
        ),
        dtype=np.uint8,
    )
    mask_fraction = coverage_alpha.astype(np.float32) / 255.0
    score_blur = np.divide(
        score_blur,
        mask_fraction,
        out=np.zeros_like(score_blur),
        where=mask_fraction > 0,
    )
    normalized_scores = np.clip(score_blur / 255.0, 0, 1)
    color_intensity = np.power(normalized_scores, 0.65)
    colors = np.array(
        [
            [64, 82, 102],
            [215, 48, 39],
            [252, 141, 89],
            [254, 224, 139],
            [145, 207, 96],
            [26, 152, 80],
        ],
        dtype=np.float32,
    )
    scale = color_intensity * (len(colors) - 1)
    lower = np.floor(scale).astype(np.int32)
    upper = np.minimum(lower + 1, len(colors) - 1)
    fraction = (scale - lower)[..., np.newaxis]
    rgb = (
        colors[lower] * (1.0 - fraction) + colors[upper] * fraction
    ).astype(np.uint8)
    alpha = np.rint(
        coverage_alpha.astype(np.float32)
        * (0.5 + 0.5 * np.power(normalized_scores, 0.4))
    ).astype(np.uint8)
    rgba = np.dstack((rgb, alpha))

    image_buffer = BytesIO()
    Image.fromarray(rgba).save(image_buffer, format="PNG", optimize=True)
    image_data = base64.b64encode(image_buffer.getvalue()).decode("ascii")
    image_uri = f"data:image/png;base64,{image_data}"

    def mercator_y_to_latitude(y: float) -> float:
        return math.degrees(2.0 * math.atan(math.exp(y / earth_radius_m)) - math.pi / 2.0)

    bounds = [
        math.degrees(min_x / earth_radius_m),
        mercator_y_to_latitude(min_y),
        math.degrees(max_x / earth_radius_m),
        mercator_y_to_latitude(max_y),
    ]
    return (
        image_uri,
        bounds,
        len(tiles),
        int((tiles["survivability_score"] == 0).sum()),
        color_limit,
    )


def render_neighborhood(longitude: float, latitude: float, radius_km: int) -> None:
    search_tiles = query_frame(
        RADIUS_NEIGHBORHOOD_SQL,
        (longitude, latitude, radius_km, radius_km),
    )

    current_tile = search_tiles.loc[search_tiles["is_current_tile"]]
    if search_tiles.empty:
        st.info(f"No modeled tile centers were found within {radius_km} km.")
    else:
        best_tile = search_tiles.sort_values(
            ["survivability_score", "distance_km"],
            ascending=[False, True],
        ).iloc[0]
        if current_tile.empty:
            st.info("The selected tile has no score in the France dataset.")
            st.write(
                f"Best modeled tile within {radius_km} km: **{best_tile['city']}**, "
                f"{best_tile['distance_km']:.1f} km away "
                f"(score {best_tile['survivability_score']:.2f}/100)."
            )
        elif best_tile["survivability_score"] <= current_tile.iloc[0]["survivability_score"]:
            st.success(f"Stay: this tile has the highest score within {radius_km} km.")
        else:
            st.info(
                f"Best score within {radius_km} km: **{best_tile['city']}**, "
                f"{best_tile['distance_km']:.1f} km away "
                f"(score {best_tile['survivability_score']:.2f}/100)."
            )

    (
        image_uri,
        bounds,
        france_tile_count,
        zero_score_tiles,
        color_limit,
    ) = france_score_raster()
    score_raster = pdk.Layer(
        "BitmapLayer",
        image=String(image_uri),
        bounds=bounds,
        opacity=0.82,
    )
    marker_data = current_tile[["longitude", "latitude"]]
    if marker_data.empty:
        marker_data = pd.DataFrame([{"longitude": longitude, "latitude": latitude}])
    marker = pdk.Layer(
        "ScatterplotLayer",
        data=marker_data,
        get_position="[longitude, latitude]",
        get_fill_color=[25, 80, 220, 240],
        get_line_color=[255, 255, 255, 255],
        get_radius=120,
        line_width_min_pixels=1,
    )
    deck = pdk.Deck(
        layers=[score_raster, marker],
        initial_view_state=pdk.ViewState(
            longitude=longitude,
            latitude=latitude,
            zoom=max(6.0, min(13.0, 13.0 - math.log2(radius_km))),
        ),
    )
    st.pydeck_chart(deck, use_container_width=True)
    st.caption(
        f"France-wide overlay: {france_tile_count:,} modeled tiles "
        f"({zero_score_tiles:,} zero-score tiles included); "
        f"{len(search_tiles):,} within {radius_km} km. "
        "Distances are straight-line, center-to-center (not travel routes). "
        "The overlay is smoothed at the 1 km source resolution. Zero-score tiles use a subdued slate tone; "
        f"positive scores use a contrast-enhanced red-to-green scale reaching green at "
        f"the positive 95th percentile ({color_limit:.1f}/100). "
        "The blue marker is the selected location."
    )
    if not search_tiles.empty:
        top_tiles = search_tiles.sort_values(
            ["survivability_score", "distance_km"],
            ascending=[False, True],
        ).head(10)
        st.dataframe(
            top_tiles[
                [
                    "is_current_tile",
                    "city",
                    "population",
                    "survivability_score",
                    "distance_km",
                    "latitude",
                    "longitude",
                ]
            ].rename(
                columns={
                    "is_current_tile": "Selected tile",
                    "city": "Commune",
                    "population": "Population",
                    "survivability_score": "Score / 100",
                    "distance_km": "Center distance (km)",
                    "latitude": "Latitude",
                    "longitude": "Longitude",
                }
            ),
            hide_index=True,
            use_container_width=True,
        )


st.set_page_config(page_title="The Walking Fed", layout="wide")
st.title("The Walking Fed")
st.caption(
    "Explore the modelled forageable food, public drinking water, and population "
    "scores for metropolitan France. The survivability score is a heuristic, not "
    "a probability of survival."
)

with st.sidebar:
    st.header("Filters")
    minimum_commune_tiles = st.slider(
        "Minimum 1 km tiles in commune",
        min_value=1,
        max_value=25,
        value=5,
    )
    minimum_commune_score = st.slider(
        "Minimum average score",
        min_value=0.0,
        max_value=100.0,
        value=0.0,
        step=1.0,
    )
    st.caption("Rankings show the 20 highest-scoring communes that match these filters.")
    if st.button("Refresh dashboard data"):
        query_frame.clear()
        france_score_raster.clear()
        st.rerun()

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
    "Tiles with food and water",
    f"{int(overview['tiles_with_food_and_water']):,}",
)

overview_tab, location_tab = st.tabs(["Commune rankings", "Check a location"])
with overview_tab:
    try:
        rankings = query_frame(
            COMMUNE_RANKINGS_SQL,
            (minimum_commune_tiles, minimum_commune_score),
        )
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

with location_tab:
    st.write(
        "Compare the selected 1 km tile with modeled tile centers within a chosen radius. "
        "Distances are straight-line, center-to-center—not travel routes."
    )
    with st.form("location-form"):
        coordinate_columns = st.columns(2)
        longitude = coordinate_columns[0].number_input(
            "Longitude",
            min_value=-180.0,
            max_value=180.0,
            value=4.8357,
            step=0.01,
            format="%.4f",
        )
        latitude = coordinate_columns[1].number_input(
            "Latitude",
            min_value=-90.0,
            max_value=90.0,
            value=45.7640,
            step=0.01,
            format="%.4f",
        )
        radius_km = st.slider(
            "Search radius (km)",
            min_value=1,
            max_value=100,
            value=10,
        )
        st.form_submit_button("Check this location")

    try:
        render_neighborhood(longitude, latitude, radius_km)
    except psycopg2.Error as error:
        st.error(f"Could not load nearby tiles: {error}")
