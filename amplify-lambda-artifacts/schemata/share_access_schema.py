share_access_schema = {
    "type": "object",
    "properties": {
        "keys": {
            "type": "array",
            "description": "Keys of the artifact's versions (any one of them is enough once it has a lineage)",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 200,
        },
        "shareWith": {
            "type": "array",
            "description": "Usernames or emails to give read access",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 50,
        },
        "message": {"type": "string", "maxLength": 500},
        "lineageId": {
            "type": "string",
            "description": "The chat's artifact id, stamped on older versions saved without a lineage",
            "maxLength": 200,
        },
    },
    "required": ["keys", "shareWith"],
}

revoke_access_schema = {
    "type": "object",
    "properties": {
        "lineageId": {"type": "string", "minLength": 1},
        "users": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 50,
        },
    },
    "required": ["lineageId", "users"],
}

remove_shared_schema = {
    "type": "object",
    "properties": {
        "owner": {"type": "string", "minLength": 1},
        "lineageId": {"type": "string", "minLength": 1},
    },
    "required": ["owner", "lineageId"],
}
