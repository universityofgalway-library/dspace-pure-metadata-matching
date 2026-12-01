#!/usr/bin/env python3
"""
Find mismatches between licence metadata (dc.rights / dc.rights.uri) in a DSpace
export CSV and the licence actually deposited with each item (<uuid>_license.txt).

Usage:
    python find_license_mismatches.py METADATA_CSV LICENSE_DIR [-o OUTPUT_DIR] [--strict]

Output:
    license_mismatches_<date>.csv  (date taken from the end of the metadata filename)
    Columns: uuid, handle, title, dc.type, collection, dc.rights, dc.rights.uri,
             license, license.uri  (handle is a full https://hdl.handle.net/ link)
    `license` uses the same short form as dc.rights (e.g. "CC BY-NC-ND 3.0 IE"),
    and `license.uri` is the canonical Creative Commons URL for it.

Comparison rules:
    - Licence type (BY, BY-NC, BY-NC-ND, CC0, ...) must match.
    - Version / jurisdiction are compared only when dc.rights states them
      (so "CC BY-NC-ND" matches "CC BY-NC-ND 3.0 IE"). Use --strict to require
      them always.
    - Empty or unrecognisable dc.rights counts as a mismatch.
    - Items with no licence file, or whose licence file can't be identified,
      are not written to the CSV. Their uuids go to
      rows_without_license_<date>.txt and license_files_unrecognised_<date>.txt.
"""

import argparse
import csv
import os
import re
import sys
from datetime import date

try:
    from tqdm import tqdm
except ImportError:
    sys.exit("This script needs tqdm. Install it with:  pip install tqdm")

# Allow very large fields (long abstracts). On Windows a C long is 32-bit,
# so sys.maxsize is too big; 2**31 - 1 works everywhere.
csv.field_size_limit(2**31 - 1)

UUID_RE = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
LICENSE_FILE_RE = re.compile(rf"({UUID_RE})_license\.txt$", re.IGNORECASE)

# Jurisdiction names that may appear in licence names -> CC port codes.
# "International" / "Unported" mean no jurisdiction.
JURISDICTIONS = {
    "ireland": "ie", "united kingdom": "uk", "england and wales": "uk",
    "scotland": "scotland", "united states": "us", "germany": "de",
    "france": "fr", "spain": "es", "italy": "it", "netherlands": "nl",
    "australia": "au", "canada": "ca",
}
UNPORTED = {"international", "unported", "generic"}

ELEMENT_ORDER = ["NC", "ND", "SA"]

HANDLE_PREFIX = "https://hdl.handle.net/"


# --------------------------------------------------------------------------- #
# Licence model
# --------------------------------------------------------------------------- #
class Licence:
    """A parsed licence: code (e.g. 'BY-NC-ND', 'CC0', 'PDM'), version, jurisdiction."""

    def __init__(self, code, version=None, jurisdiction=None):
        self.code = code
        self.version = version
        self.jurisdiction = jurisdiction.lower() if jurisdiction else None

    @property
    def label(self):
        if self.code == "CC0":
            return "CC0 1.0" if self.version else "CC0"
        if self.code == "PDM":
            return "Public Domain Mark 1.0"
        parts = [f"CC {self.code}"]
        if self.version:
            parts.append(self.version)
        if self.jurisdiction:
            parts.append(self.jurisdiction.upper())
        return " ".join(parts)

    @property
    def uri(self):
        if self.code == "CC0":
            return "https://creativecommons.org/publicdomain/zero/1.0/"
        if self.code == "PDM":
            return "https://creativecommons.org/publicdomain/mark/1.0/"
        if not self.version:
            return ""  # can't build a URL without a version
        uri = f"https://creativecommons.org/licenses/{self.code.lower()}/{self.version}/"
        if self.jurisdiction:
            uri += f"{self.jurisdiction}/"
        return uri

    def matches(self, actual, strict=False):
        """Does this (metadata) licence agree with `actual` (the deposited one)?"""
        if self.code != actual.code:
            return False
        if self.code in ("CC0", "PDM"):
            return True
        if strict or self.version:
            if self.version != actual.version:
                return False
        if strict or self.jurisdiction:
            if self.jurisdiction != actual.jurisdiction:
                return False
        return True


def _code_from_elements(elements):
    found = set()
    for e in elements:
        e = e.lower().replace("-", "").replace(" ", "")
        if e.startswith("nc") or e.startswith("noncommercial"):
            found.add("NC")
        elif e.startswith("nd") or e.startswith("noderiv"):
            found.add("ND")
        elif e.startswith("sa") or e.startswith("sharealike"):
            found.add("SA")
    return "-".join(["BY"] + [e for e in ELEMENT_ORDER if e in found])


def _jurisdiction(word):
    if not word:
        return None
    w = word.strip().lower()
    if w in UNPORTED:
        return None
    if w in JURISDICTIONS:
        return JURISDICTIONS[w]
    if re.fullmatch(r"[a-z]{2}", w):
        return w
    return None


# URL form: creativecommons.org/licenses/by-nc-nd/3.0/ie/
URL_RE = re.compile(
    r"creativecommons\.org/(?:licenses/([a-z\-]+)/(\d\.\d)(?:/([a-z]{2,8}))?"
    r"|publicdomain/(zero|mark)/(\d\.\d))",
    re.IGNORECASE,
)
# Short form: CC BY-NC-ND 4.0 / CC-BY-NC / CC BY 3.0 IE / CC0
SHORT_RE = re.compile(
    r"\bCC[\s\-]?(0|BY(?:[\s\-]+(?:NC|ND|SA)\b)*)"
    r"(?:[\s\-]+(\d\.\d))?(?:[\s\-]+([A-Z]{2})\b)?",
    re.IGNORECASE,
)
# Long form: (Creative Commons) Attribution-NonCommercial-NoDerivs 3.0 Ireland
ELEMENT = r"(?:Non[\s\-]?Commercial|No[\s\-]?Deriv(?:atives|ative\s+Works|s)?|Share[\s\-]?Alike)"
LONG_RE = re.compile(
    rf"(Creative\s+Commons\s+)?Attribution((?:[\s\-]+{ELEMENT})*)"
    r"(?:\s+(\d\.\d))?(?:\s+(International|Unported|Generic|[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?))?",
)
PD_RE = re.compile(r"(Creative\s+Commons\s+Zero|CC0|Public\s+Domain\s+Dedication)", re.IGNORECASE)


def parse_from_url(text):
    m = URL_RE.search(text)
    if not m:
        return None, None
    if m.group(4):
        return Licence("CC0" if m.group(4).lower() == "zero" else "PDM", m.group(5)), m.start()
    code = m.group(1).upper()
    if not code.startswith("BY"):
        return None, None
    return Licence(_code_from_elements(code.split("-")[1:]), m.group(2), _jurisdiction(m.group(3))), m.start()


def parse_from_name(text):
    """Find the earliest licence name (short or long form) in text."""
    best = None
    m = SHORT_RE.search(text)
    if m:
        if m.group(1) == "0":
            lic = Licence("CC0")
        else:
            lic = Licence(_code_from_elements(re.split(r"[\s\-]+", m.group(1))[1:]),
                          m.group(2), _jurisdiction(m.group(3)))
        best = (lic, m.start())
    for m in LONG_RE.finditer(text):
        # A bare "Attribution" with neither "Creative Commons" nor a version is
        # probably ordinary prose ("Attribution - You must give credit ...").
        if not m.group(1) and not m.group(3):
            continue
        elements = re.findall(ELEMENT, m.group(2) or "", re.IGNORECASE)
        lic = Licence(_code_from_elements(elements), m.group(3), _jurisdiction(m.group(4)))
        if best is None or m.start() < best[1]:
            best = (lic, m.start())
        break
    m = PD_RE.search(text)
    if m and (best is None or m.start() < best[1]):
        best = (Licence("CC0", "1.0"), m.start())
    return best if best else (None, None)


def parse_licence_string(value):
    """Parse a short metadata value such as dc.rights or dc.rights.uri."""
    if not value or not value.strip():
        return None
    lic, _ = parse_from_url(value)
    if lic:
        return lic
    lic, _ = parse_from_name(value)
    return lic


# --------------------------------------------------------------------------- #
# Licence files
# --------------------------------------------------------------------------- #
def _normalise_text(text):
    # Re-join words/URLs split by hyphenation at line ends ("by-nc-\nnd" -> "by-nc-nd").
    text = re.sub(r"-[ \t]*\r?\n[ \t]*", "-", text)
    # URLs split across lines without a hyphen ("licenses/\nby/") -> join.
    text = re.sub(r"/[ \t]*\r?\n[ \t]*(?=[a-z0-9])", "/", text)
    return text


def _end_user_section(text):
    """
    Return the part of the file that describes the end-user licence, if the
    file is a deposit agreement with an 'End User Licence' heading. The section
    runs until an 'Important Note' (which lists alternative licences) if present.
    """
    m = re.search(r"^[ \t]*End[ \t]+User[ \t]+Licen[cs]e[ \t]*:?[ \t]*$", text,
                  re.IGNORECASE | re.MULTILINE)
    if not m:
        return None
    section = text[m.end():]
    stop = re.search(r"^[ \t]*Important[ \t]+Note", section, re.IGNORECASE | re.MULTILINE)
    return section[:stop.start()] if stop else section


def parse_licence_file(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        text = _normalise_text(f.read())

    region = _end_user_section(text) or text
    # Work paragraph by paragraph: the first paragraph that names a licence wins.
    # Within it, a URL is more precise than a name, so prefer the URL.
    for para in re.split(r"\n\s*\n", region):
        flat = re.sub(r"\s+", " ", para)
        url_lic, _ = parse_from_url(flat)
        name_lic, _ = parse_from_name(flat)
        if url_lic and name_lic and url_lic.code == name_lic.code:
            return url_lic
        if name_lic or url_lic:
            return name_lic or url_lic
    return None


def index_licence_files(folder):
    files = {}
    for name in os.listdir(folder):
        m = LICENSE_FILE_RE.search(name)
        if m:
            files[m.group(1).lower()] = os.path.join(folder, name)
    return files


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def date_from_filename(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    m = re.search(r"(\d{4}-\d{2}-\d{2}|\d{8})$", stem)
    if m:
        return m.group(1)
    print(f"WARNING: no date at the end of '{os.path.basename(path)}'; using today's date.",
          file=sys.stderr)
    return date.today().isoformat()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("metadata_csv", help="DSpace metadata export CSV")
    ap.add_argument("license_dir", help="Folder with <uuid>_license.txt files")
    ap.add_argument("-o", "--output-dir", default=".", help="Where to write the result (default: current folder)")
    ap.add_argument("--strict", action="store_true",
                    help="Also flag rows where dc.rights omits the version/jurisdiction")
    args = ap.parse_args()

    licence_files = index_licence_files(args.license_dir)
    run_date = date_from_filename(args.metadata_csv)
    out_path = os.path.join(args.output_dir, f"license_mismatches_{run_date}.csv")
    no_file_path = os.path.join(args.output_dir, f"rows_without_license_{run_date}.txt")
    unparsed_path = os.path.join(args.output_dir, f"license_files_unrecognised_{run_date}.txt")

    # Count rows first so the progress bar has a total (fields can contain
    # line breaks, so counting lines in the file would be wrong).
    with open(args.metadata_csv, encoding="utf-8-sig", newline="") as fin:
        total_rows = sum(1 for _ in csv.reader(fin)) - 1

    licence_cache = {}
    stats = {"rows": 0, "checked": 0, "mismatch": 0}
    no_file, unparsed_file = [], []

    with open(args.metadata_csv, encoding="utf-8-sig", newline="") as fin, \
         open(out_path, "w", encoding="utf-8", newline="") as fout:
        reader = csv.DictReader(fin)
        writer = csv.writer(fout)
        writer.writerow(["uuid", "handle", "title", "dc.type", "collection",
                         "dc.rights", "dc.rights.uri", "license", "license.uri"])
        has_uri_col = "dc.rights.uri" in (reader.fieldnames or [])

        for row in tqdm(reader, total=total_rows, desc="Checking items", unit="row"):
            stats["rows"] += 1
            uuid = (row.get("uuid") or "").strip().lower()
            path = licence_files.get(uuid)
            if not path:
                no_file.append(uuid)
                continue

            if path not in licence_cache:
                licence_cache[path] = parse_licence_file(path)
            actual = licence_cache[path]
            if actual is None:
                unparsed_file.append(uuid)
                continue

            stats["checked"] += 1
            rights = (row.get("dc.rights") or "").strip()
            rights_uri = (row.get("dc.rights.uri") or "").strip() if has_uri_col else ""

            declared = parse_licence_string(rights)
            declared_from_uri = parse_licence_string(rights_uri)

            ok = declared is not None and declared.matches(actual, args.strict)
            if declared is None and declared_from_uri is not None:
                ok = declared_from_uri.matches(actual, args.strict) and not rights
            if ok and declared_from_uri is not None and not declared_from_uri.matches(actual, args.strict):
                ok = False  # dc.rights agrees but dc.rights.uri points elsewhere

            if not ok:
                stats["mismatch"] += 1
                handle = (row.get("handle") or "").strip()
                if handle and not handle.lower().startswith("http"):
                    handle = HANDLE_PREFIX + handle
                writer.writerow([row.get("uuid", ""), handle, row.get("dc.title", ""),
                                 row.get("dc.type", ""), row.get("collection_names", ""),
                                 rights, rights_uri, actual.label, actual.uri])

    for path, uuids in ((no_file_path, no_file), (unparsed_path, unparsed_file)):
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(u + "\n" for u in uuids)

    print(f"Rows in metadata:             {stats['rows']}")
    print(f"Licence files found:          {len(licence_files)}")
    print(f"Rows checked:                 {stats['checked']}")
    print(f"Mismatches written:           {stats['mismatch']}  -> {out_path}")
    print(f"Rows with no licence file:    {len(no_file)}  -> {no_file_path}")
    print(f"Licence files not recognised: {len(unparsed_file)}  -> {unparsed_path}")


if __name__ == "__main__":
    main()
