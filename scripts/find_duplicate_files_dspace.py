#!/usr/bin/env python3
"""
Find DSpace records that hold the same file more than once.

Two modes:

* Filename mode (default, offline)
    Reads the CSV dump only. A record is flagged when the same filename
    appears more than once in its `pdf_handle_paths` column.

* Checksum mode (--checksum, queries the DSpace 7 REST API)
    For every record that lists two or more files in the dump, fetches the
    PDF bitstreams of the item's ORIGINAL bundle and compares their stored
    checksums (algorithm + value, usually MD5). A record is flagged when two or
    more bitstreams have identical content, whatever their names are.
    Records with a single file in the dump are not queried, since they cannot
    hold a duplicate.

Input : CSV data dump with (at least) the columns `handle` and `pdf_handle_paths`.
        `pdf_handle_paths` holds one or more handle paths separated by ";"
        e.g.  /10379/6219/5/a.pdf ; /10379/6219/7/b.pdf
        The filename is the last "/"-separated segment of each path.
        If the dump also has a `uuid` column (core.py exports one), checksum
        mode uses it directly; otherwise it resolves each handle through
        /pid/find, which costs one extra request per record.
Output: a text file with one full handle link per problematic record, and
        summary statistics printed to the console.
        Checksum mode can also write a per-duplicate CSV (--details-csv) and
        writes the records it could not check to <output>.errors.txt.

Usage:
    python find_duplicate_files_dspace.py dump.csv
    python find_duplicate_files_dspace.py dump.csv -o duplicates.txt
    python find_duplicate_files_dspace.py dump.csv --handle-base https://hdl.handle.net/

    # Checksum mode (password from $DSPACE_PASSWORD, or prompted for)
    python find_duplicate_files_dspace.py dump.csv --checksum \\
        --api-root https://repo.example.org/server/api \\
        --username admin@example.org \\
        --details-csv duplicate_details.csv
"""

from __future__ import annotations

import argparse
import csv
import getpass
import logging
import os
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

HANDLE_COL = "handle"
PATHS_COL = "pdf_handle_paths"
UUID_COL = "uuid"
SEPARATOR = ";"
# The dump's dc.identifier.uri column mostly uses this form (a minority use https).
DEFAULT_HANDLE_BASE = "http://hdl.handle.net/"

LOGGER = logging.getLogger("find_duplicates")


# --------------------------------------------------------------------------- #
# CSV helpers
# --------------------------------------------------------------------------- #

def extract_filenames(paths_value: str) -> list[str]:
    """Split a pdf_handle_paths cell into a list of filenames (last path segment)."""
    filenames = []
    for path in paths_value.split(SEPARATOR):
        path = path.strip()
        if not path:
            continue
        filenames.append(path.rstrip("/").rsplit("/", 1)[-1])
    return filenames


@dataclass
class Candidate:
    """A record from the dump that lists more than one file."""
    handle: str
    uuid: str
    filenames: list[str]


# --------------------------------------------------------------------------- #
# DSpace REST client (login, retries and backoff follow core.py)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Bitstream:
    uuid: str
    name: str
    algorithm: str
    checksum: str


class DSpaceClient:
    def __init__(self, args: argparse.Namespace, password: str) -> None:
        import requests  # only needed in checksum mode

        self.requests = requests
        self.api_root = args.api_root.rstrip("/")
        self.username = args.username
        self.password = password
        self.skip_login = args.skip_login
        self.timeout = (args.connect_timeout, args.read_timeout)
        self.max_attempts = max(1, args.max_attempts)
        self.backoff_base = args.backoff_base
        self.backoff_max = args.backoff_max
        self.request_delay = args.request_delay
        self.page_size = args.page_size
        self.retryable = (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError)

        self.session = requests.Session()
        self.session.headers["Accept"] = "application/json"
        self.session.headers["User-Agent"] = "dspace-duplicate-check/1.0"

    # ---- authentication ---------------------------------------------------

    def login(self) -> None:
        if self.skip_login:
            return
        s = self.session
        s.headers.pop("Authorization", None)  # drop an expired token before re-login
        r = s.post(f"{self.api_root}/csrf", timeout=self.timeout)
        if r.status_code not in (200, 204, 403):
            r.raise_for_status()
        token = r.headers.get("DSPACE-XSRF-TOKEN") or s.cookies.get("DSPACE-XSRF-COOKIE")
        if not token:
            raise RuntimeError("No CSRF token returned during login")
        s.headers["X-XSRF-TOKEN"] = token

        r2 = s.post(
            f"{self.api_root}/authn/login",
            data={"user": self.username, "password": self.password},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=self.timeout,
        )
        r2.raise_for_status()
        jwt = r2.headers.get("Authorization") or s.cookies.get("Authorization-cookie")
        if not jwt:
            raise RuntimeError("No Authorization token returned during login")
        s.headers["Authorization"] = jwt

        r3 = s.get(f"{self.api_root}/authn/status", timeout=self.timeout)
        r3.raise_for_status()
        if not r3.json().get("authenticated", False):
            raise RuntimeError("Authentication not confirmed")
        LOGGER.info("Logged in to %s as %s", self.api_root, self.username)

    # ---- requests with retry ---------------------------------------------

    def get(self, url: str, params: Optional[dict[str, Any]] = None):
        """GET with throttling, re-authentication on 401 and capped backoff.

        max_attempts is the total number of attempts (first try + retries).
        """
        attempts = 0
        backoff = self.backoff_base

        def wait() -> None:
            nonlocal backoff
            time.sleep(backoff)
            backoff = min(backoff * 2, self.backoff_max)

        if self.request_delay > 0:
            time.sleep(self.request_delay)

        while True:
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except self.retryable as exc:
                attempts += 1
                if attempts >= self.max_attempts:
                    LOGGER.error("Giving up on GET %s after %d attempts: %s",
                                 url, attempts, exc.__class__.__name__)
                    raise
                LOGGER.warning("%s on GET %s (attempt %d/%d); retrying after %.1fs",
                               exc.__class__.__name__, url, attempts, self.max_attempts, backoff)
                wait()
                continue

            if resp.status_code == 401 and not self.skip_login:
                attempts += 1
                if attempts >= self.max_attempts:
                    return resp
                LOGGER.info("Received 401 from GET %s; re-authenticating", url)
                try:
                    self.login()
                except self.retryable as exc:
                    LOGGER.warning("Re-login failed (%s); retrying after %.1fs",
                                   exc.__class__.__name__, backoff)
                    wait()
                    continue
                time.sleep(0.5)
                continue

            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                attempts += 1
                if resp.status_code == 429:
                    retry_after = _retry_after_seconds(resp)
                    if retry_after is not None:
                        backoff = min(max(backoff, retry_after), self.backoff_max)
                LOGGER.warning("Received status %s from GET %s (attempt %d/%d); retrying after %.1fs",
                               resp.status_code, url, attempts, self.max_attempts, backoff)
                if attempts >= self.max_attempts:
                    return resp
                wait()
                continue

            return resp

    def get_json(self, url: str, params: Optional[dict[str, Any]] = None) -> dict:
        resp = self.get(url, params)
        resp.raise_for_status()
        return resp.json()

    def _embedded_all(self, url: str, key: str) -> list[dict]:
        """Collect `_embedded[key]` across all pages of a HAL collection."""
        out: list[dict] = []
        params: Optional[dict[str, Any]] = {"size": self.page_size}
        next_url: Optional[str] = url
        while next_url:
            data = self.get_json(next_url, params)
            out.extend(data.get("_embedded", {}).get(key, []) or [])
            next_url = (data.get("_links", {}).get("next") or {}).get("href")
            params = None  # the "next" link already carries page and size
        return out

    # ---- DSpace lookups ---------------------------------------------------

    def resolve_item_uuid(self, handle: str) -> Optional[str]:
        """Resolve a handle (e.g. 10379/6219) to an item uuid; None if not found."""
        resp = self.get(f"{self.api_root}/pid/find", params={"id": handle})
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        if data.get("type") not in (None, "item"):
            return None
        return data.get("uuid") or None

    def original_pdf_bitstreams(self, item_uuid: str) -> list[Bitstream]:
        """PDF bitstreams in the item's ORIGINAL bundle, with their checksums."""
        result: list[Bitstream] = []
        bundles = self._embedded_all(f"{self.api_root}/core/items/{item_uuid}/bundles", "bundles")
        for bundle in bundles:
            if bundle.get("name") != "ORIGINAL":
                continue
            href = bundle.get("_links", {}).get("bitstreams", {}).get("href")
            if not href:
                continue
            for bit in self._embedded_all(href, "bitstreams"):
                name = str(bit.get("name") or "")
                if not name.lower().endswith(".pdf"):
                    continue
                cs = bit.get("checkSum") or {}
                result.append(Bitstream(
                    uuid=str(bit.get("uuid") or ""),
                    name=name,
                    algorithm=str(cs.get("checkSumAlgorithm") or "").upper(),
                    checksum=str(cs.get("value") or "").lower(),
                ))
        return result


def _retry_after_seconds(resp) -> Optional[float]:
    value = resp.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Checksum mode
# --------------------------------------------------------------------------- #

def run_checksum_check(args: argparse.Namespace, candidates: list[Candidate], base: str) -> int:
    password = ""
    if not args.skip_login:
        password = os.environ.get(args.password_env, "")
        if not password:
            password = getpass.getpass(f"DSpace password for {args.username}: ")

    client = DSpaceClient(args, password)
    try:
        client.login()
    except Exception as exc:  # noqa: BLE001 - report and stop cleanly
        print(f"ERROR: login failed: {exc}", file=sys.stderr)
        return 1

    problem_links: list[str] = []
    detail_rows: list[list[str]] = []
    not_found: list[str] = []
    errors: list[tuple[str, str]] = []
    checked = 0
    bitstreams_seen = 0
    missing_checksum = 0
    surplus = 0
    renamed_dup_records = 0      # duplicate content stored under different names
    same_name_dup_records = 0    # duplicate content, all copies share one name
    name_only_dup_records = 0    # duplicate names, but the content differs
    interrupted = False

    total = len(candidates)
    LOGGER.info("Checking %d record(s) with more than one file via the API", total)

    try:
        for i, cand in enumerate(candidates, 1):
            if i % 50 == 0 or i == total:
                LOGGER.info("Checked %d/%d record(s); %d with duplicate content so far",
                            i, total, len(problem_links))
            link = base + cand.handle
            try:
                item_uuid = cand.uuid or client.resolve_item_uuid(cand.handle)
                if not item_uuid:
                    not_found.append(link)
                    continue
                bits = client.original_pdf_bitstreams(item_uuid)
            except (client.requests.RequestException, ValueError) as exc:
                errors.append((link, f"{exc.__class__.__name__}: {exc}"))
                LOGGER.warning("Could not check %s: %s", link, exc)
                continue

            checked += 1
            bitstreams_seen += len(bits)

            groups: dict[tuple[str, str], list[Bitstream]] = defaultdict(list)
            for b in bits:
                if not b.checksum:
                    missing_checksum += 1
                    continue
                groups[(b.algorithm, b.checksum)].append(b)
            dup_groups = [g for g in groups.values() if len(g) > 1]

            name_counts = Counter(b.name for b in bits)
            has_name_dup = any(n > 1 for n in name_counts.values())

            if not dup_groups:
                if has_name_dup:
                    name_only_dup_records += 1
                continue

            problem_links.append(link)
            surplus += sum(len(g) - 1 for g in dup_groups)
            if any(len({b.name for b in g}) > 1 for g in dup_groups):
                renamed_dup_records += 1
            else:
                same_name_dup_records += 1

            for g in dup_groups:
                detail_rows.append([
                    link,
                    item_uuid,
                    g[0].algorithm,
                    g[0].checksum,
                    str(len(g)),
                    " ; ".join(b.name for b in g),
                    " ; ".join(b.uuid for b in g),
                ])
    except KeyboardInterrupt:
        interrupted = True
        LOGGER.warning("Interrupted; writing the results gathered so far")

    write_links(args.output, problem_links)

    if args.details_csv:
        with open(args.details_csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh, quoting=csv.QUOTE_ALL, lineterminator="\n")
            w.writerow(["handle_link", "item_uuid", "checksum_algorithm", "checksum",
                        "copies", "filenames", "bitstream_uuids"])
            w.writerows(detail_rows)

    errors_path = args.output.with_name(args.output.stem + ".errors.txt")
    if errors or not_found:
        with open(errors_path, "w", encoding="utf-8", newline="\n") as fh:
            for link in not_found:
                fh.write(f"{link}\tnot found\n")
            for link, msg in errors:
                fh.write(f"{link}\t{msg}\n")

    print("-" * 60)
    print("Checksum check (DSpace API)")
    if interrupted:
        print("NOTE: run was interrupted; figures cover the records checked so far")
    print(f"Records queried                     : {checked + len(not_found) + len(errors)} of {total}")
    print(f"Records checked                     : {checked}")
    print(f"PDF bitstreams inspected            : {bitstreams_seen}")
    if missing_checksum:
        print(f"Bitstreams without a checksum       : {missing_checksum}")
    print(f"Problematic records (dup content)   : {len(problem_links)}")
    print(f"  copies all share one filename     : {same_name_dup_records}")
    print(f"  copies under different filenames  : {renamed_dup_records}")
    print(f"Surplus duplicate bitstreams        : {surplus}")
    print(f"Same filename but different content : {name_only_dup_records}")
    if not_found or errors:
        print(f"WARNING: not found {len(not_found)}, failed {len(errors)} -> {errors_path}")
    if args.details_csv:
        print(f"Details CSV                         : {args.details_csv}")
    print("=" * 60)
    return 130 if interrupted else 0


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def write_links(path: Path, links: list[str]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as out:
        for link in links:
            out.write(link + "\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find records with the same file listed more than once, "
                    "by filename (offline) or by checksum (DSpace API)."
    )
    parser.add_argument("csv_file", type=Path, help="Path to the CSV data dump")
    parser.add_argument(
        "-o", "--output", type=Path, default=Path("duplicate_file_records.txt"),
        help="Output txt file (default: duplicate_file_records.txt)",
    )
    parser.add_argument(
        "--handle-base", default=DEFAULT_HANDLE_BASE,
        help=f"Prefix prepended to the handle (default: {DEFAULT_HANDLE_BASE})",
    )

    api = parser.add_argument_group("checksum mode (DSpace API)")
    api.add_argument("--checksum", action="store_true",
                     help="Compare bitstream checksums via the DSpace REST API instead of filenames")
    api.add_argument("--api-root", default=os.environ.get("DSPACE_API_ROOT"),
                     help="REST API root, e.g. https://repo.example.org/server/api "
                          "(default: $DSPACE_API_ROOT)")
    api.add_argument("--username", default=os.environ.get("DSPACE_USERNAME"),
                     help="DSpace login e-mail (default: $DSPACE_USERNAME)")
    api.add_argument("--password-env", default="DSPACE_PASSWORD",
                     help="Environment variable holding the password; prompted for if unset "
                          "(default: DSPACE_PASSWORD)")
    api.add_argument("--skip-login", action="store_true",
                     help="Query anonymously (restricted bitstreams will fail or be hidden)")
    api.add_argument("--details-csv", type=Path,
                     help="Also write one row per duplicate group (checksum, filenames, bitstream uuids)")
    api.add_argument("--page-size", type=int, default=100,
                     help="Page size for bundle/bitstream listings (default: 100)")
    api.add_argument("--connect-timeout", type=float, default=30.0, help="Seconds (default: 30)")
    api.add_argument("--read-timeout", type=float, default=90.0, help="Seconds (default: 90)")
    api.add_argument("--max-attempts", type=int, default=8,
                     help="Total attempts per request, first try included (default: 8)")
    api.add_argument("--backoff-base", type=float, default=2.0,
                     help="Initial retry wait in seconds, doubled each retry (default: 2)")
    api.add_argument("--backoff-max", type=float, default=60.0,
                     help="Upper bound for the retry wait in seconds (default: 60)")
    api.add_argument("--request-delay", type=float, default=0.1,
                     help="Pause before every request in seconds (default: 0.1)")
    api.add_argument("-v", "--verbose", action="store_true", help="Debug logging")

    args = parser.parse_args()
    if args.checksum:
        if not args.api_root:
            parser.error("--checksum needs --api-root (or $DSPACE_API_ROOT)")
        if not args.skip_login and not args.username:
            parser.error("--checksum needs --username (or $DSPACE_USERNAME), or --skip-login")
    return args


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    base = args.handle_base if args.handle_base.endswith("/") else args.handle_base + "/"

    total_records = 0
    records_with_files = 0
    records_with_multiple_files = 0
    total_files = 0
    skipped_no_handle = 0
    extra_copies = 0                      # surplus occurrences beyond the first
    problem_handles: list[str] = []
    dup_name_counter: Counter = Counter()  # filename -> number of records it is duplicated in
    candidates: list[Candidate] = []       # records with >1 file, for checksum mode

    # csv.field_size_limit: abstracts etc. can be large
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))

    with open(args.csv_file, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        fieldnames = reader.fieldnames or []
        missing = [c for c in (HANDLE_COL, PATHS_COL) if c not in fieldnames]
        if missing:
            print(f"ERROR: column(s) not found in CSV: {', '.join(missing)}", file=sys.stderr)
            print(f"Available columns: {fieldnames}", file=sys.stderr)
            return 1
        has_uuid = UUID_COL in fieldnames

        for row in reader:
            total_records += 1
            filenames = extract_filenames(row[PATHS_COL] or "")
            if not filenames:
                continue

            records_with_files += 1
            total_files += len(filenames)
            if len(filenames) < 2:
                continue
            records_with_multiple_files += 1

            handle = (row[HANDLE_COL] or "").strip()
            counts = Counter(filenames)
            duplicated = {name: n for name, n in counts.items() if n > 1}

            if not handle:
                if duplicated or args.checksum:
                    skipped_no_handle += 1
                continue

            if args.checksum:
                uuid = (row.get(UUID_COL) or "").strip() if has_uuid else ""
                candidates.append(Candidate(handle=handle, uuid=uuid, filenames=filenames))

            if duplicated:
                problem_handles.append(base + handle)
                extra_copies += sum(n - 1 for n in duplicated.values())
                dup_name_counter.update(duplicated.keys())

    # ---- stats ----
    print("=" * 60)
    print(f"Input file                          : {args.csv_file}")
    print(f"Output file                         : {args.output}")
    print(f"Mode                                : {'checksum (DSpace API)' if args.checksum else 'filename'}")
    print("-" * 60)
    print(f"Records scanned                     : {total_records}")
    print(f"Records with at least one file      : {records_with_files}")
    print(f"Records with more than one file     : {records_with_multiple_files}")
    print(f"Total files listed                  : {total_files}")
    print("-" * 60)
    print(f"Records with dup filenames (CSV)    : {len(problem_handles)}")
    print(f"Surplus duplicate file entries      : {extra_copies}")
    if records_with_files:
        pct = 100 * len(problem_handles) / records_with_files
        print(f"Share of records that have files    : {pct:.2f}%")
    if skipped_no_handle:
        print(f"WARNING: records skipped (no handle): {skipped_no_handle}")
    if dup_name_counter:
        print("Most frequently duplicated filenames (name: records):")
        for name, n in dup_name_counter.most_common(5):
            print(f"  {name}: {n}")

    if args.checksum:
        sys.stdout.flush()
        return run_checksum_check(args, candidates, base)

    write_links(args.output, problem_handles)
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
