{{ config(materialized='view') }}
select
    trip_date,
    provider,
    operator,
    pu_borough,
    trips,
    fare_total,
    tip_total,
    case when miles > 0 then fare_total / miles end    as fare_per_mile
from {{ ref('fct_daily_trips') }}
