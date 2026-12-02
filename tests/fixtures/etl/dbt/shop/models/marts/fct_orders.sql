{{ config(materialized='incremental', unique_key='id') }}
{# incremental fact #}
select o.id, o.total, c.name, {{ var('x') }} as x
from {{ ref('stg_orders') }} o
join {{ source('raw', 'customers') }} c on c.id = o.customer_id
{% if is_incremental() %}
where o.id > (select max(id) from {{ this }})
{% endif %}
