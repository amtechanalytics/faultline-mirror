{{ config(materialized='view') }}
select * from {{ ref('int_trips_zoned') }}
