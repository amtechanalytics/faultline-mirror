{{ config(materialized='table') }}
{{ fl_union_relations([ref('stg_il'), ref('stg_tx'), ref('stg_ca')]) }}
