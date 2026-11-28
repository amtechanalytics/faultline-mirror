select
    VendorID                         as operator,
    'green'                          as provider,
    lpep_pickup_datetime             as pickup_ts,
    lpep_dropoff_datetime            as dropoff_ts,
    PULocationID                     as pu_zone_id,
    DOLocationID                     as do_zone_id,
    trip_distance                    as trip_miles,
    payment_type,
    fare_amount                      as fare,
    tip_amount                       as tip,
    tolls_amount                     as tolls,
    congestion_surcharge             as congestion_fee,
    cbd_congestion_fee               as cbd_fee
from {{ source('raw', 'green') }}
