# This import is needed (as of Pyhon 3.11) to enable type checking with modules
# imported under `TYPE_CHECKING`
# https://docs.python.org/3/whatsnew/3.7.html#pep-563-postponed-evaluation-of-annotations
# https://docs.python.org/3/whatsnew/3.11.html#pep-563-may-not-be-the-future
from __future__ import annotations

import concurrent
import json
import logging
from functools import lru_cache
from typing import Any, Iterable, Optional, cast
from urllib.parse import parse_qs, urlparse

import requests
from dockerflow import checks
from requests import exceptions as requests_exceptions

from jbi import Operation, environment
from jbi.bugzilla import models as bugzilla_models
from jbi.jira.utils import markdown_to_jira
from jbi.models import ActionContext

from .client import JiraClient, JiraCreateError

settings = environment.get_settings()

# accountId -> email, for people Jira has told us about (see `get_user_email`).
_user_email_cache: dict[str, str] = {}

logger = logging.getLogger(__name__)

JIRA_REQUIRED_PERMISSIONS = {
    "ADD_COMMENTS",
    "CREATE_ISSUES",
    "DELETE_ISSUES",
    "EDIT_ISSUES",
}


class JiraAuthenticationError(Exception):
    """Jira rejected our credentials.

    Raised rather than swallowed so an inbound event is retried instead of
    being acknowledged as "nothing to do".
    """


def _is_bug_id(value: str) -> bool:
    """ASCII digits only: `str.isdigit()` is also true for characters such as
    "²" that `int()` then refuses."""
    return value.isascii() and value.isdigit()


class JiraService:
    """Used by action workflows to perform action-specific Jira tasks"""

    def __init__(self, client) -> None:
        self.client = client

    def fetch_visible_projects(self) -> list[str]:
        """Return list of projects that are visible with the configured Jira credentials"""

        projects = self.client.permitted_projects()
        return [project["key"] for project in projects]

    def get_issue(self, context: ActionContext, issue_key):
        """Return the Jira issue fields or `None` if not found."""
        logger.info("Getting issue %s", issue_key, extra=context.model_dump())
        try:
            response = self.client.get_issue(issue_key)
            logger.info(
                "Received issue %s",
                issue_key,
                extra={"response": response, **context.model_dump()},
            )
            return response
        except requests_exceptions.HTTPError as exc:
            if getattr(exc.response, "status_code", None) != 404:
                raise
            logger.error(
                "Could not read issue %s: %s",
                issue_key,
                exc,
                extra=context.model_dump(),
            )
            return None

    def create_jira_issue(
        self, context: ActionContext, description: str, issue_type: str
    ):
        """Create a Jira issue with basic fields in the project and return its key."""
        bug = context.bug
        fields: dict[str, Any] = {
            "summary": bug.summary,
            "issuetype": {"name": issue_type},
            "description": markdown_to_jira(
                description, max_length=context.action.parameters.jira_char_limit
            ),
            "project": {"key": context.jira.project},
        }
        logger.info(
            "Creating new Jira issue for Bug %s",
            bug.id,
            extra={"fields": fields, **context.model_dump()},
        )
        try:
            response = self.client.create_issue(fields=fields)
        except requests.HTTPError as exc:
            assert exc.response is not None
            try:
                response = exc.response.json()
            except json.JSONDecodeError:
                response = exc.response.text

            logger.exception(
                "Failed to create issue for Bug %s",
                bug.id,
                extra={"response": response, **context.model_dump()},
            )
            raise JiraCreateError(f"Failed to create issue for Bug {bug.id}") from exc

        # Jira response can be of the form: List or Dictionary
        # if a list is returned, get the first item
        issue_data = response[0] if isinstance(response, list) else response
        logger.info(
            "Jira issue %s created for Bug %s",
            issue_data["key"],
            bug.id,
            extra={"response": response, **context.model_dump()},
        )
        return issue_data

    def add_jira_comment(self, context: ActionContext):
        """Publish a comment on the specified Jira issue"""
        context = context.update(operation=Operation.COMMENT)
        commenter = context.event.user.login if context.event.user else "unknown"

        if context.event.target == "attachment":
            routing_key = (
                context.event.routing_key or ".modify"  # only to please type checking.
            )
            _, verb = routing_key.rsplit(".", 1)
            past_verb = {"modify": "modified"}.get(verb, f"{verb}d")
            formatted_comment = f"*{commenter}* {past_verb} an attachment:"

            # When event target is an attachment, the webhook bug object has attachment info.
            if context.bug.attachment:
                att = context.bug.attachment
                formatted_comment += f"\n*Description*: {att.description}"
                formatted_comment += (
                    f"\n*Filename*: {att.file_name} ({att.content_type})"
                )
                if phabricator_url := att.phabricator_url(
                    base_url=settings.phabricator_base_url
                ):
                    formatted_comment += f"\n*Phabricator URL*: {phabricator_url}"

        else:
            comment = context.bug.comment
            assert comment  # See jbi.steps.create_comment()
            assert comment.body  # Also see jbi.steps.create_comment()
            prefix = f"*{commenter}* commented: \n"
            formatted_comment = prefix + markdown_to_jira(
                comment.body,
                max_length=context.action.parameters.jira_char_limit - len(prefix),
            )

        issue_key = context.jira.issue
        jira_response = self.client.issue_add_comment(
            issue_key=issue_key,
            comment=formatted_comment,
        )
        logger.info(
            "User comment added to Jira issue %s",
            issue_key,
            extra=context.model_dump(),
        )
        return jira_response

    def add_jira_comments_for_changes(self, context: ActionContext):
        """Add comments on the specified Jira issue for each change of the event"""
        bug = context.bug
        event = context.event
        issue_key = context.jira.issue

        comments: list = []
        user = event.user.login if event.user else "unknown"
        for change in event.changes or []:
            if change.field in ["status", "resolution"]:
                comments.append(
                    {
                        "modified by": user,
                        "resolution": bug.resolution,
                        "status": bug.status,
                    }
                )
            if change.field in ["assigned_to", "assignee"]:
                comments.append({"assignee": bug.assigned_to})

        jira_response_comments = []
        for i, comment in enumerate(comments):
            logger.info(
                "Create comment #%s on Jira issue %s",
                i + 1,
                issue_key,
                extra=context.update(operation=Operation.COMMENT).model_dump(),
            )
            jira_response = self.client.issue_add_comment(
                issue_key=issue_key, comment=json.dumps(comment, indent=4)
            )
            jira_response_comments.append(jira_response)

        return jira_response_comments

    def delete_jira_issue_if_duplicate(
        self, context: ActionContext, latest_bug: bugzilla_models.Bug
    ):
        """Rollback the Jira issue creation if there is already a linked Jira issue
        on the Bugzilla ticket"""
        issue_key = context.jira.issue
        jira_key_in_bugzilla = latest_bug.extract_from_see_also(
            project_key=context.jira.project
        )
        _duplicate_creation_event = (
            jira_key_in_bugzilla is not None and issue_key != jira_key_in_bugzilla
        )
        if not _duplicate_creation_event:
            return None

        logger.warning(
            "Delete duplicated Jira issue %s from Bug %s",
            issue_key,
            context.bug.id,
            extra=context.update(operation=Operation.DELETE).model_dump(),
        )
        jira_response_delete = self.client.delete_issue(issue_id_or_key=issue_key)
        return jira_response_delete

    def add_link_to_bugzilla(self, context: ActionContext):
        """Add link to Bugzilla ticket in Jira issue"""
        bug = context.bug
        issue_key = context.jira.issue
        bugzilla_url = f"{settings.bugzilla_base_url}/show_bug.cgi?id={bug.id}"
        logger.info(
            "Link %r on Jira issue %s",
            bugzilla_url,
            issue_key,
            extra=context.update(operation=Operation.LINK).model_dump(),
        )
        icon_url = f"{settings.bugzilla_base_url}/favicon.ico"
        return self.client.create_or_update_issue_remote_links(
            issue_key=issue_key,
            global_id=str(bug.id),
            link_url=bugzilla_url,
            title=bugzilla_url,
            icon_url=icon_url,
            icon_title=icon_url,
        )

    def get_linked_bugzilla_bug_id(self, issue_key: str) -> Optional[int]:
        """Return the Bugzilla bug id linked to a Jira issue, or `None`.

        JBI writes this link itself on every issue it creates
        (`add_link_to_bugzilla`), using the bug id as the remote link's
        `globalId`, so it is the authoritative issue -> bug direction. The
        link URL is parsed as a fallback for issues linked by hand.
        """
        try:
            links = self.client.get_issue_remote_links(issue_key)
        except requests_exceptions.HTTPError as exc:
            if getattr(exc.response, "status_code", None) != 404:
                raise
            # Jira answers 404 both for "no such issue" and for "you cannot
            # see it", including when the credentials have stopped working.
            # Those need opposite handling: the first means the event is
            # genuinely uncorrelated and should be acknowledged, the second
            # is an outage whose events must be redelivered once access is
            # restored. Returning None for both silently discards every
            # inbound event for the duration of a credentials failure.
            # Same defence as `BugzillaClient.get_bug`: confirm we are
            # authenticated before concluding the issue does not exist.
            if not self.is_authenticated():
                raise JiraAuthenticationError(
                    f"cannot read issue {issue_key}: Jira credentials are not working"
                ) from exc
            logger.error("Could not read remote links of issue %s", issue_key)
            return None

        bugzilla_host = urlparse(settings.bugzilla_base_url).hostname
        for link in links or []:
            global_id = str(link.get("globalId") or "")
            if _is_bug_id(global_id):
                return int(global_id)

            # Hand-made links: only a link to *our* Bugzilla names a bug.
            url = urlparse((link.get("object") or {}).get("url") or "")
            if url.hostname != bugzilla_host or not url.path.endswith("show_bug.cgi"):
                continue
            bug_ids = parse_qs(url.query).get("id") or []
            if bug_ids and _is_bug_id(bug_ids[0]):
                return int(bug_ids[0])

        return None

    def clear_assignee(self, context: ActionContext):
        """Clear the assignee of the specified Jira issue."""
        issue_key = context.jira.issue
        logger.info("Clearing assignee", extra=context.model_dump())
        return self.client.update_issue_field(key=issue_key, fields={"assignee": None})

    def find_jira_user(self, context: ActionContext, email: str):
        """Lookup Jira users, raise an error if not exactly one found."""
        logger.info("Find Jira user with email %s", email, extra=context.model_dump())
        users = self.client.user_find_by_user_string(query=email)
        if len(users) != 1:
            raise ValueError(f"User {email} not found")
        return users[0]

    def assign_jira_user_by_account_id(self, context: ActionContext, account_id: str):
        """Set the assignee from a known Jira accountId, raise if it fails.

        Used when the identity map resolved the person already (R-11 tier 1),
        so no email lookup is needed -- which is the whole point for users
        whose Jira email is hidden or differs from their BMO one.
        """
        issue_key = context.jira.issue
        assert issue_key  # Until we have more fine-grained typing of contexts

        try:
            return self.update_issue_field(
                context, "assignee", account_id, wrap_value="accountId"
            )
        except (requests_exceptions.HTTPError, IOError) as exc:
            raise ValueError(
                f"Could not assign {account_id} to issue {issue_key}"
            ) from exc

    def assign_jira_user(self, context: ActionContext, email: str):
        """Set the assignee of the specified Jira issue, raise if fails."""
        issue_key = context.jira.issue
        assert issue_key  # Until we have more fine-grained typing of contexts

        jira_user = self.find_jira_user(context, email)
        jira_user_id = jira_user["accountId"]
        try:
            # There doesn't appear to be an easy way to verify that
            # this user can be assigned to this issue, so just try
            # and do it.
            return self.update_issue_field(
                context, "assignee", jira_user_id, wrap_value="accountId"
            )
        except (requests_exceptions.HTTPError, IOError) as exc:
            raise ValueError(
                f"Could not assign {jira_user_id} to issue {issue_key}"
            ) from exc

    def update_issue_field(
        self,
        context: ActionContext,
        field: str,
        value: Any,
        wrap_value: Optional[str] = None,
    ):
        bug = context.bug
        issue_key = context.jira.issue
        logger.info(
            f"Updating {field} of Jira issue %s to %s for Bug %s",
            issue_key,
            value,
            bug.id,
            extra=context.model_dump(),
        )
        fields: dict[str, Any] = {
            field: {wrap_value: value} if wrap_value and value is not None else value
        }
        response = self.client.update_issue_field(key=issue_key, fields=fields)
        logger.info(
            f"Updated {field} of Jira issue %s to %s for Bug %s",
            issue_key,
            value,
            bug.id,
            extra={"response": response, **context.model_dump()},
        )
        return response

    def get_issue_status_category(
        self, context: ActionContext, issue_key: str
    ) -> Optional[str]:
        """Return the issue's status category key, or `None` if unavailable.

        Jira statuses are per-project and freely renamed, but every status
        belongs to one of three built-in categories (`new`, `indeterminate`,
        `done`). Callers use this to reason about an issue's state without
        knowing a project's workflow -- eg. "is this issue already closed?".
        """
        issue = self.get_issue(context, issue_key)
        if not issue:
            return None
        category = (
            issue.get("fields", {}).get("status", {}).get("statusCategory", {}) or {}
        )
        key = category.get("key")
        return str(key) if key else None

    def issue_is_in_terminal_state(
        self, context: ActionContext, issue_key: str
    ) -> bool:
        """Return True when the issue is in a `done`-category status."""
        return self.get_issue_status_category(context, issue_key) == "done"

    def update_issue_status(self, context: ActionContext, jira_status: str):
        """Update the status of the Jira issue"""
        issue_key = context.jira.issue
        assert issue_key  # Until we have more fine-grained typing of contexts

        current_status = self.client.get_issue_status(issue_key)
        if current_status == jira_status:
            logger.info(
                "Jira issue %s is already in status %s, skipping",
                issue_key,
                jira_status,
                extra=context.model_dump(),
            )
            return None

        # `set_issue_status` would otherwise POST a null transition id and fail,
        # which queues the event and blocks every later event for this bug.
        if self.client.get_transition_id_to_status_name(issue_key, jira_status) is None:
            logger.warning(
                "No transition to status %s is available for Jira issue %s, skipping",
                jira_status,
                issue_key,
                extra=context.model_dump(),
            )
            return None

        kwargs: dict[str, Any] = {}
        if jira_status == "Cancelled":
            # Check if resolution field is available on the transition screen
            transitions = self.client.get_issue_transitions_with_fields(issue_key)
            target_transition = next(
                (t for t in transitions if t.get("to", {}).get("name") == jira_status),
                None,
            )

            if target_transition and "resolution" in target_transition.get(
                "fields", {}
            ):
                kwargs["fields"] = {
                    "resolution": {"name": "Invalid"},
                }
            else:
                logger.info(
                    "Resolution field not available on transition screen for %s, skipping",
                    issue_key,
                    extra=context.model_dump(),
                )

            kwargs["update"] = {
                "comment": [{"add": {"body": "Issue was cancelled."}}],
            }

        logger.info(
            "Updating Jira status to %s",
            jira_status,
            extra=context.model_dump(),
        )
        return self.client.set_issue_status(
            issue_key,
            jira_status,
            **kwargs,
        )

    def is_authenticated(self) -> bool:
        """Whether the configured credentials currently work."""
        try:
            return bool(self.client.myself())
        except Exception:
            return False

    def get_issue_type(self, context: ActionContext, issue_key: str) -> Optional[str]:
        """Return an issue's type name, or `None` if it cannot be read."""
        issue = self.get_issue(context, issue_key)
        if not issue:
            return None
        name = (issue.get("fields", {}).get("issuetype") or {}).get("name")
        return str(name) if name else None

    def create_epic(self, context: ActionContext, summary: str, project_key: str):
        """Create an Epic and return the created issue payload.

        Deliberately minimal: `Epic Name` (customfield_10011) exists on the
        pilot project but is not required, and writing project-specific custom
        fields from here would not port to other projects.
        """
        fields: dict[str, Any] = {
            "summary": summary,
            "issuetype": {"name": "Epic"},
            "project": {"key": project_key},
        }
        logger.info(
            "Creating mirror Epic in %s for Bug %s",
            project_key,
            context.bug.id,
            extra={"fields": fields, **context.model_dump()},
        )
        response = self.client.create_issue(fields=fields)
        return response[0] if isinstance(response, list) else response

    def get_user_email(self, account_id: str) -> Optional[str]:
        """Return the email of a Jira account, or `None` if Jira won't say.

        Jira Cloud webhooks identify people by `accountId` only; the email is
        left out of the payload. Reverse sync matches people by email, so it
        asks Jira's user API -- the same "Browse users and groups" access the
        forward direction already uses to assign issues. Emails found are
        remembered for the life of the process; a miss is not, so a person
        who later makes their email visible is picked up.
        """
        if account_id in _user_email_cache:
            return _user_email_cache[account_id]
        try:
            user = self.client.user(account_id=account_id) or {}
        except Exception:  # noqa: BLE001 -- a lookup failure is "unknown", not an error
            logger.warning(
                "Could not look up Jira account %s", account_id, exc_info=True
            )
            return None
        email = (user.get("emailAddress") or "").strip() or None
        if email:
            _user_email_cache[account_id] = email
        return email

    def get_issue_parent(self, context: ActionContext, issue_key: str) -> Optional[str]:
        """Return the key of the issue's parent, or `None` when it has none."""
        issue = self.get_issue(context, issue_key)
        if not issue:
            return None
        parent = (issue.get("fields") or {}).get("parent") or {}
        key = parent.get("key")
        return key if isinstance(key, str) else None

    def set_issue_parent(self, context: ActionContext, issue_key: str, parent_key: str):
        """Set an issue's parent.

        Uses the modern `parent` field rather than the legacy `Epic Link`
        custom field: the pilot project expresses epic membership through
        `parent` (verified against live issues), and `parent` is
        project-agnostic where the custom field id is not.
        """
        logger.info(
            "Parenting Jira issue %s under %s",
            issue_key,
            parent_key,
            extra=context.model_dump(),
        )
        return self.client.update_issue_field(
            key=issue_key, fields={"parent": {"key": parent_key}}
        )

    def update_issue_summary(self, context: ActionContext):
        """Update's an issue's summary with the description of an incoming bug"""
        truncated_summary = context.bug.summary or ""

        if len(truncated_summary) > context.action.parameters.jira_char_limit:
            # Truncate on last word.
            truncated_summary = truncated_summary[
                : context.action.parameters.jira_char_limit
            ].rsplit(maxsplit=1)[0]

        return self.update_issue_field(
            context, field="summary", value=truncated_summary
        )

    def update_issue_resolution(self, context: ActionContext, jira_resolution: str):
        """Update the resolution of the Jira issue."""
        return self.update_issue_field(
            context,
            field="resolution",
            value=jira_resolution,
            wrap_value="name",
        )

    def update_issue_components(
        self,
        context: ActionContext,
        components: Iterable[str],
        create_components: bool = False,
    ) -> tuple[Optional[dict], set]:
        """Attempt to add components to the specified issue

        Args:
            issue_key: key of the issues to add the components to
            project: the project key
            components: Component names to add to the issue

        Returns:
            The Jira response (if any), and any components that weren't added
            to the issue because they weren't available on the project
        """
        missing_components = set(components)
        jira_components = []

        all_project_components = self.client.get_project_components(
            context.jira.project
        )
        for comp in all_project_components:
            if comp["name"] in missing_components:
                jira_components.append({"id": comp["id"]})
                missing_components.remove(comp["name"])

        if not jira_components:
            if not create_components:
                return None, missing_components

            for comp_name in missing_components:
                comp_data = {"name": comp_name, "project": context.jira.project}
                new_comp = self.client.create_component(comp_data)
                jira_components.append({"id": new_comp["id"]})
            missing_components.clear()

        resp = self.update_issue_field(
            context, field="components", value=jira_components
        )
        return resp, missing_components

    def get_issue_labels(
        self, context: Optional[ActionContext], issue_key: Optional[str]
    ) -> list[str]:
        """Return an issue's current labels, or `[]` if unreadable.

        Needed in two places: to retire labels in a JBI-owned namespace (a
        release flag moving from `affected` to `fixed` has to remove the old
        label, and the old value is not derivable from the bug's current
        state), and to check the sync-stop label on the reverse path.

        `context` may be `None` for callers outside a forward action -- the
        inbound path has a `ReverseContext`, not an `ActionContext` -- in
        which case the issue is fetched without the action logging context.
        """
        if not issue_key:
            return []

        if context is None:
            try:
                issue = self.client.get_issue(issue_key, fields="labels")
            except requests_exceptions.HTTPError as exc:
                if getattr(exc.response, "status_code", None) != 404:
                    raise
                logger.error("Could not read labels of issue %s", issue_key)
                return []
        else:
            issue = self.get_issue(context, issue_key)

        if not issue:
            return []
        labels = issue.get("fields", {}).get("labels") or []
        return [str(label) for label in labels]

    def update_issue_labels(
        self, issue_key: str, add: Iterable[str], remove: Optional[Iterable[str]]
    ):
        """Update the labels for a specified issue

        Args:
            issue_key: key of the issues to modify the labels on
            add: labels to add
            remove (Optional): labels to remove

        Returns:
            The response from Jira
        """
        if not remove:
            remove = []

        updated_labels = [{"add": label} for label in add] + [
            {"remove": label} for label in remove
        ]
        return self.client.update_issue(
            issue_key=issue_key,
            update={"update": {"labels": updated_labels}},
        )

    def _create_issue_link(
        self,
        context: ActionContext,
        link_type: str,
        inward_issue: str,
        outward_issue: str,
    ):
        """Create a Jira issue link, ignoring 400 errors for duplicate links.

        Args:
            context: The action context
            link_type: The link type name (e.g., 'Blocks', 'Relates')
            inward_issue: The inward issue key (e.g., 'JBI-123')
            outward_issue: The outward issue key (e.g., 'JBI-456')
        """
        try:
            self.client.create_issue_link(
                data={
                    "type": {"name": link_type},
                    "inwardIssue": {"key": inward_issue},
                    "outwardIssue": {"key": outward_issue},
                }
            )
            logger.info(
                "Created '%s' link: %s -> %s",
                link_type,
                inward_issue,
                outward_issue,
                extra=context.update(operation=Operation.LINK).model_dump(),
            )
        except requests_exceptions.HTTPError as e:
            # Handle idempotency: 400 error for duplicate links
            if e.response is not None and e.response.status_code == 400:
                logger.info(
                    "Link already exists: '%s' %s -> %s",
                    link_type,
                    inward_issue,
                    outward_issue,
                    extra=context.model_dump(),
                )
            else:
                raise

    def _get_issue_links(self, issue_key: str, link_type: str) -> list[dict]:
        """Return all issue links of a given type for an issue, or [] if not found."""
        issue = self.client.get_issue(issue_key, fields="issuelinks")
        if not issue:
            return []
        return [
            link
            for link in issue.get("fields", {}).get("issuelinks", [])
            if link.get("type", {}).get("name") == link_type
        ]

    def create_issue_link_blocks(
        self, context: ActionContext, blocking_issue: str, blocked_issue: str
    ):
        """Create a 'Blocks' link between two Jira issues.

        Args:
            context: The action context
            blocking_issue: The issue key that blocks (e.g., 'JBI-123')
            blocked_issue: The issue key that is blocked (e.g., 'JBI-456')
        """
        self._create_issue_link(context, "Blocks", blocking_issue, blocked_issue)

    def delete_issue_link_blocks(
        self, context: ActionContext, blocking_issue: str, blocked_issue: str
    ):
        """Delete a 'Blocks' link between two Jira issues.

        Args:
            context: The action context
            blocking_issue: The issue key that blocks (e.g., 'JBI-123')
            blocked_issue: The issue key that is blocked (e.g., 'JBI-456')
        """
        for link in self._get_issue_links(blocked_issue, "Blocks"):
            if link.get("inwardIssue", {}).get("key") == blocking_issue:
                self.client.remove_issue_link(link["id"])
                logger.info(
                    "Deleted 'Blocks' link: %s -> %s",
                    blocking_issue,
                    blocked_issue,
                    extra=context.update(operation=Operation.LINK).model_dump(),
                )
                return
        logger.info(
            "No 'Blocks' link found to delete: %s -> %s",
            blocking_issue,
            blocked_issue,
            extra=context.model_dump(),
        )

    def lookup_jira_issues_for_bug(
        self, context: ActionContext, bug_id: int, bug_data: bugzilla_models.Bug
    ) -> list[str]:
        """Find all Jira issue keys for a Bugzilla bug ID.

        Uses bug_data.extract_from_see_also(project_key=None) to get all issues,
        supporting cross-project linking. Excludes issues from projects in
        context.action.parameters.linked_project_excludes.

        Args:
            context: The action context
            bug_id: The Bugzilla bug ID
            bug_data: The Bug object containing see_also links

        Returns:
            List of all Jira issue keys found (may be empty)
        """
        # When project_key is None, extract_from_see_also always returns a list
        jira_keys = cast(list[str], bug_data.extract_from_see_also(project_key=None))
        if not jira_keys:
            logger.info(
                "No Jira issues found for bug %s",
                bug_id,
                extra=context.model_dump(),
            )
            return []

        excluded = context.action.parameters.linked_project_excludes
        if excluded:
            jira_keys = [k for k in jira_keys if k.split("-")[0] not in excluded]

        logger.info(
            "Found Jira issues %s for bug %s",
            jira_keys,
            bug_id,
            extra=context.model_dump(),
        )
        return jira_keys

    def create_issue_link_relates_to(
        self, context: ActionContext, source_issue: str, related_issue: str
    ):
        """Create a 'Relates' link between two Jira issues.

        Key order is normalized (sorted) so that both (A, B) and (B, A) produce
        the same Jira link, preventing duplicates when both sides of a Bugzilla
        see_also relationship trigger webhook events.

        Args:
            context: The action context
            source_issue: The issue key to link from (e.g., 'JBI-123')
            related_issue: The issue key to link to (e.g., 'JBI-456')
        """
        inward, outward = sorted([source_issue, related_issue])
        self._create_issue_link(context, "Relates", inward, outward)

    def delete_issue_link_relates_to(
        self, context: ActionContext, source_issue: str, related_issue: str
    ):
        """Delete a 'Relates' link between two Jira issues.

        Fetches the source issue's links and checks both inwardIssue and
        outwardIssue since 'Relates' is symmetric.

        Args:
            context: The action context
            source_issue: The issue key to fetch links from (e.g., 'JBI-123')
            related_issue: The issue key to unlink (e.g., 'JBI-456')
        """
        for link in self._get_issue_links(source_issue, "Relates"):
            linked_key = (
                link.get("inwardIssue") or link.get("outwardIssue") or {}
            ).get("key")
            if linked_key == related_issue:
                self.client.remove_issue_link(link["id"])
                logger.info(
                    "Deleted 'Relates' link: %s -> %s",
                    source_issue,
                    related_issue,
                    extra=context.update(operation=Operation.LINK).model_dump(),
                )
                return
        logger.info(
            "No 'Relates' link found to delete: %s -> %s",
            source_issue,
            related_issue,
            extra=context.model_dump(),
        )

    def create_issue_link_duplicates(
        self, context: ActionContext, duplicate_issue: str, original_issue: str
    ):
        """Create a 'Duplicate' link. inwardIssue = duplicate, outwardIssue = original.

        Args:
            context: The action context
            duplicate_issue: The issue key that IS a duplicate (e.g., 'FXP-1')
            original_issue: The issue key that was duplicated (e.g., 'FXP-2')
        """
        self._create_issue_link(context, "Duplicate", duplicate_issue, original_issue)

    def delete_issue_link_duplicates(
        self, context: ActionContext, duplicate_issue: str, original_issue: str
    ):
        """Delete a 'Duplicate' link. Fetches original_issue and matches duplicate_issue.

        Jira returns only the OTHER issue in each link object, not the queried issue.
        Since duplicate_issue is inward, we query original_issue (outward) to get a
        link containing inwardIssue=duplicate_issue.

        Args:
            context: The action context
            duplicate_issue: The issue key that IS a duplicate (e.g., 'FXP-1')
            original_issue: The issue key that was duplicated (e.g., 'FXP-2')
        """
        for link in self._get_issue_links(original_issue, "Duplicate"):
            if link.get("inwardIssue", {}).get("key") == duplicate_issue:
                self.client.remove_issue_link(link["id"])
                logger.info(
                    "Deleted 'Duplicate' link: %s -> %s",
                    duplicate_issue,
                    original_issue,
                    extra=context.update(operation=Operation.LINK).model_dump(),
                )
                return
        logger.info(
            "No 'Duplicate' link found to delete: %s -> %s",
            duplicate_issue,
            original_issue,
            extra=context.model_dump(),
        )

    def create_issue_link_causes(
        self, context: ActionContext, causing_issue: str, caused_issue: str
    ):
        """Create a 'Problem/Incident' link. inwardIssue = causing, outwardIssue = caused.

        Args:
            context: The action context
            causing_issue: The issue key that IS the cause (e.g., 'FXP-1')
            caused_issue: The issue key that was caused to regress (e.g., 'FXP-2')
        """
        self._create_issue_link(
            context, "Problem/Incident", causing_issue, caused_issue
        )

    def delete_issue_link_causes(
        self, context: ActionContext, causing_issue: str, caused_issue: str
    ):
        """Delete a 'Problem/Incident' link. Fetches caused_issue and matches causing_issue.

        Jira returns only the OTHER issue in each link object, not the queried issue.
        Since causing_issue is inward, we query caused_issue (outward) to get a link
        containing inwardIssue=causing_issue.

        Args:
            context: The action context
            causing_issue: The issue key that IS the cause (e.g., 'FXP-1')
            caused_issue: The issue key that was caused to regress (e.g., 'FXP-2')
        """
        for link in self._get_issue_links(caused_issue, "Problem/Incident"):
            if link.get("inwardIssue", {}).get("key") == causing_issue:
                self.client.remove_issue_link(link["id"])
                logger.info(
                    "Deleted 'Problem/Incident' link: %s -> %s",
                    causing_issue,
                    caused_issue,
                    extra=context.update(operation=Operation.LINK).model_dump(),
                )
                return
        logger.info(
            "No 'Problem/Incident' link found to delete: %s -> %s",
            causing_issue,
            caused_issue,
            extra=context.model_dump(),
        )

    def check_jira_connection(self):
        try:
            if self.client.get_server_info(True) is None:
                return [checks.Error("Login fails", id="login.fail")]
        except requests.RequestException:
            return [checks.Error("Could not connect to server", id="jira.server.down")]
        return []

    def check_jira_all_projects_are_visible(self, actions):
        # Do not bother executing the rest of checks if connection fails.
        if messages := self.check_jira_connection():
            return messages

        try:
            visible_projects = self.fetch_visible_projects()
        except requests.HTTPError:
            return [
                checks.Error(
                    "Error fetching visible Jira projects", id="jira.visible.error"
                )
            ]

        missing_projects = actions.configured_jira_projects_keys - set(visible_projects)
        if missing_projects:
            return [
                checks.Warning(
                    f"Jira projects {missing_projects} are not visible with configured credentials",
                    id="jira.projects.missing",
                )
            ]

        return []

    def check_jira_all_projects_have_permissions(self, actions):
        """Fetches and validates that required permissions exist for the configured projects"""

        # Do not bother executing the rest of checks if connection fails.
        if messages := self.check_jira_connection():
            return messages

        try:
            projects = self.client.permitted_projects(JIRA_REQUIRED_PERMISSIONS)
        except requests.HTTPError:
            return [
                checks.Error(
                    "Error fetching permitted Jira projects", id="jira.permitted.error"
                )
            ]

        projects_with_required_perms = {project["key"] for project in projects}
        missing_perms = (
            actions.configured_jira_projects_keys - projects_with_required_perms
        )
        if missing_perms:
            missing = ", ".join(missing_perms)
            return [
                checks.Warning(
                    f"Missing permissions for projects {missing}",
                    id="jira.permitted.missing",
                )
            ]

        return []

    def check_jira_all_project_custom_components_exist(self, actions):
        # Do not bother executing the rest of checks if connection fails.

        if messages := self.check_jira_connection():
            return messages

        results = []

        with concurrent.futures.ThreadPoolExecutor() as executor:
            futures = {
                executor.submit(self._check_project_components, action): action
                for action in actions
                if action.parameters.jira_components.set_custom_components
            }
            for future in concurrent.futures.as_completed(futures):
                results.extend(future.result())
        return results

    def _check_project_components(self, action):
        project_key = action.parameters.jira_project_key
        specified_components = set(
            action.parameters.jira_components.set_custom_components
        )

        try:
            all_project_components = self.client.get_project_components(project_key)
        except requests.HTTPError:
            return [
                checks.Error(
                    f"Error checking project components for {project_key}",
                    id="jira.components.error",
                )
            ]

        try:
            all_components_names = set(comp["name"] for comp in all_project_components)
        except KeyError:
            return [
                checks.Error(
                    f"Unexpected get_project_components response for {action.whiteboard_tag}",
                    id="jira.components.parsing",
                )
            ]

        unknown = specified_components - all_components_names
        if unknown:
            return [
                checks.Warning(
                    f"Jira project {project_key} does not have components {unknown}",
                    id="jira.components.missing",
                )
            ]

        return []

    def check_jira_all_project_issue_types_exist(self, actions):
        # Do not bother executing the rest of checks if connection fails.

        if messages := self.check_jira_connection():
            return messages

        try:
            paginated_project_response = self.client.paginated_projects(
                expand="issueTypes", keys=sorted(actions.configured_jira_projects_keys)
            )
        except requests.RequestException:
            return [
                checks.Error(
                    "Couldn't fetch projects",
                    id="jira.projects.error",
                )
            ]

        projects = paginated_project_response["values"]
        issue_types_by_project = {
            project["key"]: {issue_type["name"] for issue_type in project["issueTypes"]}
            for project in projects
        }
        missing_issue_types_by_project = {}
        for action in actions:
            action_issue_types = set(action.parameters.issue_type_map.values())
            project_issue_types = issue_types_by_project.get(
                action.jira_project_key, set()
            )
            if missing_issue_types := action_issue_types - project_issue_types:
                missing_issue_types_by_project[action.jira_project_key] = (
                    missing_issue_types
                )
        if missing_issue_types_by_project:
            return [
                checks.Warning(
                    f"Jira projects {set(missing_issue_types_by_project.keys())} with missing issue types",
                    obj=missing_issue_types_by_project,
                    id="jira.types.missing",
                )
            ]
        return []

    def check_jira_pandoc_install(self):
        if markdown_to_jira("- Test") != "* Test":
            return [checks.Error("Pandoc conversion failed", id="jira.pandoc")]
        return []


@lru_cache(maxsize=1)
def get_service():
    """Get atlassian Jira Service"""
    client = JiraClient(
        url=settings.jira_base_url,
        username=settings.jira_username,
        password=settings.jira_api_key,  # package calls this param 'password' but actually expects an api key
        cloud=True,  # we run against an instance of Jira cloud
        # Keep this well under the load balancer's ~30s request budget (the
        # library default is 75s): a slow Jira call must fail fast enough
        # for the webhook handler to still return a response, so the event
        # is parked in the dead letter queue and retried later instead of
        # stalling Bugzilla's in-order delivery queue.
        timeout=10,
    )

    return JiraService(client=client)
