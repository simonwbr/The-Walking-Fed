{{ config(indexes=[{'columns': ['tile_id'], 'unique': True}, {'columns': ['grid_row', 'grid_col']}]) }}

-- Survivability score of every 1 km tile, with its parts (one row per tile).
-- dim_tiles takes survivability_score from here; the dashboard shows the parts.
--
-- Walking distance: a resource counts for every tile whose centre is within access_radius_km,
-- weighted by exp(-distance / access_decay_km). Each tile with resources spreads them to its
-- neighbours (tile_id +/- 1 per column, +/- 1,000,000 per row), so only the ~25,000 tiles
-- that hold resources are expanded, never all tiles against all tiles.
-- Distances are between tile centres on the 1 km grid.
--
-- Score = 100 x water x (food_base_share + (1 - food_base_share) x food) x (1 - zombie threat):
-- water is required, food is a bonus, and more inhabitants means more zombies.
{% set fw = var('fruit_quality_weights') %}
{% set ww = var('water_quality_weights') %}
{% set cell_km = var('cell_size') / 1000 %}
{% set radius_cells = (var('access_radius_km') / cell_km) | int %}

with food_sources as (
    select
        f.tile_id,
        sum(case r.quality when 'good' then {{ fw['good'] }} when 'medium' then {{ fw['medium'] }}
                           else {{ fw['bad'] }} end) as points
    from {{ ref('fact_fruit') }} f
    join {{ ref('dim_fruit_resource') }} r using (fruit_resource_id)
    group by f.tile_id
),

water_sources as (
    select
        f.tile_id,
        sum(case r.quality when 'good' then {{ ww['good'] }} when 'medium' then {{ ww['medium'] }}
                           else {{ ww['bad'] }} end) as points
    from {{ ref('fact_water') }} f
    join {{ ref('dim_water_resource') }} r using (water_resource_id)
    group by f.tile_id
),

offsets as (
    -- Every tile offset within the walking radius (a disc of tiles), with its distance in km
    select
        dr,
        dc,
        sqrt(dr * dr + dc * dc) * {{ cell_km }} as distance_km
    from generate_series(-{{ radius_cells }}, {{ radius_cells }}) as dr,
         generate_series(-{{ radius_cells }}, {{ radius_cells }}) as dc
    where dr * dr + dc * dc <= {{ radius_cells * radius_cells }}
),

food_access as (
    select
        s.tile_id + o.dr * 1000000 + o.dc as tile_id,
        sum(s.points * exp(-o.distance_km / {{ var('access_decay_km') }})) as access,
        min(o.distance_km) as nearest_km
    from food_sources s
    cross join offsets o
    group by 1
),

water_access as (
    select
        s.tile_id + o.dr * 1000000 + o.dc as tile_id,
        sum(s.points * exp(-o.distance_km / {{ var('access_decay_km') }})) as access,
        min(o.distance_km) as nearest_km
    from water_sources s
    cross join offsets o
    group by 1
),

parts as (
    select
        t.tile_id,
        t.grid_row,
        t.grid_col,
        t.longitude,
        t.latitude,
        t.commune_code,
        t.commune_name as city,
        t.departement_code,
        t.country,
        t.population,
        coalesce(fa.access, 0) as food_access,
        coalesce(wa.access, 0) as water_access,
        fa.nearest_km as nearest_food_km,
        wa.nearest_km as nearest_water_km,
        -- Each part grows with the amount and tends to 1 (x / (x + half) = 0.5 when x = half)
        coalesce(fa.access, 0) / (coalesce(fa.access, 0) + {{ var('food_half_saturation') }}) as food_score,
        coalesce(wa.access, 0) / (coalesce(wa.access, 0) + {{ var('water_half_saturation') }}) as water_score,
        t.population / (t.population + {{ var('zombie_half_population') }}) as zombie_threat
    from {{ ref('silver_tiles') }} t
    left join food_access fa on fa.tile_id = t.tile_id
    left join water_access wa on wa.tile_id = t.tile_id
)

select
    *,
    -- Falling Fruit only covers some areas: no fruit within walking distance may mean "no data"
    nearest_food_km is not null as has_fruit_data_nearby,
    round((100 * water_score
                * ({{ var('food_base_share') }} + (1 - {{ var('food_base_share') }}) * food_score)
                * (1 - zombie_threat))::numeric, 2)::double precision as survivability_score
from parts
