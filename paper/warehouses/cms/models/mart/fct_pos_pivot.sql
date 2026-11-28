{{ config(materialized='table') }}
-- static pivot by place of service
select
    provider_type,
    sum(case when place_of_service = 'F' then services end)   as facility_services,
    sum(case when place_of_service = 'O' then services end)   as office_services,
    avg(avg_charge)                                            as mean_charge
from {{ ref('int_services') }}
group by 1
