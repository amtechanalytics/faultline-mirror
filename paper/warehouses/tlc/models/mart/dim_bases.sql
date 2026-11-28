{{ config(materialized='table') }}
select
    base_num,
    provider,
    count(*)                         as trips,
    sum(fare)                        as fare_total
from {{ ref('int_trips_zoned') }}
where base_num is not null
group by 1, 2
