-- Dashboard search: one row per commune, with where to centre the map and its score summary.
-- Communes too small to hold a tile centre keep their own point (tile_count = 0).
with scores as (
    select
        commune_code,
        count(*) as tile_count,
        round(sum(population)::numeric)::bigint as population,
        round(avg(survivability_score)::numeric, 2)::double precision as average_score,
        max(survivability_score) as best_score
    from {{ ref('gold_tile_scores') }}
    group by commune_code
)

select
    c.commune_code,
    c.commune_name,
    c.departement_code,
    ST_X(ST_PointOnSurface(c.geom)) as longitude,
    ST_Y(ST_PointOnSurface(c.geom)) as latitude,
    coalesce(s.tile_count, 0) as tile_count,
    s.population,
    s.average_score,
    s.best_score
from {{ ref('silver_communes') }} c
left join scores s using (commune_code)
