# find_duplicate_files_dspace.py

Finds DSpace records that hold the same file more than once.

The script reads a DSpace metadata CSV and lists the records where a file
appears twice or more. It works in one of two ways:

- **Filename mode** (the default) looks only at the CSV and flags records that
  list the same filename more than once. It needs no network access.
- **Checksum mode** (`--checksum`) asks the DSpace REST API for the checksum
  that DSpace stores for each file, and flags records where two or more files
  have identical content, whatever they are called.

Both modes write a text file with one handle link per problematic record and
print summary statistics to the console.

- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Input CSV](#input-csv)
- [Modes](#modes)
- [How checksum mode works](#how-checksum-mode-works)
- [Outputs](#outputs)
- [Console summary](#console-summary)
- [Command-line options](#command-line-options)
- [Environment variables](#environment-variables)
- [Exit codes](#exit-codes)
- [Examples](#examples)
- [Troubleshooting](#troubleshooting)

---

## Requirements

- Python 3.9 or later
- [`requests`](https://pypi.org/project/requests/) (checksum mode only)

```bash
pip install requests
```

Filename mode uses only the standard library.

For checksum mode, the DSpace server must run the DSpace 7 (or later) REST
API, at `https://<host>/server/api`.

---

## Quick start

```bash
# Filename mode: no network access
python find_duplicate_files_dspace.py dspace_metadata.csv

# Checksum mode: compare file contents through the DSpace API
python find_duplicate_files_dspace.py dspace_metadata.csv --checksum \
    --api-root https://researchrepository.universityofgalway.ie/server/api \
    --username me@example.org --password '...' \
    --details-csv duplicate_details.csv
```

The list of problematic records is written to `duplicate_file_records.txt`
unless you choose another name with `-o`.

---

## Input CSV

A UTF-8 CSV with one row per DSpace record, such as the export written by
`core.py` with `--pdf-link-format handle-path` or `both`. The script uses
these columns:

| Column | Required | Meaning |
|---|---|---|
| `handle` | yes | The record's handle, e.g. `10379/6219`. Rows without one are skipped and counted in a warning. |
| `pdf_handle_paths` | yes | One or more handle paths, e.g. `/10379/6219/5/a.pdf ; /10379/6219/7/b.pdf`. The filename is the last `/`-separated segment of each path. |
| `uuid` | no | The DSpace item UUID. Checksum mode uses it directly; without it, each handle is looked up through the API, which costs one extra request per record. |

Values in `pdf_handle_paths` are separated by `;`. Filenames are compared
exactly as they appear in the CSV, so they stay percent-encoded (for
example `My%20thesis.pdf`). Two spellings of the same name, one encoded and
one not, count as different names.

Other columns are ignored, and the file may start with a byte order mark.

---

## Modes

| Mode | Contacts DSpace | Compares | Records looked at |
|---|---|---|---|
| *(default)* | no | filenames in the CSV | every record with files |
| `--checksum` | yes | checksums stored in DSpace | records that list two or more files in the CSV |

- **Filename mode** is quick and needs no login. It misses the same file
  uploaded under two different names, and it flags two different files that
  happen to share a name.
- **Checksum mode** compares content, so it catches renamed copies and does
  not flag different files that share a name. It is slower because it makes
  API calls for every record it checks.

Checksum mode still prints the filename figures first, so you can compare the
two results in one run.

---

## How checksum mode works

### Which records are checked

Only records that list **two or more** files in the CSV are checked. A record
with a single file cannot hold a duplicate, so it is not queried.

This means the result is only as current as the CSV. If a second file was
added to a record after the dump was made, that record is not checked.
Export a fresh CSV before a cleanup run.

### What is compared

For each record, the script:

1. finds the item UUID, from the `uuid` column or with
   `GET /server/api/pid/find?id=<handle>`;
2. lists the item's bundles with
   `GET /server/api/core/items/<item-uuid>/bundles`;
3. lists the bitstreams in the `ORIGINAL` bundle, following every page of
   results;
4. keeps the PDF bitstreams (names ending in `.pdf`, any case), as `core.py`
   does;
5. groups them by checksum algorithm and value (usually MD5).

A record is flagged when any group holds two or more bitstreams. The files
themselves are never downloaded; DSpace already stores their checksums, so
each record costs only two or three small requests.

Bitstreams that have no checksum in DSpace are left out of the comparison and
counted in the summary.

### Logging in

Restricted or embargoed files may be hidden or return HTTP 401 or 403 unless
you log in. The script uses the same DSpace 7 login flow as `core.py`: CSRF
token, `authn/login`, then `authn/status`.

Give the password with `--password`. If you leave it out, the script asks for
it when the run starts, without showing what you type.

A password given on the command line is saved in your shell history and, on a
shared machine, can be seen by other users while the script runs. Leave out
`--password` and type it at the prompt if that is a concern.

Use `--skip-login` to query anonymously.

### Network handling

Requests are handled the same way as in `core.py`:

- separate connect and read timeouts (`--connect-timeout`, `--read-timeout`);
- a short pause before every request (`--request-delay`), so the server is not
  flooded;
- retries for timeouts, connection errors, HTTP 429 and 5xx, with a backoff
  that doubles after each failure up to a ceiling (`--backoff-base`,
  `--backoff-max`), honouring `Retry-After` on HTTP 429;
- an automatic re-login after HTTP 401, for when the session expires during a
  long run;
- a limit on the total number of attempts per request (`--max-attempts`).

A record that still fails after all attempts is written to the errors file
and the run carries on with the next record.

---

## Outputs

| File | Content | Written when |
|---|---|---|
| `duplicate_file_records.txt` (or `-o`) | One handle link per problematic record. In filename mode, records with a repeated filename; in checksum mode, records with repeated content. | Always |
| `<output>.errors.txt` | Records that could not be checked, one per line. | Checksum mode, when any record was not found or failed |
| `--details-csv` file | One row per set of identical files. | Checksum mode, with `--details-csv` |

Handle links are built from `--handle-base` and the handle, e.g.
`http://hdl.handle.net/10379/6219`.

If a checksum run is interrupted with Ctrl+C, the output files still cover
the records checked so far.

### `<output>.errors.txt`

Each line holds the handle link and the reason, separated by a tab:

```
http://hdl.handle.net/10379/9	not found
http://hdl.handle.net/10379/12	HTTPError: 403 Client Error: Forbidden for url: ...
```

`not found` means the handle does not resolve to an item in DSpace (for
example, the record was withdrawn or deleted after the dump was made).

### Details CSV

| Column | Meaning |
|---|---|
| `handle_link` | The record's handle link |
| `item_uuid` | The DSpace item UUID |
| `checksum_algorithm` | Usually `MD5` |
| `checksum` | The shared checksum (lower case) |
| `copies` | How many bitstreams share it |
| `filenames` | Their names, separated by `" ; "` |
| `bitstream_uuids` | Their bitstream UUIDs, in the same order as `filenames` |

A record with two separate sets of duplicates has two rows. Use the bitstream
UUIDs to decide which copies to remove.

---

## Console summary

### Both modes

| Line | Meaning |
|---|---|
| Records scanned | Data rows in the CSV |
| Records with at least one file | Rows with a non-empty `pdf_handle_paths` |
| Records with more than one file | Rows listing two or more files |
| Total files listed | All paths in `pdf_handle_paths` |
| Records with dup filenames (CSV) | Records listing the same filename more than once |
| Surplus duplicate file entries | Extra copies beyond the first, by filename |
| Share of records that have files | Records with dup filenames as a percentage of records with files |
| Most frequently duplicated filenames | The five names repeated in the most records |

### Checksum mode only

| Line | Meaning |
|---|---|
| Records queried | Records sent to the API, out of those with two or more files |
| Records checked | Records whose bitstreams were read successfully |
| PDF bitstreams inspected | PDF bitstreams found in the `ORIGINAL` bundles |
| Bitstreams without a checksum | Left out of the comparison (shown only when there are any) |
| Problematic records (dup content) | Records with two or more identical files |
| copies all share one filename | …where every set of copies has a single name; filename mode finds these too |
| copies under different filenames | …where at least one set of copies has different names; filename mode misses these |
| Surplus duplicate bitstreams | Extra copies beyond the first, by content |
| Same filename but different content | Records with a repeated name but no repeated content; filename mode flags these wrongly |

Progress messages and warnings go to standard error, so the summary can be
redirected to a file on its own.

---

## Command-line options

### Input and output

| Option | Default | Description |
|---|---|---|
| `csv_file` | *(required)* | The DSpace metadata CSV. |
| `-o`, `--output FILE` | `duplicate_file_records.txt` | Text file for the handle links. |
| `--handle-base URL` | `http://hdl.handle.net/` | Prefix for each handle. A trailing `/` is added if missing. |

### Checksum mode

| Option | Default | Description |
|---|---|---|
| `--checksum` | off | Compare checksums through the DSpace API instead of filenames. |
| `--api-root URL` | `$DSPACE_API_ROOT` | REST API root, e.g. `https://researchrepository.universityofgalway.ie/server/api`. Required with `--checksum`. |
| `--username USER` | `$DSPACE_USERNAME` | DSpace login e-mail. Required with `--checksum` unless `--skip-login` is given. |
| `--password PASS` | *(prompted for)* | DSpace password. If not given, the script asks for it. |
| `--skip-login` | off | Query anonymously. Restricted files may be hidden or fail. |
| `--details-csv FILE` | *(none)* | Also write one row per set of identical files. |
| `--page-size N` | `100` | Results per page when listing bundles and bitstreams. |

### Network

| Option | Default | Description |
|---|---|---|
| `--connect-timeout SECONDS` | `30` | Time allowed to connect. |
| `--read-timeout SECONDS` | `90` | Time allowed to wait for a response. |
| `--max-attempts N` | `8` | Total attempts per request, the first try included. |
| `--backoff-base SECONDS` | `2` | First pause between retries, doubled after each failure. |
| `--backoff-max SECONDS` | `60` | Longest pause between retries. |
| `--request-delay SECONDS` | `0.1` | Pause before every request. |

### Other

| Option | Description |
|---|---|
| `-v`, `--verbose` | Show debug messages. |

---

## Environment variables

Command-line options take precedence.

| Variable | Used for |
|---|---|
| `DSPACE_API_ROOT` | `--api-root` |
| `DSPACE_USERNAME` | `--username` |

The password is not read from the environment; give it with `--password` or
at the prompt.

```bash
export DSPACE_API_ROOT=https://researchrepository.universityofgalway.ie/server/api
export DSPACE_USERNAME=me@example.org
python find_duplicate_files_dspace.py dspace_metadata.csv --checksum --password '...'
```

---

## Exit codes

| Code | Meaning |
|---|---|
| `0` | The run finished. In checksum mode, some records may still have failed; check the errors file. |
| `1` | The CSV lacks the `handle` or `pdf_handle_paths` column, or the DSpace login failed. |
| `2` | Invalid arguments, e.g. `--checksum` without `--api-root` or `--username`. |
| `130` | Checksum run interrupted with Ctrl+C. The outputs cover the records checked so far. |

---

## Examples

```bash
# Filename check, links written to a chosen file
python find_duplicate_files_dspace.py items.csv -o duplicates.txt

# Filename check with https handle links
python find_duplicate_files_dspace.py items.csv --handle-base https://hdl.handle.net/

# Checksum check, logged in, with a details CSV for the cleanup
python find_duplicate_files_dspace.py items.csv --checksum \
    --api-root https://researchrepository.universityofgalway.ie/server/api \
    --username me@example.org --password '...' --details-csv duplicate_details.csv

# The same, typing the password at the prompt instead
python find_duplicate_files_dspace.py items.csv --checksum \
    --api-root https://researchrepository.universityofgalway.ie/server/api \
    --username me@example.org

# Checksum check without logging in (public files only)
python find_duplicate_files_dspace.py items.csv --checksum --skip-login \
    --api-root https://researchrepository.universityofgalway.ie/server/api

# Gentler on the server: half a second between requests
python find_duplicate_files_dspace.py items.csv --checksum --request-delay 0.5
```

---

## Troubleshooting

**Many records fail with HTTP 401 or 403.**
The files are restricted or embargoed. Log in with an account that can read
them, rather than using `--skip-login`.

**Many records are "not found".**
The handles no longer resolve to items, usually because records were
withdrawn or deleted after the dump was made. If the CSV has a `uuid` column,
those records fail with HTTP 404 instead. Export a fresh CSV.

**"Bitstreams without a checksum" is high.**
DSpace computes checksums on upload, so this is rare. It can happen with
files that are restricted from the account you logged in with, or with
damaged records. Those files are left out of the comparison, so a duplicate
among them would be missed.

**The checksum run is slow.**
Each record needs two requests (three without a `uuid` column), each preceded
by `--request-delay`. Including the `uuid` column in the CSV saves one request
per record. Lowering `--request-delay` speeds things up but puts more load on
the server.

**A record with duplicates was not reported.**
In checksum mode, only records listing two or more files in the CSV are
checked, and only PDFs are compared. A record whose second copy was added
after the dump, or whose duplicates are not PDFs, is not found.

**Filename and checksum results differ.**
This is expected. See the lines "copies under different filenames" (found
only by checksum) and "Same filename but different content" (flagged only by
filename) in the [console summary](#console-summary).
