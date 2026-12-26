"""Synchronous upload preflight. DataBridge still validates and stages every row."""

import csv
import hashlib
import io
import json
import os
import re
import time
import zipfile
import zlib
from contextlib import closing
from xml.parsers import expat

MAX_BYTES = 5 * 1024 * 1024
MAX_UNPACKED = 200 * 1024 * 1024
KEY = re.compile(r"incoming/[0-9a-f]{32}\.(csv|xlsx)")
WORKBOOK_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
_s3 = None


def _download(key, size):
    global _s3
    if _s3 is None:
        import boto3  # Included in the Lambda Python runtime.

        _s3 = boto3.client("s3")
    obj = _s3.get_object(Bucket=os.environ["UPLOAD_BUCKET"], Key=key)
    with closing(obj["Body"]) as stream:
        # Don't trust either the request or the object's metadata to bound memory.
        if obj["ContentLength"] != size:
            return b""
        return stream.read(size + 1)


def _valid_csv(data):
    csv.field_size_limit(MAX_BYTES)
    try:
        with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig", newline="") as src:
            rows = 0
            for row in csv.reader(src, strict=True):
                if any("\x00" in value or "\ufffd" in value for value in row):
                    return False
                if any(value.strip() for value in row):
                    rows += 1
            return rows >= 2  # Header and at least one nonblank data record.
    except (csv.Error, UnicodeDecodeError):
        return False


def _scan_xml(archive, part, root, on_element, on_text=None):
    """Stream a workbook part without building a tree or accepting XML entities."""
    parser = expat.ParserCreate(namespace_separator="}")
    first = True

    def start(name, attrs):
        nonlocal first
        name = name.rsplit("}", 1)[-1]
        if first and name != root:
            raise ValueError("wrong root")
        first = False
        on_element(name, attrs)

    def reject_doctype(*_):
        raise ValueError("unexpected DTD")

    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = reject_doctype
    parser.CharacterDataHandler = on_text
    with archive.open(part) as src:
        parser.ParseFile(src)


def _require_xml(archive, part, root, tag, attributes=None):
    match = None

    def find(name, attrs):
        nonlocal match
        if name == tag and match is None:
            local = {k.rsplit("}", 1)[-1]: v for k, v in attrs.items()}
            if not attributes or attributes.items() <= local.items():
                match = local

    _scan_xml(archive, part, root, find)
    if match is None:
        raise ValueError("missing workbook structure")
    return match


def _has_sheet_data(archive, path):
    # Stored values and shared-string IDs are <v>, inline string text is <t>.
    rows = 0
    row_pending = reading_value = False

    def start(name, _):
        nonlocal row_pending, reading_value
        if name == "row":
            row_pending = True
        reading_value = name in ("t", "v")

    def text(value):
        nonlocal rows, row_pending
        if row_pending and reading_value and value.strip():
            rows += 1
            row_pending = False

    _scan_xml(archive, path, "worksheet", start, text)
    return rows >= 2


def _valid_xlsx(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 2048 or len(set(archive.namelist())) != len(entries):
                return False
            if sum(item.file_size for item in entries) > MAX_UNPACKED:
                return False
            for item in entries:
                if item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    return False
                if item.filename.startswith("/") or "\\" in item.filename or ".." in item.filename.split("/"):
                    return False
            _require_xml(archive, "[Content_Types].xml", "Types", "Override",
                         {"PartName": "/xl/workbook.xml", "ContentType": WORKBOOK_TYPE})
            sheet = _require_xml(archive, "xl/workbook.xml", "workbook", "sheet")
            link = _require_xml(archive, "xl/_rels/workbook.xml.rels", "Relationships",
                                "Relationship", {"Id": sheet["id"]})
            target = link["Target"]
            path = target[1:] if target.startswith("/") else "xl/" + target
            if link.get("TargetMode") == "External" or not re.fullmatch(r"xl/worksheets/[^/]+\.xml", path):
                return False
            return _has_sheet_data(archive, path)
    except (zipfile.BadZipFile, expat.ExpatError, zlib.error, EOFError, LookupError, ValueError):
        return False


def _validate(event):
    if not isinstance(event, dict):
        return "invalid_request"
    key, size, digest = event.get("key"), event.get("size"), event.get("sha256")
    if not isinstance(key, str) or not KEY.fullmatch(key):
        return "invalid_request"
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return "invalid_request"
    if type(size) is not int or not 1 <= size <= MAX_BYTES:
        return "invalid_size"

    data = _download(key, size)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        return "integrity_mismatch"
    if key.endswith(".csv"):
        return "ok" if _valid_csv(data) else "invalid_csv"
    return "ok" if _valid_xlsx(data) else "invalid_xlsx"


def _emit(outcome, code):
    # Embedded Metric Format. Never include a key, digest, filename or customer value.
    names = ("Accepted", "Rejected", "Failed")
    print(json.dumps({
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "DataBridge/Uploads",
                "Dimensions": [[]],
                "Metrics": [{"Name": name, "Unit": "Count"} for name in names],
            }],
        },
        "code": code,
        **{name: int(outcome == name) for name in names},
    }))


def lambda_handler(event, context):
    try:
        code = _validate(event)
    except Exception:
        _emit("Failed", "unavailable")
        # An unavailable dependency must not be mistaken for invalid customer data.
        raise RuntimeError("Upload validation unavailable") from None

    if code != "ok":
        _emit("Rejected", code)
        return {"valid": False, "code": code}
    _emit("Accepted", code)
    return {"valid": True, "code": code, "sha256": event["sha256"]}
