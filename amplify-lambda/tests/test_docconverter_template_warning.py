"""The converter tells the client when a requested template was not applied (issue #489)."""
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

LAMBDA_ROOT = Path(__file__).parents[1]
INPUT_KEY = "conversion/input/user@x.edu/abc-123-to-pptx.md"


def load_docconverter():
    """Load converters/docconverter.py with boto3 and the project-only imports stubbed."""
    s3 = Mock(name="s3")
    s3.generate_presigned_url.side_effect = lambda op, Params, ExpiresIn: "https://signed/" + Params["Key"]
    boto3 = types.SimpleNamespace(client=Mock(return_value=s3))

    def passthrough(*_args, **_kwargs):
        return lambda fn: fn

    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        return mod

    perms = types.SimpleNamespace(PUT_OBJECT="put_object", GET_OBJECT="get_object", PUT_ITEM="put_item")
    stubs = {
        "boto3": boto3,
        "botocore": types.ModuleType("botocore"),
        "botocore.exceptions": module("botocore.exceptions", NoCredentialsError=Exception),
        "pycommon": types.ModuleType("pycommon"),
        "pycommon.authz": module("pycommon.authz", validated=passthrough, setup_validated=lambda *a, **k: None),
        "pycommon.decorators": module("pycommon.decorators", required_env_vars=passthrough, track_execution=passthrough),
        "pycommon.logger": module("pycommon.logger", getLogger=lambda _name: Mock()),
        "pycommon.dal": types.ModuleType("pycommon.dal"),
        "pycommon.dal.providers": types.ModuleType("pycommon.dal.providers"),
        "pycommon.dal.providers.aws": types.ModuleType("pycommon.dal.providers.aws"),
        "pycommon.dal.providers.aws.resource_perms": module(
            "pycommon.dal.providers.aws.resource_perms", S3Operation=perms, DynamoDBOperation=perms),
        "schemata": types.ModuleType("schemata"),
        "schemata.schema_validation_rules": module("schemata.schema_validation_rules", rules={}),
        "schemata.permissions": module("schemata.permissions", get_permission_checker=lambda *a, **k: None),
        "converters": types.ModuleType("converters"),
        "converters.pandoc_runner": module("converters.pandoc_runner", convert_with_fallbacks=Mock()),
    }
    with patch.dict(sys.modules, stubs), patch.dict(os.environ, {"S3_CONSOLIDATION_BUCKET_NAME": "bucket"}):
        spec = importlib.util.spec_from_file_location("docconverter_under_test", LAMBDA_ROOT / "converters" / "docconverter.py")
        converter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(converter)
    return converter, s3


class SubmitConversionJobTest(unittest.TestCase):
    def test_response_includes_a_warning_url_next_to_the_error_url(self):
        converter, _s3 = load_docconverter()
        data = {"data": {"content": {"history": []}, "format": "pptx", "templateName": "t.pptx"}}
        with patch.dict(os.environ, {"S3_CONSOLIDATION_BUCKET_NAME": "bucket"}):
            response = converter.submit_conversion_job({}, None, "user@x.edu", "convert", data)
        urls = response["data"]
        self.assertTrue(urls["warningUrl"].endswith(".warning"))
        self.assertTrue(urls["errorUrl"].endswith(".error"))
        self.assertEqual(urls["warningUrl"][:-len(".warning")], urls["errorUrl"][:-len(".error")])
        self.assertTrue(urls["url"].endswith(".pptx"))


class HandlerTemplateWarningTest(unittest.TestCase):
    def run_handler(self, template_name, template_path, convert_result):
        converter, s3 = load_docconverter()
        events = []  # order of the S3 writes, to check the warning lands before the output

        s3.put_object.side_effect = lambda **kwargs: events.append(("put_object", kwargs["Key"], kwargs["Body"]))
        converter.get_template_from_s3 = Mock(return_value=template_name)
        converter.download_template = Mock(return_value=template_path)
        converter.download_file_from_s3 = Mock(return_value=True)
        converter.convert_with_fallbacks = Mock(return_value=convert_result)
        converter.upload_file_to_s3 = Mock(side_effect=lambda *a, **k: events.append("upload_output"))
        event = {"Records": [{"s3": {"bucket": {"name": "bucket"}, "object": {"key": INPUT_KEY}}}]}
        with patch.dict(os.environ, {"S3_CONSOLIDATION_BUCKET_NAME": "bucket"}):
            converter.handler(event, None)
        return events

    def warnings(self, events):
        return [e for e in events if isinstance(e, tuple) and e[1].endswith(".warning")]

    def test_no_template_requested_writes_no_warning(self):
        events = self.run_handler("", None, (True, []))
        self.assertEqual(self.warnings(events), [])
        self.assertIn("upload_output", events)

    def test_template_applied_writes_no_warning(self):
        events = self.run_handler("t.pptx", "/tmp/t.pptx", (True, []))
        self.assertEqual(self.warnings(events), [])

    def test_template_dropped_by_pandoc_writes_a_warning_before_the_output(self):
        events = self.run_handler("t.pptx", "/tmp/t.pptx", (True, ["template"]))
        warnings = self.warnings(events)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0][1], "conversion/output/user@x.edu/abc-123.warning")
        self.assertIn(b"t.pptx", warnings[0][2])
        self.assertLess(events.index(warnings[0]), events.index("upload_output"))

    def test_template_that_could_not_be_downloaded_writes_a_warning(self):
        events = self.run_handler("missing.pptx", None, (True, []))
        self.assertEqual(len(self.warnings(events)), 1)
        self.assertIn("upload_output", events)

    def test_dropping_only_images_does_not_warn_about_the_template(self):
        events = self.run_handler("t.pptx", "/tmp/t.pptx", (True, ["images"]))
        self.assertEqual(self.warnings(events), [])


if __name__ == "__main__":
    unittest.main()
