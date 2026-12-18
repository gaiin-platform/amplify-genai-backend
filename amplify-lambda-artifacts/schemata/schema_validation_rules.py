from .save_artifact_schema import save_artifact_schema
from .rename_artifact_schema import rename_artifact_schema
from .share_artifact_schema import share_artifact_schema
from .share_access_schema import share_access_schema, revoke_access_schema, remove_shared_schema
from .doc_schemas import create_doc_schema, rename_doc_schema, save_version_schema

rules = {
    "validators": {
        "/artifacts/get_all": {"read": {}},  # get
        "/artifacts/get": {"read": {}},  # get
        "/artifacts/delete": {"delete": {}},  # delete
        "/artifacts/save": {"save": save_artifact_schema},
        "/artifacts/rename": {"rename": rename_artifact_schema},
        "/artifacts/share": {"share": share_artifact_schema},
        "/artifacts/share_access": {"share_access": share_access_schema},
        "/artifacts/access": {"read": {}},  # get
        "/artifacts/revoke_access": {"revoke_access": revoke_access_schema},
        "/artifacts/remove_shared": {"remove_shared": remove_shared_schema},
        # Word, Excel and PowerPoint artifacts (service/docs.py). GET/DELETE take query params.
        "/artifacts/docs/create": {"create": create_doc_schema},
        "/artifacts/docs/save_version": {"save_version": save_version_schema},
        "/artifacts/docs/list": {"read": {}},
        "/artifacts/docs/for_source": {"read": {}},
        "/artifacts/docs/get": {"read": {}},
        "/artifacts/docs/versions": {"read": {}},
        "/artifacts/docs/rename": {"rename": rename_doc_schema},
        "/artifacts/docs/delete": {"delete": {}},
    },
    "api_validators": {},
}
