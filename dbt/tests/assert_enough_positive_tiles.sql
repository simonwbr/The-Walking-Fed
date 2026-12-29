-- Warns when too few tiles get a positive score (the old score left 99.7 % of France at 0).
{{ config(severity='warn') }}

select
    count(*) filter (where survivability_score > 0)::float / count(*) as positive_share
from {{ ref('gold_tile_scores') }}
having count(*) filter (where survivability_score > 0)::float / count(*) < {{ var('min_positive_tile_share') }}
