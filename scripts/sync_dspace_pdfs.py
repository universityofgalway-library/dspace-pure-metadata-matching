#!/usr/bin/env python3
"""
sync_dspace_pdfs.py

Make sure every PDF listed in a DSpace metadata CSV is present in a local
folder, downloading missing ones from DSpace, and report the records whose
PDFs are (still) not available locally.

For every record (CSV row) with a non-empty "pdf_handle_paths" cell:

  1. Each file is taken from "pdf_handle_paths" (the DSpace file ID, e.g.
     "/10379/6474/1/Some%20file.pdf") together with the matching link in
     "pdf_links" (".../server/api/core/bitstreams/<bitstream-uuid>/content").
     Several files are separated by " ; ".

  2. Name check -- the file name is decoded robustly:
       * percent-encoding, including double encoding ("%2527" -> "'"),
       * HTML character references, including those that were percent-encoded
         ("%26%23769%3B" -> "&#769;" -> combining acute accent) and
         double-escaped ones ("&amp;#769;"),
       * Unicode normalisation (NFC and NFKC, so "e" + combining accent equals
         "é", and the "fl" ligature equals "fl"),
       * characters that cannot appear in a file name ("/" from "%2F",
         Windows-illegal characters, control characters).
     A local file counts as a name match when its name equals any of the
     decoded / partially decoded / encoded / sanitised spellings, or when it
     matches loosely (case, accents and punctuation ignored, and Pure-style
     "_769_" remnants of un-decoded entities recognised) -- the same rules as
     add_pdfs_to_pure.py.

  3. Hash check -- DSpace stores an MD5 checksum and the size of every
     bitstream (GET /server/api/core/bitstreams/<uuid>). A local file only
     counts as the record's file when its MD5 equals the DSpace checksum. This
     matters because many unrelated records share generic names such as
     "thesis.pdf". With --scan-hashes, files that were renamed locally are
     found by their checksum alone. Local checksums and DSpace checksums are
     cached (--cache-file), so later runs are fast.
     When DSpace does not give a checksum (e.g. a restricted file while not
     logged in, or --offline), the file is accepted on name + size + PDF
     sanity only and marked "present_unverified" (or treated as missing with
     --require-verified).

  4. Missing files are downloaded (unless --check-only / --offline): streamed
     to a temporary ".part" file while the MD5 is computed, checked against
     the DSpace checksum and size, checked to be a PDF, then atomically moved
     into place. An existing local file is never overwritten: if the preferred
     name is taken by a different file, the new one is saved as
     "<name>__<bitstream-uuid>.pdf".

  5. Network robustness: separate connect / read timeouts, a wall-clock limit
     per download, a maximum file size, retries with exponential backoff for
     connection errors, timeouts, HTTP 429 and 5xx (honouring Retry-After),
     a polite delay between DSpace requests, and a re-login on HTTP 401 when
     logged in.

Modes:
  (default)        check local copies, download what is missing
  --check-only     check local copies, download nothing
  --offline        check local copies without any network access
  --download-only  download EVERY file of every record (all files listed in
                   pdf_handle_paths, several per record where present) without
                   checking whether local copies already exist. Downloads are
                   still verified (DSpace MD5 and size, PDF header). Existing
                   files are never overwritten: a file whose name is already
                   taken by different content is saved as
                   "<name>__<bitstream-uuid>.pdf"; if identical content is
                   already there under that name, the existing file is kept
                   (status "identical_exists"). A bitstream listed twice under
                   the same file name is downloaded once per run.

Licences (--licenses, combinable with every mode above):
  For every processed record, the deposit licence "license.txt" is looked up
  in the item's LICENSE bundle (GET /server/api/core/items/<uuid>/bundles,
  then GET /server/api/core/bundles/<bundle-uuid>/bitstreams) and saved as
  "<pdf-dir>/licenses/<record UUID>_license.txt". The same rules as for PDFs
  apply: the DSpace MD5 and size are checked, existing files are never
  overwritten (a different licence is saved as
  "<uuid>_license__<bitstream-uuid>.txt"), --check-only / --offline only
  check, --download-only downloads without checking first. Licence lookups
  are cached in the checksum cache. Results go to license_report_<ts>.csv;
  the PDF reports are unchanged.
  --licenses-only does the same for licences alone: PDFs are neither checked
  nor downloaded, no PDF reports are written, and every record in the CSV is
  processed, including records without PDFs (the API root is then taken
  from pdf_links where present, otherwise give --dspace-api-root).

Outputs (in --log-dir, time-stamped):
  missing_pdfs_<ts>.csv   records with at least one PDF not available locally
                          after the run (in --check-only / --offline mode:
                          before any download; in --download-only mode: the
                          records with at least one failed download). Written row by row, so it
                          survives an interrupted run.
  file_report_<ts>.csv    one row per file with its status, local path, MD5.
  license_report_<ts>.csv one row per record with its licence status (only
                          with --licenses).
  run_<ts>.log            full log.

Usage:
  python sync_dspace_pdfs.py --csv enriched_dspace_items.csv --pdf-dir ./dspace_pdfs
  python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --check-only
  python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --offline
  python sync_dspace_pdfs.py --csv items.csv --download-only            (into ./dspace_pdfs)
  python sync_dspace_pdfs.py --csv items.csv --download-only --pdf-dir /data/pdfs
  python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs \
      --username me@example.org --password ...        (or DSPACE_USERNAME / DSPACE_PASSWORD)
  python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --licenses
  python sync_dspace_pdfs.py --csv items.csv --pdf-dir ./dspace_pdfs --licenses-only

Requires: requests. Optional: tqdm (progress bar), python-dotenv (.env file).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote, unquote

import requests

try:
    from tqdm import tqdm
except ImportError:  # progress bar is optional
    tqdm = None

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_args, **_kwargs):
        return False


RUN_TS = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
log = logging.getLogger("sync_dspace_pdfs")

# Separator between several values in one DSpace CSV cell (" ; "). At least
# one side must be whitespace, so a ";" inside a value is never split.
MULTI_VALUE_SEPARATOR = re.compile(r"\s+;\s*|\s*;\s+")
OUTPUT_SEPARATOR = " ; "

BITSTREAM_UUID_RE = re.compile(
    r"/bitstreams/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)", re.IGNORECASE)
API_ROOT_RE = re.compile(r"^(https?://[^/]+(?:/[^/]+)*?/server/api)/", re.IGNORECASE)
DOI_RE = re.compile(r"^(?:https?:/{1,2})?(?:(?:dx\.)?doi\.org/|doi\s*:?\s*|:)?(10\.\S+)$", re.IGNORECASE)
REPOSITORY_DOI_PREFIX = "10.13025/"

PCT_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")
HTML_REF_RE = re.compile(r"&(?:#\d+|#[xX][0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]{1,31});")
ENTITY_DIGIT_RUN_RE = re.compile(r"_\d{2,6}_")      # "&#769;" after Pure-style punctuation replacement
ILLEGAL_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                          *(f"LPT{i}" for i in range(1, 10))}
MAX_FILENAME_BYTES = 240                             # below the usual 255-byte limit, leaves room for ".part"
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}
CHUNK_SIZE = 1024 * 256

ITEM_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
LICENSE_BUNDLE_NAME = "LICENSE"
LICENSE_FILE_NAME = "license.txt"
LICENSE_SUBDIR = "licenses"
MAX_API_PAGES = 50                                   # safety limit when following "next" links


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def split_multi(value: str) -> list[str]:
    """Values of a multi-valued DSpace CSV cell, stripped, empty ones dropped."""
    return [v.strip() for v in MULTI_VALUE_SEPARATOR.split((value or "").strip()) if v.strip()]


def safe_path(path: str) -> str:
    """Long-path prefix on Windows; no-op elsewhere."""
    if sys.platform == "win32":
        abs_path = os.path.abspath(path)
        return abs_path if abs_path.startswith("\\\\?\\") else "\\\\?\\" + abs_path
    return path


def bitstream_uuid_from_link(link: str) -> str:
    match = BITSTREAM_UUID_RE.search(link or "")
    return match.group(1).lower() if match else ""


def dspace_api_root_from_links(links) -> str | None:
    for link in links:
        match = API_ROOT_RE.match(link or "")
        if match:
            return match.group(1)
    return None


def repository_dois(row: dict) -> list[str]:
    """Repository DOIs (10.13025) from dc.identifier.uri and dc.identifier.doi, normalised, unique."""
    found = []
    for column in ("dc.identifier.uri", "dc.identifier.doi"):
        for value in split_multi(row.get(column, "")):
            match = DOI_RE.match(value.strip())
            if not match:
                continue
            doi = match.group(1).rstrip(".").lower()
            if doi.startswith(REPOSITORY_DOI_PREFIX):
                url = f"https://doi.org/{doi}"
                if url not in found:
                    found.append(url)
    return found


def handle_from_uri(uri_cell: str) -> str:
    """First Handle in dc.identifier.uri ("http://hdl.handle.net/10379/123" -> "10379/123")."""
    for value in split_multi(uri_cell):
        match = re.match(r"^(?:https?://)?(?:www\.|hdl\.)?handle\.net/(\S+?)/*$", value, re.IGNORECASE)
        if match:
            return match.group(1)
    return ""


def human_size(num: int | None) -> str:
    if num is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return str(num)


def md5_of_file(path: str) -> str:
    digest = hashlib.md5()
    with open(safe_path(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pdf_problem_in_file(path: str) -> str | None:
    """Why a file is not an acceptable PDF, or None. Same rule as add_pdfs_to_pure.py."""
    try:
        size = os.path.getsize(safe_path(path))
        with open(safe_path(path), "rb") as fh:
            head = fh.read(1024)
    except OSError as exc:
        return f"cannot read file: {exc}"
    if size == 0:
        return "empty file (0 bytes)"
    if size <= 1024:
        return f"file is under 1 KB ({size} bytes)"
    if b"%PDF" not in head:
        return f"no %PDF header in the first 1 KB (first bytes: {head[:8]!r})"
    return None


# ---------------------------------------------------------------------------
# File-name decoding and comparison
# ---------------------------------------------------------------------------

def _unquote_once(text: str) -> str:
    """Percent-decode once as UTF-8; if the escapes are not valid UTF-8, as Latin-1 (old DSpace exports)."""
    try:
        return unquote(text, errors="strict")
    except UnicodeDecodeError:
        return unquote(text, encoding="latin-1")


def percent_decode_fully(text: str, max_rounds: int = 4) -> list[str]:
    """
    Every stage of repeated percent-decoding: [raw, decoded once, decoded twice, ...].
    Decoding repeats only while the text still contains a valid "%XX" escape,
    so "%2527" -> "%27" -> "'" while a literal "50% off" is left alone.
    """
    stages = [text]
    current = text
    for _ in range(max_rounds):
        if not PCT_ESCAPE_RE.search(current):
            break
        decoded = _unquote_once(current)
        if decoded == current:
            break
        stages.append(decoded)
        current = decoded
    return stages


def html_unescape_fully(text: str, max_rounds: int = 3) -> str:
    """Decode HTML character references, repeatedly ("&amp;#769;" -> "&#769;" -> U+0301)."""
    for _ in range(max_rounds):
        if not HTML_REF_RE.search(text):
            break
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    return text


def sanitize_filename(name: str, fallback: str = "file.pdf") -> str:
    """
    Portable, safe file name: path separators, Windows-illegal and control
    characters -> "_", no leading/trailing dots or spaces, no reserved device
    names, at most MAX_FILENAME_BYTES bytes in UTF-8 (extension kept).
    """
    name = ILLEGAL_FILENAME_CHARS_RE.sub("_", name).strip().strip(".").strip()
    if not name or name in {".", ".."}:
        name = fallback
    stem, ext = os.path.splitext(name)
    if stem.upper() in WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"
    if len(ext.encode("utf-8")) > 16:          # not a real extension
        stem, ext = stem + ext, ""
    while len((stem + ext).encode("utf-8")) > MAX_FILENAME_BYTES and stem:
        stem = stem[:-1]
    return (stem.rstrip(". ") or "file") + ext


def decoded_filename(raw_name: str) -> str:
    """The real file name: fully percent-decoded, HTML-unescaped, NFC-normalised."""
    decoded = percent_decode_fully(raw_name.strip())[-1]
    return unicodedata.normalize("NFC", html_unescape_fully(decoded))


def preferred_local_name(raw_name: str) -> str:
    """
    Name used when saving a new download. Same convention as
    add_pdfs_to_pure.py (HTML-unescape + NFKC), but fully percent-decoded and
    always sanitised (a "%2F" in a DSpace name must never become a directory).
    """
    decoded = percent_decode_fully(raw_name.strip())[-1]
    return sanitize_filename(unicodedata.normalize("NFKC", html_unescape_fully(decoded)))


def candidate_local_names(raw_name: str, extra_names=()) -> list[str]:
    """
    Every spelling under which this file may already have been saved: raw,
    each percent-decoding stage, with and without HTML unescaping, NFC / NFKC /
    NFD, Windows-sanitised, and re-percent-encoded. Order: most likely first.
    """
    seeds = []
    for stage in percent_decode_fully(raw_name.strip()):
        seeds += [stage, html.unescape(stage), html_unescape_fully(stage)]
    seeds += [n for n in extra_names if n]
    names = []

    def add(name):
        if name and "/" not in name and "\x00" not in name and name not in (".", "..") and name not in names:
            names.append(name)

    preferred = preferred_local_name(raw_name)
    add(preferred)
    for seed in seeds:
        for form in ("NFC", "NFKC", "NFD"):
            normalised = unicodedata.normalize(form, seed)
            add(normalised)
            add(re.sub(r'[\\/:*?"<>|]', "_", normalised))       # add_pdfs_to_pure.py on Windows
            add(sanitize_filename(normalised))
    for seed in list(names):
        add(quote(seed, safe=""))                                 # add_pdfs_to_pure.py --source local fallback
    return names


def _strip_accents(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))


def _drop_accented_letters(name: str) -> str:
    out = []
    for c in unicodedata.normalize("NFKD", name):
        if unicodedata.combining(c):
            if out:
                out.pop()
            continue
        out.append(c)
    return "".join(out)


def _punctuation_to_underscore(name: str) -> str:
    return re.sub(r"[^\w.\- ]", "_", name)


def loose_name_key(name: str) -> str:
    """Case, accents and punctuation ignored (file_name_key of add_pdfs_to_pure.py)."""
    step = unicodedata.normalize("NFKC", html_unescape_fully(name))
    return _punctuation_to_underscore(_strip_accents(step)).lower()


def garbled_name_key(name: str) -> str | None:
    """Key of a name that contains "_NNN_" runs, with the runs removed; None otherwise."""
    clean = unicodedata.normalize("NFKC", html_unescape_fully(name))
    if not ENTITY_DIGIT_RUN_RE.search(clean):
        return None
    return _punctuation_to_underscore(ENTITY_DIGIT_RUN_RE.sub("", _strip_accents(clean))).lower()


def accented_letter_count(name: str) -> int:
    decomposed = unicodedata.normalize("NFKD", html_unescape_fully(name))
    return sum(1 for c in decomposed if unicodedata.combining(c))


def is_garbled_copy_of(garbled: str, clean: str) -> bool:
    """"Me_769_liacin.pdf" is a garbled copy of "Méliacin.pdf" (as in add_pdfs_to_pure.py)."""
    key = garbled_name_key(garbled)
    if key is None:
        return False
    runs = len(ENTITY_DIGIT_RUN_RE.findall(unicodedata.normalize("NFKC", html_unescape_fully(garbled))))
    if accented_letter_count(clean) < runs:
        return False
    clean_n = unicodedata.normalize("NFKC", html_unescape_fully(clean))
    return key in {_punctuation_to_underscore(_strip_accents(clean_n)).lower(),
                   _punctuation_to_underscore(_drop_accented_letters(clean_n)).lower()}


def garbled_lookup_keys(clean: str) -> set[str]:
    clean_n = unicodedata.normalize("NFKC", html_unescape_fully(clean))
    return {_punctuation_to_underscore(_strip_accents(clean_n)).lower(),
            _punctuation_to_underscore(_drop_accented_letters(clean_n)).lower()}


def disambiguated_name(preferred: str, bitstream_uuid: str, n: int | None = None) -> str:
    """"<stem>__<bitstream UUID hex>[_<n>]<ext>" -- used when the preferred name is taken."""
    stem, ext = os.path.splitext(preferred)
    suffix = f"__{(bitstream_uuid or 'nouuid').replace('-', '')}" + (f"_{n}" if n else "")
    budget = MAX_FILENAME_BYTES - len((suffix + ext).encode("utf-8"))
    while len(stem.encode("utf-8")) > budget and stem:
        stem = stem[:-1]
    return sanitize_filename(f"{stem}{suffix}{ext}")


# ---------------------------------------------------------------------------
# Cache (local MD5s and DSpace bitstream metadata)
# ---------------------------------------------------------------------------

class Cache:
    """
    JSON cache:
      local      : abs path -> {size, mtime_ns, md5}   (re-hashed when size/mtime change)
      bitstreams : uuid     -> {name, size, md5, algorithm, fetched}
      licenses   : item uuid -> {bitstream_uuid, name, size, md5, algorithm, link, fetched}
                               or {none: true, reason, fetched} when the item has no license.txt
    """

    def __init__(self, path: str | None):
        self.path = path
        self.local: dict = {}
        self.bitstreams: dict = {}
        self.licenses: dict = {}
        self.dirty = False
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                self.local = data.get("local", {}) or {}
                self.bitstreams = data.get("bitstreams", {}) or {}
                self.licenses = data.get("licenses", {}) or {}
                log.info("Loaded cache %s (%d local hashes, %d bitstreams, %d licences)",
                         path, len(self.local), len(self.bitstreams), len(self.licenses))
            except (OSError, ValueError) as exc:
                log.warning("Cache %s unreadable (%s) — starting with an empty cache", path, exc)

    def local_md5(self, path: str) -> str:
        abs_path = os.path.abspath(path)
        stat = os.stat(safe_path(abs_path))
        entry = self.local.get(abs_path)
        if entry and entry.get("size") == stat.st_size and entry.get("mtime_ns") == stat.st_mtime_ns:
            return entry["md5"]
        md5 = md5_of_file(abs_path)
        self.local[abs_path] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "md5": md5}
        self.dirty = True
        return md5

    def remember_local(self, path: str, md5: str):
        abs_path = os.path.abspath(path)
        stat = os.stat(safe_path(abs_path))
        self.local[abs_path] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "md5": md5}
        self.dirty = True

    def save(self):
        if not self.path or not self.dirty:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".cache_", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"local": self.local, "bitstreams": self.bitstreams, "licenses": self.licenses},
                          fh, ensure_ascii=False)
            os.replace(tmp, self.path)
            self.dirty = False
        except OSError as exc:
            log.warning("Could not save cache %s: %s", self.path, exc)
            try:
                os.remove(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Local folder index
# ---------------------------------------------------------------------------

class LocalIndex:
    """Index of the files in the PDF folder (top level only) by exact, NFC, loose and garbled name."""

    def __init__(self, pdf_dir: str, cache: "Cache | None" = None, scan: bool = True):
        self.pdf_dir = pdf_dir
        self.by_name: dict[str, str] = {}
        self.by_nfc: dict[str, list[str]] = defaultdict(list)
        self.by_loose: dict[str, list[str]] = defaultdict(list)
        self.by_garbled: dict[str, list[str]] = defaultdict(list)
        self.by_md5: dict[str, list[str]] = defaultdict(list)
        self.hashes_scanned = False
        if scan and os.path.isdir(pdf_dir):
            with os.scandir(safe_path(pdf_dir)) as entries:
                for entry in entries:
                    if entry.is_file() and not entry.name.endswith(".part") and not entry.name.startswith("."):
                        self.add(entry.name, self._cached_md5(cache, entry))

    @staticmethod
    def _cached_md5(cache, entry) -> str | None:
        """MD5 from the cache if the file is unchanged (same size and mtime) -- no hashing needed."""
        if cache is None:
            return None
        cached = cache.local.get(os.path.abspath(entry.path))
        if not cached:
            return None
        try:
            stat = entry.stat()
        except OSError:
            return None
        if cached.get("size") == stat.st_size and cached.get("mtime_ns") == stat.st_mtime_ns:
            return cached.get("md5")
        return None

    def path_of(self, name: str) -> str:
        return os.path.join(self.pdf_dir, name)

    def add(self, name: str, md5: str | None = None):
        if name in self.by_name:
            return
        path = self.path_of(name)
        self.by_name[name] = path
        self.by_nfc[unicodedata.normalize("NFC", name)].append(path)
        self.by_loose[loose_name_key(name)].append(path)
        garbled = garbled_name_key(name)
        if garbled is not None:
            self.by_garbled[garbled].append(path)
        if md5:
            self.by_md5[md5].append(path)

    def scan_hashes(self, cache: Cache, show_progress: bool):
        paths = list(self.by_name.values())
        log.info("Hashing %d local files (cached hashes are reused)...", len(paths))
        iterator = tqdm(paths, desc="Hashing local files", unit="file") if (tqdm and show_progress) else paths
        for path in iterator:
            try:
                md5 = cache.local_md5(path)
                if path not in self.by_md5[md5]:
                    self.by_md5[md5].append(path)
            except OSError as exc:
                log.warning("Cannot hash %s: %s", path, exc)
        self.hashes_scanned = True

    def name_candidates(self, names: list[str], clean_name: str) -> tuple[list[str], list[str]]:
        """(exact-name matches, loose/garbled-name matches), each without duplicates."""
        exact, loose = [], []
        for name in names:
            if name in self.by_name:
                exact.append(self.by_name[name])
            for path in self.by_nfc.get(unicodedata.normalize("NFC", name), []):
                exact.append(path)
        for name in names[:3]:
            loose += self.by_loose.get(loose_name_key(name), [])
        for key in garbled_lookup_keys(clean_name):
            for path in self.by_garbled.get(key, []):
                if is_garbled_copy_of(os.path.basename(path), clean_name):
                    loose.append(path)
        exact = list(dict.fromkeys(exact))
        loose = [p for p in dict.fromkeys(loose) if p not in exact]
        return exact, loose


# ---------------------------------------------------------------------------
# DSpace client
# ---------------------------------------------------------------------------

class DownloadError(Exception):
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class DSpaceClient:
    """
    Polite, robust HTTP access to DSpace: (connect, read) timeouts, retries
    with exponential backoff + jitter for connection errors, timeouts, 429 and
    5xx (Retry-After honoured), a minimum delay between requests, optional
    login (CSRF -> authn/login -> authn/status, as in add_pdfs_to_pure.py)
    and one re-login on HTTP 401.
    """

    def __init__(self, api_root: str | None, username: str | None, password: str | None,
                 connect_timeout: float, read_timeout: float, retries: int, backoff: float,
                 delay: float, user_agent: str):
        self.api_root = (api_root or "").rstrip("/") or None
        self.username = username
        self.password = password
        self.timeout = (connect_timeout, read_timeout)
        self.retries = max(0, retries)
        self.backoff = max(0.1, backoff)
        self.delay = max(0.0, delay)
        self.logged_in = False
        self._last_request = 0.0
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent

    # -- pacing / retry ----------------------------------------------------
    def _pace(self):
        wait = self.delay - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def backoff_seconds(self, attempt: int, response: requests.Response | None = None) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After", "").strip()
            if retry_after.isdigit():
                return min(float(retry_after), 300.0)
        return min(self.backoff * (2 ** attempt), 120.0) * (0.75 + random.random() / 2)

    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        """One HTTP request with retries. Returns the final response (any status); raises after the last failure."""
        kwargs.setdefault("timeout", self.timeout)
        relogged = False
        attempt = 0
        while True:
            self._pace()
            try:
                resp = self.session.request(method, url, **kwargs)
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
                if attempt >= self.retries:
                    raise
                pause = self.backoff_seconds(attempt)
                log.debug("    %s %s failed (%s) — retry %d/%d in %.1fs", method, url, exc, attempt + 1,
                          self.retries, pause)
                time.sleep(pause)
                attempt += 1
                continue
            if resp.status_code == 401 and self.logged_in and not relogged:
                resp.close()
                log.info("    DSpace returned 401 — logging in again")
                self.login()
                relogged = True
                continue
            if resp.status_code in RETRY_STATUSES and attempt < self.retries:
                pause = self.backoff_seconds(attempt, resp)
                log.debug("    %s %s -> HTTP %d — retry %d/%d in %.1fs", method, url, resp.status_code,
                          attempt + 1, self.retries, pause)
                resp.close()
                time.sleep(pause)
                attempt += 1
                continue
            return resp

    # -- login -------------------------------------------------------------
    def login(self):
        if not self.api_root:
            raise RuntimeError("DSpace API root unknown — use --dspace-api-root or DSPACE_API_ROOT")
        self.session.headers.pop("Authorization", None)
        r = self.session.post(f"{self.api_root}/security/csrf", headers={"Accept": "application/json"},
                              timeout=self.timeout)
        if r.status_code == 404:   # DSpace 7.0-7.4 used /csrf
            r = self.session.post(f"{self.api_root}/csrf", headers={"Accept": "application/json"},
                                  timeout=self.timeout)
        token = r.headers.get("DSPACE-XSRF-TOKEN") or self.session.cookies.get("DSPACE-XSRF-COOKIE")
        if not token:
            raise RuntimeError(f"No CSRF token returned by DSpace (HTTP {r.status_code})")
        self.session.headers["X-XSRF-TOKEN"] = token
        r2 = self.session.post(f"{self.api_root}/authn/login",
                               data={"user": self.username, "password": self.password},
                               headers={"Content-Type": "application/x-www-form-urlencoded",
                                        "Accept": "application/json"},
                               timeout=self.timeout)
        new_token = r2.headers.get("DSPACE-XSRF-TOKEN")
        if new_token:
            self.session.headers["X-XSRF-TOKEN"] = new_token
        r2.raise_for_status()
        jwt = r2.headers.get("Authorization") or self.session.cookies.get("Authorization-cookie")
        if not jwt:
            raise RuntimeError("No Authorization token returned by DSpace during login")
        self.session.headers["Authorization"] = jwt
        r3 = self.session.get(f"{self.api_root}/authn/status", headers={"Accept": "application/json"},
                              timeout=self.timeout)
        r3.raise_for_status()
        if not r3.json().get("authenticated", False):
            raise RuntimeError("DSpace did not confirm the login")
        self.logged_in = True

    # -- bitstream metadata --------------------------------------------------
    def bitstream_metadata(self, bitstream_uuid: str, link: str) -> tuple[dict | None, str | None]:
        """({name, size, md5, algorithm}, None) or (None, reason)."""
        api_root = self.api_root or dspace_api_root_from_links([link])
        if not api_root or not bitstream_uuid:
            return None, "no DSpace API root / bitstream UUID"
        url = f"{api_root}/core/bitstreams/{bitstream_uuid}"
        try:
            resp = self.request("GET", url, headers={"Accept": "application/json"})
        except requests.RequestException as exc:
            return None, f"metadata request failed: {exc}"
        try:
            if resp.status_code != 200:
                return None, f"metadata HTTP {resp.status_code}"
            data = resp.json()
        except ValueError:
            return None, "metadata response is not JSON"
        finally:
            resp.close()
        return bitstream_info_from_json(data), None

    # -- licence (LICENSE bundle) ---------------------------------------------
    def get_json(self, url: str, params: dict | None = None) -> tuple[dict | None, str | None]:
        """(parsed JSON, None) for HTTP 200, else (None, reason)."""
        try:
            resp = self.request("GET", url, params=params, headers={"Accept": "application/json"})
        except requests.RequestException as exc:
            return None, f"request failed: {exc}"
        try:
            if resp.status_code != 200:
                extra = (" (restricted — log in with --username/--password)"
                         if resp.status_code in (401, 403) else "")
                return None, f"HTTP {resp.status_code} for {url}{extra}"
            data = resp.json()
            return (data, None) if isinstance(data, dict) else (None, f"unexpected JSON from {url}")
        except ValueError:
            return None, f"response from {url} is not JSON"
        finally:
            resp.close()

    def get_embedded_list(self, url: str, key: str, params: dict | None = None) -> tuple[list | None, str | None]:
        """All objects in _embedded[key] of a paged HAL collection, following "next" links."""
        results = []
        pages = 0
        while url and pages < MAX_API_PAGES:
            data, reason = self.get_json(url, params)
            if data is None:
                return None, reason
            results += (data.get("_embedded") or {}).get(key) or []
            url = ((data.get("_links") or {}).get("next") or {}).get("href")
            params = None       # the "next" link already carries the paging parameters
            pages += 1
        return results, None

    def license_metadata(self, item_uuid: str, link_hints=()) -> tuple[dict | None, str | None]:
        """
        The item's deposit licence ("license.txt" in the LICENSE bundle):
          ({bitstream_uuid, name, size, md5, algorithm, link, fetched}, None)  -- licence found
          ({none: True, reason, fetched}, None)                               -- item has no licence
          (None, reason)                                                      -- lookup failed
        """
        api_root = self.api_root or dspace_api_root_from_links(link_hints)
        if not api_root:
            return None, "DSpace API root unknown — use --dspace-api-root or DSPACE_API_ROOT"
        bundles, reason = self.get_embedded_list(f"{api_root}/core/items/{item_uuid}/bundles", "bundles",
                                                 {"size": 100})
        if bundles is None:
            return None, f"bundles: {reason}"
        now = datetime.now().isoformat(timespec="seconds")
        license_bundles = [b for b in bundles if (b.get("name") or "").upper() == LICENSE_BUNDLE_NAME]
        if not license_bundles:
            return {"none": True, "reason": "item has no LICENSE bundle", "fetched": now}, None
        bitstreams = []
        for bundle in license_bundles:
            href = ((bundle.get("_links") or {}).get("bitstreams") or {}).get("href")
            if not href and bundle.get("uuid"):
                href = f"{api_root}/core/bundles/{bundle['uuid']}/bitstreams"
            if not href:
                continue
            found, reason = self.get_embedded_list(href, "bitstreams", {"size": 100})
            if found is None:
                return None, f"LICENSE bundle bitstreams: {reason}"
            bitstreams += found
        chosen = [b for b in bitstreams if (b.get("name") or "").lower() == LICENSE_FILE_NAME]
        if not chosen:
            names = ", ".join(b.get("name") or "?" for b in bitstreams) or "empty bundle"
            return {"none": True, "reason": f"no {LICENSE_FILE_NAME} in LICENSE bundle ({names})",
                    "fetched": now}, None
        bitstream = chosen[0]
        uuid = (bitstream.get("uuid") or bitstream.get("id") or "").lower()
        link = ((bitstream.get("_links") or {}).get("content") or {}).get("href") or (
            f"{api_root}/core/bitstreams/{uuid}/content" if uuid else "")
        if not link:
            return None, "licence bitstream has no UUID / content link"
        info = bitstream_info_from_json(bitstream)
        info.update({"bitstream_uuid": uuid, "link": link})
        return info, None

    # -- download ----------------------------------------------------------
    def download(self, url: str, dest_dir: str, max_bytes: int, max_seconds: float,
                 expected_size: int | None) -> tuple[str, str, int]:
        """
        Stream url into a temporary ".part" file in dest_dir. Returns
        (temp_path, md5, size). The whole download (not only the request) is
        retried on transient errors. Raises DownloadError.
        """
        attempt = 0
        while True:
            try:
                return self._download_once(url, dest_dir, max_bytes, max_seconds, expected_size)
            except DownloadError as exc:
                if not exc.retryable or attempt >= self.retries:
                    raise
                pause = self.backoff_seconds(attempt)
                log.info("    ↻ %s — retrying download (%d/%d) in %.1fs", exc, attempt + 1, self.retries, pause)
                time.sleep(pause)
                attempt += 1

    def _download_once(self, url, dest_dir, max_bytes, max_seconds, expected_size):
        try:
            resp = self.request("GET", url, stream=True, allow_redirects=True)
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
            raise DownloadError(f"connection failed: {exc}", retryable=True)
        except requests.RequestException as exc:
            raise DownloadError(f"request failed: {exc}")
        with resp:
            if resp.status_code != 200:
                raise DownloadError(f"HTTP {resp.status_code}" + (
                    " (restricted/embargoed — log in with --username/--password)" if resp.status_code in (401, 403)
                    else ""), retryable=resp.status_code in RETRY_STATUSES)
            content_type = resp.headers.get("Content-Type", "").lower()
            if "text/html" in content_type:
                raise DownloadError("DSpace returned an HTML page instead of the file")
            length = resp.headers.get("Content-Length")
            length = int(length) if length and length.isdigit() else None
            if length is not None and length > max_bytes:
                raise DownloadError(f"file too large ({human_size(length)} > --max-size)")

            fd, tmp_path = tempfile.mkstemp(prefix=".dl_", suffix=".part", dir=safe_path(dest_dir))
            digest = hashlib.md5()
            size = 0
            started = time.monotonic()
            try:
                with os.fdopen(fd, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > max_bytes:
                            raise DownloadError(f"file too large (> {human_size(max_bytes)}, --max-size)")
                        if time.monotonic() - started > max_seconds:
                            raise DownloadError(f"download took longer than {max_seconds:.0f}s "
                                                f"(--max-download-seconds)", retryable=True)
                        digest.update(chunk)
                        fh.write(chunk)
                    fh.flush()
                    os.fsync(fh.fileno())
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
                _remove_quietly(tmp_path)
                raise DownloadError(f"transfer interrupted: {exc}", retryable=True)
            except BaseException:
                _remove_quietly(tmp_path)
                raise
            if length is not None and size != length:
                _remove_quietly(tmp_path)
                raise DownloadError(f"truncated transfer ({size} of {length} bytes)", retryable=True)
            if expected_size is not None and size != expected_size:
                _remove_quietly(tmp_path)
                raise DownloadError(f"size {size} differs from DSpace sizeBytes {expected_size}", retryable=True)
            return tmp_path, digest.hexdigest(), size


def _remove_quietly(path: str):
    try:
        os.remove(safe_path(path))
    except OSError:
        pass


def bitstream_info_from_json(data: dict) -> dict:
    """{name, size, md5, algorithm, fetched} from a DSpace bitstream JSON object."""
    checksum = data.get("checkSum") or {}
    algorithm = (checksum.get("checkSumAlgorithm") or "").upper()
    value = (checksum.get("value") or "").strip().lower()
    size = data.get("sizeBytes")
    return {
        "name": data.get("name") or "",
        "size": size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None,
        "md5": value if algorithm == "MD5" and re.fullmatch(r"[0-9a-f]{32}", value) else None,
        "algorithm": algorithm or None,
        "fetched": datetime.now().isoformat(timespec="seconds"),
    }


def place_without_overwrite(tmp: str, final_path: str):
    """Move tmp to final_path; raises FileExistsError (or OSError) instead of overwriting."""
    # os.link fails if the target exists: never overwrite a file.
    try:
        os.link(safe_path(tmp), safe_path(final_path))
        os.remove(safe_path(tmp))
    except (OSError, NotImplementedError) as exc:
        if os.path.exists(safe_path(final_path)):
            raise FileExistsError(final_path) from exc
        os.replace(safe_path(tmp), safe_path(final_path))


# ---------------------------------------------------------------------------
# Per-file processing
# ---------------------------------------------------------------------------

@dataclass
class FileItem:
    handle_path: str          # DSpace file ID, as in pdf_handle_paths
    link: str                 # as in pdf_links
    bitstream_uuid: str
    raw_name: str             # last path segment of handle_path, as in the CSV
    clean_name: str           # fully decoded
    status: str = ""
    local_path: str = ""
    md5: str = ""
    dspace_md5: str = ""
    dspace_size: int | None = None
    detail: str = ""
    notes: list = field(default_factory=list)

    @property
    def available(self) -> bool:
        return self.status in ("present_verified", "present_unverified", "downloaded", "identical_exists")


@dataclass
class LicenseItem:
    item_uuid: str
    status: str = ""
    local_path: str = ""
    md5: str = ""
    dspace_md5: str = ""
    dspace_size: int | None = None
    bitstream_uuid: str = ""
    link: str = ""
    detail: str = ""
    notes: list = field(default_factory=list)

    @property
    def available(self) -> bool:
        return self.status in ("present_verified", "present_unverified", "downloaded", "identical_exists")


def license_file_name(item_uuid: str, bitstream_uuid: str = "", n: int | None = None) -> str:
    """"<uuid>_license.txt"; with a bitstream UUID "<uuid>_license__<hex>[_<n>].txt" (preferred name taken)."""
    if not bitstream_uuid and not n:
        return f"{item_uuid}_license.txt"
    suffix = f"__{(bitstream_uuid or 'nouuid').replace('-', '')}" + (f"_{n}" if n else "")
    return f"{item_uuid}_license{suffix}.txt"


def parse_files(row: dict) -> tuple[list[FileItem], list[str]]:
    """Files of a record, pairing pdf_handle_paths with pdf_links by position."""
    paths = split_multi(row.get("pdf_handle_paths", ""))
    links = split_multi(row.get("pdf_links", ""))
    problems = []
    if links and len(links) != len(paths):
        problems.append(f"{len(paths)} pdf_handle_paths but {len(links)} pdf_links — pairing by position")
    items = []
    for i, path in enumerate(paths):
        link = links[i] if i < len(links) else ""
        raw = path.rstrip("/").split("/")[-1]
        items.append(FileItem(handle_path=path, link=link, bitstream_uuid=bitstream_uuid_from_link(link),
                              raw_name=raw, clean_name=decoded_filename(raw)))
    return items, problems


class Syncer:
    def __init__(self, args, cache: Cache, index: LocalIndex, client: DSpaceClient | None):
        self.args = args
        self.cache = cache
        self.index = index
        self.client = client
        self.counts = defaultdict(int)
        self.name_counts: dict[str, int] = defaultdict(int)   # loose name key -> files in the CSV with it
        self.done_bitstreams: dict[tuple, tuple] = {}          # --download-only: (uuid, name) -> (status, path, md5)
        self.license_counts = defaultdict(int)
        self.done_licenses: dict[str, tuple] = {}              # item uuid -> (status, path, md5), per run
        self.license_dir = os.path.join(args.pdf_dir, LICENSE_SUBDIR)

    # -- DSpace checksum ----------------------------------------------------
    def expected(self, item: FileItem) -> dict | None:
        uuid = item.bitstream_uuid
        if not uuid:
            item.notes.append("no bitstream UUID in pdf_links")
            return None
        cached = self.cache.bitstreams.get(uuid)
        if cached and not self.args.refresh_checksums:
            return cached
        if self.client is None:
            return cached
        meta, reason = self.client.bitstream_metadata(uuid, item.link)
        if meta is None:
            item.notes.append(f"no DSpace checksum ({reason})")
            return cached
        self.cache.bitstreams[uuid] = meta
        self.cache.dirty = True
        return meta

    # -- local check --------------------------------------------------------
    def find_local(self, item: FileItem, meta: dict | None) -> bool:
        expected_md5 = (meta or {}).get("md5")
        expected_size = (meta or {}).get("size")
        item.dspace_md5 = expected_md5 or ""
        item.dspace_size = expected_size
        extra = [meta.get("name")] if meta and meta.get("name") else []
        own_name = disambiguated_name(preferred_local_name(item.raw_name), item.bitstream_uuid)
        names = [own_name] + candidate_local_names(item.raw_name, extra)
        exact, loose = self.index.name_candidates(names, item.clean_name)

        if expected_md5:
            mismatched = []
            for path in exact + loose:
                try:
                    md5 = self.cache.local_md5(path)
                except OSError as exc:
                    item.notes.append(f"cannot read {os.path.basename(path)}: {exc}")
                    continue
                if md5 == expected_md5:
                    item.status, item.local_path, item.md5 = "present_verified", path, md5
                    item.detail = "name and MD5 match" if path in exact else "loose name match, MD5 match"
                    return True
                mismatched.append(os.path.basename(path))
            for path in self.index.by_md5.get(expected_md5, []):
                try:   # re-check: the cached hash may be stale
                    if self.cache.local_md5(path) != expected_md5:
                        continue
                except OSError:
                    continue
                item.status, item.local_path, item.md5 = "present_verified", path, expected_md5
                item.detail = "found by MD5 under another name"
                return True
            if mismatched:
                item.notes.append("same-name local file(s) have a different MD5 (another record's file or "
                                  f"outdated/corrupt copy): {', '.join(mismatched)}")
            return False

        # No checksum available: name + size + PDF sanity only.
        for path in exact + loose:
            try:
                size = os.path.getsize(safe_path(path))
            except OSError:
                continue
            if expected_size is not None and size != expected_size:
                item.notes.append(f"{os.path.basename(path)}: size {size} ≠ DSpace {expected_size}")
                continue
            problem = pdf_problem_in_file(path)
            if problem and not self.args.allow_non_pdf:
                item.notes.append(f"{os.path.basename(path)}: {problem}")
                continue
            item.status, item.local_path = "present_unverified", path
            item.detail = ("name" + (" + size" if expected_size is not None else "") + " match, no checksum"
                           + ("" if path in exact else " (loose name match)"))
            shared = self.name_counts.get(loose_name_key(item.clean_name), 0)
            if shared > 1 and os.path.basename(path) != own_name:
                item.detail += (f"; WARNING: {shared} files in the CSV share this name — "
                                "the local file may belong to another record")
            if self.args.require_verified:
                item.status = "unverified"
                return False
            return True
        return False

    # -- download -----------------------------------------------------------
    def download(self, item: FileItem, meta: dict | None):
        if not item.link:
            item.status, item.detail = "missing", "no download link in pdf_links"
            return
        expected_md5 = (meta or {}).get("md5")
        expected_size = (meta or {}).get("size")
        try:
            tmp, md5, size = self.client.download(item.link, self.args.pdf_dir, self.args.max_size_bytes,
                                                  self.args.max_download_seconds, expected_size)
        except DownloadError as exc:
            item.status, item.detail = "download_failed", str(exc)
            return
        except requests.RequestException as exc:
            item.status, item.detail = "download_failed", f"request error: {exc}"
            return
        except OSError as exc:
            item.status, item.detail = "download_failed", f"cannot write to {self.args.pdf_dir}: {exc}"
            return

        if expected_md5 and md5 != expected_md5:
            _remove_quietly(tmp)
            item.status, item.detail = "download_failed", f"MD5 {md5} differs from DSpace checksum {expected_md5}"
            return
        problem = pdf_problem_in_file(tmp)
        if problem and not self.args.allow_non_pdf:
            _remove_quietly(tmp)
            item.status, item.detail = "download_failed", f"not a valid PDF: {problem}"
            return

        target = self.choose_target_name(item, md5)
        if target is None:      # identical content already saved under that name meanwhile
            _remove_quietly(tmp)
            return
        final_path = os.path.join(self.args.pdf_dir, target)
        try:
            place_without_overwrite(tmp, final_path)
        except OSError as exc:
            _remove_quietly(tmp)
            item.status, item.detail = "download_failed", f"cannot save as '{target}': {exc}"
            return
        self.cache.remember_local(final_path, md5)
        self.index.add(target, md5)
        item.status, item.local_path, item.md5 = "downloaded", final_path, md5
        item.detail = (f"{human_size(size)}, MD5 verified" if expected_md5 else
                       f"{human_size(size)}, no DSpace checksum to verify against")

    def choose_target_name(self, item: FileItem, md5: str) -> str | None:
        preferred = preferred_local_name(item.raw_name)
        for name in (preferred, disambiguated_name(preferred, item.bitstream_uuid)):
            path = os.path.join(self.args.pdf_dir, name)
            if not os.path.exists(safe_path(path)):
                return name
            try:
                if self.cache.local_md5(path) == md5:
                    item.status = "identical_exists" if self.args.download_only else "present_verified"
                    item.local_path, item.md5 = path, md5
                    item.detail = "downloaded; identical file already in the folder under this name — kept it"
                    return None
            except OSError:
                pass
        n = 2
        while True:
            name = disambiguated_name(preferred, item.bitstream_uuid, n)
            if not os.path.exists(safe_path(os.path.join(self.args.pdf_dir, name))):
                return name
            n += 1

    # -- one file ------------------------------------------------------------
    def process(self, item: FileItem):
        if self.args.download_only:
            self.process_download_only(item)
            return
        meta = self.expected(item)
        if self.find_local(item, meta):
            self.counts[item.status] += 1
            return
        if self.args.check_only or self.client is None:
            if not item.status:
                item.status = "missing"
            item.detail = item.detail or "not found locally"
            self.counts[item.status] += 1
            return
        log.info("    ⬇ downloading %s", item.clean_name)
        self.download(item, meta)
        self.counts[item.status] += 1

    def process_download_only(self, item: FileItem):
        """Download without looking for an existing local copy (the DSpace checksum is still used to verify)."""
        key = (item.bitstream_uuid, preferred_local_name(item.raw_name))
        done = self.done_bitstreams.get(key) if item.bitstream_uuid else None
        if done:
            item.status, item.local_path, item.md5 = done
            item.detail = "same bitstream and file name already downloaded earlier in this run"
            self.counts[item.status] += 1
            return
        meta = self.expected(item)
        item.dspace_md5 = (meta or {}).get("md5") or ""
        item.dspace_size = (meta or {}).get("size")
        log.info("    ⬇ downloading %s", item.clean_name)
        self.download(item, meta)
        if item.available and item.bitstream_uuid:
            self.done_bitstreams[key] = (item.status, item.local_path, item.md5)
        self.counts[item.status] += 1

    # -- licences (--licenses) -----------------------------------------------
    def license_meta(self, lic: LicenseItem, row: dict) -> dict | None:
        """Licence bitstream metadata from the cache or DSpace (None when unknown)."""
        cached = self.cache.licenses.get(lic.item_uuid)
        if cached and not self.args.refresh_checksums:
            return cached
        if self.client is None:
            return cached
        meta, reason = self.client.license_metadata(lic.item_uuid, split_multi(row.get("pdf_links", "")))
        if meta is None:
            lic.notes.append(f"no DSpace licence information ({reason})")
            return cached
        self.cache.licenses[lic.item_uuid] = meta
        self.cache.dirty = True
        return meta

    def process_license(self, row: dict) -> LicenseItem:
        item_uuid = (row.get("uuid") or "").strip().lower()
        lic = LicenseItem(item_uuid=item_uuid)
        if not ITEM_UUID_RE.match(item_uuid):     # also keeps the CSV value from becoming a path
            lic.status, lic.detail = "error", f"invalid record UUID {item_uuid!r}"
        elif item_uuid in self.done_licenses:
            lic.status, lic.local_path, lic.md5 = self.done_licenses[item_uuid]
            lic.detail = "record listed again in the CSV; licence handled earlier in this run"
        else:
            self._process_license(lic, row)
            if lic.available:
                self.done_licenses[item_uuid] = (lic.status, lic.local_path, lic.md5)
        if lic.notes:
            lic.detail = "; ".join(filter(None, [lic.detail] + lic.notes))
        self.license_counts[lic.status] += 1
        return lic

    def _process_license(self, lic: LicenseItem, row: dict):
        meta = self.license_meta(lic, row)
        has_license = bool(meta) and not meta.get("none")
        if has_license:
            lic.bitstream_uuid = meta.get("bitstream_uuid") or ""
            lic.link = meta.get("link") or ""
            lic.dspace_md5 = meta.get("md5") or ""
            lic.dspace_size = meta.get("size")

        if not self.args.download_only and self.find_local_license(lic, meta):
            if meta and meta.get("none"):
                lic.notes.append(f"DSpace lists no licence: {meta.get('reason')}")
            return
        if meta and meta.get("none"):
            lic.status, lic.detail = "no_license", meta.get("reason") or "item has no license.txt"
            return
        if self.args.check_only or self.client is None:
            if not lic.status:
                lic.status = "missing"
            lic.detail = lic.detail or "not found locally"
            return
        if not has_license:
            lic.status = "unavailable"
            lic.detail = "licence could not be looked up in DSpace"
            return
        log.info("    ⬇ downloading licence of %s", lic.item_uuid)
        self.download_license(lic)

    def find_local_license(self, lic: LicenseItem, meta: dict | None) -> bool:
        names = [license_file_name(lic.item_uuid)]
        if lic.bitstream_uuid:
            names.append(license_file_name(lic.item_uuid, lic.bitstream_uuid))
        existing = [p for p in (os.path.join(self.license_dir, n) for n in names) if os.path.isfile(safe_path(p))]
        if lic.dspace_md5:
            for path in existing:
                md5 = self.cache.local_md5(path)
                if md5 == lic.dspace_md5:
                    lic.status, lic.local_path, lic.md5 = "present_verified", path, md5
                    lic.detail = "MD5 matches DSpace"
                    return True
            if existing:
                lic.notes.append("local licence file(s) differ from the DSpace licence (kept, not overwritten): "
                                 + ", ".join(os.path.basename(p) for p in existing))
            return False
        for path in existing:
            size = os.path.getsize(safe_path(path))
            if size == 0:
                lic.notes.append(f"{os.path.basename(path)}: empty file")
                continue
            if lic.dspace_size is not None and size != lic.dspace_size:
                lic.notes.append(f"{os.path.basename(path)}: size {size} ≠ DSpace {lic.dspace_size}")
                continue
            lic.status, lic.local_path = "present_unverified", path
            lic.detail = "file present" + (" + size match" if lic.dspace_size is not None else "") + ", no checksum"
            if self.args.require_verified:
                lic.status = "unverified"
                return False
            return True
        return False

    def download_license(self, lic: LicenseItem):
        if not lic.link:
            lic.status, lic.detail = "download_failed", "no licence download link"
            return
        try:
            tmp, md5, size = self.client.download(lic.link, self.license_dir, self.args.max_size_bytes,
                                                  self.args.max_download_seconds, lic.dspace_size)
        except DownloadError as exc:
            lic.status, lic.detail = "download_failed", str(exc)
            return
        except requests.RequestException as exc:
            lic.status, lic.detail = "download_failed", f"request error: {exc}"
            return
        except OSError as exc:
            lic.status, lic.detail = "download_failed", f"cannot write to {self.license_dir}: {exc}"
            return
        if lic.dspace_md5 and md5 != lic.dspace_md5:
            _remove_quietly(tmp)
            lic.status, lic.detail = "download_failed", f"MD5 {md5} differs from DSpace checksum {lic.dspace_md5}"
            return
        if size == 0:
            _remove_quietly(tmp)
            lic.status, lic.detail = "download_failed", "empty licence file (0 bytes)"
            return

        target = None
        candidates = [license_file_name(lic.item_uuid)]
        if lic.bitstream_uuid:
            candidates.append(license_file_name(lic.item_uuid, lic.bitstream_uuid))
        for name in candidates:
            path = os.path.join(self.license_dir, name)
            if not os.path.exists(safe_path(path)):
                target = name
                break
            try:
                if self.cache.local_md5(path) == md5:
                    _remove_quietly(tmp)
                    lic.status = "identical_exists" if self.args.download_only else "present_verified"
                    lic.local_path, lic.md5 = path, md5
                    lic.detail = "downloaded; identical licence already in the folder under this name — kept it"
                    return
            except OSError:
                pass
        n = 2
        while target is None:
            name = license_file_name(lic.item_uuid, lic.bitstream_uuid, n)
            if not os.path.exists(safe_path(os.path.join(self.license_dir, name))):
                target = name
            n += 1

        final_path = os.path.join(self.license_dir, target)
        try:
            place_without_overwrite(tmp, final_path)
        except OSError as exc:
            _remove_quietly(tmp)
            lic.status, lic.detail = "download_failed", f"cannot save as '{target}': {exc}"
            return
        self.cache.remember_local(final_path, md5)
        lic.status, lic.local_path, lic.md5 = "downloaded", final_path, md5
        lic.detail = (f"{human_size(size)}, MD5 verified" if lic.dspace_md5 else
                      f"{human_size(size)}, no DSpace checksum to verify against")


# ---------------------------------------------------------------------------
# Logging / output
# ---------------------------------------------------------------------------

class TqdmHandler(logging.StreamHandler):
    def emit(self, record):
        try:
            msg = self.format(record)
            if tqdm is not None:
                tqdm.write(msg, file=sys.stdout)
            else:
                print(msg, file=sys.stdout)
        except Exception:
            self.handleError(record)


def setup_logging(log_path: str, verbose: bool):
    log.setLevel(logging.DEBUG)
    console = TqdmHandler()
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(message)s"))
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(console)
    log.addHandler(file_handler)


MISSING_FIELDS = [
    "dspace_uuid", "handle", "repository_doi", "title",
    "file_names", "dspace_file_ids", "bitstream_links", "bitstream_uuids",
    "n_files", "n_missing", "statuses", "reasons",
]
FILE_REPORT_FIELDS = [
    "dspace_uuid", "handle", "repository_doi", "title",
    "file_name", "dspace_file_id", "bitstream_link", "bitstream_uuid",
    "status", "local_path", "local_md5", "dspace_md5", "dspace_size", "detail",
]
LICENSE_REPORT_FIELDS = [
    "dspace_uuid", "handle", "repository_doi", "title",
    "bitstream_link", "bitstream_uuid",
    "status", "local_path", "local_md5", "dspace_md5", "dspace_size", "detail",
]


def parse_size(text: str) -> int:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMG]?)B?\s*", text.upper())
    if not match:
        raise argparse.ArgumentTypeError(f"invalid size: {text!r} (e.g. 500MB, 2GB)")
    return int(float(match.group(1)) * {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}[match.group(2)])


def main(argv=None):
    load_dotenv()
    p = argparse.ArgumentParser(description="Check DSpace PDFs against a local folder, download missing ones "
                                            "and report records whose PDFs are not available locally.")
    p.add_argument("--csv", required=True, help="DSpace metadata CSV (with pdf_handle_paths and pdf_links)")
    p.add_argument("--pdf-dir", default="./dspace_pdfs",
                   help="Local PDF folder / download folder, created if missing (default: ./dspace_pdfs)")
    p.add_argument("--log-dir", default="./pdf_sync_logs", help="Reports and logs (default: ./pdf_sync_logs)")
    p.add_argument("--cache-file", default=None,
                   help="Checksum cache (default: <log-dir>/pdf_checksum_cache.json; 'none' to disable)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check-only", action="store_true",
                      help="Do not download; still asks DSpace for checksums to verify local files")
    mode.add_argument("--download-only", action="store_true",
                      help="Download every file of every record into --pdf-dir without checking for existing "
                           "local copies (downloads are still checksum-verified; nothing is overwritten)")
    mode.add_argument("--offline", action="store_true",
                      help="No network at all: name/size/PDF checks plus cached checksums only")
    p.add_argument("--require-verified", action="store_true",
                   help="Count a local file without a matching DSpace MD5 as missing (download it again)")
    p.add_argument("--scan-hashes", action="store_true",
                   help="Hash every local file so renamed copies are found by MD5 (cached between runs)")
    p.add_argument("--refresh-checksums", action="store_true",
                   help="Ask DSpace again for checksums that are already cached")
    p.add_argument("--licenses", action="store_true",
                   help=f"Also get each record's {LICENSE_FILE_NAME} (LICENSE bundle) and save it as "
                        f"<pdf-dir>/{LICENSE_SUBDIR}/<record UUID>_license.txt; follows the chosen mode")
    p.add_argument("--licenses-only", action="store_true",
                   help="Only handle licences, no PDFs: every record in the CSV (with or without PDFs) is "
                        "processed; combinable with --check-only / --offline / --download-only")
    p.add_argument("--allow-non-pdf", action="store_true",
                   help="Accept files that do not look like PDFs (no %%PDF header / under 1 KB)")
    p.add_argument("--collection", action="append", default=[],
                   help="Only rows whose collection_names contains this collection (exact, case-insensitive; "
                        "repeatable). Default: all rows")
    p.add_argument("--limit", type=int, default=None, help="Process only the first N records (testing)")
    p.add_argument("--username", default=os.getenv("DSPACE_USERNAME"), help="DSpace login (or DSPACE_USERNAME)")
    p.add_argument("--password", default=os.getenv("DSPACE_PASSWORD"), help="DSpace password (or DSPACE_PASSWORD)")
    p.add_argument("--dspace-api-root", default=os.getenv("DSPACE_API_ROOT"),
                   help="e.g. https://researchrepository.universityofgalway.ie/server/api "
                        "(default: derived from pdf_links)")
    p.add_argument("--connect-timeout", type=float, default=15, help="Seconds to connect (default 15)")
    p.add_argument("--read-timeout", type=float, default=120,
                   help="Seconds without receiving data before giving up (default 120)")
    p.add_argument("--max-download-seconds", type=float, default=900,
                   help="Wall-clock limit for one download (default 900)")
    p.add_argument("--max-size", type=parse_size, default=parse_size("2GB"), dest="max_size_bytes",
                   help="Largest file to download (default 2GB)")
    p.add_argument("--retries", type=int, default=4, help="Retries for transient errors (default 4)")
    p.add_argument("--backoff", type=float, default=2.0, help="Initial backoff seconds, doubled per retry (default 2)")
    p.add_argument("--delay", type=float, default=1.0, help="Minimum seconds between DSpace requests (default 1)")
    p.add_argument("--user-agent", default="dspace-pdf-sync/1.0")
    p.add_argument("--verbose", "-v", action="store_true")
    args = p.parse_args(argv)

    os.makedirs(args.log_dir, exist_ok=True)
    run_log = os.path.join(args.log_dir, f"run_{RUN_TS}.log")
    missing_csv = os.path.join(args.log_dir, f"missing_pdfs_{RUN_TS}.csv")
    file_csv = os.path.join(args.log_dir, f"file_report_{RUN_TS}.csv")
    license_csv = os.path.join(args.log_dir, f"license_report_{RUN_TS}.csv")
    setup_logging(run_log, args.verbose)
    if args.cache_file is None:
        args.cache_file = os.path.join(args.log_dir, "pdf_checksum_cache.json")
    elif args.cache_file.lower() == "none":
        args.cache_file = None

    if not os.path.isfile(args.csv):
        log.error("CSV not found: %s", args.csv)
        return 2
    if args.download_only and (args.scan_hashes or args.require_verified):
        log.error("--scan-hashes and --require-verified check local copies; they cannot be used with --download-only")
        return 2
    if args.licenses_only:
        args.licenses = True
        if args.scan_hashes:
            log.error("--scan-hashes looks for renamed PDFs; it cannot be used with --licenses-only")
            return 2
    if bool(args.username) != bool(args.password):
        log.error("Give both --username and --password (or neither)")
        return 2
    if not (args.check_only or args.offline):
        try:
            os.makedirs(safe_path(args.pdf_dir), exist_ok=True)
        except OSError as exc:
            log.error("Cannot create --pdf-dir %s: %s", args.pdf_dir, exc)
            return 2
        if args.licenses:
            try:
                os.makedirs(safe_path(os.path.join(args.pdf_dir, LICENSE_SUBDIR)), exist_ok=True)
            except OSError as exc:
                log.error("Cannot create licence folder in %s: %s", args.pdf_dir, exc)
                return 2
    elif not os.path.isdir(args.pdf_dir):
        log.warning("--pdf-dir %s does not exist — every file will be reported missing", args.pdf_dir)

    # -- read CSV -----------------------------------------------------------
    csv.field_size_limit(min(sys.maxsize, 2 ** 31 - 1))
    with open(args.csv, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        required = {"uuid"} if args.licenses_only else {"uuid", "pdf_handle_paths"}
        missing_cols = required - set(reader.fieldnames or [])
        if missing_cols:
            log.error("CSV lacks column(s): %s", ", ".join(sorted(missing_cols)))
            return 2
        if "pdf_links" not in (reader.fieldnames or []) and not args.licenses_only:
            log.warning("CSV has no pdf_links column — files cannot be checked against DSpace or downloaded")
        rows = list(reader)
    wanted = {c.strip().lower() for c in args.collection}
    if wanted:
        rows = [r for r in rows if {c.lower() for c in split_multi(r.get("collection_names", ""))} & wanted]
    if args.licenses_only:
        records = [r for r in rows if (r.get("uuid") or "").strip()]
    else:
        records = [r for r in rows if (r.get("pdf_handle_paths") or "").strip()]
    if args.limit:
        records = records[:args.limit]

    log.info("=" * 70)
    log.info("DSpace PDF sync — %s", RUN_TS)
    log.info("  CSV            : %s (%d rows%s)", args.csv, len(rows), f", collections {sorted(wanted)}" if wanted else "")
    if args.licenses_only:
        log.info("  Records        : %d (licences only — PDFs are not checked or downloaded)", len(records))
    else:
        log.info("  Records w/ PDFs: %d", len(records))
        log.info("  PDF folder     : %s", os.path.abspath(args.pdf_dir))
    log.info("  Mode           : %s", "download only (no local check)" if args.download_only else "offline"
             if args.offline else "check only" if args.check_only else "check + download")
    if args.licenses:
        log.info("  Licences       : %s", os.path.abspath(os.path.join(args.pdf_dir, LICENSE_SUBDIR)))
    log.info("  Timeouts       : connect %ss, read %ss, per download %ss; retries %d; delay %ss",
             args.connect_timeout, args.read_timeout, args.max_download_seconds, args.retries, args.delay)
    log.info("=" * 70)

    cache = Cache(args.cache_file)
    index = LocalIndex(args.pdf_dir, cache, scan=not (args.download_only or args.licenses_only))
    if not (args.download_only or args.licenses_only):
        log.info("Local folder: %d files", len(index.by_name))
    if args.scan_hashes:
        index.scan_hashes(cache, show_progress=True)
        cache.save()

    client = None
    if not args.offline:
        api_root = args.dspace_api_root or dspace_api_root_from_links(
            link for r in (rows if args.licenses_only else records) for link in split_multi(r.get("pdf_links", "")))
        if args.licenses_only and not api_root:
            log.error("DSpace API root unknown (no pdf_links in the CSV) — use --dspace-api-root or DSPACE_API_ROOT")
            return 2
        client = DSpaceClient(api_root, args.username, args.password, args.connect_timeout, args.read_timeout,
                              args.retries, args.backoff, args.delay, args.user_agent)
        if args.username:
            try:
                client.login()
                log.info("Logged in to DSpace as %s (%s)", args.username, api_root)
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                log.error("DSpace login failed (%s): %s", api_root, exc)
                return 1
        else:
            log.info("Not logged in — restricted/embargoed files will fail (HTTP 401/403)")

    syncer = Syncer(args, cache, index, client)
    for r in records:
        for item in parse_files(r)[0]:
            syncer.name_counts[loose_name_key(item.clean_name)] += 1

    do_pdfs = not args.licenses_only
    missing_fh = file_fh = missing_writer = file_writer = None
    if do_pdfs:
        missing_fh = open(missing_csv, "w", newline="", encoding="utf-8-sig")
        file_fh = open(file_csv, "w", newline="", encoding="utf-8-sig")
        missing_writer = csv.DictWriter(missing_fh, fieldnames=MISSING_FIELDS)
        file_writer = csv.DictWriter(file_fh, fieldnames=FILE_REPORT_FIELDS)
        missing_writer.writeheader()
        file_writer.writeheader()
    license_fh = license_writer = None
    if args.licenses:
        license_fh = open(license_csv, "w", newline="", encoding="utf-8-sig")
        license_writer = csv.DictWriter(license_fh, fieldnames=LICENSE_REPORT_FIELDS)
        license_writer.writeheader()

    records_missing = 0
    interrupted = False
    started = time.monotonic()
    iterator = tqdm(records, desc="Records", unit="rec") if tqdm else records
    try:
        for n, row in enumerate(iterator, start=1):
            uuid = (row.get("uuid") or "").strip()
            handle = (row.get("handle") or "").strip() or handle_from_uri(row.get("dc.identifier.uri", ""))
            title = (row.get("dc.title") or "").strip()
            repo_doi = OUTPUT_SEPARATOR.join(repository_dois(row))
            items, problems = parse_files(row) if do_pdfs else ([], [])
            for problem in problems:
                log.warning("[%s] %s", uuid, problem)
            log.debug("[%d/%d] %s %s", n, len(records), uuid, title[:70])

            for item in items:
                try:
                    syncer.process(item)
                except OSError as exc:
                    item.status, item.detail = "error", f"local file error: {exc}"
                    syncer.counts["error"] += 1
                if item.notes:
                    item.detail = "; ".join(filter(None, [item.detail] + item.notes))
                level = logging.DEBUG if item.available else logging.WARNING
                log.log(level, "  [%s] %s — %s: %s", uuid, item.clean_name, item.status, item.detail)
                file_writer.writerow({
                    "dspace_uuid": uuid, "handle": handle, "repository_doi": repo_doi, "title": title,
                    "file_name": item.clean_name, "dspace_file_id": item.handle_path,
                    "bitstream_link": item.link, "bitstream_uuid": item.bitstream_uuid,
                    "status": item.status, "local_path": item.local_path, "local_md5": item.md5,
                    "dspace_md5": item.dspace_md5,
                    "dspace_size": "" if item.dspace_size is None else item.dspace_size,
                    "detail": item.detail,
                })

            missing = [i for i in items if not i.available]
            if missing and do_pdfs:
                records_missing += 1
                missing_writer.writerow({
                    "dspace_uuid": uuid, "handle": handle, "repository_doi": repo_doi, "title": title,
                    "file_names": OUTPUT_SEPARATOR.join(i.clean_name for i in missing),
                    "dspace_file_ids": OUTPUT_SEPARATOR.join(i.handle_path for i in missing),
                    "bitstream_links": OUTPUT_SEPARATOR.join(i.link for i in missing),
                    "bitstream_uuids": OUTPUT_SEPARATOR.join(i.bitstream_uuid for i in missing),
                    "n_files": len(items), "n_missing": len(missing),
                    "statuses": OUTPUT_SEPARATOR.join(i.status for i in missing),
                    "reasons": " | ".join(f"{i.clean_name}: {i.detail}" for i in missing),
                })

            if args.licenses:
                try:
                    lic = syncer.process_license(row)
                except OSError as exc:
                    lic = LicenseItem(item_uuid=uuid, status="error", detail=f"local file error: {exc}")
                    syncer.license_counts["error"] += 1
                level = logging.DEBUG if lic.available or lic.status == "no_license" else logging.WARNING
                log.log(level, "  [%s] %s — %s: %s", uuid, LICENSE_FILE_NAME, lic.status, lic.detail)
                license_writer.writerow({
                    "dspace_uuid": uuid, "handle": handle, "repository_doi": repo_doi, "title": title,
                    "bitstream_link": lic.link, "bitstream_uuid": lic.bitstream_uuid,
                    "status": lic.status, "local_path": lic.local_path, "local_md5": lic.md5,
                    "dspace_md5": lic.dspace_md5,
                    "dspace_size": "" if lic.dspace_size is None else lic.dspace_size,
                    "detail": lic.detail,
                })
                license_fh.flush()

            if do_pdfs:
                missing_fh.flush()
                file_fh.flush()
            if n % 50 == 0:
                cache.save()
    except KeyboardInterrupt:
        interrupted = True
        log.warning("Interrupted — reports contain the records processed so far")
    finally:
        if do_pdfs:
            missing_fh.close()
            file_fh.close()
        if license_fh:
            license_fh.close()
        cache.save()

    elapsed = int(time.monotonic() - started)
    log.info("=" * 70)
    log.info("SUMMARY%s", " (interrupted)" if interrupted else "")
    for status in ("present_verified", "present_unverified", "downloaded", "identical_exists", "unverified", "missing",
                   "download_failed", "error"):
        if syncer.counts.get(status):
            log.info("  %-20s: %d files", status, syncer.counts[status])
    if do_pdfs:
        log.info("  Records lacking PDFs: %d of %d", records_missing, len(records))
    if args.licenses:
        log.info("  Licences:")
        for status in ("present_verified", "present_unverified", "downloaded", "identical_exists", "unverified",
                       "no_license", "missing", "unavailable", "download_failed", "error"):
            if syncer.license_counts.get(status):
                log.info("    %-18s: %d records", status, syncer.license_counts[status])
    log.info("  Time                : %02d:%02d:%02d", elapsed // 3600, elapsed % 3600 // 60, elapsed % 60)
    if do_pdfs:
        log.info("  Missing-PDF report  : %s", missing_csv)
        log.info("  Per-file report     : %s", file_csv)
    if args.licenses:
        log.info("  Licence report      : %s", license_csv)
    log.info("  Log                 : %s", run_log)
    log.info("=" * 70)
    return 130 if interrupted else 0


if __name__ == "__main__":
    sys.exit(main())
