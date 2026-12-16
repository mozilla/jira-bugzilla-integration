"""Every reverse step against what a *native* Jira Cloud webhook sends.

Stage and production receive Jira events from a native webhook, not from an
Automation rule. Its users carry `accountId` and `displayName` only -- never
`emailAddress` -- and its changelog uses Jira's own item format. Earlier tests
used Automation-shaped events that included emails, which hid a production
bug: no assignee (and no ASSIGNED status) could ever be written back.

These run each field change through the whole inbound handler with a native
payload, so any field the code expects but the webhook does not send fails
here rather than in production.
"""

import copy
import json
from pathlib import Path

import pytest

from jbi.errors import IgnoreInvalidRequestError
from jbi.jira_inbound.handler import execute_jira_event
from jbi.jira_inbound.models import JiraWebhookRequest
from jbi.models import Actions

FIXTURES = Path("tests/fixtures")
ASSIGNEE_EVENT = json.loads(
    (FIXTURES / "jira_native_webhook_assignee.json").read_text()
)
COMMENT_EVENT = json.loads((FIXTURES / "jira_native_webhook_comment.json").read_text())


def _no_emails(payload) -> list[str]:
    """Paths of every emailAddress in a payload (there should be none)."""
    found = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "emailAddress":
                    found.append(path + key)
                walk(value, f"{path}{key}.")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{path}{i}.")

    walk(payload, "")
    return found


def test_the_fixtures_are_native_shaped():
    """Guard the fixtures themselves: no emails, no Automation-only items."""
    for event in (ASSIGNEE_EVENT, COMMENT_EVENT):
        assert _no_emails(event) == []
    assert all(i["field"] != "__rule__" for i in ASSIGNEE_EVENT["changelog"]["items"])


def test_native_payload_parses():
    event = JiraWebhookRequest.model_validate(ASSIGNEE_EVENT)

    assert event.issue.key == "JBI-234"
    assert event.issue.fields.assignee.accountId == "712020:person"
    assert event.issue.fields.assignee.emailAddress is None
    assert event.issue.fields.created is not None
    assert event.has_changelog


@pytest.fixture
def actions(action_factory):
    return Actions(
        root=[
            action_factory(
                whiteboard_tag="devtest",
                parameters__jira_project_key="JBI",
                parameters__jira_inbound_enabled=True,
                parameters__resolution_map={"FIXED": "Done", "WONTFIX": "Won't Do"},
            )
        ]
    )


@pytest.fixture
def linked_bug(mocked_jira, mocked_bugzilla, bug_factory, settings):
    """An unassigned, public bug linked to JBI-234; Jira knows the person."""
    from jbi.jira import service

    getattr(service, "_user_email_cache", {}).clear()
    bug = bug_factory(
        id=654321,
        whiteboard="[devtest]",
        status="NEW",
        resolution="",
        priority="P3",
        summary="test epic blocker",
        assigned_to="nobody@mozilla.org",
        groups=[],
        is_private=False,
        see_also=[f"{settings.jira_base_url}browse/JBI-234"],
    )
    mocked_jira.get_issue_remote_links.return_value = [{"globalId": "654321"}]
    mocked_jira.user.return_value = {
        "accountId": "712020:person",
        "emailAddress": "person@mozilla.com",
    }
    mocked_bugzilla.get_bug.return_value = bug
    mocked_bugzilla.get_comments.return_value = []
    yield bug
    getattr(service, "_user_email_cache", {}).clear()


def _event(fields=None, items=None):
    payload = copy.deepcopy(ASSIGNEE_EVENT)
    payload["issue"]["fields"].update(fields or {})
    if items is not None:
        payload["changelog"]["items"] = items
    return JiraWebhookRequest.model_validate(payload)


def _item(field, from_string, to_string, to=None):
    return {
        "field": field,
        "fieldtype": "jira",
        "fieldId": field,
        "from": None,
        "fromString": from_string,
        "to": to,
        "toString": to_string,
    }


IN_PROGRESS = {
    "id": "3",
    "name": "In Progress",
    "statusCategory": {"id": 4, "key": "indeterminate"},
}
DONE = {"id": "6", "name": "Closed", "statusCategory": {"id": 3, "key": "done"}}


def _written(mocked_bugzilla) -> dict:
    merged = {}
    for call in mocked_bugzilla.update_bug.call_args_list:
        merged.update(call.kwargs)
    return merged


@pytest.mark.parametrize(
    "fields,items,expected",
    [
        pytest.param(
            {},
            None,
            {"assigned_to": "person@mozilla.com"},
            id="assignee (the production bug)",
        ),
        pytest.param(
            {"status": IN_PROGRESS},
            [_item("status", "Backlog", "In Progress")],
            {"status": "ASSIGNED", "assigned_to": "person@mozilla.com"},
            id="in progress on an unassigned bug",
        ),
        pytest.param(
            {"status": DONE, "resolution": {"id": "10000", "name": "Done"}},
            [_item("status", "Backlog", "Closed"), _item("resolution", None, "Done")],
            {"status": "RESOLVED", "resolution": "FIXED"},
            id="closed as Done",
        ),
        pytest.param(
            {"priority": {"id": "1", "name": "P1"}},
            [_item("priority", "P3", "P1")],
            {"priority": "P1"},
            id="priority",
        ),
        pytest.param(
            {"summary": "renamed in Jira"},
            [_item("summary", "test epic blocker", "renamed in Jira")],
            {"summary": "renamed in Jira"},
            id="summary",
        ),
    ],
)
def test_each_field_change_reaches_the_bug(
    actions, linked_bug, mocked_bugzilla, fields, items, expected
):
    execute_jira_event(_event(fields, items), actions)

    written = _written(mocked_bugzilla)
    for key, value in expected.items():
        assert written.get(key) == value, (key, written)


def test_reopening_a_closed_issue_reopens_the_bug(actions, linked_bug, mocked_bugzilla):
    """AIPLAT-1948 in production: Closed -> In Progress left the bug RESOLVED.

    The changelog below is the one Jira sent. In Progress is in the
    indeterminate category, which mapped to ASSIGNED, and BMO refuses
    RESOLVED -> ASSIGNED; the bug has to go through REOPENED.
    """
    mocked_bugzilla.get_bug.return_value = linked_bug.model_copy(
        update={
            "status": "RESOLVED",
            "resolution": "FIXED",
            "assigned_to": "person@mozilla.com",
        }
    )

    execute_jira_event(
        _event(
            {"status": IN_PROGRESS, "resolution": None},
            [
                _item("resolution", "Done", None),
                _item("status", "Closed", "In Progress"),
            ],
        ),
        actions,
    )

    written = _written(mocked_bugzilla)
    assert written.get("status") == "REOPENED", written
    assert written.get("resolution") == "", written


def test_a_comment_reaches_the_bug(actions, linked_bug, mocked_bugzilla):
    execute_jira_event(JiraWebhookRequest.model_validate(COMMENT_EVENT), actions)

    body = _written(mocked_bugzilla).get("comment", {}).get("body", "")
    assert body.startswith("from Jira, by A Person:")
    assert "Looks good from Jira." in body


def test_jbis_own_change_is_still_ignored(actions, linked_bug, mocked_bugzilla, mocker):
    """Invariant C with a native payload, which names the actor by accountId."""
    from jbi.jira_inbound import handler

    mocker.patch.object(handler, "_resolved_bot_account_id", "712020:person")

    with pytest.raises(IgnoreInvalidRequestError, match="authored by JBI"):
        execute_jira_event(_event(), actions)
    assert not mocked_bugzilla.update_bug.called
