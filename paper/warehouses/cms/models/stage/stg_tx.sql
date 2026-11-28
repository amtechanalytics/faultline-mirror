-- pass-through staging for the positional feed
select
    Rndrng_NPI                       as npi,
    Rndrng_Prvdr_Last_Org_Name       as last_name,
    Rndrng_Prvdr_First_Name          as first_name,
    Rndrng_Prvdr_State_Abrvtn        as state,
    Rndrng_Prvdr_Type                as provider_type,
    HCPCS_Cd                         as hcpcs,
    Place_Of_Srvc                    as place_of_service,
    Tot_Benes                        as beneficiaries,
    Tot_Srvcs                        as services,
    Avg_Sbmtd_Chrg                   as avg_charge,
    Avg_Mdcr_Pymt_Amt                as avg_payment,
    t.*
from {{ source('raw', 'tx') }} as t
