DOC_ID = {"type": "string", "pattern": "^[a-f0-9]{32}$"}
DOC_NAME = {"type": "string", "minLength": 1, "maxLength": 200}
DOC_CONTENT = {"type": "string", "minLength": 1, "maxLength": 5_600_000}
SOURCE_KEY = {"type": "string", "minLength": 1, "maxLength": 1024}

create_doc_schema = {
    "type": "object",
    "properties": {
        "name": DOC_NAME,
        "type": {"type": "string", "enum": ["docx", "xlsx", "pptx"]},
        "source": {"type": "string", "enum": ["blank", "upload", "attachment", "ai-create"]},
        "content": DOC_CONTENT,
        "sourceKey": SOURCE_KEY,
    },
    "required": ["name", "type", "source", "content"],
    "additionalProperties": False,
}

save_version_schema = {
    "type": "object",
    "properties": {
        "docId": DOC_ID,
        "version": {"type": "integer", "minimum": 2},
        "editedBy": {"type": "string", "enum": ["user", "ai"]},
        "content": DOC_CONTENT,
        "sessionId": {"type": "string", "pattern": "^[A-Za-z0-9-]{8,64}$"},
        "replace": {"type": "boolean"},
    },
    "required": ["docId", "version", "editedBy", "content"],
    "additionalProperties": False,
}

rename_doc_schema = {
    "type": "object",
    "properties": {"docId": DOC_ID, "name": DOC_NAME},
    "required": ["docId", "name"],
    "additionalProperties": False,
}
