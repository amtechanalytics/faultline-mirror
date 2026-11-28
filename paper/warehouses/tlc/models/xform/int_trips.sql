{{ config(materialized='table') }}
-- union by name across the four providers (columns missing in one provider are NULL there)
{{ fl_union_relations([ref('stg_yellow'), ref('stg_green'), ref('stg_fhv'), ref('stg_fhvhv')]) }}
