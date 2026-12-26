"""Offline contract tests for the upload Lambda. No AWS credentials or packages required."""

import hashlib
import io
import json
import os
import sys
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "validator"))
import handler


CSV = b"Email,Name\r\nuser@example.com,Test\r\n"


def event(data=CSV, suffix="csv"):
    return {"key": f"incoming/{'a' * 32}.{suffix}", "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}


SHEET_ROWS = '<row><c t="inlineStr"><is><t>Number</t></is></c></row><row><c><v>0</v></c></row>'


def workbook(target="worksheets/sheet1.xml", rows=SHEET_ROWS, extra=None):
    parts = {
        "[Content_Types].xml": (
            f'<Types><Override PartName="/xl/workbook.xml" ContentType="{handler.WORKBOOK_TYPE}"/></Types>'
        ),
        "xl/workbook.xml": '<workbook xmlns:r="urn:rel"><sheets><sheet r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships><Relationship Id="rId1" Target="{target}"/></Relationships>'
        ),
        "xl/worksheets/sheet1.xml": f"<worksheet><sheetData>{rows}</sheetData></worksheet>",
    }
    if extra:
        parts.update(extra)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as output:
        for path, content in parts.items():
            output.writestr(path, content)
    return data.getvalue()


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.enterContext(patch.dict(os.environ, UPLOAD_BUCKET="private-uploads"))
        self.enterContext(patch.object(handler, "_s3", self.client))

    def invoke(self, request, data=CSV, outcome="Rejected", length=None):
        stream = io.BytesIO(data)
        self.client.get_object.return_value = {
            "Body": stream, "ContentLength": length if length is not None else len(data)
        }
        log = io.StringIO()
        with redirect_stdout(log):
            if outcome == "Failed":
                with self.assertRaisesRegex(RuntimeError, "^Upload validation unavailable$"):
                    handler.lambda_handler(request, None)
                result = None
            else:
                result = handler.lambda_handler(request, None)
        record = json.loads(log.getvalue())  # Also checks that exactly one record was emitted.
        metric, = record["_aws"]["CloudWatchMetrics"]
        self.assertEqual(metric["Namespace"], "DataBridge/Uploads")
        self.assertEqual(metric["Dimensions"], [[]])
        self.assertEqual({m["Name"] for m in metric["Metrics"]}, {"Accepted", "Rejected", "Failed"})
        for name in ("Accepted", "Rejected", "Failed"):
            self.assertEqual(record[name], int(name == outcome))
        for private in ("user@example.com", "incoming/", event()["sha256"], "private-uploads"):
            self.assertNotIn(private, log.getvalue())
        if result is not None:
            self.assertEqual(result["valid"], outcome == "Accepted")
            self.assertEqual(record["code"], result["code"])
        if self.client.get_object.called and outcome != "Failed":
            self.assertTrue(stream.closed)
        return result

    def test_accepts_csv_and_binds_result_to_exact_object(self):
        data = b'\xef\xbb\xbfName,Notes\r\n"A,B","one\ntwo"\r\n'
        request = event(data)
        result = self.invoke(request, data, "Accepted")
        self.client.get_object.assert_called_once_with(Bucket="private-uploads", Key=request["key"])
        self.assertEqual(result, {"valid": True, "code": "ok", "sha256": request["sha256"]})

    def test_exact_five_mib_limit(self):
        data = b"Name\n" + b"a" * (5 * 1024 * 1024 - 5)
        self.assertEqual(self.invoke(event(data), data, "Accepted")["code"], "ok")

    def test_repository_samples(self):
        for suffix in ("csv", "xlsx"):
            data = (Path(__file__).resolve().parents[3] / f"customers-sample.{suffix}").read_bytes()
            self.invoke(event(data, suffix), data, "Accepted")

    def test_rejects_invalid_requests_before_s3(self):
        for key in ["incoming/../other.csv", "incoming/customers.csv", "other/" + "a" * 32 + ".csv",
                    "incoming/" + "0" * 32 + ".xls", None]:
            self.assertEqual(self.invoke(dict(event(), key=key))["code"], "invalid_request")
        for request in [None, {}, [], dict(event(), sha256="z" * 64)]:
            self.assertEqual(self.invoke(request)["code"], "invalid_request")
        for size in (None, False, 0, -1, 1.0, 5 * 1024 * 1024 + 1):
            self.assertEqual(self.invoke(dict(event(), size=size))["code"], "invalid_size")
        self.client.get_object.assert_not_called()

    def test_size_and_digest_must_match(self):
        for data, length in [(CSV, 300), (CSV[:-1], len(CSV)), (CSV + b"x", len(CSV)),
                             (CSV.replace(b"Test", b"TEST"), len(CSV))]:
            self.assertEqual(self.invoke(event(), data, length=length),
                             {"valid": False, "code": "integrity_mismatch"})

    def test_s3_failure_is_sanitized_and_distinct_from_file_rejection(self):
        self.client.get_object.side_effect = OSError("private-uploads user@example.com")
        self.invoke(event(), outcome="Failed")

    def test_rejects_unreadable_csv_and_missing_data(self):
        for data in (b"\n,\n,,", b"a,b\n", b"a,b\n, ", b"a,b\n\xff,2", b"a\n\0",
                     b'a,b\n1,"unfinished', workbook()):
            self.assertEqual(self.invoke(event(data), data)["code"], "invalid_csv")

    def test_accepts_workbook_with_relative_or_absolute_sheet_target(self):
        for target in ["worksheets/sheet1.xml", "/xl/worksheets/sheet1.xml"]:
            data = workbook(target)
            self.assertEqual(self.invoke(event(data, "xlsx"), data, "Accepted")["code"], "ok")

    def test_rejects_invalid_archives_workbooks_and_xml_entities(self):
        for data in [CSV, workbook()[:-40], workbook(rows="<row/><row/>"), workbook(rows="<row>"),
                     workbook(target="https://example.org/sheet.xml"), workbook(target="worksheets/other.xml"),
                     workbook(extra={"../file": "x"}), workbook(extra={"[Content_Types].xml": "<Types/>"}),
                     workbook(extra={"xl/workbook.xml": "<!DOCTYPE workbook><workbook/>"})]:
            self.assertEqual(self.invoke(event(data, "xlsx"), data)["code"], "invalid_xlsx")

    def test_unpacked_size_cap(self):
        data = workbook(extra={"xl/sharedStrings.xml": "a" * 4096})
        with patch.object(handler, "MAX_UNPACKED", 2048):
            self.assertEqual(self.invoke(event(data, "xlsx"), data)["code"], "invalid_xlsx")


if __name__ == "__main__":
    unittest.main()
