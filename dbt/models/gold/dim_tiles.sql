{{ config(indexes=[{'columns': ['tile_id']}]) }}

-- DIM_TILES: one row per 1 km tile of metropolitan France, SCD type 1.
-- Binds the two fact tables and carries the precomputed survivability score.
-- The score and its parts are computed in gold_tile_scores (walking-distance access to food and water).

select
    tile_id,
    latitude,
    longitude,
    city,
    country,
    population,
    survivability_score
from {{ ref('gold_tile_scores') }}
