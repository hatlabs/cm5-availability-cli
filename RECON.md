# Distributor API Reconnaissance

Captures the findings that shape Unit 4 (Mouser, Farnell) and Unit 5 (Digikey)
implementation. Live API behavior verifications will be appended during those units.

## Web Recon (Public Product Pages — 2026-05-14)

Verified via Playwright against the three distributors' Finnish storefronts using
a known good test pair: **`SC1604` ↔ `CM5116000`** (Raspberry Pi CM5, 16GB RAM,
0GB eMMC, wireless).

### Mouser (mouser.fi)

- Search by either `SC1604` or `CM5116000` lands on the same product row.
- `manufacturer_part_no` is the **SC code** (`SC1604`). Mouser SKU: `358-SC1604`.
- Currency: **EUR native** on `mouser.fi`.
- Stock & price visible in search-row data attributes (`data-mfrpartnumber`,
  `data-partnumber`, `data-stockstatus`) and row text.
- Bot protection: DataDome challenge on direct HTTP fetches. Public-API path
  (Search API V2) bypasses this — see API recon below.

### Digikey (digikey.fi)

- Search auto-redirects to the product detail page on exact MPN match.
- URL pattern: `/en/products/detail/<manufacturer>/<MPN>/<digikey-id>`
- `manufacturer_part_no` is the **SC code** (`SC1604`). Digikey SKU: `2648-SC1604-ND`.
- Currency: **EUR native** on `digikey.fi`.
- Stock & price exposed via stable `data-testid` attributes
  (`in-stock-title`, `price-procurement`, `std-lead-time`, `product-info`).
- Lead time is **free-text only** ("Manufacturer Standard Lead Time 26 Weeks");
  no structured replenishment date is exposed.
- Bot protection: Akamai 403 on plain `httpx` and `curl-cffi`.

### Farnell (fi.farnell.com)

- Search auto-redirects to the product detail page on exact MPN match.
- URL pattern: `/<manufacturer>/<MPN>/<slug>/dp/<sku>`
- `mpn` is the **CM5 product code** (`CM5116000`), **not the SC code**.
  Farnell SKU: `4575893`. This differs from Mouser and Digikey.
- Currency: **EUR native** on `fi.farnell.com` (Farnell may quote GBP on other
  storefronts; per-row currency detection from response).
- Stock & price exposed in Schema.org JSON-LD (`AggregateOffer` with
  `inventoryLevel`, `price`, `availability`).
- List price vs web price: JSON-LD reports `320.73 €`, visible page also shows
  `255,56 €` — two prices exist. **Decide which is canonical at API recon**;
  likely the API returns one of these explicitly.
- Lead time not exposed pre-checkout ("calculated at checkout").
- Bot protection: Akamai 403 on plain `httpx` and `curl-cffi`.

### Resolved Decisions

- **Search, don't exact-match.** All three sites accept both SC and CM5 forms in
  free-text search. Each distributor client searches; the canonical value stored
  in ERPNext `default_manufacturer_part_no` is the SC code (universal short form).
- **`replenishment_date` is permanently `null`** for v1; only `lead_time` (string)
  is populated.
- **Bot protection rules out direct page scraping** — official APIs are required
  for production reliability.

## API Recon (Pending)

To be filled during Unit 4 (Mouser, Farnell) and Unit 5 (Digikey) implementation.
Verify per distributor:

- Authentication flow + key handling
- Search-by-MPN endpoint signature and exact field names
  (`manufacturerPartNumber` vs `mfrpartnumber` etc.)
- Stock-quantity field (`AvailabilityInStock`, `inventoryLevel`, etc.)
- Price field with currency
- Lead-time / replenishment-date fields (structured vs free-text)
- Product-detail-page URL field
- Rate-limit terms (per minute, per day) — affects Phase 2 cadence
- Currency returned by Mouser API (EUR via `mouser.fi` endpoint vs USD globally)

### Credential Status (2026-05-14)

| Distributor | Env vars | Status |
|---|---|---|
| Mouser | `MOUSER_API_APP_NAME`, `MOUSER_API_KEY` | Acquired |
| Digikey | `DIGIKEY_API_CLIENT_ID`, `DIGIKEY_API_CLIENT_SECRET` | Acquired |
| Farnell | `FARNELL_API_KEY` | **Pending manual approval** |
