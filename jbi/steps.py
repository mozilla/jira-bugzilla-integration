"""
Collection of reusable action steps.

Each step takes an `ActionContext` and a list of arbitrary parameters.
"""

# This import is needed (as of Python 3.11) to enable type checking with modules
# imported under `TYPE_CHECKING`
# https://docs.python.org/3/whatsnew/3.7.html#pep-563-postponed-evaluation-of-annotations
# https://docs.python.org/3/whatsnew/3.11.html#pep-563-may-not-be-the-future
from __future__ import annotations

import logging
from enum import Enum, auto
from typing import TYPE_CHECKING, Iterable, Optional
from urllib.parse import parse_qs, urlparse

from requests import exceptions as requests_exceptions

from jbi import Operation
from jbi.bugzilla.models import JIRA_HOSTNAMES, WebhookAttachment
from jbi.environment import get_settings
from jbi.hierarchy import ensure_mirror_epic, is_metabug, resolve_metabugs
from jbi.identity import get_identity_map, report_unresolved
from jbi.sync_markers import was_written_by_reverse_sync
from jbi.visibility import bug_restriction_reason


class StepStatus(Enum):
    """
    Options for the result of executing a step function:
        SUCCESS: The step succeeded at doing meaningful work
        INCOMPLETE: The step did not execute successfully, but it's an error we anticipated
        NOOP: The step executed successfully, but didn't have any meaningful work to do
    """

    SUCCESS = auto()
    INCOMPLETE = auto()
    NOOP = auto()


# https://docs.python.org/3.11/library/typing.html#typing.TYPE_CHECKING
if TYPE_CHECKING:
    from jbi.bugzilla.service import BugzillaService
    from jbi.jira import JiraService
    from jbi.models import ActionContext, ActionParams

    StepResult = tuple[StepStatus, ActionContext]

logger = logging.getLogger(__name__)


def create_comment(context: ActionContext, *, jira_service: JiraService) -> StepResult:
    """Create a Jira comment using `context.bug.comment`"""
    bug = context.bug

    if context.event.target == "comment":
        if bug.comment is None:
            logger.info(
                "No matching comment found in payload",
                extra=context.model_dump(),
            )
            return (StepStatus.NOOP, context)

        if not bug.comment.body:
            logger.info(
                "Comment message is empty",
                extra=context.model_dump(),
            )
            return (StepStatus.NOOP, context)

        if was_written_by_reverse_sync(bug.comment.body):
            # JBI copied this comment from Jira; sending it back would nest
            # the attribution and grow the text on every hop.
            logger.info(
                "Comment %s on Bug %s came from JBI's reverse sync; not "
                "copying it to Jira",
                bug.comment.id,
                bug.id,
                extra=context.update(operation=Operation.IGNORE).model_dump(),
            )
            return (StepStatus.NOOP, context)

        if bug.comment.is_private:
            # A private comment on an otherwise-public bug is still
            # confidential. `BugzillaClient.get_bug` deliberately re-fetches
            # it when JBI's account can read it, so without this guard the
            # text would be copied into Jira verbatim.
            logger.info(
                "Comment %s on Bug %s is private, not copying it to Jira",
                bug.comment.id,
                bug.id,
                extra=context.update(operation=Operation.IGNORE).model_dump(),
            )
            return (StepStatus.NOOP, context)

    if (
        context.event.target == "attachment"
        and bug.attachment
        and bug.attachment.is_private
    ):
        # Attachment events post the attachment's description and filename
        # into Jira; both are confidential on a private attachment.
        logger.info(
            "Attachment %s on Bug %s is private, not copying it to Jira",
            bug.attachment.id,
            bug.id,
            extra=context.update(operation=Operation.IGNORE).model_dump(),
        )
        return (StepStatus.NOOP, context)

    jira_response = jira_service.add_jira_comment(context)
    context = context.append_responses(jira_response)
    return (StepStatus.SUCCESS, context)


def create_issue(
    context: ActionContext,
    *,
    parameters: ActionParams,
    jira_service: JiraService,
    bugzilla_service: BugzillaService,
) -> StepResult:
    """Create the Jira issue with the first comment as the description."""
    if context.jira.issue is not None:
        # Jira issue already exists (tag added to an already-linked bug). CREATE
        # is used so steps sync all fields unconditionally; update the title here
        # and let the remaining new steps handle all other fields.
        jira_response = jira_service.update_issue_summary(context)
        context = context.append_responses(jira_response)
        return (StepStatus.SUCCESS, context)

    bug = context.bug
    issue_type = parameters.issue_type_map.get(bug.type or "", "Task")
    if parameters.metabug_epics_enabled and is_metabug(bug):
        # A metabug is a tracker, so it is mirrored as an Epic whether or not
        # any of its children sync (R-05).
        issue_type = "Epic"
    # In the payload of a bug creation, the `comment` field is `null`.
    description = bugzilla_service.get_description(bug.id)

    jira_create_response = jira_service.create_jira_issue(
        context, description, issue_type
    )
    issue_key = jira_create_response.get("key")

    context = context.update(
        jira=context.jira.update(issue=issue_key),
    )
    context = context.append_responses(jira_create_response)
    return (StepStatus.SUCCESS, context)


def add_link_to_jira(
    context: ActionContext, *, bugzilla_service: BugzillaService
) -> StepResult:
    """Add the URL to the Jira issue in the `see_also` field on the Bugzilla ticket"""
    settings = get_settings()
    jira_url = f"{settings.jira_base_url}browse/{context.jira.issue}"
    logger.info(
        "Link %r on Bug %s",
        jira_url,
        context.bug.id,
        extra=context.update(operation=Operation.LINK).model_dump(),
    )
    bugzilla_response = bugzilla_service.add_link_to_see_also(context.bug, jira_url)
    context = context.append_responses(bugzilla_response)
    return (StepStatus.SUCCESS, context)


def add_link_to_bugzilla(
    context: ActionContext, *, jira_service: JiraService
) -> StepResult:
    """Add the URL of the Bugzilla ticket to the links of the Jira issue"""
    jira_response = jira_service.add_link_to_bugzilla(context)
    context = context.append_responses(jira_response)
    return (StepStatus.SUCCESS, context)


def maybe_add_phabricator_link(
    context: ActionContext,
    *,
    jira_service: JiraService,
) -> StepResult:
    """Add a phabricator link to the Jira issue if an attachment is a phabricator attachment"""
    if context.event.target != "attachment" or not context.bug.attachment:
        return (StepStatus.NOOP, context)

    attachment = context.bug.attachment

    if attachment.is_private:
        # The remote link carries the attachment description as its title.
        logger.info(
            "Attachment %s on Bug %s is private, not linking it in Jira",
            attachment.id,
            context.bug.id,
            extra=context.update(operation=Operation.IGNORE).model_dump(),
        )
        return (StepStatus.NOOP, context)

    settings = get_settings()
    phabricator_url = attachment.phabricator_url(base_url=settings.phabricator_base_url)

    if not phabricator_url:
        return (StepStatus.NOOP, context)

    description = attachment.description
    if attachment.is_obsolete:
        description = f"{0} - {1}".format("Abandoned", attachment.description)

    issue_key = context.jira.issue

    jira_response = jira_service.client.create_or_update_issue_remote_links(
        issue_key=issue_key,
        global_id=f"{context.bug.id}-{attachment.id}",
        link_url=phabricator_url,
        title=description,
    )

    if jira_response:
        logger.info(
            "Phabricator patch added or updated in Jira issue %s",
            issue_key,
            extra=context.update(operation=Operation.LINK).model_dump(),
        )
        context = context.append_responses(jira_response)
        return (StepStatus.SUCCESS, context)
    else:
        logger.info(
            "Failed to add or update phabricator url in Jira issue %s",
            issue_key,
        )

    return (StepStatus.NOOP, context)


def maybe_update_issue_status_on_patch(
    context: ActionContext,
    *,
    parameters: ActionParams,
    jira_service: JiraService,
) -> StepResult:
    """Move the Jira issue to the configured review status when a patch is posted (R-02).

    Jira should reflect that code review is the real state of the work as soon
    as a Phabricator patch is attached to the bug. Inert unless the action
    configures `phabricator_review_status`.
    """
    target_status = parameters.phabricator_review_status
    if not target_status:
        return (StepStatus.NOOP, context)

    if context.event.target != "attachment" or not context.bug.attachment:
        return (StepStatus.NOOP, context)

    attachment = context.bug.attachment
    if not attachment.is_phabricator_patch():
        return (StepStatus.NOOP, context)

    if attachment.is_obsolete:
        # An abandoned patch is not a request for review.
        return (StepStatus.NOOP, context)

    # Only a request for review moves the issue: a new patch, or the review
    # flag being (re-)requested after rework. Reviewer verdicts arrive as
    # attachment *modify* events too; `review-` belongs to
    # `sync_phabricator_review_state`, and `review+` must not drag finished
    # work back into review.
    review_flag = _review_flag_value(attachment)
    if review_flag in ("-", "+"):
        return (StepStatus.NOOP, context)
    if context.event.action != "create" and review_flag != "?":
        return (StepStatus.NOOP, context)

    issue_key = context.jira.issue
    assert issue_key  # Attachment events only run on linked bugs.

    if jira_service.issue_is_in_terminal_state(context, issue_key):
        # Never drag a closed issue back into review: the bug may have been
        # resolved while a stale patch was still being attached.
        logger.info(
            "Issue %s is in a terminal state, not moving it to %r",
            issue_key,
            target_status,
            extra=context.update(operation=Operation.IGNORE).model_dump(),
        )
        return (StepStatus.NOOP, context)

    resp = jira_service.update_issue_status(context, target_status)
    context = context.append_responses(resp)
    return (StepStatus.SUCCESS, context)


def _another_patch_awaits_review(
    context: ActionContext, attachment_id: int, bugzilla_service: BugzillaService
) -> bool:
    """Whether a live Phabricator patch other than this one has `review?`.

    Read from Bugzilla, since a webhook carries only the attachment it is
    about. If the lookup fails, fall back to judging this patch alone, as
    before, rather than block the move.
    """
    try:
        attachments = bugzilla_service.client.get_attachments(context.bug.id)
    except Exception:  # noqa: BLE001 -- a lookup failure must not fail the step
        logger.warning(
            "Could not read the attachments of Bug %s; judging this patch alone",
            context.bug.id,
            exc_info=True,
            extra=context.model_dump(),
        )
        return False
    for other in attachments:
        if other.get("id") == attachment_id or other.get("is_obsolete"):
            continue
        if "phabricator-request" not in (other.get("content_type") or ""):
            continue
        for flag in other.get("flags") or []:
            # The REST API calls it `status`; webhook payloads call it `value`.
            if (
                flag.get("name") == "review"
                and (flag.get("status") or flag.get("value")) == "?"
            ):
                return True
    return False


def _review_flag_value(attachment: WebhookAttachment) -> Optional[str]:
    """Return the value of the attachment's `review` flag, if any."""
    for flag in attachment.flags or []:
        if flag.name == "review":
            return flag.value
    return None


def sync_phabricator_review_state(
    context: ActionContext,
    *,
    parameters: ActionParams,
    jira_service: JiraService,
    bugzilla_service: Optional[BugzillaService] = None,
) -> StepResult:
    """Move the issue out of review when a reviewer requests changes (R-03).

    A `review-` flag means the patch is back with its author, so leaving the
    issue in review would wrongly imply reviewers are the bottleneck. `review+`
    and `review?` are left alone: the former is handled by the bug's own status
    change, and the latter is the request that R-02 already reacted to.

    Inert unless the action configures `phabricator_changes_requested_status`.
    """
    target_status = parameters.phabricator_changes_requested_status
    if not target_status:
        return (StepStatus.NOOP, context)

    if context.event.target != "attachment" or not context.bug.attachment:
        return (StepStatus.NOOP, context)

    attachment = context.bug.attachment
    if not attachment.is_phabricator_patch():
        return (StepStatus.NOOP, context)

    if _review_flag_value(attachment) != "-":
        return (StepStatus.NOOP, context)

    if attachment.is_obsolete:
        # A verdict on an abandoned patch says nothing about the work now.
        return (StepStatus.NOOP, context)

    if bugzilla_service is not None and _another_patch_awaits_review(
        context, attachment.id, bugzilla_service
    ):
        # Review state is per bug: while any live patch still waits on a
        # reviewer, review is what the work is blocked on.
        logger.info(
            "Bug %s has another patch awaiting review; leaving the issue in review",
            context.bug.id,
            extra=context.update(operation=Operation.IGNORE).model_dump(),
        )
        return (StepStatus.NOOP, context)

    issue_key = context.jira.issue
    assert issue_key  # Attachment events only run on linked bugs.

    if jira_service.issue_is_in_terminal_state(context, issue_key):
        logger.info(
            "Issue %s is in a terminal state, not moving it to %r",
            issue_key,
            target_status,
            extra=context.update(operation=Operation.IGNORE).model_dump(),
        )
        return (StepStatus.NOOP, context)

    resp = jira_service.update_issue_status(context, target_status)
    context = context.append_responses(resp)
    return (StepStatus.SUCCESS, context)


def _placed_parent(
    context: ActionContext,
    issue_key: str,
    parameters: ActionParams,
    jira_service: JiraService,
) -> Optional[str]:
    """The issue's parent, if it is one JBI must leave alone.

    A parent is Jira's once set (R-07) -- except the team's
    `default_parent_epic`, which only means "no metabug claimed this yet" and
    so gives way to a metabug relationship added later.
    """
    parent = jira_service.get_issue_parent(context, issue_key)
    default = parameters.default_parent_epic
    if parent and default and parent.upper() == default.upper():
        return None
    return parent


def _maybe_default_parent(
    context: ActionContext,
    issue_key: str,
    parameters: ActionParams,
    jira_service: JiraService,
) -> StepResult:
    """P3-2: put a new issue no metabug claimed under the team's default Epic.

    Only an open Epic qualifies. A closed or missing one -- typically last
    quarter's -- leaves the issue unparented with a warning, rather than
    guessing another.
    """
    epic = parameters.default_parent_epic
    if not epic or context.operation != Operation.CREATE:
        return (StepStatus.NOOP, context)

    issue = jira_service.get_issue(context, epic)
    fields = (issue or {}).get("fields") or {}
    issue_type = (fields.get("issuetype") or {}).get("name")
    category = ((fields.get("status") or {}).get("statusCategory") or {}).get("key")
    if issue_type != "Epic" or category == "done":
        logger.warning(
            "default_parent_epic %s is %s; leaving %s unparented",
            epic,
            "closed" if category == "done" else f"not an open Epic ({issue_type})",
            issue_key,
            extra=context.model_dump(),
        )
        return (StepStatus.INCOMPLETE, context)

    resp = jira_service.set_issue_parent(context, issue_key, epic)
    logger.info(
        "Parented %s under the default Epic %s (no metabug claims it)",
        issue_key,
        epic,
        extra=context.model_dump(),
    )
    return (StepStatus.SUCCESS, context.append_responses(resp))


# The Bugzilla fields that carry metabug membership. "Depends On" on a
# metabug and "Blocks" on its child are the two ends of one relationship.
MEMBERSHIP_FIELDS = {"blocks", "depends_on", "keywords"}


def maybe_seed_epic_parent(
    context: ActionContext,
    *,
    parameters: ActionParams,
    jira_service: JiraService,
    bugzilla_service: BugzillaService,
) -> StepResult:
    """Put issues under their metabug's Epic (R-05/R-06), from either end.

    One rule for every metabug relationship, however it was set in Bugzilla
    (a child's Blocks or a metabug's Depends On -- the same relationship):

    * an issue with **no parent** becomes a child of its metabug's Epic --
      at creation or later; for several metabugs, the lowest bug id wins;
    * an issue that **already has a parent** keeps it -- the parent is a
      planning decision Jira owns once set, and JBI never moves it (R-07);
      `sync_dependencies` (which runs after this step) adds a "blocks" link
      to the Epic instead;
    * Epics are never parented -- Jira cannot nest them -- so a metabug inside
      another metabug is a "blocks" link between their Epics.

    Every metabug the bug belongs to gets its Epic here, so the links that
    follow always have an issue to point at (plan 10.1).
    """
    if not parameters.metabug_epics_enabled:
        return (StepStatus.NOOP, context)

    issue_key = context.jira.issue
    if not issue_key:
        return (StepStatus.NOOP, context)

    if context.operation != Operation.CREATE and not (
        MEMBERSHIP_FIELDS & set(context.event.changed_fields())
    ):
        # Nothing about this bug's metabug relationships changed.
        return (StepStatus.NOOP, context)

    if is_metabug(context.bug):
        return _seed_from_metabug(
            context, issue_key, parameters, jira_service, bugzilla_service
        )

    metabugs = resolve_metabugs(context.bug, parameters, bugzilla_service)
    if not metabugs:
        return _maybe_default_parent(context, issue_key, parameters, jira_service)

    # A metabug already mirrored as a non-Epic (the rollout case) keeps its
    # issue and is linked rather than parented.
    epics = [
        (metabug, ensure_mirror_epic(context, metabug, jira_service, bugzilla_service))
        for metabug in metabugs
    ]

    if context.operation != Operation.CREATE and _placed_parent(
        context, issue_key, parameters, jira_service
    ):
        # Already placed, by JBI earlier or by a person: Jira owns it now.
        return (StepStatus.SUCCESS, context)

    # Lowest metabug id with an Epic wins the parent, so re-runs do not flap.
    for metabug, epic_key in epics:
        if not epic_key:
            continue

        resp = jira_service.set_issue_parent(context, issue_key, epic_key)
        logger.info(
            "Parented %s under %s (metabug %s of %s candidates)",
            issue_key,
            epic_key,
            metabug.id,
            len(metabugs),
            extra=context.model_dump(),
        )
        context = context.append_responses(resp)
        return (StepStatus.SUCCESS, context)

    logger.info(
        "No metabug of Bug %s has an Epic mirror",
        context.bug.id,
        extra=context.model_dump(),
    )
    status, context = _maybe_default_parent(
        context, issue_key, parameters, jira_service
    )
    return (StepStatus.INCOMPLETE if status == StepStatus.NOOP else status, context)


def _seed_from_metabug(
    context: ActionContext,
    issue_key: str,
    parameters: ActionParams,
    jira_service: JiraService,
    bugzilla_service: BugzillaService,
) -> StepResult:
    """The metabug's end of the relationship: its Depends On list.

    Its own outer metabugs get Epics (nesting becomes links). Each bug it
    depends on that already has an issue in this project, is not itself a
    metabug, and has no parent, becomes a child of this Epic. Bugs without an
    issue -- typically untagged ones -- are skipped: only tagged bugs sync.
    """
    for outer in resolve_metabugs(context.bug, parameters, bugzilla_service):
        ensure_mirror_epic(context, outer, jira_service, bugzilla_service)

    if not context.bug.depends_on:
        return (StepStatus.SUCCESS, context)
    if jira_service.get_issue_type(context, issue_key) != "Epic":
        # A metabug mirrored as a Task before Phase 2 cannot hold children.
        return (StepStatus.SUCCESS, context)

    project = context.jira.project
    children = bugzilla_service.get_bugs_by_ids(sorted(context.bug.depends_on))
    parented = 0
    for child in children.values():
        if is_metabug(child) or bug_restriction_reason(child):
            continue
        child_key = child.extract_from_see_also(project_key=project)
        if not isinstance(child_key, str):
            continue
        if _placed_parent(context, child_key, parameters, jira_service):
            continue
        resp = jira_service.set_issue_parent(context, child_key, issue_key)
        context = context.append_responses(resp)
        parented += 1
        logger.info(
            "Parented %s under %s (metabug %s lists bug %s in Depends On)",
            child_key,
            issue_key,
            context.bug.id,
            child.id,
            extra=context.model_dump(),
        )
    return (StepStatus.SUCCESS if parented else StepStatus.NOOP, context)


def maybe_delete_duplicate(
    context: ActionContext,
    *,
    bugzilla_service: BugzillaService,
    jira_service: JiraService,
) -> StepResult:
    """
    In the time taken to create the Jira issue the bug may have been updated so
    re-retrieve it to ensure we have the latest data, and delete any duplicate
    if two Jira issues were created for the same Bugzilla ticket.
    """
    latest_bug = bugzilla_service.refresh_bug_data(context.bug)
    jira_response_delete = jira_service.delete_jira_issue_if_duplicate(
        context, latest_bug
    )
    if jira_response_delete:
        context = context.append_responses(jira_response_delete)
        return (StepStatus.SUCCESS, context)
    return (StepStatus.NOOP, context)


def update_issue_summary(
    context: ActionContext, *, jira_service: JiraService
) -> StepResult:
    """Update the Jira issue's summary if the linked bug is modified."""

    if "summary" not in context.event.changed_fields():
        return (StepStatus.NOOP, context)

    jira_response_update = jira_service.update_issue_summary(context)
    context = context.append_responses(jira_response_update)
    return (StepStatus.SUCCESS, context)


def add_jira_comments_for_changes(
    context: ActionContext, *, jira_service: JiraService
) -> StepResult:
    """Add a Jira comment for each field (assignee, status, resolution) change on
    the Bugzilla ticket."""
    comments_responses = jira_service.add_jira_comments_for_changes(context)
    context.append_responses(comments_responses)
    return (StepStatus.SUCCESS, context)


def _assign_from_identity_map(
    context: ActionContext, parameters: ActionParams, jira_service: JiraService
):
    """Assign via the identity map, or return `None` to fall through (R-11).

    Tier 1 of the resolution cascade documented in `jbi.identity`. Returning
    `None` -- rather than raising -- is what makes the cascade a cascade: an
    unmapped person is the normal case, not a failure.
    """
    if not parameters.identity_map_enabled:
        return None

    account_id = get_identity_map().jira_account_id_for(context.bug.assigned_to)
    if not account_id:
        return None

    return jira_service.assign_jira_user_by_account_id(context, account_id)


def maybe_assign_jira_user(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """Assign the user on the Jira issue, based on the Bugzilla assignee email.

    It will attempt to assign the Jira issue the same person as the bug is assigned to. This relies on
    the user using the same email address in both Bugzilla and Jira. If the user does not exist in Jira
    then the assignee is cleared from the Jira issue. The Jira account that JBI uses requires the "Browse
    users and groups" global permission in order to set the assignee.
    """
    event = context.event
    bug = context.bug

    if context.operation == Operation.CREATE:
        if not bug.is_assigned():
            return (StepStatus.NOOP, context)

        try:
            resp = _assign_from_identity_map(
                context, parameters, jira_service
            ) or jira_service.assign_jira_user(context, bug.assigned_to)  # type: ignore
            context.append_responses(resp)
            return (StepStatus.SUCCESS, context)
        except ValueError as exc:
            logger.info(str(exc), extra=context.model_dump())
            report_unresolved("to_jira")
            return (StepStatus.INCOMPLETE, context)

    if context.operation == Operation.UPDATE:
        if "assigned_to" not in event.changed_fields():
            return (StepStatus.SUCCESS, context)

        if not bug.is_assigned():
            resp = jira_service.clear_assignee(context)
        else:
            try:
                resp = _assign_from_identity_map(
                    context, parameters, jira_service
                ) or jira_service.assign_jira_user(context, bug.assigned_to)  # type: ignore
            except ValueError as exc:
                logger.info(str(exc), extra=context.model_dump())
                report_unresolved("to_jira")
                # If that failed then just fall back to clearing the assignee.
                resp = jira_service.clear_assignee(context)
        context.append_responses(resp)
        return (StepStatus.SUCCESS, context)

    return (StepStatus.NOOP, context)


def _maybe_update_issue_mapped_field(
    source_field: str,
    context: ActionContext,
    parameters: ActionParams,
    jira_service: JiraService,
    wrap_value: Optional[str] = None,
) -> StepResult:
    source_value = getattr(context.bug, source_field, None) or ""
    target_field = getattr(parameters, f"jira_{source_field}_field")
    field_map = getattr(parameters, f"{source_field}_map")

    # If field is empty on create, or update is about another field, then nothing to do.
    if (context.operation == Operation.CREATE and source_value in ["", "---"]) or (
        context.operation == Operation.UPDATE
        and source_field not in context.event.changed_fields()
    ):
        return (StepStatus.NOOP, context)

    # Check if source_value exists in the map
    if source_value not in field_map:
        logger.info(
            f"Bug {source_field} %r was not in the {source_field} map.",
            source_value,
            extra=context.update(
                operation=Operation.IGNORE,
            ).model_dump(),
        )
        return (StepStatus.INCOMPLETE, context)

    target_value = field_map[source_value]

    # target_value can be None to clear the field in Jira
    resp = jira_service.update_issue_field(
        context,
        target_field,
        target_value,
        wrap_value,
    )
    context.append_responses(resp)
    return (StepStatus.SUCCESS, context)


def maybe_update_issue_priority(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """
    Update the Jira issue priority
    """
    return _maybe_update_issue_mapped_field(
        "priority", context, parameters, jira_service, wrap_value="name"
    )


def maybe_update_issue_resolution(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """
    Update the Jira issue status
    https://support.atlassian.com/jira-cloud-administration/docs/what-are-issue-statuses-priorities-and-resolutions/
    """
    return _maybe_update_issue_mapped_field(
        "resolution", context, parameters, jira_service, wrap_value="name"
    )


def maybe_update_issue_severity(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """
    Update the Jira issue severity
    """
    return _maybe_update_issue_mapped_field(
        "severity", context, parameters, jira_service, wrap_value="value"
    )


def maybe_update_issue_points(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """
    Update the Jira issue story points
    """
    return _maybe_update_issue_mapped_field(
        "cf_fx_points", context, parameters, jira_service
    )


def maybe_update_issue_status(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """
    Update the Jira issue resolution
    https://support.atlassian.com/jira-cloud-administration/docs/what-are-issue-statuses-priorities-and-resolutions/
    """
    bz_status = context.bug.resolution or context.bug.status
    jira_status = parameters.status_map.get(bz_status or "")

    if jira_status is None:
        logger.info(
            "Bug status %r was not in the status map.",
            bz_status,
            extra=context.update(
                operation=Operation.IGNORE,
            ).model_dump(),
        )
        return (StepStatus.INCOMPLETE, context)

    if context.operation == Operation.CREATE:
        resp = jira_service.update_issue_status(context, jira_status)
        context.append_responses(resp)
        return (StepStatus.SUCCESS, context)

    if context.operation == Operation.UPDATE:
        changed_fields = context.event.changed_fields()

        if "status" in changed_fields or "resolution" in changed_fields:
            resp = jira_service.update_issue_status(context, jira_status)
            context.append_responses(resp)
            return (StepStatus.SUCCESS, context)

    return (StepStatus.NOOP, context)


def maybe_update_issue_type(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """Update the Jira issue type when the Bugzilla bug type changes."""
    # The issue type is set at creation time by `create_issue`. This step only
    # reacts to subsequent changes of the bug `type` field on existing issues.
    if context.operation != Operation.UPDATE:
        return (StepStatus.NOOP, context)
    if "type" not in context.event.changed_fields():
        return (StepStatus.NOOP, context)
    if parameters.metabug_epics_enabled and is_metabug(context.bug):
        # A metabug's mirror is an Epic regardless of its bug type.
        return (StepStatus.NOOP, context)

    # Fall back to "Task" for unmapped types, mirroring `create_issue`.
    issue_type = parameters.issue_type_map.get(context.bug.type or "", "Task")

    resp = jira_service.update_issue_field(
        context, "issuetype", issue_type, wrap_value="name"
    )
    context.append_responses(resp)
    return (StepStatus.SUCCESS, context)


def maybe_update_components(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """
    Update the Jira issue components
    """
    candidate_components = set(parameters.jira_components.set_custom_components)
    if context.bug.component and parameters.jira_components.use_bug_component:
        candidate_components.add(context.bug.component)
    if context.bug.product and parameters.jira_components.use_bug_product:
        candidate_components.add(context.bug.product)
    if (
        context.bug.product_component
        and parameters.jira_components.use_bug_component_with_product_prefix
    ):
        candidate_components.add(context.bug.product_component)

    if not candidate_components:
        # no components to update
        return (StepStatus.NOOP, context)

    # Although we previously introspected the project components, we
    # still have to catch any potential 400 error response here, because
    # the `components` field may not be on the create / update issue.

    if not context.jira.issue:
        raise ValueError("Jira issue unset in Action Context")

    try:
        resp, missing_components = jira_service.update_issue_components(
            context=context,
            components=candidate_components,
            create_components=parameters.jira_components.create_components,
        )
    except requests_exceptions.HTTPError as exc:
        if getattr(exc.response, "status_code", None) != 400:
            raise
        # If `components` is not a valid field on create/update screens,
        # then warn developers and ignore the error.
        logger.error(
            f"Could not set components on issue {context.jira.issue}: %s",
            str(exc),
            extra=context.model_dump(),
        )
        context.append_responses(exc.response)
        return (StepStatus.INCOMPLETE, context)

    if missing_components:
        logger.warning(
            "Could not find components '%s' in project",
            ",".join(sorted(missing_components)),
            extra=context.model_dump(),
        )
        return (StepStatus.INCOMPLETE, context)

    context.append_responses(resp)
    return (StepStatus.SUCCESS, context)


def _whiteboard_as_labels(labels_brackets: str, whiteboard: Optional[str]) -> list[str]:
    """Split the whiteboard string into a list of labels"""
    splitted = whiteboard.replace("[", "").split("]") if whiteboard else []
    stripped = [x.strip() for x in splitted if x not in ["", " "]]
    # Jira labels can't contain a " ", convert to "."
    nospace = [wb.replace(" ", ".") for wb in stripped]
    with_brackets = [f"[{wb}]" for wb in nospace]

    if labels_brackets == "yes":
        labels = with_brackets
    elif labels_brackets == "both":
        labels = nospace + with_brackets
    else:
        labels = nospace

    return ["bugzilla"] + labels


def _build_labels_update(
    labels_brackets, added, removed=None
) -> tuple[list[str], list[str]]:
    # We don't bother detecting if label was already there.
    additions = _whiteboard_as_labels(labels_brackets, added)
    removals = []
    if removed:
        before = _whiteboard_as_labels(labels_brackets, removed)
        removals = sorted(
            set(before).difference(set(additions))
        )  # sorted for unit testing
    return additions, removals


def sync_whiteboard_labels(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """
    Set whiteboard tags as labels on the Jira issue.
    """
    # On update of the whiteboard field, add/remove the corresponding labels.
    # We gate on the operation (not just the presence of changes): adding a
    # whiteboard tag to a pre-existing bug creates the Jira issue in response to
    # a *modify* webhook, so `event.changes` is populated even though this is a
    # CREATE. In that case we must sync the full label set, not just the delta.
    if context.event.changes and context.operation == Operation.UPDATE:
        changes_by_field = {change.field: change for change in context.event.changes}
        if change := changes_by_field.get("whiteboard"):
            additions, removals = _build_labels_update(
                added=change.added,
                removed=change.removed,
                labels_brackets=parameters.labels_brackets,
            )
        else:
            return (StepStatus.NOOP, context)
    else:
        # On creation, just add them all.
        additions, removals = _build_labels_update(
            added=context.bug.whiteboard, labels_brackets=parameters.labels_brackets
        )

    return _update_issue_labels(context, jira_service, additions, removals)


# R-09/R-10 land in labels rather than in Jira fields, because the pilot
# project has no release-flag or milestone custom field and `fixVersions` --
# the only release-shaped field available -- is already written by a separate
# release automation. Two writers on one field fight; labels cannot collide.
#
# Both namespaces are owned by JBI: any label matching the prefix is assumed
# to be ours and is removed when the corresponding BMO value goes away. That
# is what keeps a flag flipping from `affected` to `fixed` from leaving both
# labels behind. The prefixes are deliberately specific: a bare `fx` would
# claim -- and delete -- team labels such as the `fx-vpn` and `fxa`
# whiteboard tags.
RELEASE_FLAG_LABEL_PREFIX = "bz-status-"
MILESTONE_LABEL_PREFIX = "bz-milestone-"


def _release_flag_labels(release_flags: dict[str, str]) -> list[str]:
    """Render BMO release flags as Jira labels, eg. `bz-status-157-fixed`."""
    labels = []
    for release, value in sorted(release_flags.items()):
        # `firefox157` -> `157`, `firefox_esr140` -> `esr140`.
        short = release.replace("firefox", "", 1).lstrip("_") or release
        labels.append(
            f"{RELEASE_FLAG_LABEL_PREFIX}{short}-{value}".replace(" ", ".").lower()
        )
    return labels


def _milestone_label(target_milestone: Optional[str]) -> Optional[str]:
    """Render BMO's Target Milestone as a label, eg. `bz-milestone-157-branch`.

    `---` means unset, which is an absence rather than a milestone.
    """
    milestone = (target_milestone or "").strip()
    if not milestone or milestone == "---":
        return None
    slug = milestone.lower().replace(" ", "-")
    return f"{MILESTONE_LABEL_PREFIX}{slug}"


def _labels_owned_by(existing: Iterable[str], prefix: str) -> list[str]:
    """Return the existing labels in a JBI-owned namespace."""
    return [label for label in existing if str(label).startswith(prefix)]


def mirror_release_flags(
    context: ActionContext, *, jira_service: JiraService
) -> StepResult:
    """Mirror BMO per-release status flags onto the Jira issue as labels (R-09)."""
    desired = _release_flag_labels(context.bug.release_flags)

    current = jira_service.get_issue_labels(context, context.jira.issue)
    stale = [
        label
        for label in _labels_owned_by(current, RELEASE_FLAG_LABEL_PREFIX)
        if label not in desired
    ]

    if not desired and not stale:
        return (StepStatus.NOOP, context)

    return _update_issue_labels(context, jira_service, desired, stale)


def mirror_target_milestone(
    context: ActionContext, *, jira_service: JiraService
) -> StepResult:
    """Mirror BMO's Target Milestone onto the Jira issue as a label (R-10)."""
    desired_label = _milestone_label(context.bug.target_milestone)
    desired = [desired_label] if desired_label else []

    current = jira_service.get_issue_labels(context, context.jira.issue)
    stale = [
        label
        for label in _labels_owned_by(current, MILESTONE_LABEL_PREFIX)
        if label not in desired
    ]

    if not desired and not stale:
        return (StepStatus.NOOP, context)

    return _update_issue_labels(context, jira_service, desired, stale)


def sync_keywords_labels(
    context: ActionContext, *, parameters: ActionParams, jira_service: JiraService
) -> StepResult:
    """
    Set keywords as labels on the Jira issue.
    """
    # See sync_whiteboard_labels: a CREATE triggered by a whiteboard-add modify
    # webhook carries `event.changes`, so gate the delta path on the operation.
    if context.event.changes and context.operation == Operation.UPDATE:
        changes_by_field = {change.field: change for change in context.event.changes}
        if change := changes_by_field.get("keywords"):
            additions = [x.strip() for x in change.added.split(",")]
            removed = [x.strip() for x in change.removed.split(",")]
            removals = sorted(
                set(removed).difference(set(additions))
            )  # sorted for unit testing
        else:
            return (StepStatus.NOOP, context)
    else:
        # On creation, just add them all.
        additions = context.bug.keywords or []
        removals = []

    return _update_issue_labels(context, jira_service, additions, removals)


def _update_issue_labels(
    context: ActionContext,
    jira_service: JiraService,
    additions: Iterable[str],
    removals: Iterable[str],
) -> StepResult:
    if not context.jira.issue:
        raise ValueError("Jira issue unset in Action Context")
    try:
        resp = jira_service.update_issue_labels(
            issue_key=context.jira.issue, add=additions, remove=removals
        )
    except requests_exceptions.HTTPError as exc:
        if getattr(exc.response, "status_code", None) != 400:
            raise
        # If `labels` is not a valid field in this project, then warn developers
        # and ignore the error.
        logger.error(
            f"Could not set labels on issue {context.jira.issue}: %s",
            str(exc),
            extra=context.model_dump(),
        )
        context.append_responses(exc.response)
        return (StepStatus.INCOMPLETE, context)

    context.append_responses(resp)
    return (StepStatus.SUCCESS, context)


def _parse_changed_bug_ids(
    changes: Optional[list], field: str, direction: str
) -> list[int]:
    """Parse bug IDs from a depends_on/blocks change event.

    Args:
        changes: list of WebhookEventChange objects (or None)
        field: field name (e.g., "depends_on", "blocks")
        direction: "removed" or "added"

    Returns:
        List of bug IDs parsed from the comma-separated change value
    """
    for change in changes or []:
        if change.field == field:
            value = getattr(change, direction)
            if not value.strip():
                return []
            return [int(x.strip()) for x in value.split(",") if x.strip()]
    return []


def sync_dependencies(
    context: ActionContext,
    *,
    jira_service: JiraService,
    bugzilla_service: BugzillaService,
    parameters: Optional[ActionParams] = None,
) -> StepResult:
    """Create and remove Jira 'Blocks' links for depends_on and blocks changes.

    depends_on: if bug A depends_on bug B, B's Jira issue blocks A's issue.
    blocks: if bug A blocks bug B, A's Jira issue blocks B's Jira issue.
    """
    # A CREATE triggered by a whiteboard-add modify webhook carries
    # `event.changes`, so gate the delta path on the operation, not just on the
    # presence of changes.
    is_update = bool(context.event.changes) and context.operation == Operation.UPDATE

    depends_on_changed = not is_update or "depends_on" in context.event.changed_fields()
    blocks_changed = not is_update or "blocks" in context.event.changed_fields()

    if is_update and not depends_on_changed and not blocks_changed:
        return (StepStatus.NOOP, context)

    if not is_update and not context.bug.depends_on and not context.bug.blocks:
        return (StepStatus.NOOP, context)

    if not context.jira.issue:
        raise ValueError("Jira issue unset in Action Context")

    primary_issue: str = context.jira.issue
    links_changed = 0
    epics_on = bool(parameters and parameters.metabug_epics_enabled)
    primary_parent = (
        jira_service.get_issue_parent(context, primary_issue) if epics_on else None
    )

    def _is_parent_link(jira_key: str, primary_is_blocked: bool) -> bool:
        """A child and its own parent Epic need no link: the parent says it."""
        if not epics_on:
            return False
        if not primary_is_blocked:  # primary blocks jira_key: is it our parent?
            return jira_key == primary_parent
        return jira_service.get_issue_parent(context, jira_key) == primary_issue

    def _sync_field(
        bug_ids: list[int], *, action: str, primary_is_blocked: bool
    ) -> None:
        nonlocal links_changed
        bugs_by_id = bugzilla_service.get_bugs_by_ids(bug_ids)
        for bug_id, bug_data in bugs_by_id.items():
            for jira_key in jira_service.lookup_jira_issues_for_bug(
                context, bug_id, bug_data
            ):
                blocking = jira_key if primary_is_blocked else primary_issue
                blocked = primary_issue if primary_is_blocked else jira_key
                if action == "create" and _is_parent_link(jira_key, primary_is_blocked):
                    # Also clears a link an earlier run made before the
                    # issue was parented.
                    action_here = "delete"
                else:
                    action_here = action
                try:
                    if action_here == "create":
                        jira_service.create_issue_link_blocks(
                            context, blocking_issue=blocking, blocked_issue=blocked
                        )
                    else:
                        jira_service.delete_issue_link_blocks(
                            context, blocking_issue=blocking, blocked_issue=blocked
                        )
                    links_changed += 1
                except requests_exceptions.HTTPError as e:
                    logger.warning(
                        "Failed to %s 'Blocks' link %s -> %s: %s",
                        action,
                        blocking,
                        blocked,
                        e,
                        extra=context.model_dump(),
                    )

    # depends_on: dependency bug BLOCKS the current bug
    if depends_on_changed:
        if is_update:
            removed = _parse_changed_bug_ids(
                context.event.changes, "depends_on", "removed"
            )
            if removed:
                _sync_field(removed, action="delete", primary_is_blocked=True)
        if context.bug.depends_on:
            _sync_field(
                context.bug.depends_on, action="create", primary_is_blocked=True
            )

    # blocks: current bug BLOCKS the related bug
    if blocks_changed:
        if is_update:
            removed = _parse_changed_bug_ids(context.event.changes, "blocks", "removed")
            if removed:
                _sync_field(removed, action="delete", primary_is_blocked=False)
        if context.bug.blocks:
            _sync_field(context.bug.blocks, action="create", primary_is_blocked=False)

    return (StepStatus.SUCCESS if links_changed > 0 else StepStatus.NOOP, context)


def _parse_changed_see_also_urls(changes: Optional[list], direction: str) -> list[str]:
    """Extract added or removed URLs from a see_also WebhookEventChange."""
    for change in changes or []:
        if change.field == "see_also":
            value = getattr(change, direction, "").strip()
            return [u.strip() for u in value.split(",") if u.strip()] if value else []
    return []


def _classify_see_also_url(
    url: str, bugzilla_base_url: str
) -> tuple[str, Optional[str]]:
    """Classify a see_also URL as 'jira', 'bugzilla', or 'other'.

    Returns (kind, value):
      - ('jira', issue_key) for Jira URLs
      - ('bugzilla', bug_id_str) for Bugzilla bug URLs
      - ('other', None) for everything else
    """
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname or ""
    except ValueError:
        return ("other", None)

    if any(part in JIRA_HOSTNAMES for part in hostname.split(".")):
        key = parsed.path.rstrip("/").split("/")[-1]
        return ("jira", key or None)

    base_host = urlparse(bugzilla_base_url).hostname or ""
    if hostname == base_host:
        bug_id = parse_qs(parsed.query).get("id", [None])[0]
        return ("bugzilla", bug_id)

    return ("other", None)


def sync_see_also(
    context: ActionContext,
    *,
    jira_service: JiraService,
    bugzilla_service: BugzillaService,
) -> StepResult:
    """Create or delete Jira 'Relates' links when see_also URLs are added/removed.

    - Jira URLs → 'Relates' link directly to that issue (skips the primary issue)
    - Bugzilla URLs → looks up the linked bug's Jira issue(s) and 'Relates' to those
    """
    settings = get_settings()

    # A CREATE triggered by a whiteboard-add modify webhook carries
    # `event.changes`, so gate the delta path on the operation, not just on the
    # presence of changes.
    is_update = bool(context.event.changes) and context.operation == Operation.UPDATE

    # On UPDATE, only run if see_also changed
    if is_update:
        if "see_also" not in context.event.changed_fields():
            return (StepStatus.NOOP, context)
    elif not context.bug.see_also:
        # CREATE with no see_also
        return (StepStatus.NOOP, context)

    if not context.jira.issue:
        raise ValueError("Jira issue unset in ActionContext")

    primary_issue: str = context.jira.issue
    excluded_projects = context.action.parameters.linked_project_excludes
    links_changed = 0

    def _process_urls(urls: list[str], link_action: str) -> None:
        nonlocal links_changed
        for url in urls:
            kind, value = _classify_see_also_url(url, settings.bugzilla_base_url)

            if kind == "jira":
                # Skip the primary issue and excluded projects
                if (
                    not value
                    or value == primary_issue
                    or value.split("-")[0] in excluded_projects
                ):
                    continue
                try:
                    if link_action == "create":
                        jira_service.create_issue_link_relates_to(
                            context, primary_issue, value
                        )
                    else:
                        jira_service.delete_issue_link_relates_to(
                            context, primary_issue, value
                        )
                    links_changed += 1
                except requests_exceptions.HTTPError as e:
                    logger.warning(
                        "Failed to %s 'Relates' link between %s and %s: %s",
                        link_action,
                        primary_issue,
                        value,
                        e,
                        extra=context.model_dump(),
                    )

            elif kind == "bugzilla" and value:
                bugs_by_id = bugzilla_service.get_bugs_by_ids([int(value)])
                for bug_id, bug_data in bugs_by_id.items():
                    jira_keys = jira_service.lookup_jira_issues_for_bug(
                        context, bug_id, bug_data
                    )
                    for jira_key in jira_keys:
                        if jira_key == primary_issue:
                            continue
                        try:
                            if link_action == "create":
                                jira_service.create_issue_link_relates_to(
                                    context, primary_issue, jira_key
                                )
                            else:
                                jira_service.delete_issue_link_relates_to(
                                    context, primary_issue, jira_key
                                )
                            links_changed += 1
                        except requests_exceptions.HTTPError as e:
                            logger.warning(
                                "Failed to %s 'Relates' link between %s and %s: %s",
                                link_action,
                                primary_issue,
                                jira_key,
                                e,
                                extra=context.model_dump(),
                            )

    # Handle removals (UPDATE only)
    if is_update:
        removed_urls = _parse_changed_see_also_urls(context.event.changes, "removed")
        _process_urls(removed_urls, "delete")

    # Handle additions: use change delta on UPDATE, full see_also on CREATE
    if is_update:
        added_urls = _parse_changed_see_also_urls(context.event.changes, "added")
    else:
        added_urls = [str(u) for u in (context.bug.see_also or [])]
    _process_urls(added_urls, "create")

    return (StepStatus.SUCCESS if links_changed > 0 else StepStatus.NOOP, context)


def sync_duplicates(
    context: ActionContext,
    *,
    jira_service: JiraService,
    bugzilla_service: BugzillaService,
) -> StepResult:
    """Create and remove Jira 'Duplicate' links for dupe_of and duplicates changes.

    dupe_of: if this bug is a duplicate of bug B, creates Duplicate(inward=this, outward=B).
    duplicates: if bug A is a duplicate of this bug, creates Duplicate(inward=A, outward=this).

    Only runs on UPDATE events: a bug cannot be filed as a duplicate (dupe_of is set
    when resolving an existing bug as DUPLICATE, and duplicates is the inverse list
    populated at the same time).
    """
    # dupe_of and duplicates are only ever set via resolution updates, never on creation.
    if not context.event.changes:
        return (StepStatus.NOOP, context)

    if not (
        "dupe_of" in context.event.changed_fields()
        or "duplicates" in context.event.changed_fields()
    ):
        return (StepStatus.NOOP, context)

    if not context.jira.issue:
        raise ValueError("Jira issue unset in Action Context")

    primary_issue: str = context.jira.issue
    links_changed = 0

    def _process(
        bug_ids: list[int], *, action: str, current_is_duplicate: bool
    ) -> None:
        nonlocal links_changed
        bugs_by_id = bugzilla_service.get_bugs_by_ids(bug_ids)
        for bug_id, bug_data in bugs_by_id.items():
            for jira_key in jira_service.lookup_jira_issues_for_bug(
                context, bug_id, bug_data
            ):
                dup = primary_issue if current_is_duplicate else jira_key
                orig = jira_key if current_is_duplicate else primary_issue
                try:
                    if action == "create":
                        jira_service.create_issue_link_duplicates(context, dup, orig)
                    else:
                        jira_service.delete_issue_link_duplicates(context, dup, orig)
                    links_changed += 1
                except requests_exceptions.HTTPError as e:
                    logger.warning(
                        "Failed to %s 'Duplicate' link %s -> %s: %s",
                        action,
                        dup,
                        orig,
                        e,
                        extra=context.model_dump(),
                    )

    # dupe_of: this bug IS the duplicate (current_is_duplicate=True means primary_issue is dup)
    if "dupe_of" in context.event.changed_fields():
        removed = _parse_changed_bug_ids(context.event.changes, "dupe_of", "removed")
        if removed:
            _process(removed, action="delete", current_is_duplicate=True)
        if context.bug.dupe_of:
            _process([context.bug.dupe_of], action="create", current_is_duplicate=True)

    # duplicates: other bugs ARE duplicates of this bug (current_is_duplicate=False means jira_key is dup)
    if "duplicates" in context.event.changed_fields():
        removed = _parse_changed_bug_ids(context.event.changes, "duplicates", "removed")
        if removed:
            _process(removed, action="delete", current_is_duplicate=False)
        if context.bug.duplicates:
            _process(
                context.bug.duplicates, action="create", current_is_duplicate=False
            )

    return (StepStatus.SUCCESS if links_changed > 0 else StepStatus.NOOP, context)


def sync_regressions(
    context: ActionContext,
    *,
    jira_service: JiraService,
    bugzilla_service: BugzillaService,
) -> StepResult:
    """Create and remove Jira 'Problem/Incident' links for regressions/regressed_by changes.

    regressions: if this bug caused bug B to regress (B → FXP-2, this → FXP-1),
               creates Problem/Incident(inward=FXP-1, outward=FXP-2).
    regressed_by: if bug A caused this bug to regress (A → FXP-1, this → FXP-2),
               creates Problem/Incident(inward=FXP-1, outward=FXP-2).

    Regression links can be set when filing a new bug, so this step runs on both
    CREATE (syncs full field values) and UPDATE (syncs delta).
    """
    # A CREATE triggered by a whiteboard-add modify webhook carries
    # `event.changes`, so gate the delta path on the operation, not just on the
    # presence of changes.
    is_update = bool(context.event.changes) and context.operation == Operation.UPDATE

    if is_update:
        if not (
            "regressions" in context.event.changed_fields()
            or "regressed_by" in context.event.changed_fields()
        ):
            return (StepStatus.NOOP, context)
    else:
        # CREATE: only proceed if there are fields to sync
        if not context.bug.regressions and not context.bug.regressed_by:
            return (StepStatus.NOOP, context)

    if not context.jira.issue:
        raise ValueError("Jira issue unset in Action Context")

    primary_issue: str = context.jira.issue
    links_changed = 0

    def _process(bug_ids: list[int], *, action: str, current_is_cause: bool) -> None:
        nonlocal links_changed
        bugs_by_id = bugzilla_service.get_bugs_by_ids(bug_ids)
        for bug_id, bug_data in bugs_by_id.items():
            for jira_key in jira_service.lookup_jira_issues_for_bug(
                context, bug_id, bug_data
            ):
                causing = primary_issue if current_is_cause else jira_key
                caused = jira_key if current_is_cause else primary_issue
                try:
                    if action == "create":
                        jira_service.create_issue_link_causes(context, causing, caused)
                    else:
                        jira_service.delete_issue_link_causes(context, causing, caused)
                    links_changed += 1
                except requests_exceptions.HTTPError as e:
                    logger.warning(
                        "Failed to %s 'Problem/Incident' link %s -> %s: %s",
                        action,
                        causing,
                        caused,
                        e,
                        extra=context.model_dump(),
                    )

    # regressions: current bug IS the cause (Bugzilla API field name: "regressions")
    if not is_update or "regressions" in context.event.changed_fields():
        if is_update:
            removed = _parse_changed_bug_ids(
                context.event.changes, "regressions", "removed"
            )
            if removed:
                _process(removed, action="delete", current_is_cause=True)
        if context.bug.regressions:
            _process(context.bug.regressions, action="create", current_is_cause=True)

    # regressed_by: current bug IS the effect
    if not is_update or "regressed_by" in context.event.changed_fields():
        if is_update:
            removed = _parse_changed_bug_ids(
                context.event.changes, "regressed_by", "removed"
            )
            if removed:
                _process(removed, action="delete", current_is_cause=False)
        if context.bug.regressed_by:
            _process(context.bug.regressed_by, action="create", current_is_cause=False)

    return (StepStatus.SUCCESS if links_changed > 0 else StepStatus.NOOP, context)
