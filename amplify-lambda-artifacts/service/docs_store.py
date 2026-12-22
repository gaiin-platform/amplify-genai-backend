import io
import uuid
import zipfile
from datetime import datetime, timezone

VERSION_WIDTH = 6
MAX_DOC_BYTES = 4 * 1024 * 1024
ZIP_MAGIC = b"PK\x03\x04"
DOC_PREFIX = "doc#"
STALE_ENTRY_PREFIX = "stale#"
UPDATED_INDEX = "byUpdated"

OFFICE_MAIN_PART = {
    "docx": "word/document.xml",
    "xlsx": "xl/workbook.xml",
    "pptx": "ppt/presentation.xml",
}
OFFICE_LABEL = {"docx": "Word document", "xlsx": "Excel spreadsheet", "pptx": "PowerPoint presentation"}


def detect_office_type(data):
    if not data.startswith(ZIP_MAGIC):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
    except (zipfile.BadZipFile, ValueError):
        return None
    for kind, part in OFFICE_MAIN_PART.items():
        if part in names:
            return kind
    return None


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def new_id():
    return uuid.uuid4().hex


def owner_pk(owner):
    return f"user#{owner}"


def doc_sk(doc_id):
    return f"{DOC_PREFIX}{doc_id}"


def version_sk(doc_id, version):
    return f"{version_prefix(doc_id)}{version:0{VERSION_WIDTH}d}"


def version_prefix(doc_id):
    return f"ver#{doc_id}#"


def legacy_version_sk(doc_id, version):
    return f"{legacy_version_prefix(doc_id)}{version:0{VERSION_WIDTH}d}"


def legacy_version_prefix(doc_id):
    return f"{DOC_PREFIX}{doc_id}#v#"


def source_sk(source_key):
    return f"src#{source_key}"


def stale_entry_sk(doc_id):
    return f"{STALE_ENTRY_PREFIX}{doc_id}"


def file_key(owner, doc_id):
    return f"artifacts/{owner}/docs/{doc_id}"


OFFICE_MIME = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def is_metadata_row(item):
    sk = item.get("SK", "")
    return sk.startswith(DOC_PREFIX) and sk.count("#") == 1


def public_doc(item):
    return {
        "docId": item["docId"],
        "name": item["name"],
        "type": item.get("type", "docx"),
        "source": item["source"],
        "latestVersion": int(item["latestVersion"]),
        "sizeBytes": int(item.get("sizeBytes", 0)),
        "createdAt": item["createdAt"],
        "updatedAt": item["updatedAt"],
    }


def public_version(item):
    return {
        "version": int(item["version"]),
        "editedBy": item["editedBy"],
        "sizeBytes": int(item.get("sizeBytes", 0)),
        "createdAt": item["createdAt"],
    }
