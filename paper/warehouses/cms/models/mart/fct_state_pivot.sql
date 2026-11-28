{{ config(materialized='table') }}
-- dynamic pivot: one column per state present at build time
select
    provider_type,
    {{ fl_pivot('state', ref('int_services'), 'sum(services)', 'srv') }}
from {{ ref('int_services') }}
group by provider_type
