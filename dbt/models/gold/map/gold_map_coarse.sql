-- Dashboard map: a 10 x 10 km grid over the 1 km tiles (about 6,000 cells).
-- Light enough to be clickable on the France-wide map: clicking a cell moves the active zone there.
select
    floor(grid_row / 10.0)::int as coarse_row,
    floor(grid_col / 10.0)::int as coarse_col,
    count(*) as tile_count,
    round(sum(population)::numeric)::bigint as population,
    round(avg(survivability_score)::numeric, 2)::double precision as average_score,
    max(survivability_score) as best_score,
    avg(longitude) as longitude,
    avg(latitude) as latitude,
    mode() within group (order by city) as main_city
from {{ ref('gold_tile_scores') }}
group by 1, 2
