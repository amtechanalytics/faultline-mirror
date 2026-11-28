{{ config(materialized='table') }}
select
    t.*,
    pz.borough                       as pu_borough,
    pz.zone_name                     as pu_zone,
    dz.borough                       as do_borough
from {{ ref('int_trips') }} as t
left join {{ ref('stg_zones') }} as pz on t.pu_zone_id = pz.zone_id
left join {{ ref('stg_zones') }} as dz on t.do_zone_id = dz.zone_id
