"""Check an uploaded PowerPoint template against what the pandoc pptx writer needs.

Templates are uploaded with a presigned S3 PUT, so they can only be inspected after the
upload, when the S3 event reaches ``handle_pptx_upload``. This module only reports: it never
rejects a template and never raises (see ``check_template_object``).

Standard library only. What pandoc needs is described in docs/powerpoint-templates.md.
"""

import io
import re
import zipfile
import xml.etree.ElementTree as ET

# Layout names the pandoc pptx writer looks up (case-insensitive, first match wins) in pandoc 2.10+.
REQUIRED_LAYOUTS = [
    "Title Slide",
    "Title and Content",
    "Section Header",
    "Two Content",
    "Comparison",
    "Content with Caption",
    "Blank",
]
# pandoc 2.7.2 (the version in misc_deployment_files/pandoc_layer.zip) ignores layout names and uses the
# first four layouts by position instead.
POSITIONAL_LAYOUTS = REQUIRED_LAYOUTS[:4]

# Content placeholders each layout must offer. "obj" is a placeholder with no type attribute
# (what PowerPoint calls Content); "body" is type="body" (Text). When one is missing pandoc fails
# the whole conversion ("Could not find a 0th placeholder of type obj (or nothing)").
REQUIRED_CONTENT_PLACEHOLDERS = {
    "Title and Content": {"obj": 1},
    "Two Content": {"obj": 2},
    "Comparison": {"body": 2, "obj": 2},
    "Content with Caption": {"body": 1, "obj": 1},
}
# Heading placeholders; without one the slide heading text is silently dropped.
TITLE_PLACEHOLDER = {
    "Title Slide": "ctrTitle",
    "Title and Content": "title",
    "Section Header": "title",
    "Two Content": "title",
    "Comparison": "title",
    "Content with Caption": "title",
}

MAX_TEMPLATE_BYTES = 50 * 1024 * 1024
MAX_LAYOUT_XML_BYTES = 5 * 1024 * 1024

_LAYOUT_PATH = re.compile(r"ppt/slideLayouts/slideLayout(\d+)\.xml")
_P_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"


def _layouts(archive):
    """Return [(file_number, layout_name, {placeholder_kind: count})] ordered by file number."""
    found = []
    for info in archive.infolist():
        match = _LAYOUT_PATH.fullmatch(info.filename)
        if not match:
            continue
        if info.file_size > MAX_LAYOUT_XML_BYTES:
            raise ValueError(f"{info.filename} is unreasonably large")
        data = archive.read(info)
        if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            raise ValueError(f"{info.filename} contains a DTD, which is not allowed")
        root = ET.fromstring(data)
        c_sld = root.find(_P_NS + "cSld")
        name = (c_sld.get("name") if c_sld is not None else None) or "Untitled layout"
        placeholders = {}
        for ph in root.iter(_P_NS + "ph"):
            kind = ph.get("type") or "obj"
            placeholders[kind] = placeholders.get(kind, 0) + 1
        found.append((int(match.group(1)), name, placeholders))
    return sorted(found)


def validate_template_bytes(data):
    """Return a list of problem descriptions for a .pptx file's bytes (empty when it looks fine)."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        return [f"the file is not a valid .pptx (zip) file: {e}"]

    try:
        layouts = _layouts(archive)
    except (ET.ParseError, ValueError, zipfile.BadZipFile) as e:
        return [f"a slide layout could not be read: {e}"]
    if not layouts:
        return ["the file contains no slide layouts (ppt/slideLayouts/slideLayoutN.xml)"]

    problems = []
    by_name = {}
    for _number, name, placeholders in layouts:
        by_name.setdefault(name.lower(), placeholders)  # pandoc uses the first layout with a given name

    missing = [n for n in REQUIRED_LAYOUTS if n.lower() not in by_name]
    if missing:
        problems.append(
            "missing layouts: " + ", ".join(missing)
            + " (current pandoc falls back to its own layout for these, so the template's styling is not applied to them)"
        )

    first_four = [name for number, name, _ in layouts if number <= len(POSITIONAL_LAYOUTS)]
    expected = [n.lower() for n in POSITIONAL_LAYOUTS]
    if [n.lower() for n in first_four] != expected:
        problems.append(
            "the first four layouts (slideLayout1-4.xml) are [" + ", ".join(first_four) + "] but should be ["
            + ", ".join(POSITIONAL_LAYOUTS) + "] in that order (pandoc 2.7.2 picks layouts by position)"
        )

    for layout_name, needed in REQUIRED_CONTENT_PLACEHOLDERS.items():
        placeholders = by_name.get(layout_name.lower())
        if placeholders is None:
            continue  # already reported as missing
        short = [
            f"{count} {'Content' if kind == 'obj' else 'Text'} placeholder(s) (have {placeholders.get(kind, 0)})"
            for kind, count in needed.items() if placeholders.get(kind, 0) < count
        ]
        if short:
            problems.append(f"layout '{layout_name}' needs " + " and ".join(short) + "; conversion fails without them")

    for layout_name, kind in TITLE_PLACEHOLDER.items():
        placeholders = by_name.get(layout_name.lower())
        if placeholders is not None and not placeholders.get(kind):
            problems.append(f"layout '{layout_name}' has no {kind} placeholder; slide headings will be dropped")

    return problems


def check_template_object(s3_client, bucket, key, template_name, logger):
    """Download an uploaded template and log a warning describing anything pandoc cannot use.

    Best effort and report-only: any failure here is logged and swallowed so it can never stop
    the template from being registered. Returns the list of problems (empty when the template looks
    fine), or None when the template could not be checked (unreadable, or over the size limit).
    """
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
        size = response.get("ContentLength") or 0
        if size > MAX_TEMPLATE_BYTES:
            logger.info("Not validating template '%s': %d bytes is over the %d byte limit",
                        template_name, size, MAX_TEMPLATE_BYTES)
            return None
        problems = validate_template_bytes(response["Body"].read(MAX_TEMPLATE_BYTES))
    except Exception as e:
        logger.warning("Could not validate PowerPoint template '%s': %s", template_name, str(e))
        return None

    if problems:
        logger.warning(
            "PowerPoint template '%s' may not convert correctly: %s. See docs/powerpoint-templates.md.",
            template_name, "; ".join(problems),
        )
    else:
        logger.info("PowerPoint template '%s' has the layouts the converter needs.", template_name)
    return problems
