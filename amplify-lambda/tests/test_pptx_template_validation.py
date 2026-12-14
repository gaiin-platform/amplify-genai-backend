import io
import os
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock

LAMBDA_ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(LAMBDA_ROOT))
sys.path.insert(0, str(Path(__file__).parent))

from powerpoints import template_validation as tv  # noqa: E402
from test_pptx_template_upload import load_core, upload_event  # noqa: E402

BUNDLED_TEMPLATES = LAMBDA_ROOT.parent / "misc_deployment_files" / "templates"

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"

# Layouts as the default PowerPoint theme defines them: (name, [(type or None, idx)]).
# A placeholder with no type is a Content placeholder.
STANDARD = [
    ("Title Slide", [("ctrTitle", None), ("subTitle", 1)]),
    ("Title and Content", [("title", None), (None, 1)]),
    ("Section Header", [("title", None), ("body", 1)]),
    ("Two Content", [("title", None), (None, 1), (None, 2)]),
    ("Comparison", [("title", None), ("body", 1), (None, 2), ("body", 3), (None, 4)]),
    ("Content with Caption", [("title", None), (None, 1), ("body", 2)]),
    ("Blank", []),
]


def layout_xml(name, placeholders, extra=""):
    shapes = "".join(
        "<p:sp><p:nvSpPr><p:cNvPr id=\"%d\" name=\"s\"/><p:cNvSpPr/><p:nvPr><p:ph%s%s/></p:nvPr></p:nvSpPr></p:sp>"
        % (i + 2, f' type="{t}"' if t else "", f' idx="{idx}"' if idx is not None else "")
        for i, (t, idx) in enumerate(placeholders)
    )
    return (
        f'{extra}<p:sldLayout xmlns:a="{A}" xmlns:p="{P}"><p:cSld name="{name}"><p:spTree>{shapes}</p:spTree></p:cSld></p:sldLayout>'
    ).encode()


def make_pptx(layouts=STANDARD, raw_layouts=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, (name, phs) in enumerate(layouts, start=1):
            z.writestr(f"ppt/slideLayouts/slideLayout{n}.xml", layout_xml(name, phs))
        for path, data in (raw_layouts or {}).items():
            z.writestr(path, data)
    return buf.getvalue()


def replaced(index, name=None, placeholders=None):
    layouts = list(STANDARD)
    layouts[index] = (name or layouts[index][0], layouts[index][1] if placeholders is None else placeholders)
    return layouts


class ValidateTemplateBytesTest(unittest.TestCase):
    def test_standard_layouts_have_no_problems(self):
        self.assertEqual(tv.validate_template_bytes(make_pptx()), [])

    def test_extra_layouts_and_case_differences_are_fine(self):
        layouts = [(n.upper(), p) for n, p in STANDARD] + [("Title Only", [("title", None)])]
        self.assertEqual(tv.validate_template_bytes(make_pptx(layouts)), [])

    def test_every_bundled_template_passes(self):
        paths = sorted(BUNDLED_TEMPLATES.glob("*.pptx"))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(template=path.name):
                self.assertEqual(tv.validate_template_bytes(path.read_bytes()), [])

    def test_missing_layouts_are_listed_by_name(self):
        layouts = [l for l in STANDARD if l[0] not in ("Comparison", "Blank")]
        problems = tv.validate_template_bytes(make_pptx(layouts))
        self.assertEqual(len(problems), 1)
        self.assertIn("missing layouts: Comparison, Blank", problems[0])

    def test_first_four_layouts_out_of_order_are_reported(self):
        layouts = list(STANDARD)
        layouts[1], layouts[2] = layouts[2], layouts[1]
        problems = tv.validate_template_bytes(make_pptx(layouts))
        self.assertEqual(len(problems), 1)
        self.assertIn("first four layouts", problems[0])
        self.assertIn("Title Slide, Section Header, Title and Content, Two Content", problems[0])

    def test_content_layout_without_a_content_placeholder_is_reported(self):
        problems = tv.validate_template_bytes(make_pptx(replaced(1, placeholders=[("title", None)])))
        self.assertEqual(len(problems), 1)
        self.assertIn("'Title and Content' needs 1 Content placeholder(s) (have 0)", problems[0])
        self.assertIn("conversion fails", problems[0])

    def test_two_content_needs_two_content_placeholders(self):
        problems = tv.validate_template_bytes(make_pptx(replaced(3, placeholders=[("title", None), (None, 1)])))
        self.assertIn("'Two Content' needs 2 Content placeholder(s) (have 1)", problems[0])

    def test_comparison_and_caption_need_text_and_content_placeholders(self):
        problems = tv.validate_template_bytes(make_pptx(replaced(4, placeholders=[("title", None), (None, 1), (None, 2)])))
        self.assertIn("'Comparison' needs 2 Text placeholder(s) (have 0)", problems[0])
        problems = tv.validate_template_bytes(make_pptx(replaced(5, placeholders=[("title", None), (None, 1)])))
        self.assertIn("'Content with Caption' needs 1 Text placeholder(s) (have 0)", problems[0])

    def test_layout_without_title_placeholder_is_reported(self):
        problems = tv.validate_template_bytes(make_pptx(replaced(2, placeholders=[("body", 1)])))
        self.assertEqual(problems, ["layout 'Section Header' has no title placeholder; slide headings will be dropped"])

    def test_first_layout_with_a_name_is_the_one_checked(self):
        # pandoc uses the first layout with a given name; a good duplicate later does not rescue a bad first one.
        layouts = replaced(1, placeholders=[("title", None)]) + [("Title and Content", [("title", None), (None, 1)])]
        self.assertTrue(any("'Title and Content' needs" in p for p in tv.validate_template_bytes(make_pptx(layouts))))

    def test_not_a_zip(self):
        problems = tv.validate_template_bytes(b"not a pptx")
        self.assertEqual(len(problems), 1)
        self.assertIn("not a valid .pptx", problems[0])

    def test_zip_without_layouts(self):
        problems = tv.validate_template_bytes(make_pptx([]))
        self.assertEqual(len(problems), 1)
        self.assertIn("no slide layouts", problems[0])

    def test_unparsable_layout_is_reported_not_raised(self):
        data = make_pptx([], raw_layouts={"ppt/slideLayouts/slideLayout1.xml": b"<p:sldLayout"})
        self.assertIn("could not be read", tv.validate_template_bytes(data)[0])

    def test_dtd_in_a_layout_is_refused(self):
        bomb = b'<!DOCTYPE x [<!ENTITY a "aaaa">]><p:sldLayout xmlns:p="%s"><p:cSld name="&a;"/></p:sldLayout>' % P.encode()
        data = make_pptx([], raw_layouts={"ppt/slideLayouts/slideLayout1.xml": bomb})
        self.assertIn("DTD", tv.validate_template_bytes(data)[0])

    def test_layout_without_a_name_is_called_untitled(self):
        xml = b'<p:sldLayout xmlns:p="%s"><p:cSld><p:spTree/></p:cSld></p:sldLayout>' % P.encode()
        data = make_pptx([], raw_layouts={"ppt/slideLayouts/slideLayout1.xml": xml})
        self.assertIn("Untitled layout", " ".join(tv.validate_template_bytes(data)))


class CheckTemplateObjectTest(unittest.TestCase):
    def s3_returning(self, data, length=None):
        s3 = Mock()
        s3.get_object.return_value = {"ContentLength": len(data) if length is None else length, "Body": io.BytesIO(data)}
        return s3

    def test_logs_one_warning_listing_the_problems(self):
        logger = Mock()
        layouts = [l for l in STANDARD if l[0] != "Blank"]
        problems = tv.check_template_object(self.s3_returning(make_pptx(layouts)), "b", "powerPointTemplates/x.pptx", "x.pptx", logger)
        self.assertEqual(len(problems), 1)
        logger.warning.assert_called_once()
        message = logger.warning.call_args.args[0] % logger.warning.call_args.args[1:]
        self.assertIn("'x.pptx'", message)
        self.assertIn("missing layouts: Blank", message)
        self.assertIn("docs/powerpoint-templates.md", message)

    def test_valid_template_logs_no_warning(self):
        logger = Mock()
        self.assertEqual(tv.check_template_object(self.s3_returning(make_pptx()), "b", "k", "x.pptx", logger), [])
        logger.warning.assert_not_called()

    def test_s3_error_is_swallowed(self):
        s3, logger = Mock(), Mock()
        s3.get_object.side_effect = RuntimeError("denied")
        self.assertIsNone(tv.check_template_object(s3, "b", "k", "x.pptx", logger))
        logger.warning.assert_called_once()

    def test_oversized_object_is_not_read(self):
        s3, logger = self.s3_returning(b"x", length=tv.MAX_TEMPLATE_BYTES + 1), Mock()
        self.assertIsNone(tv.check_template_object(s3, "b", "k", "x.pptx", logger))
        logger.warning.assert_not_called()


class HandlerUsesValidationTest(unittest.TestCase):
    def setUp(self):
        self.core, self.s3, self.table = load_core()
        self.s3.head_object.return_value = {"Metadata": {}}

    def test_invalid_template_is_warned_about_but_still_registered(self):
        self.s3.get_object.return_value = {"ContentLength": 10, "Body": io.BytesIO(b"not a pptx")}
        self.core.handle_pptx_upload(upload_event("Bad Template.pptx"), None)
        self.s3.get_object.assert_called_once_with(Bucket="bucket", Key="powerPointTemplates/Bad Template.pptx")
        self.core.logger.warning.assert_called_once()
        self.assertEqual(self.table.put_item.call_args.kwargs["Item"]["data"][0]["name"], "Bad Template.pptx")

    def test_validation_failure_does_not_block_registration(self):
        self.s3.get_object.side_effect = RuntimeError("no GetObject permission")
        self.core.handle_pptx_upload(upload_event("a.pptx"), None)
        entry = self.table.put_item.call_args.kwargs["Item"]["data"][0]
        self.assertEqual(entry["name"], "a.pptx")
        self.assertNotIn("validationProblems", entry)  # not checked, so nothing is claimed either way

    def test_problems_are_stored_with_the_template_for_the_admin_list(self):
        self.s3.get_object.return_value = {"ContentLength": 10, "Body": io.BytesIO(b"not a pptx")}
        self.core.handle_pptx_upload(upload_event("Bad Template.pptx"), None)
        entry = self.table.put_item.call_args.kwargs["Item"]["data"][0]
        self.assertEqual(len(entry["validationProblems"]), 1)
        self.assertIn("not a valid .pptx", entry["validationProblems"][0])

    def test_valid_template_is_stored_with_an_empty_problem_list(self):
        data = make_pptx()
        self.s3.get_object.return_value = {"ContentLength": len(data), "Body": io.BytesIO(data)}
        self.core.handle_pptx_upload(upload_event("good.pptx"), None)
        entry = self.table.put_item.call_args.kwargs["Item"]["data"][0]
        self.assertEqual(entry["validationProblems"], [])

    def test_reupload_refreshes_the_stored_result_even_when_metadata_is_unchanged(self):
        bad, good = b"not a pptx", make_pptx()
        self.core.admin_table = FakeTable()
        for body in (bad, good):
            self.s3.get_object.return_value = {"ContentLength": len(body), "Body": io.BytesIO(body)}
            self.core.handle_pptx_upload(upload_event("t.pptx"), None)
        self.assertEqual(self.core.admin_table.item["data"][0]["validationProblems"], [])


class FakeTable:
    """Minimal single-item table that accepts the handler's conditional writes."""

    def __init__(self):
        self.item = None

    def get_item(self, Key, **kwargs):
        return {"Item": self.item} if self.item is not None else {}

    def put_item(self, Item, **kwargs):
        self.item = Item


if __name__ == "__main__":
    unittest.main()
