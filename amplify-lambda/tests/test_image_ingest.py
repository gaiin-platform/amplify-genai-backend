import base64
import importlib.util
import json
import sys
import types
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

try:
    from PIL import Image
except ImportError:  # Pillow ships in the Lambda layer, not necessarily the dev machine
    Image = None

LAMBDA_ROOT = Path(__file__).parents[1]


def load_modules():
    """Load chat.image_ingest (real Pillow code, fake AWS) with the project-only imports stubbed."""
    s3, tables = Mock(name="s3"), {}

    def table(name):
        return tables.setdefault(name, Mock(name=name))

    boto3 = types.SimpleNamespace(
        client=Mock(return_value=s3),
        resource=Mock(return_value=types.SimpleNamespace(Table=table)),
    )
    logger = types.ModuleType("pycommon.logger")
    logger.getLogger = lambda _name: Mock()
    stubs = {"boto3": boto3, "pycommon": types.ModuleType("pycommon"), "pycommon.logger": logger}

    images_pkg = types.ModuleType("images")
    images_pkg.__path__ = [str(LAMBDA_ROOT / "images")]
    chat_pkg = types.ModuleType("chat")
    chat_pkg.__path__ = [str(LAMBDA_ROOT / "chat")]
    stubs.update({"images": images_pkg, "chat": chat_pkg})

    with patch.dict(sys.modules, stubs):
        for name, path in (("images.processing", LAMBDA_ROOT / "images" / "processing.py"),
                           ("chat.openai_compat", LAMBDA_ROOT / "chat" / "openai_compat.py"),
                           ("chat.image_ingest", LAMBDA_ROOT / "chat" / "image_ingest.py")):
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        return sys.modules["chat.image_ingest"], sys.modules["chat.openai_compat"], s3, tables


def encoded(size=(40, 30), mode="RGB", fmt="PNG"):
    buffer = BytesIO()
    Image.new(mode, size, "red").save(buffer, format=fmt)
    return base64.b64encode(buffer.getvalue()).decode()


ENV = {"S3_IMAGE_INPUT_BUCKET_NAME": "img-bucket", "FILES_DYNAMO_TABLE": "files",
       "OBJECT_ACCESS_DYNAMODB_TABLE": "access"}


@unittest.skipIf(Image is None, "Pillow is not installed")
class StoreImagesTests(unittest.TestCase):
    def setUp(self):
        self.mod, self.oc, self.s3, self.tables = load_modules()

    def store(self, *items):
        with patch.dict("os.environ", ENV):
            return self.mod.store_images(list(items), "user@example.edu")

    def item(self, data=None, mime="image/png", name="image_1.png"):
        return {"mime": mime, "data": data or encoded(), "name": name}

    def test_image_is_stored_as_processed_base64_with_owner_access_and_metadata(self):
        sources = self.store(self.item())
        key = sources[0]["key"]
        self.assertTrue(key.startswith("user@example.edu/") and key.endswith(".json"))
        self.assertEqual((sources[0]["id"], sources[0]["type"], sources[0]["name"]),
                         ("s3://" + key, "image/png", "image_1.png"))

        puts = {c.kwargs["Key"]: c.kwargs for c in self.s3.put_object.call_args_list}
        stored = puts[key]
        self.assertEqual((stored["Bucket"], stored["ContentType"]), ("img-bucket", "text/plain"))
        image = Image.open(BytesIO(base64.b64decode(stored["Body"])))
        self.assertEqual(image.format, "PNG")
        self.assertGreaterEqual(min(image.size), 200)  # small images are scaled up like the S3 trigger does
        metadata = json.loads(puts[key + ".metadata.json"]["Body"])
        self.assertTrue(metadata["isImage"])
        self.assertEqual(metadata["totalTokens"], sources[0]["metadata"]["totalTokens"])

        row = self.tables["files"].put_item.call_args.kwargs["Item"]
        self.assertEqual((row["id"], row["type"], row["createdBy"]), (key, "image/png", "user@example.edu"))
        grant = self.tables["access"].put_item.call_args.kwargs["Item"]
        self.assertEqual((grant["object_id"], grant["principal_id"], grant["permission_level"]),
                         (key, "user@example.edu", "write"))
        self.assertEqual(self.tables["files"].update_item.call_args.kwargs["Key"], {"id": key})

    def test_order_is_preserved_and_keys_are_unique(self):
        sources = self.store(self.item(name="image_1.png"), self.item(name="image_2.png"))
        self.assertEqual([s["name"] for s in sources], ["image_1.png", "image_2.png"])
        self.assertNotEqual(sources[0]["key"], sources[1]["key"])

    def test_large_images_are_scaled_down(self):
        sources = self.store(self.item(encoded((4000, 3000))))
        body = [c.kwargs for c in self.s3.put_object.call_args_list if c.kwargs["Key"] == sources[0]["key"]][0]["Body"]
        self.assertLessEqual(max(Image.open(BytesIO(base64.b64decode(body))).size), 1568)

    def test_transparent_png_labeled_jpeg_follows_the_actual_bytes(self):
        sources = self.store(self.item(encoded(mode="RGBA"), mime="image/jpeg"))
        self.assertEqual(sources[0]["type"], "image/png")

    def test_grayscale_jpeg_is_stored_as_jpeg(self):
        sources = self.store(self.item(encoded(mode="L", fmt="JPEG"), mime="image/jpeg"))
        self.assertEqual(sources[0]["type"], "image/jpeg")

    def test_corrupt_image_is_a_400_and_nothing_is_written(self):
        junk = base64.b64encode(b"definitely not an image").decode()
        with self.assertRaises(self.oc.OpenAIRequestError) as ctx:
            self.store(self.item(), self.item(junk))
        self.assertEqual((ctx.exception.status_code, ctx.exception.code), (400, "invalid_image_data"))
        self.s3.put_object.assert_not_called()
        self.assertEqual(self.tables["files"].put_item.call_count, 0)

    def test_unsupported_format_with_allowed_mime_label_is_rejected(self):
        with self.assertRaises(self.oc.OpenAIRequestError):
            self.store(self.item(encoded(fmt="BMP")))

    def test_no_images_does_no_aws_work(self):
        self.assertEqual(self.mod.store_images([], "u@e.edu"), [])
        self.s3.put_object.assert_not_called()


if __name__ == "__main__":
    unittest.main()
