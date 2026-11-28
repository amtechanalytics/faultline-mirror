-- pass-through staging: every feed column flows downstream, plus the canonical names
select
    hvfhs_license_num                as operator,
    'fhvhv'                          as provider,
    pickup_datetime                  as pickup_ts,
    dropoff_datetime                 as dropoff_ts,
    PULocationID                     as pu_zone_id,
    DOLocationID                     as do_zone_id,
    base_passenger_fare              as fare,
    tips                             as tip,
    congestion_surcharge             as congestion_fee,
    cbd_congestion_fee               as cbd_fee,
    dispatching_base_num             as base_num,
    h.*
from {{ source('raw', 'fhvhv') }} as h
