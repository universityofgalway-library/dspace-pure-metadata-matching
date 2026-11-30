# sync_dspace_pdfs.py

Keeps a local folder in step with the PDFs (and, optionally, the deposit
licences) of records in a DSpace repository.

The script reads a DSpace metadata CSV and, for every record, makes sure each
listed PDF exists in a local folder. It downloads any that are missing,
checks every file against the MD5 checksum that DSpace stores, and reports
the records whose files are still not available. It can also download each
record's `license.txt`.

- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Input CSV](#input-csv)
- [Modes](#modes)
- [Licences](#licences)
- [How files are matched](#how-files-are-matched)
- [How downloads work](#how-downloads-work)
- [Outputs](#outputs)
- [Status values](#status-values)
- [Command-line options](#command-line-options)
- [Environment variables](#environment-variables)
- [Exit codes](#exit-codes)
- [Examples](#examples)
- [Troubleshooting](#troubleshooting)

---

## Requirements

- Python 3.9 or later
- [`requests`](https://pypi.org/project/requests/) (required)
- [`tqdm`](https://pypi.org/project/tqdm/) (optional, shows a progress bar)
- [`python-dotenv`](https://pypi.org/project/python-dotenv/) (optional, reads settings from a `.env` file)

```bash
pip install requests tqdm python-dotenv
```

The DSpace server must run the DSpace 7 (or later) REST API, at
`https://<host>/server/api`.

---

## Quick start

```bash
# Check the local folder and download every missing PDF
python sync_dspace_pdfs.py --csv enriched_dspace_items.csv --pdf-dir ./dspace_pdfs

# The same, plus each record's licence
python sync_dspace_pdfs.py --csv enriched_dspace_items.csv --pdf-dir ./dspace_pdfs --licenses

# Only licences, no PDFs
python sync_dspace_pdfs.py --csv enriched_dspace_items.csv --pdf-dir ./dspace_pdfs --licenses-only

# Report what is missing without downloading anything
python sync_dspace_pdfs.py --csv enriched_dspace_items.csv --pdf-dir ./dspace_pdfs --check-only
```

When the run finishes, the summary shows where the reports are (by default in
`./pdf_sync_logs`).

---

## Input CSV

A UTF-8 CSV with one row per DSpace record. The script uses these columns:

| Column | Required | Meaning |
|---|---|---|
| `uuid` | yes | DSpace item UUID. Also used to name licence files. |
| `pdf_handle_paths` | yes (not with `--licenses-only`) | DSpace file IDs, e.g. `/10379/6474/1/Some%20file.pdf`. The last path segment is the file name. |
| `pdf_links` | recommended | Bitstream download links, e.g. `https://…/server/api/core/bitstreams/<bitstream-uuid>/content`. Paired with `pdf_handle_paths` by position. Without it, files cannot be checked against DSpace or downloaded. |
| `handle` | no | Copied to the reports. If empty, taken from `dc.identifier.uri`. |
| `dc.identifier.uri`, `dc.identifier.doi` | no | Repository DOIs (prefix `10.13025/`) are copied to the reports. |
| `dc.title` | no | Copied to the reports. |
| `collection_names` | no | Used by `--collection`. |

A cell with several values separates them with `" ; "` (a semicolon with
whitespace on at least one side), so a semicolon inside a file name is never
treated as a separator.

Only rows with a non-empty `pdf_handle_paths` are processed, except with
`--licenses-only`, which processes every row that has a `uuid`.

---

## Modes

Choose at most one of `--check-only`, `--offline` and `--download-only`.

| Mode | Looks for local copies | Contacts DSpace | Downloads |
|---|---|---|---|
| *(default)* | yes | yes | missing files only |
| `--check-only` | yes | yes, for checksums only | no |
| `--offline` | yes | no (uses cached checksums) | no |
| `--download-only` | no | yes | every file |

- **Default:** each file is looked for in the local folder and verified
  against DSpace. Anything missing, or present but different from DSpace, is
  downloaded.
- **`--check-only`:** the same checks, but nothing is downloaded. The missing
  report shows what a normal run would download.
- **`--offline`:** no network access at all. Files are checked by name, size
  and PDF header, plus any checksums already in the cache.
- **`--download-only`:** downloads every listed file without looking for an
  existing copy first. Downloads are still verified, and nothing is
  overwritten (see [How downloads work](#how-downloads-work)). A bitstream
  listed twice under the same name is downloaded once per run.

`--licenses` and `--licenses-only` work with all four modes.

---

## Licences

DSpace stores each item's deposit licence as `license.txt` in the item's
`LICENSE` bundle. The script finds it through the REST API:

1. `GET /server/api/core/items/<item-uuid>/bundles` finds the `LICENSE` bundle.
2. `GET /server/api/core/bundles/<bundle-uuid>/bitstreams` lists its files.
3. The bitstream named `license.txt` is downloaded from its `content` link.

Other files in the `LICENSE` bundle (permission letters, for example) are
ignored.

Licences are saved as:

```
<pdf-dir>/licenses/<record UUID>_license.txt
```

They follow the same rules as PDFs: checked against the DSpace MD5 and size,
never overwritten, and handled according to the chosen mode.

| Option | PDFs | Licences | Records processed |
|---|---|---|---|
| `--licenses` | yes | yes | records with PDFs |
| `--licenses-only` | no | yes | every record with a `uuid` |

With `--licenses-only`, the PDF folder is not scanned and the PDF reports are
not written. The DSpace API address is taken from `pdf_links` wherever the
CSV has it. If no row has a link, give `--dspace-api-root`.

Licence lookups (including "this item has no licence") are cached, so later
runs make no extra API calls. Use `--refresh-checksums` to look them up again.

---

## How files are matched

### By name

File names in DSpace exports are often encoded, sometimes more than once. A
local file counts as a name match when its name equals any decoded, partly
decoded, re-encoded or sanitised spelling of the DSpace name. The script
handles:

- percent-encoding, including double encoding (`%2527` → `'`), with a
  Latin-1 fallback for old exports;
- HTML character references, including percent-encoded ones
  (`%26%23769%3B` → `&#769;` → a combining accent) and double-escaped ones
  (`&amp;#769;`);
- Unicode normalisation (NFC, NFKC, NFD), so `e` + combining accent equals
  `é` and the `ﬂ` ligature equals `fl`;
- characters not allowed in file names (`/` from `%2F`, Windows-illegal
  characters, control characters), which become `_`.

If no spelling matches exactly, a **loose match** is tried: case, accents and
punctuation are ignored. Names such as `Me_769_liacin.pdf` are recognised as
copies of `Méliacin.pdf` with an undecoded HTML entity. These rules are the
same as in `add_pdfs_to_pure.py`.

Only the top level of `--pdf-dir` is scanned. Hidden files and `.part` files
are ignored, and so is the `licenses` subfolder.

### By checksum

DSpace stores an MD5 checksum and size for every bitstream
(`GET /server/api/core/bitstreams/<uuid>`). A local file only counts as the
record's file when its MD5 equals the DSpace checksum. This matters because
many unrelated records share generic names such as `thesis.pdf`.

With `--scan-hashes`, every local file is hashed, so a file that was renamed
locally is still found by its checksum.

### When no checksum is available

When DSpace gives no checksum (a restricted file while not logged in, or
`--offline` without a cached checksum), a file is accepted on name, size and
a PDF sanity check. The file must be over 1 KB and contain `%PDF` in its
first 1 KB. Such files get the status `present_unverified`. With
`--require-verified`, they are treated as missing and downloaded again.

If several records in the CSV share the same file name, the report warns
that an unverified local file may belong to another record.

---

## How downloads work

Each download is:

1. streamed to a temporary `.part` file in the target folder while its MD5
   is computed;
2. checked against `Content-Length`, the DSpace size and the DSpace MD5;
3. checked to be a real PDF (`%PDF` header, over 1 KB) unless
   `--allow-non-pdf` is given (licences only need to be non-empty);
4. moved into place atomically, without ever overwriting an existing file.

If the preferred name is already taken by a **different** file, the new file
is saved with the bitstream UUID added:

```
<name>__<bitstream-uuid-without-dashes>.pdf
<record UUID>_license__<bitstream-uuid-without-dashes>.txt
```

If the name is taken by an **identical** file, the download is discarded and
the existing file is kept.

### Network handling

- separate connect and read timeouts (`--connect-timeout`, `--read-timeout`);
- a wall-clock limit per download (`--max-download-seconds`) and a maximum
  size (`--max-size`);
- retries with exponential backoff and jitter for connection errors,
  timeouts, HTTP 408, 425, 429 and 5xx, honouring `Retry-After`
  (`--retries`, `--backoff`);
- a minimum pause between requests to DSpace (`--delay`);
- when logged in, one automatic re-login after HTTP 401.

### Logging in

Restricted or embargoed files return HTTP 401 or 403 unless you log in with
`--username` and `--password` (or the matching environment variables). The
script uses the DSpace 7 login flow: CSRF token, `authn/login`, then
`authn/status`.

### Cache

A JSON cache (default `<log-dir>/pdf_checksum_cache.json`) stores:

- MD5s of local files, reused while the file's size and modification time
  are unchanged;
- DSpace bitstream metadata (name, size, MD5);
- licence lookups per item.

The cache is saved every 50 records and at the end of the run, so later runs
are much faster. Disable it with `--cache-file none`.

---

## Outputs

All reports are written to `--log-dir` with a timestamp in the name
(`YYYY-MM-DD_HH-MM-SS`). They are written row by row, so an interrupted run
still leaves usable reports.

| File | Content | Written when |
|---|---|---|
| `missing_pdfs_<ts>.csv` | One row per record with at least one PDF not available locally. | Always, except with `--licenses-only` |
| `file_report_<ts>.csv` | One row per PDF with its status, local path and MD5s. | Always, except with `--licenses-only` |
| `license_report_<ts>.csv` | One row per record with its licence status. | With `--licenses` or `--licenses-only` |
| `run_<ts>.log` | Full log, including debug messages. | Always |
| `pdf_checksum_cache.json` | Cache, reused between runs. | Unless `--cache-file none` |

What counts as "missing" in `missing_pdfs_<ts>.csv`:

- **default mode:** still not available after the run;
- **`--check-only` and `--offline`:** not available before any download;
- **`--download-only`:** the download failed.

### `missing_pdfs_<ts>.csv`

| Column | Meaning |
|---|---|
| `dspace_uuid`, `handle`, `repository_doi`, `title` | Record identification |
| `file_names` | Decoded names of the missing files |
| `dspace_file_ids` | Their `pdf_handle_paths` values |
| `bitstream_links`, `bitstream_uuids` | Their download links and bitstream UUIDs |
| `n_files`, `n_missing` | Files in the record and how many are missing |
| `statuses` | Status of each missing file |
| `reasons` | `file name: detail` for each missing file |

Several values in one cell are separated by `" ; "`.

### `file_report_<ts>.csv`

| Column | Meaning |
|---|---|
| `dspace_uuid`, `handle`, `repository_doi`, `title` | Record identification |
| `file_name` | Decoded file name |
| `dspace_file_id` | The `pdf_handle_paths` value |
| `bitstream_link`, `bitstream_uuid` | Download link and bitstream UUID |
| `status` | See [Status values](#status-values) |
| `local_path` | The matching or downloaded local file |
| `local_md5`, `dspace_md5`, `dspace_size` | Checksums and size |
| `detail` | Explanation, including warnings |

### `license_report_<ts>.csv`

| Column | Meaning |
|---|---|
| `dspace_uuid`, `handle`, `repository_doi`, `title` | Record identification |
| `bitstream_link`, `bitstream_uuid` | The licence bitstream in DSpace |
| `status` | See [Status values](#status-values) |
| `local_path` | The local licence file |
| `local_md5`, `dspace_md5`, `dspace_size` | Checksums and size |
| `detail` | Explanation |

---

## Status values

| Status | PDFs | Licences | Meaning | Counts as available |
|---|---|---|---|---|
| `present_verified` | ✓ | ✓ | A local file matches the DSpace MD5. | yes |
| `present_unverified` | ✓ | ✓ | A local file matches by name (and size), but DSpace gave no checksum. | yes |
| `downloaded` | ✓ | ✓ | Downloaded and verified in this run. | yes |
| `identical_exists` | ✓ | ✓ | `--download-only`: an identical file was already there; it was kept. | yes |
| `unverified` | ✓ | ✓ | `--require-verified` with `--check-only` or `--offline`: a local file exists but could not be verified. | no |
| `missing` | ✓ | ✓ | Not found locally, and nothing was downloaded (`--check-only` or `--offline`). | no |
| `download_failed` | ✓ | ✓ | The download failed or did not pass verification; see `detail`. | no |
| `error` | ✓ | ✓ | A local file error, or an invalid record UUID. | no |
| `no_license` | | ✓ | The DSpace item has no `license.txt`. This is information, not a failure. | — |
| `unavailable` | | ✓ | The licence could not be looked up in DSpace (network error, HTTP 401/403/404). | no |

---

## Command-line options

### Input and output

| Option | Default | Description |
|---|---|---|
| `--csv FILE` | *(required)* | The DSpace metadata CSV. |
| `--pdf-dir DIR` | `./dspace_pdfs` | Local PDF folder and download folder. Created if missing (not in `--check-only` or `--offline`). Licences go in its `licenses` subfolder. |
| `--log-dir DIR` | `./pdf_sync_logs` | Where reports, logs and the cache are written. |
| `--cache-file FILE` | `<log-dir>/pdf_checksum_cache.json` | Checksum cache. `none` disables it. |

### Mode

| Option | Description |
|---|---|
| `--check-only` | Check local copies, download nothing. |
| `--offline` | Check local copies without any network access. |
| `--download-only` | Download every file without checking for local copies. |

These three cannot be combined.

### Licences

| Option | Description |
|---|---|
| `--licenses` | Also handle each record's `license.txt`. |
| `--licenses-only` | Handle only licences, for every record in the CSV. PDFs are not touched. |

### Checking

| Option | Description |
|---|---|
| `--require-verified` | Treat local files that cannot be verified by MD5 as missing, and download them again. Not with `--download-only`. |
| `--scan-hashes` | Hash every local file so renamed copies are found by MD5. Not with `--download-only` or `--licenses-only`. |
| `--refresh-checksums` | Ask DSpace again for checksums and licence lookups that are already cached. |
| `--allow-non-pdf` | Accept files that do not look like PDFs. |

### Selection

| Option | Description |
|---|---|
| `--collection NAME` | Only rows whose `collection_names` contains this collection (exact, case-insensitive). Repeat for several collections. |
| `--limit N` | Process only the first N records. Useful for testing. |

### DSpace access

| Option | Default | Description |
|---|---|---|
| `--username USER` | `$DSPACE_USERNAME` | DSpace login. Give both username and password, or neither. |
| `--password PASS` | `$DSPACE_PASSWORD` | DSpace password. |
| `--dspace-api-root URL` | `$DSPACE_API_ROOT`, otherwise taken from `pdf_links` | E.g. `https://researchrepository.universityofgalway.ie/server/api`. |
| `--user-agent TEXT` | `dspace-pdf-sync/1.0` | User-Agent header sent to DSpace. |

### Network

| Option | Default | Description |
|---|---|---|
| `--connect-timeout SECONDS` | `15` | Time allowed to connect. |
| `--read-timeout SECONDS` | `120` | Time allowed without receiving data. |
| `--max-download-seconds SECONDS` | `900` | Wall-clock limit for one download. |
| `--max-size SIZE` | `2GB` | Largest file to download, e.g. `500MB`, `2GB`. |
| `--retries N` | `4` | Retries for transient errors. |
| `--backoff SECONDS` | `2` | First backoff pause, doubled per retry (max 120 s). |
| `--delay SECONDS` | `1` | Minimum pause between requests to DSpace. |

### Other

| Option | Description |
|---|---|
| `--verbose`, `-v` | Show debug messages on the console (they are always in the log file). |

---

## Environment variables

These can be set in the shell or in a `.env` file in the working folder (if
`python-dotenv` is installed). Command-line options take precedence.

| Variable | Used for |
|---|---|
| `DSPACE_USERNAME` | `--username` |
| `DSPACE_PASSWORD` | `--password` |
| `DSPACE_API_ROOT` | `--dspace-api-root` |

Example `.env`:

```
DSPACE_USERNAME=me@example.org
DSPACE_PASSWORD=secret
DSPACE_API_ROOT=https://researchrepository.universityofgalway.ie/server/api
```

Keep the `.env` file out of version control.

---

## Exit codes

| Code | Meaning |
|---|---|
| `0` | The run finished. Individual files may still have failed; check the reports. |
| `1` | DSpace login failed. |
| `2` | Invalid arguments, CSV not found, required columns missing, a folder could not be created, or the DSpace API address is unknown with `--licenses-only`. |
| `130` | Interrupted with Ctrl+C. The reports cover the records processed so far. |

---

## Examples

```bash
# Test on the first 20 records
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --limit 20

# Check and download, logged in so restricted files are included
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs \
    --username me@example.org --password '...'

# Check only, no downloads
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --check-only

# Check without network access
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --offline

# Find locally renamed files by checksum
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --scan-hashes

# Re-download anything that cannot be verified by MD5
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --require-verified

# Download everything into a new folder
python sync_dspace_pdfs.py --csv items.csv --download-only --pdf-dir /data/pdfs

# Only two collections
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs \
    --collection "Theses" --collection "Research articles"

# PDFs and licences
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --licenses

# Licences only
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --licenses-only

# Licences only, from a CSV without pdf_links
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --licenses-only \
    --dspace-api-root https://researchrepository.universityofgalway.ie/server/api

# Check which licences are missing, without downloading
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --licenses-only --check-only

# Gentler on the server: two seconds between requests
python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --delay 2
```

---

## Troubleshooting

**Many files fail with HTTP 401 or 403.**
The files are restricted or embargoed. Log in with `--username` and
`--password`. Without a login, DSpace may also withhold checksums, so local
copies of these files show as `present_unverified`.

**Many licences are `unavailable`.**
Some repositories restrict the `LICENSE` bundle to administrators. Log in
with an account that can read it.

**"DSpace API root unknown".**
The CSV has no `pdf_links` the script can read the address from. Give
`--dspace-api-root` or set `DSPACE_API_ROOT`.

**"same-name local file(s) have a different MD5".**
A file with the right name exists but contains something else: another
record's file with the same generic name, or an outdated or damaged copy. The
existing file is kept, and the correct file is downloaded under a
`__<bitstream-uuid>` name.

**"WARNING: N files in the CSV share this name".**
The file was accepted without a checksum, and other records use the same
file name, so it may belong to a different record. Log in or use
`--require-verified` to be sure.

**"DSpace returned an HTML page instead of the file".**
Usually a login page or an error page. Check that the link works in a
browser, and log in if the file is restricted.

**A run was interrupted.**
Run the same command again. Files already downloaded are found and verified
from the cache, so the run picks up where it stopped.

**The first run is slow.**
Each file needs a checksum lookup in DSpace, and each licence two more
requests, with `--delay` seconds between requests. Later runs use the cache.
Lowering `--delay` speeds things up but puts more load on the server.
