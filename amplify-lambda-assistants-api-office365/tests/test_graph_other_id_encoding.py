"""
Unit tests for URL-encoding of opaque Graph ids in request paths outside the
message/attachment ids covered by test_graph_id_encoding.py (#484): mail folders,
calendars and events, OneDrive, SharePoint, OneNote, Planner, Teams, Excel, Word,
contacts, users and groups.

The Graph session is mocked; these tests check the request URLs we BUILD. They do not
prove Graph accepts the encoded form (that needs a live smoke test with ids that
contain "+", "/" or "=").

Run from the amplify-lambda-assistants-api-office365 directory:
    python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from unittest import mock
from urllib.parse import quote

SERVICE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVICE_ROOT not in sys.path:
    sys.path.insert(0, SERVICE_ROOT)

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from test_graph_id_encoding import _install_stubs, ok_response, requested_urls  # noqa: E402

_install_stubs()
# calendar.py also imports get_default_timezone_iana; the shared stub may not define it.
_admin = sys.modules["integrations.o365.admin_config"]
if not hasattr(_admin, "get_default_timezone_iana"):
    _admin.get_default_timezone_iana = lambda *a, **k: "UTC"

from integrations.o365 import (  # noqa: E402
    calendar,
    contacts,
    excel,
    onedrive,
    onenote,
    outlook,
    planner,
    shared_inbox,
    sharepoint,
    teams,
    user_groups,
    word_doc,
)


def raw(kind):
    """An id containing the characters Graph ids use that are unsafe in a path."""
    return f"{kind}+a/b="


def enc(kind):
    return f"{kind}%2Ba%2Fb%3D"


# SharePoint site ids look like "host,siteCollectionId,webId"; commas stay as is.
SITE_RAW = "contoso.sharepoint.com,SC+1/x=,WEB+2/y="
SITE_ENC = "contoso.sharepoint.com,SC%2B1%2Fx%3D,WEB%2B2%2Fy%3D"
# Guest UPNs contain "#" and "@"; "@" must stay, "#" must not start a fragment.
USER_RAW = "guest+tag_gmail.com#EXT#@contoso.onmicrosoft.com"
USER_ENC = "guest%2Btag_gmail.com%23EXT%23@contoso.onmicrosoft.com"

MAILBOX = "support@example.com"
T = {"access_token": "t"}

# (module, function name, args after current_user, kwargs, encoded fragments that must
# appear in a requested URL, raw values that must appear in none)
CASES = [
    # ---- mail folders
    (outlook, "list_messages", (), {"folder_id": raw("fld")}, [f"/me/mailFolders/{enc('fld')}/messages"], [raw("fld")]),
    (outlook, "get_folder_details", (raw("fld"),), {}, [f"/me/mailFolders/{enc('fld')}"], [raw("fld")]),
    (outlook, "search_messages", ("hello",), {"folder_id": raw("fld")}, [f"/me/mailFolders/{enc('fld')}/messages"], [raw("fld")]),
    (shared_inbox, "list_shared_mailbox_messages", (MAILBOX,), {"folder_id": raw("fld")},
     [f"/users/{MAILBOX}/mailFolders/{enc('fld')}/messages"], [raw("fld")]),
    # ---- calendar
    (calendar, "create_event", ("t", "2025-01-01T10:00:00", "2025-01-01T11:00:00"), {"calendar_id": raw("cal")},
     [f"/me/calendars/{enc('cal')}/events"], [raw("cal")]),
    (calendar, "get_event_details", (raw("ev"),), {}, [f"/me/events/{enc('ev')}"], [raw("ev")]),
    (calendar, "update_event", (raw("ev"), {"subject": "s"}), {}, [f"/me/events/{enc('ev')}"], [raw("ev")]),
    (calendar, "delete_event", (raw("ev"),), {}, [f"/me/events/{enc('ev')}"], [raw("ev")]),
    (calendar, "respond_to_event", (raw("ev"), "accept"), {}, [f"/me/events/{enc('ev')}/accept"], [raw("ev")]),
    (calendar, "update_recurring_event", (raw("ev"), {"subject": "s"}), {"update_type": "series"},
     [f"/me/events/{enc('ev')}"], [raw("ev")]),
    (calendar, "get_attachments", (raw("ev"),), {}, [f"/me/events/{enc('ev')}/attachments"], [raw("ev")]),
    (calendar, "add_attachment", (raw("ev"), "n.txt", b"hi", "text/plain"), {},
     [f"/me/events/{enc('ev')}/attachments"], [raw("ev")]),
    (calendar, "delete_attachment", (raw("ev"), raw("att")), {},
     [f"/me/events/{enc('ev')}/attachments/{enc('att')}"], [raw("ev"), raw("att")]),
    (calendar, "delete_calendar", (raw("cal"),), {}, [f"/me/calendars/{enc('cal')}"], [raw("cal")]),
    (calendar, "list_calendar_events", (raw("cal"),), {}, [f"/me/calendars/{enc('cal')}/events"], [raw("cal")]),
    (calendar, "get_calendar_permissions", (raw("cal"),), {},
     [f"/me/calendars/{enc('cal')}/calendarPermissions"], [raw("cal")]),
    (calendar, "share_calendar", (raw("cal"), "a@b.com"), {},
     [f"/me/calendars/{enc('cal')}/calendarPermissions"], [raw("cal")]),
    (calendar, "remove_calendar_sharing", (raw("cal"), raw("perm")), {},
     [f"/me/calendars/{enc('cal')}/calendarPermissions/{enc('perm')}"], [raw("cal"), raw("perm")]),
    (calendar, "check_event_conflicts", ("2025-01-01T10:00:00", "2025-01-01T11:00:00"),
     {"calendar_ids": [raw("cal")]}, [f"/me/calendars/{enc('cal')}/calendarView"], [raw("cal")]),
    # ---- contacts
    (contacts, "get_contact_details", (raw("con"),), {}, [f"/me/contacts/{enc('con')}"], [raw("con")]),
    (contacts, "delete_contact", (raw("con"),), {}, [f"/me/contacts/{enc('con')}"], [raw("con")]),
    # ---- OneDrive
    (onedrive, "list_drive_items", (), {"folder_id": raw("fld")}, [f"/me/drive/items/{enc('fld')}/children"], [raw("fld")]),
    (onedrive, "get_drive_item", (raw("itm"),), {}, [f"/me/drive/items/{enc('itm')}"], [raw("itm")]),
    (onedrive, "update_drive_item", (raw("itm"), {"name": "n"}), {}, [f"/me/drive/items/{enc('itm')}"], [raw("itm")]),
    (onedrive, "delete_item", (raw("itm"),), {}, [f"/me/drive/items/{enc('itm')}"], [raw("itm")]),
    (onedrive, "download_file", (raw("itm"),), {}, [f"/me/drive/items/{enc('itm')}"], [raw("itm")]),
    (onedrive, "copy_drive_item", (raw("itm"), "n"), {}, [f"/me/drive/items/{enc('itm')}/copy"], [raw("itm")]),
    (onedrive, "create_sharing_link", (raw("itm"),), {}, [f"/me/drive/items/{enc('itm')}/createLink"], [raw("itm")]),
    (onedrive, "invite_to_drive_item", (raw("itm"), [{"email": "a@b.com"}]), {},
     [f"/me/drive/items/{enc('itm')}/invite"], [raw("itm")]),
    (onedrive, "create_folder", ("New",), {"parent_folder_id": raw("fld")},
     [f"/me/drive/items/{enc('fld')}/children"], [raw("fld")]),
    # ---- SharePoint
    (sharepoint, "list_site_lists", (SITE_RAW,), {}, [f"/sites/{SITE_ENC}/lists"], [SITE_RAW]),
    (sharepoint, "get_list_items", (SITE_RAW, raw("lst")), {},
     [f"/sites/{SITE_ENC}/lists/{enc('lst')}/items"], [SITE_RAW, raw("lst")]),
    (sharepoint, "create_list_item", (SITE_RAW, raw("lst"), {"Title": "x"}), {},
     [f"/sites/{SITE_ENC}/lists/{enc('lst')}/items"], [SITE_RAW, raw("lst")]),
    (sharepoint, "update_list_item", (SITE_RAW, raw("lst"), raw("itm"), {"Title": "x"}), {},
     [f"/sites/{SITE_ENC}/lists/{enc('lst')}/items/{enc('itm')}/fields"], [SITE_RAW, raw("lst"), raw("itm")]),
    (sharepoint, "delete_list_item", (SITE_RAW, raw("lst"), raw("itm")), {},
     [f"/sites/{SITE_ENC}/lists/{enc('lst')}/items/{enc('itm')}"], [SITE_RAW, raw("lst"), raw("itm")]),
    (sharepoint, "list_document_libraries", (SITE_RAW,), {}, [f"/sites/{SITE_ENC}/drives"], [SITE_RAW]),
    (sharepoint, "list_library_files", (SITE_RAW, raw("drv")), {},
     [f"/sites/{SITE_ENC}/drives/{enc('drv')}/root/children"], [SITE_RAW, raw("drv")]),
    (sharepoint, "get_drive_item_metadata", (SITE_RAW, raw("drv"), raw("itm")), {},
     [f"/sites/{SITE_ENC}/drives/{enc('drv')}/items/{enc('itm')}"], [SITE_RAW, raw("drv"), raw("itm")]),
    (sharepoint, "get_file_download_url", (SITE_RAW, raw("drv"), raw("itm")), {},
     [f"/sites/{SITE_ENC}/drives/{enc('drv')}/items/{enc('itm')}"], [SITE_RAW, raw("drv"), raw("itm")]),
    (sharepoint, "upload_file_to_library", (SITE_RAW, raw("drv"), "f.txt", b"hi"), {},
     [f"/sites/{SITE_ENC}/drives/{enc('drv')}/root:/f.txt:/content"], [SITE_RAW, raw("drv")]),
    # ---- OneNote
    (onenote, "list_sections_in_notebook", (raw("nb"),), {}, [f"/notebooks/{enc('nb')}/sections"], [raw("nb")]),
    (onenote, "list_pages_in_section", (raw("sec"),), {}, [f"/sections/{enc('sec')}/pages"], [raw("sec")]),
    (onenote, "create_page_in_section", (raw("sec"), "t", "<p>x</p>"), {}, [f"/sections/{enc('sec')}/pages"], [raw("sec")]),
    (onenote, "get_page_content", (raw("pg"),), {}, [f"/pages/{enc('pg')}/content"], [raw("pg")]),
    # ---- Planner
    (planner, "list_plans_in_group", (raw("grp"),), {}, [f"/groups/{enc('grp')}/planner/plans"], [raw("grp")]),
    (planner, "list_buckets_in_plan", (raw("pln"),), {}, [f"/planner/plans/{enc('pln')}/buckets"], [raw("pln")]),
    (planner, "list_tasks_in_plan", (raw("pln"),), {}, [f"/planner/plans/{enc('pln')}/tasks"], [raw("pln")]),
    (planner, "update_task", (raw("tsk"), "etag", {"title": "x"}), {}, [f"/planner/tasks/{enc('tsk')}"], [raw("tsk")]),
    (planner, "delete_task", (raw("tsk"), "etag"), {}, [f"/planner/tasks/{enc('tsk')}"], [raw("tsk")]),
    # ---- Teams (team_id only; see test_teams_channel_id_is_left_unchanged)
    (teams, "list_channels", (raw("tm"),), {}, [f"/teams/{enc('tm')}/channels"], [raw("tm")]),
    (teams, "create_channel", (raw("tm"), "n"), {}, [f"/teams/{enc('tm')}/channels"], [raw("tm")]),
    (teams, "send_channel_message", (raw("tm"), "19:abc@thread.tacv2", "hi"), {},
     [f"/teams/{enc('tm')}/channels/19:abc@thread.tacv2/messages"], [raw("tm")]),
    (teams, "schedule_meeting", (raw("tm"), "s", "2025-01-01T10:00:00", "2025-01-01T11:00:00"), {},
     [f"/teams/{enc('tm')}/schedule"], [raw("tm")]),
    # ---- users and groups
    (user_groups, "get_group_details", (raw("grp"),), {}, [f"/groups/{enc('grp')}"], [raw("grp")]),
    (user_groups, "delete_group", (raw("grp"),), {}, [f"/groups/{enc('grp')}"], [raw("grp")]),
    (user_groups, "get_user_details", (USER_RAW,), {}, [f"/users/{USER_ENC}"], [USER_RAW]),
    # ---- Excel
    (excel, "list_worksheets", (raw("itm"),), {}, [f"/me/drive/items/{enc('itm')}/workbook/worksheets"], [raw("itm")]),
    (excel, "get_worksheet", (raw("itm"), raw("ws")), {},
     [f"/me/drive/items/{enc('itm')}/workbook/worksheets/{enc('ws')}"], [raw("itm"), raw("ws")]),
    (excel, "read_range", (raw("itm"), raw("ws"), "A1:B2"), {},
     [f"/workbook/worksheets/{enc('ws')}/range(address='A1:B2')"], [raw("itm"), raw("ws")]),
    (excel, "update_range", (raw("itm"), raw("ws"), "A1:B2", [[1, 2], [3, 4]]), {},
     [f"/workbook/worksheets/{enc('ws')}/range(address='A1:B2')"], [raw("itm"), raw("ws")]),
    (excel, "create_worksheet", (raw("itm"), "n"), {}, [f"/me/drive/items/{enc('itm')}/workbook/worksheets/add"], [raw("itm")]),
    (excel, "delete_worksheet", (raw("itm"), raw("ws")), {}, [f"/workbook/worksheets/{enc('ws')}"], [raw("itm"), raw("ws")]),
    (excel, "list_tables", (raw("itm"),), {"worksheet_name": raw("ws")},
     [f"/workbook/worksheets/{enc('ws')}/tables"], [raw("itm"), raw("ws")]),
    (excel, "create_table", (raw("itm"), raw("ws"), "A1:B2"), {},
     [f"/workbook/worksheets/{enc('ws')}/tables/add"], [raw("itm"), raw("ws")]),
    (excel, "add_row_to_table", (raw("itm"), raw("tbl"), [1, 2]), {},
     [f"/workbook/tables/{enc('tbl')}/rows/add"], [raw("itm"), raw("tbl")]),
    (excel, "delete_table", (raw("itm"), raw("tbl")), {}, [f"/workbook/tables/{enc('tbl')}"], [raw("itm"), raw("tbl")]),
    (excel, "get_table_range", (raw("itm"), raw("tbl")), {}, [f"/workbook/tables/{enc('tbl')}/range"], [raw("itm"), raw("tbl")]),
    (excel, "list_charts", (raw("itm"), raw("ws")), {}, [f"/workbook/worksheets/{enc('ws')}/charts"], [raw("itm"), raw("ws")]),
    (excel, "get_chart", (raw("itm"), raw("ws"), raw("ch")), {},
     [f"/workbook/worksheets/{enc('ws')}/charts/{enc('ch')}"], [raw("itm"), raw("ws"), raw("ch")]),
    (excel, "delete_chart", (raw("itm"), raw("ws"), raw("ch")), {},
     [f"/workbook/worksheets/{enc('ws')}/charts/{enc('ch')}"], [raw("itm"), raw("ws"), raw("ch")]),
    (excel, "create_chart", (raw("itm"), raw("ws"), "ColumnClustered", "A1:B2", "Auto"), {},
     [f"/workbook/worksheets/{enc('ws')}/charts/add"], [raw("itm"), raw("ws")]),
    # ---- Word documents (document ids live in /me/drive/items/)
    (word_doc, "get_document_content", (raw("doc"),), {}, [f"/me/drive/items/{enc('doc')}/content"], [raw("doc")]),
    (word_doc, "update_document_content", (raw("doc"), b"x"), {}, [f"/me/drive/items/{enc('doc')}/content"], [raw("doc")]),
    (word_doc, "delete_document", (raw("doc"),), {}, [f"/me/drive/items/{enc('doc')}"], [raw("doc")]),
    (word_doc, "share_document", (raw("doc"), "a@b.com"), {}, [f"/me/drive/items/{enc('doc')}/invite"], [raw("doc")]),
    (word_doc, "get_document_permissions", (raw("doc"),), {}, [f"/me/drive/items/{enc('doc')}/permissions"], [raw("doc")]),
    (word_doc, "remove_permission", (raw("doc"), raw("perm")), {},
     [f"/me/drive/items/{enc('doc')}/permissions/{enc('perm')}"], [raw("doc"), raw("perm")]),
    (word_doc, "get_document_versions", (raw("doc"),), {}, [f"/me/drive/items/{enc('doc')}/versions"], [raw("doc")]),
    (word_doc, "restore_version", (raw("doc"), raw("ver")), {},
     [f"/me/drive/items/{enc('doc')}/versions/{enc('ver')}/restoreVersion"], [raw("doc"), raw("ver")]),
    (word_doc, "add_comment", (raw("doc"), "c", {"start": 0, "end": 1}), {},
     [f"/me/drive/items/{enc('doc')}/comments"], [raw("doc")]),
    (word_doc, "search_document", (raw("doc"), "needle"), {},
     [f"/me/drive/items/{enc('doc')}/search(q='needle')"], [raw("doc")]),
    (word_doc, "update_table_cell", (raw("doc"), raw("tbl"), 0, 0, "x"), {},
     [f"/me/drive/items/{enc('doc')}/content/tables/{enc('tbl')}/cell"], [raw("doc"), raw("tbl")]),
    (word_doc, "set_header_footer", (raw("doc"), "x"), {},
     [f"/me/drive/items/{enc('doc')}/content/sections/0/header"], [raw("doc")]),
    (word_doc, "insert_page_break", (raw("doc"),), {},
     [f"/me/drive/items/{enc('doc')}/content/body/insertPageBreak"], [raw("doc")]),
]


class OtherIdEncodingTests(unittest.TestCase):
    def make_session(self, module):
        session = mock.MagicMock()
        for verb in ("get", "post", "patch", "put", "delete"):
            getattr(session, verb).return_value = ok_response({"id": "X", "value": []})
        patcher = mock.patch.object(module, "get_ms_graph_session", return_value=session)
        patcher.start()
        self.addCleanup(patcher.stop)
        return session

    def call(self, module, fn_name, args, kwargs, session=None):
        session = session or self.make_session(module)
        try:
            getattr(module, fn_name)("u", *args, **{**T, **kwargs})
        except Exception:
            # The mocked response bodies are minimal; only the requested URLs matter.
            pass
        return requested_urls(session)

    def test_opaque_ids_are_encoded_in_request_paths(self):
        for module, fn_name, args, kwargs, expected, forbidden in CASES:
            with self.subTest(f"{module.__name__.rsplit('.', 1)[-1]}.{fn_name}"):
                urls = self.call(module, fn_name, args, kwargs)
                self.assertTrue(urls, "no request was made")
                for fragment in expected:
                    self.assertTrue(
                        any(fragment in u for u in urls),
                        f"expected {fragment!r} in one of {urls}",
                    )
                for value in forbidden:
                    for u in urls:
                        self.assertNotIn(value, u)

    def test_folder_mail_folders_listing_encodes_child_folder_ids(self):
        for module, fn_name, args in (
            (outlook, "list_folders", ()),
            (shared_inbox, "list_shared_mailbox_folders", (MAILBOX,)),
        ):
            with self.subTest(fn_name):
                session = self.make_session(module)
                session.get.side_effect = [
                    ok_response({"value": [{"id": raw("fld"), "displayName": "F", "childFolderCount": 1}]}),
                    ok_response({"value": []}),
                ]
                urls = self.call(module, fn_name, args, {}, session=session)
                child_urls = [u for u in urls if u.endswith("/childFolders")]
                self.assertEqual(len(child_urls), 1, urls)
                self.assertIn(f"/mailFolders/{enc('fld')}/childFolders", child_urls[0])
                self.assertNotIn(raw("fld"), child_urls[0])

    def test_well_known_folder_names_are_unchanged(self):
        session = self.make_session(outlook)
        urls = self.call(outlook, "list_messages", (), {"folder_id": "Inbox"}, session=session)
        self.assertTrue(any("/me/mailFolders/Inbox/messages" in u for u in urls), urls)
        urls = self.call(onedrive, "list_drive_items", (), {"folder_id": "root"})
        self.assertTrue(any("/me/drive/items/root/children" in u for u in urls), urls)

    def test_onedrive_path_addressing_keeps_structural_slashes(self):
        # upload_file builds items/{folder_id}:/{file_path}:/content; only the id is encoded.
        session = self.make_session(onedrive)
        try:
            onedrive.upload_file("u", "dir/sub/file.txt", b"hi", folder_id=raw("fld"), access_token="t")
        except Exception:
            pass
        urls = requested_urls(session)
        self.assertTrue(
            any(f"/me/drive/items/{enc('fld')}:/dir/sub/file.txt:/content" in u for u in urls), urls
        )

    def test_sharepoint_site_id_commas_are_kept(self):
        urls = self.call(sharepoint, "list_site_lists", (SITE_RAW,), {})
        self.assertTrue(urls)
        self.assertIn(",", urls[0].split("/sites/")[1].split("/lists")[0])
        self.assertNotIn("%2C", urls[0])

    def test_user_principal_name_keeps_at_sign(self):
        urls = self.call(user_groups, "get_user_details", ("user@contoso.com",), {})
        self.assertTrue(any(u.endswith("/users/user@contoso.com") for u in urls), urls)

    def test_teams_channel_id_is_left_unchanged(self):
        # Channel ids ("19:...@thread.tacv2") are documented and used in their raw form.
        urls = self.call(teams, "send_channel_message", ("tm", "19:abc@thread.tacv2", "hi"), {})
        self.assertTrue(any("/channels/19:abc@thread.tacv2/messages" in u for u in urls), urls)

    def test_graph_path_safe_parameter(self):
        from integrations.o365.graph_path import encode_path_id

        self.assertEqual(encode_path_id("a,b+c", safe=","), "a,b%2Bc")
        self.assertEqual(encode_path_id("a,b+c"), quote("a,b+c", safe=""))


if __name__ == "__main__":
    unittest.main()
