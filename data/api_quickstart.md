# Granite Peak Care Plan member API — quickstart (synthetic)

This sandbox serves **synthetic** data only. The JSON files attached to the build stage are exact exports of the API responses, so you can build against the files (or serve them from a tiny mock) — same shapes, same field names.

- `GET /v1/members?page=1` — care-gap worklist members, paginated
- `GET /v1/claims/recent` — recently received claims
- Field descriptions live under /v1/metadata.

Responses are JSON. Identifiers look like `SYN-M-000123`.