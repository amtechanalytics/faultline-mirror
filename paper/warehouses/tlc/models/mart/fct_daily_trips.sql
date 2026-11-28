{{ config(materialized='table') }}
select
    date_trunc('day', pickup_ts)::date          as trip_date,
    provider,
    operator,
    pu_borough,
    count(*)                                     as trips,
    sum(trip_miles)                              as miles,
    sum(fare)                                    as fare_total,
    sum(tip)                                     as tip_total,
    sum(coalesce(congestion_fee, 0))             as congestion_total,
    sum(coalesce(airport_fee, 0))                as airport_total,
    sum(coalesce(cbd_fee, 0))                    as cbd_total
from {{ ref('int_trips_zoned') }}
group by 1, 2, 3, 4
