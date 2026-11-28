{{ config(materialized='view') }}
select
    provider_type,
    state,
    sum(payment_total)                            as payment_total,
    sum(services)                                 as services,
    case when sum(services) > 0 then sum(payment_total) / sum(services) end as payment_per_service
from {{ ref('fct_provider_summary') }}
group by 1, 2
