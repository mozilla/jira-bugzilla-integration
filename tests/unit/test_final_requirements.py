"""The last requirements: P3-2 default parent, per-bug review state, obsolete
patches in D5, untagged metabugs, and a full-sync backfill."""

from unittest import mock

import pytest

from jbi import Operation, steps
from jbi.bugzilla.service import BugzillaService
from jbi.jira import JiraService
from jbi.models import ActionParams, Actions


def _issue(parent=None, issuetype="Task", category="indeterminate"):
    fields = {
        "issuetype": {"name": issuetype},
        "status": {"statusCategory": {"key": category}},
    }
    if parent:
        fields["parent"] = {"key": parent}
    return {"fields": fields}


def _services(mocked_jira, mocked_bugzilla):
    return dict(
        jira_service=JiraService(mocked_jira),
        bugzilla_service=BugzillaService(mocked_bugzilla),
    )


# --- default_parent_epic: validation ----------------------------------------


@pytest.mark.parametrize("key", ["JBI-12", "jbi-12"])
def test_default_parent_epic_accepts_a_key_in_the_project(key):
    ActionParams(jira_project_key="JBI", default_parent_epic=key)


@pytest.mark.parametrize("key", ["OTHER-12", "JBI-", "JBI12", "triage"])
def test_default_parent_epic_rejects_anything_else(key):
    with pytest.raises(ValueError, match="default_parent_epic"):
        ActionParams(jira_project_key="JBI", default_parent_epic=key)


def test_default_parent_epic_can_be_set_in_a_project_file(tmp_path):
    from jbi import configuration

    (tmp_path / "config.test.yaml").write_text(
        "- whiteboard_tag: alpha\n  bugzilla_user_id: tbd\n  description: A\n"
        "  parameters:\n    jira_project_key: ALPHA\n    jira_inbound_enabled: true\n"
    )
    (tmp_path / "projects").mkdir()
    (tmp_path / "projects" / "ALPHA.yaml").write_text(
        "jira_project_key: ALPHA\ndefault_parent_epic: ALPHA-7\n"
    )
    params = configuration.get_actions_from_file(str(tmp_path / "config.test.yaml"))[
        "alpha"
    ].parameters
    assert params.default_parent_epic == "ALPHA-7"


# --- default_parent_epic: behavior ------------------------------------------


@pytest.fixture
def new_unclaimed_issue(action_context_factory):
    return action_context_factory(
        operation=Operation.CREATE,
        jira__issue="JBI-1",
        jira__project="JBI",
        bug__blocks=[],
        bug__keywords=[],
        current_step="maybe_seed_epic_parent",
    )


def _params(action_params_factory, **kwargs):
    return action_params_factory(
        jira_project_key="JBI",
        metabug_epics_enabled=True,
        default_parent_epic="JBI-7",
        **kwargs,
    )


def test_new_issue_no_metabug_claims_goes_under_the_default(
    new_unclaimed_issue, action_params_factory, mocked_jira, mocked_bugzilla
):
    mocked_jira.get_issue.return_value = _issue(issuetype="Epic")

    result, _ = steps.maybe_seed_epic_parent(
        new_unclaimed_issue,
        parameters=_params(action_params_factory),
        **_services(mocked_jira, mocked_bugzilla),
    )

    assert result == steps.StepStatus.SUCCESS
    mocked_jira.update_issue_field.assert_called_once_with(
        key="JBI-1", fields={"parent": {"key": "JBI-7"}}
    )


@pytest.mark.parametrize(
    "default_issue",
    [_issue(issuetype="Epic", category="done"), _issue(issuetype="Task"), None],
)
def test_a_closed_or_missing_default_leaves_the_issue_unparented(
    new_unclaimed_issue,
    action_params_factory,
    mocked_jira,
    mocked_bugzilla,
    default_issue,
):
    """Last quarter's closed epic is not a home; never guess another."""
    mocked_jira.get_issue.return_value = default_issue

    result, _ = steps.maybe_seed_epic_parent(
        new_unclaimed_issue,
        parameters=_params(action_params_factory),
        **_services(mocked_jira, mocked_bugzilla),
    )

    assert result == steps.StepStatus.INCOMPLETE
    assert not mocked_jira.update_issue_field.called


def test_no_default_configured_means_no_parent(
    new_unclaimed_issue, action_params_factory, mocked_jira, mocked_bugzilla
):
    result, _ = steps.maybe_seed_epic_parent(
        new_unclaimed_issue,
        parameters=action_params_factory(metabug_epics_enabled=True),
        **_services(mocked_jira, mocked_bugzilla),
    )
    assert result == steps.StepStatus.NOOP
    assert not mocked_jira.update_issue_field.called


def _membership_update(action_context_factory, **bug):
    from tests.fixtures.factories import WebhookEventChangeFactory

    return action_context_factory(
        operation=Operation.UPDATE,
        jira__issue="JBI-1",
        jira__project="JBI",
        event__changes=[WebhookEventChangeFactory(field="blocks")],
        current_step="maybe_seed_epic_parent",
        **{f"bug__{k}": v for k, v in bug.items()},
    )


def test_a_metabug_added_later_replaces_the_default_parent(
    action_context_factory,
    action_params_factory,
    mocked_jira,
    mocked_bugzilla,
    bug_factory,
    settings,
):
    """The default is provisional: it only meant 'no metabug claimed it yet'."""
    mocked_bugzilla.get_bug.side_effect = lambda bug_id: bug_factory(
        id=bug_id,
        keywords=["meta"],
        see_also=[f"{settings.jira_base_url}browse/JBI-60"],
    )
    mocked_jira.get_issue.side_effect = lambda key, *a, **k: (
        _issue(issuetype="Epic") if key == "JBI-60" else _issue(parent="JBI-7")
    )

    steps.maybe_seed_epic_parent(
        _membership_update(action_context_factory, blocks=[60], keywords=[]),
        parameters=_params(action_params_factory),
        **_services(mocked_jira, mocked_bugzilla),
    )

    mocked_jira.update_issue_field.assert_called_once_with(
        key="JBI-1", fields={"parent": {"key": "JBI-60"}}
    )


def test_a_parent_a_person_chose_is_still_never_replaced(
    action_context_factory,
    action_params_factory,
    mocked_jira,
    mocked_bugzilla,
    bug_factory,
    settings,
):
    mocked_bugzilla.get_bug.side_effect = lambda bug_id: bug_factory(
        id=bug_id,
        keywords=["meta"],
        see_also=[f"{settings.jira_base_url}browse/JBI-60"],
    )
    mocked_jira.get_issue.side_effect = lambda key, *a, **k: (
        _issue(issuetype="Epic") if key == "JBI-60" else _issue(parent="JBI-PLAN")
    )

    steps.maybe_seed_epic_parent(
        _membership_update(action_context_factory, blocks=[60], keywords=[]),
        parameters=_params(action_params_factory),
        **_services(mocked_jira, mocked_bugzilla),
    )

    assert not mocked_jira.update_issue_field.called


# --- D5: obsolete patches and review state per bug --------------------------


def _review_minus(action_context_factory, **attachment):
    return action_context_factory(
        operation=Operation.ATTACHMENT,
        bug__id=42,
        bug__with_attachment=True,
        bug__attachment__id=900,
        bug__attachment__is_patch=True,
        bug__attachment__is_obsolete=attachment.get("is_obsolete", False),
        bug__attachment__content_type="text/x-phabricator-request",
        bug__attachment__file_name="phabricator-D1-url.txt",
        bug__attachment__flags=[{"id": None, "name": "review", "value": "-"}],
        event__target="attachment",
        event__action="modify",
        jira__issue="JBI-1",
        current_step="sync_phabricator_review_state",
    )


PHAB = "text/x-phabricator-request"


@pytest.mark.parametrize(
    "others,moves",
    [
        ([], True),
        (
            [
                {
                    "id": 901,
                    "content_type": PHAB,
                    "is_obsolete": False,
                    "flags": [{"name": "review", "status": "?"}],
                }
            ],
            False,
        ),
        (
            [
                {
                    "id": 901,
                    "content_type": PHAB,
                    "is_obsolete": True,
                    "flags": [{"name": "review", "status": "?"}],
                }
            ],
            True,
        ),
        (
            [
                {
                    "id": 901,
                    "content_type": "text/plain",
                    "is_obsolete": False,
                    "flags": [{"name": "review", "status": "?"}],
                }
            ],
            True,
        ),
        (
            [
                {
                    "id": 901,
                    "content_type": PHAB,
                    "is_obsolete": False,
                    "flags": [{"name": "review", "status": "+"}],
                }
            ],
            True,
        ),
        # the event's own patch is not "another" patch
        (
            [
                {
                    "id": 900,
                    "content_type": PHAB,
                    "is_obsolete": False,
                    "flags": [{"name": "review", "status": "?"}],
                }
            ],
            True,
        ),
    ],
)
def test_review_minus_waits_while_another_patch_awaits_review(
    action_context_factory,
    action_params_factory,
    mocked_jira,
    mocked_bugzilla,
    others,
    moves,
):
    mocked_bugzilla.get_attachments.return_value = others
    mocked_jira.get_issue.return_value = _issue()

    steps.sync_phabricator_review_state(
        _review_minus(action_context_factory),
        parameters=action_params_factory(
            phabricator_changes_requested_status="In Progress"
        ),
        **_services(mocked_jira, mocked_bugzilla),
    )

    assert mocked_jira.set_issue_status.called is moves


def test_review_minus_on_an_obsolete_patch_moves_nothing(
    action_context_factory, action_params_factory, mocked_jira, mocked_bugzilla
):
    result, _ = steps.sync_phabricator_review_state(
        _review_minus(action_context_factory, is_obsolete=True),
        parameters=action_params_factory(
            phabricator_changes_requested_status="In Progress"
        ),
        **_services(mocked_jira, mocked_bugzilla),
    )
    assert result == steps.StepStatus.NOOP
    assert not mocked_jira.set_issue_status.called


def test_a_failed_attachment_lookup_falls_back_to_this_patch(
    action_context_factory, action_params_factory, mocked_jira, mocked_bugzilla
):
    mocked_bugzilla.get_attachments.side_effect = RuntimeError("bmo down")
    mocked_jira.get_issue.return_value = _issue()

    steps.sync_phabricator_review_state(
        _review_minus(action_context_factory),
        parameters=action_params_factory(
            phabricator_changes_requested_status="In Progress"
        ),
        **_services(mocked_jira, mocked_bugzilla),
    )
    assert mocked_jira.set_issue_status.called


# --- Untagged metabugs --------------------------------------------------------


def _untagged_metabug_request(webhook_request_factory, depends_on):
    from tests.fixtures.factories import WebhookEventChangeFactory

    return webhook_request_factory(
        bug__id=100,
        bug__whiteboard="",
        bug__keywords=["meta"],
        bug__depends_on=depends_on,
        bug__blocks=[],
        bug__see_also=[],
        event__action="modify",
        event__changes=[
            WebhookEventChangeFactory(field="depends_on", removed="", added="1")
        ],
    )


def test_an_untagged_metabugs_depends_on_is_applied_for_its_childrens_team(
    webhook_request_factory,
    action_factory,
    mocked_jira,
    mocked_bugzilla,
    bug_factory,
    settings,
):
    from jbi.runner import execute_action

    actions = Actions(
        root=[
            action_factory(
                whiteboard_tag="devtest",
                parameters__jira_project_key="JBI",
                parameters__jira_inbound_enabled=True,
            )
        ]
    )
    request = _untagged_metabug_request(webhook_request_factory, [1])
    child = bug_factory(
        id=1,
        whiteboard="[devtest]",
        keywords=[],
        see_also=[f"{settings.jira_base_url}browse/JBI-1"],
    )
    mocked_bugzilla.get_bug.side_effect = lambda bug_id: (
        request.bug if bug_id == 100 else child
    )
    mocked_jira.create_issue.return_value = {"key": "JBI-99"}
    mocked_jira.get_issue.side_effect = lambda key, *a, **k: (
        _issue(issuetype="Epic") if key == "JBI-99" else _issue()
    )

    details = execute_action(request, actions)

    assert details["devtest"]["epic"] == "JBI-99"
    mocked_jira.update_issue_field.assert_any_call(
        key="JBI-1", fields={"parent": {"key": "JBI-99"}}
    )


def test_an_untagged_metabug_with_no_onboarded_children_is_still_ignored(
    webhook_request_factory, action_factory, mocked_bugzilla, bug_factory
):
    from jbi.errors import IgnoreInvalidRequestError
    from jbi.runner import execute_action

    actions = Actions(
        root=[
            action_factory(whiteboard_tag="devtest", parameters__jira_project_key="JBI")
        ]
    )
    request = _untagged_metabug_request(webhook_request_factory, [1])
    mocked_bugzilla.get_bug.side_effect = lambda bug_id: (
        request.bug if bug_id == 100 else bug_factory(id=1, whiteboard="[devtest]")
    )

    with pytest.raises(IgnoreInvalidRequestError, match="no bug whiteboard"):
        execute_action(request, actions)


def test_an_untagged_ordinary_bug_is_still_ignored(
    webhook_request_factory, action_factory
):
    from jbi.errors import IgnoreInvalidRequestError
    from jbi.runner import execute_action

    actions = Actions(root=[action_factory(whiteboard_tag="devtest")])
    request = webhook_request_factory(bug__whiteboard="", bug__keywords=[])

    with pytest.raises(IgnoreInvalidRequestError, match="no bug whiteboard"):
        execute_action(request, actions)


# --- Backfill runs the full sync -----------------------------------------------


def _script():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "ensure_metabug_epics", Path("bin/ensure_metabug_epics.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backfill_creates_through_the_normal_pipeline(
    action_factory, bug_factory, mocker, settings
):
    script = _script()
    action = action_factory(
        whiteboard_tag="devtest",
        parameters__jira_project_key="JBI",
        parameters__jira_inbound_enabled=True,
    )
    new = bug_factory(id=5, keywords=["meta"], whiteboard="[devtest]", see_also=[])
    mirrored = bug_factory(
        id=6,
        keywords=["meta"],
        whiteboard="[devtest]",
        see_also=[f"{settings.jira_base_url}browse/JBI-60"],
    )
    mocker.patch.object(script, "find_metabugs", return_value=[new, mirrored])
    bz = mock.Mock()
    bz.refresh_bug_data.side_effect = lambda b: b
    mocker.patch.object(script, "get_bugzilla_service", return_value=bz)
    jira_service = mock.Mock()
    jira_service.get_issue_type.return_value = "Epic"
    mocker.patch.object(script, "get_jira_service", return_value=jira_service)
    execute = mocker.patch("jbi.runner.execute_action")

    script.run(
        action, apply=True, include_closed=False, active_within_days=None, resync=True
    )

    synced = [c.args[0] for c in execute.call_args_list]
    assert [r.bug.id for r in synced] == [5, 6]  # created, then re-synced
    assert all(r.event.action == "create" and r.event.target == "bug" for r in synced)
    assert all(c.args[1].root == [action] for c in execute.call_args_list)


def test_backfill_dry_run_changes_nothing(action_factory, bug_factory, mocker):
    script = _script()
    action = action_factory(parameters__jira_inbound_enabled=True)
    mocker.patch.object(
        script,
        "find_metabugs",
        return_value=[bug_factory(id=5, keywords=["meta"], see_also=[])],
    )
    mocker.patch.object(script, "get_bugzilla_service", return_value=mock.Mock())
    mocker.patch.object(script, "get_jira_service", return_value=mock.Mock())
    execute = mocker.patch("jbi.runner.execute_action")

    script.run(
        action, apply=False, include_closed=False, active_within_days=None, resync=True
    )

    assert not execute.called
