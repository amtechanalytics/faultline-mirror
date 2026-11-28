{{ config(materialized='table') }}
select
    npi,
    last_name,
    first_name,
    state,
    provider_type,
    count(distinct hcpcs)                         as distinct_codes,
    sum(services)                                 as services,
    sum(services * avg_payment)                   as payment_total
from {{ ref('int_services') }}
group by 1, 2, 3, 4, 5
