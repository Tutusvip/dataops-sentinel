{{ config(alias='dim_customer') }}
select id, name from {{ source('raw', 'customers') }}
