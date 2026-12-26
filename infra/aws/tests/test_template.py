"""Offline checks for the trust boundaries and telemetry of the SAM stack."""
import json
from pathlib import Path
import unittest

import yaml


TEMPLATE = yaml.safe_load((Path(__file__).resolve().parents[1] / "template.yaml").read_text())
RESOURCES = TEMPLATE["Resources"]


def properties(name):
    return RESOURCES[name]["Properties"]


class TemplateTests(unittest.TestCase):
    def test_private_transient_storage(self):
        bucket = properties("UploadBucket")
        self.assertEqual(bucket["PublicAccessBlockConfiguration"], {
            "BlockPublicAcls": True, "BlockPublicPolicy": True,
            "IgnorePublicAcls": True, "RestrictPublicBuckets": True,
        })
        encryption = bucket["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]
        self.assertEqual(encryption["ServerSideEncryptionByDefault"]["SSEAlgorithm"], "AES256")
        rule, = bucket["LifecycleConfiguration"]["Rules"]
        self.assertEqual((rule["Prefix"], rule["Status"], rule["ExpirationInDays"]),
                         ("incoming/", "Enabled", 1))
        policy = properties("UploadBucketPolicy")
        self.assertEqual(policy["Bucket"], {"Ref": "UploadBucket"})
        deny, = policy["PolicyDocument"]["Statement"]
        self.assertEqual((deny["Effect"], deny["Principal"], deny["Action"]), ("Deny", "*", "s3:*"))
        self.assertEqual(deny["Condition"]["Bool"]["aws:SecureTransport"], "false")
        self.assertIn({"Fn::Sub": "${UploadBucket.Arn}/*"}, deny["Resource"])

    def test_app_cannot_read_uploads_and_validator_cannot_write(self):
        role = properties("ValidatorRole")
        self.assertNotIn("ManagedPolicyArns", role)
        policy, = role["Policies"]
        read, logs = policy["PolicyDocument"]["Statement"]
        write, invoke = properties("AppPolicy")["PolicyDocument"]["Statement"]
        for statement in (read, logs, write, invoke):
            self.assertEqual(statement["Effect"], "Allow")
        allowed = [{"Fn::Sub": "${UploadBucket.Arn}/incoming/*." + ext} for ext in ("csv", "xlsx")]
        self.assertEqual(read["Resource"], allowed)
        self.assertEqual(write["Resource"], allowed)
        self.assertEqual(read["Action"], "s3:GetObject")
        self.assertCountEqual(write["Action"], ["s3:PutObject", "s3:DeleteObject"])
        self.assertCountEqual(logs["Action"], ["logs:CreateLogStream", "logs:PutLogEvents"])
        self.assertEqual(logs["Resource"], {"Fn::GetAtt": ["ValidationLogs", "Arn"]})
        self.assertEqual(invoke["Action"], "lambda:InvokeFunction")
        self.assertEqual(invoke["Resource"], {"Fn::GetAtt": ["Validator", "Arn"]})

    def test_direct_invocation_only(self):
        function = properties("Validator")
        self.assertNotIn("Events", function)
        self.assertNotIn("FunctionUrlConfig", function)
        self.assertNotIn("NotificationConfiguration", properties("UploadBucket"))
        self.assertEqual(function["Role"], {"Fn::GetAtt": ["ValidatorRole", "Arn"]})
        self.assertEqual(function["Environment"]["Variables"]["UPLOAD_BUCKET"], {"Ref": "UploadBucket"})
        self.assertEqual(function["LoggingConfig"], {"LogFormat": "Text", "LogGroup": {"Ref": "ValidationLogs"}})
        self.assertEqual(properties("ValidationLogs")["RetentionInDays"], 14)

    def test_dashboard_and_alarms_match_the_metric_contract(self):
        dashboard = json.loads(properties("ValidationDashboard")["DashboardBody"]["Fn::Sub"])
        metrics = [metric for widget in dashboard["widgets"] for metric in widget["properties"]["metrics"]]
        for decision in ("Accepted", "Rejected", "Failed"):
            self.assertIn(["DataBridge/Uploads", decision], metrics)
        for metric in ("Errors", "Throttles", "Duration"):
            self.assertIn(["AWS/Lambda", metric, "FunctionName", "${Validator}"], metrics)
        for name in ("Errors", "Throttles"):
            alarm = properties("Validation" + name)
            self.assertEqual((alarm["Namespace"], alarm["MetricName"]), ("AWS/Lambda", name))
            self.assertEqual(alarm["Dimensions"], [{"Name": "FunctionName", "Value": {"Ref": "Validator"}}])
            self.assertEqual(alarm["TreatMissingData"], "notBreaching")
