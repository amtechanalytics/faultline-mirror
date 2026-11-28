{{ config(materialized='table') }}
-- static pivot: one column per provider and fee
select
    date_trunc('month', pickup_ts)::date                                        as trip_month,
    sum(case when provider = 'yellow' then fare end)                            as yellow_fare,
    sum(case when provider = 'green'  then fare end)                            as green_fare,
    sum(case when provider = 'fhvhv'  then fare end)                            as fhvhv_fare,
    sum(case when payment_type = 1 then tip end)                                as card_tips,
    sum(case when payment_type = 2 then fare end)                               as cash_fares,
    sum(coalesce(cbd_fee, 0))                                                   as cbd_total
from {{ ref('int_trips_zoned') }}
group by 1
