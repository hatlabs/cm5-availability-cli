# ERPNext MPN Data Population

One-time data task: populate the standard `default_manufacturer_part_no` field on
each `SOM-CM5*` Item record with its Raspberry Pi SC stock code.

Performed on 2026-05-14.

## Mapping

SC codes were discovered by querying the Digikey Product Information API and the
Mouser Search API with each variant's CM5 product code, then reading the
`ManufacturerProductNumber` (Digikey) / `ManufacturerPartNumber` (Mouser) field
from the Raspberry Pi result.

| ERPNext item   | CM5 product code | SC stock code | Configuration              |
|----------------|------------------|---------------|----------------------------|
| SOM-CM5102032  | CM5102032        | **SC1589**    | 2GB RAM / 32GB eMMC        |
| SOM-CM5104000  | CM5104000        | **SC1592**    | 4GB RAM / 0GB eMMC         |
| SOM-CM5104032  | CM5104032        | **SC1595**    | 4GB RAM / 32GB eMMC        |
| SOM-CM5108000  | CM5108000        | **SC1598**    | 8GB RAM / 0GB eMMC         |
| SOM-CM5108032  | CM5108032        | **SC1601**    | 8GB RAM / 32GB eMMC        |
| SOM-CM5108064  | CM5108064        | **SC1602**    | 8GB RAM / 64GB eMMC        |
| SOM-CM5116000  | CM5116000        | **SC1604**    | 16GB RAM / 0GB eMMC        |
| SOM-CM5116016  | CM5116016        | **SC1606**    | 16GB RAM / 16GB eMMC       |

## Procedure

For each row above, the following `erpnext-cli` command was run from the
`hatlabs/ops` workspace:

```bash
.venv/bin/erpnext-cli --json document update "Item" "<SOM-CMx-code>" \
    -d '{"default_manufacturer_part_no": "<SC-code>"}'
```

## Verification

After population, running `.venv/bin/cm5-availability-cli --distributors mouser,digikey`
returned a schema-valid envelope with all 8 items showing `mpn_status: "ok"` and
non-empty `distributors` maps. `summary.mouser` and `summary.digikey` both reported
`ok`.

## Re-running

If Raspberry Pi reissues an SC code or a new CM5 variant is introduced in ERPNext,
the discovery + update procedure can be re-run. The discovery is in
`docs/data-population.md` (this file) as the prose record; the actual mappings live
in `default_manufacturer_part_no` on the ERPNext Item records and are the source of
truth at runtime.

## Field Ownership Note

`default_manufacturer_part_no` is a **standard ERPNext field** also used by other
workflows (Purchase Order autofill, supplier-quotation imports, Item-Manufacturer
mapping). If another workflow ever overwrites it with a non-conforming value,
`cm5-availability-cli` will surface that item with
`mpn_status: "malformed_mpn"` rather than making a bad API call — so the corruption
is loud, not silent. No other workflow is currently observed to write this field
on CM5 items.
