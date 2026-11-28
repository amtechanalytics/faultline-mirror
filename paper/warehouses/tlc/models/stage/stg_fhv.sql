-- pass-through staging: every feed column flows downstream, plus the canonical names
select
    'fhv'                            as provider,
    'FHV'                            as operator,
    pickup_datetime                  as pickup_ts,
    dropOff_datetime                 as dropoff_ts,
    PUlocationID                     as pu_zone_id,
    DOlocationID                     as do_zone_id,
    dispatching_base_num             as base_num,
    f.*
from {{ source('raw', 'fhv') }} as f
