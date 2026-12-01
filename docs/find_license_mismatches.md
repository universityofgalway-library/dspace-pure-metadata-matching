# find_license_mismatches.py

Compares the licence in DSpace metadata (`dc.rights` / `dc.rights.uri`) with the licence actually deposited with each item (`<uuid>_license.txt`).

## Usage

```
pip install tqdm
python find_license_mismatches.py <metadata.csv> <license_folder> [-o OUTPUT_DIR] [--strict]
```

- `metadata.csv`: DSpace export, e.g. `enriched_dspace_prod_items_2026-11-13.csv` (date at end of filename).
- `license_folder`: files named `<uuid>_license.txt` (a prefix before the uuid is tolerated).

## Output (date = date from the metadata filename)

- `license_mismatches_<date>.csv`, with the columns `uuid, handle, title, dc.type, collection, dc.rights, dc.rights.uri, license, license.uri`
  - `handle` is a full `https://hdl.handle.net/...` link; `collection` comes from `collection_names`.
  - `license` uses the same short form as `dc.rights` (e.g. `CC BY-NC-ND 3.0 IE`); `license.uri` is the canonical CC URL.
  - `dc.rights.uri` is blank if the column isn't in the source CSV.
- `rows_without_license_<date>.txt`: uuids with no licence file, one per line.
- `license_files_unrecognised_<date>.txt`: uuids whose licence file has no identifiable CC/CC0 licence, one per line.

## Comparison rules

- In ARAN deposit agreements only the "End User Licence" section is read (ignores the CC BY-NC-SA 3.0 grant in clause 2 and the CC BY example under "Important Note").
- Licence type must match. Version/jurisdiction are compared only when `dc.rights` states them (`--strict` always compares them).
- `CC-BY-NC-ND`, `CC BY-NC-ND` and "Attribution-NonCommercial-NoDerivatives 4.0 International" are treated as equivalent.
- Empty or unrecognisable `dc.rights` counts as a mismatch.

## Caveat

The standard ARAN deposit agreement's default end-user licence is CC BY-NC-ND 3.0 IE. Records with CC BY 4.0 / CC BY-NC 4.0 metadata will be flagged even where the administrator legitimately chose another licence (e.g. for Plan S funding), since that choice isn't recorded in the licence file.

## Notes

- Windows: CSV field size limit is set to 2**31-1 (sys.maxsize overflows a 32-bit C long).
