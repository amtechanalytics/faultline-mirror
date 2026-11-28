{{ config(materialized='table') }}
-- dynamic pivot: one column per operator value present at build time
select
    pu_borough,
    {{ fl_pivot('operator', ref('int_trips_zoned'), 'count(*)', 'trips') }}
from {{ ref('int_trips_zoned') }}
group by pu_borough
