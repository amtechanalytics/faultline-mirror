{{ config(materialized='view') }}
select * from {{ ref('fct_provider_summary') }}
