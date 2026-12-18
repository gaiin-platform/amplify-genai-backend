from pycommon.logger import getLogger
logger = getLogger("permissions")

def get_permission_checker(user, ptype, op, data):
    logger.debug(
        "Checking permissions for user: %s and type: %s and op: %s", user, ptype, op
    )
    return permissions_by_state_type.get(ptype, {}).get(
        op, lambda for_user, with_data: False
    )


def can_read(user, data):
    return True


def can_save(user, data):
    return True


def can_rename(user, data):
    return True


def can_share(user, data):
    return True


def can_delete(user, data):
    return True


# Ownership for the sharing routes is checked in the handlers, against the caller's
# own artifact entries — these only gate the operation itself.
def can_share_access(user, data):
    return True


def can_revoke_access(user, data):
    return True


def can_remove_shared(user, data):
    return True


"""
Every service must define the permissions for each operation
here. The permissions are defined as a dictionary of
dictionaries where the top level key is the path to the
service and the second level key is the operation. The value
is a function that takes a user and data and returns if the
user can do the operation.
"""
permissions_by_state_type = {
    "/artifacts/get_all": {"read": can_read},
    "/artifacts/get": {"read": can_read},
    "/artifacts/delete": {"delete": can_delete},
    "/artifacts/save": {"save": can_save},
    "/artifacts/rename": {"rename": can_rename},
    "/artifacts/share": {"share": can_share},
    "/artifacts/share_access": {"share_access": can_share_access},
    "/artifacts/access": {"read": can_read},
    "/artifacts/revoke_access": {"revoke_access": can_revoke_access},
    "/artifacts/remove_shared": {"remove_shared": can_remove_shared},
    # Docs: ownership is enforced in the data layer, where every key is built from the
    # authenticated user (service/docs_store.py, owner_pk), so these only gate the operation.
    "/artifacts/docs/create": {"create": can_save},
    "/artifacts/docs/save_version": {"save_version": can_save},
    "/artifacts/docs/list": {"read": can_read},
    "/artifacts/docs/for_source": {"read": can_read},
    "/artifacts/docs/get": {"read": can_read},
    "/artifacts/docs/versions": {"read": can_read},
    "/artifacts/docs/rename": {"rename": can_rename},
    "/artifacts/docs/delete": {"delete": can_delete},
}
