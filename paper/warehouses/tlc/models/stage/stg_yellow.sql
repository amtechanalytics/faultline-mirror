select
    VendorID                         as operator,
    'yellow'                         as provider,
    tpep_pickup_datetime             as pickup_ts,
    tpep_dropoff_datetime            as dropoff_ts,
    PULocationID                     as pu_zone_id,
    DOLocationID                     as do_zone_id,
    trip_distance                    as trip_miles,
    payment_type,
    fare_amount                      as fare,
    tip_amount                       as tip,
    tolls_amount                     as tolls,
    congestion_surcharge             as congestion_fee,
    Airport_fee                      as airport_fee,
    cbd_congestion_fee               as cbd_fee
from {{ source('raw', 'yellow') }}
