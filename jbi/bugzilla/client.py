import logging

import requests

from jbi import environment
from jbi.common.instrument import instrument

from .models import (
    ApiResponse,
    Bug,
    BugzillaComments,
    Comment,
    WebhooksResponse,
)

settings = environment.get_settings()

logger = logging.getLogger(__name__)


class BugzillaClientError(Exception):
    """Errors raised by `BugzillaClient`."""


class BugNotAccessibleError(BugzillaClientError):
    """Bug is private or not accessible."""


instrumented_method = instrument(
    prefix="bugzilla",
    exceptions=(
        BugzillaClientError,
        requests.RequestException,
    ),
)


def error_detail(resp: requests.Response, limit: int = 500) -> str:
    """Return Bugzilla's explanation of a failed request, for the log.

    Prefers the `message` field of its JSON error; falls back to the raw text
    for anything else (a proxy's HTML page, say). Truncated so one bad
    response cannot flood the log.
    """
    try:
        body = resp.json()
        text = body.get("message") if isinstance(body, dict) else None
    except ValueError:
        text = None
    return str(text or resp.text or "")[:limit] or "<empty response>"


# Fields whose values are free text. They can carry a copied Jira comment
# or an embargoed title, and application logs sit outside the visibility and
# retention controls that guard the bug, so only their size is logged.
FREE_TEXT_FIELDS = frozenset({"comment", "summary", "description"})


def _redact_free_text(fields):
    """Return `fields` with free-text values replaced by a length marker."""
    if not isinstance(fields, dict):
        return fields
    return {
        key: (
            f"<redacted, {len(str(value))} chars>"
            if key in FREE_TEXT_FIELDS and value is not None
            else value
        )
        for key, value in fields.items()
    }


class BugzillaClient:
    """A wrapper around `requests` to interact with a Bugzilla REST API."""

    def __init__(self, base_url, api_key):
        """Initialize the client, without network activity."""
        self.base_url = base_url
        self.api_key = api_key
        self._client = requests.Session()

    def _call(self, verb, url, *args, **kwargs):
        """Send HTTP requests with API key in querystring parameters."""
        # Send API key in headers.
        # https://bmo.readthedocs.io/en/latest/api/core/v1/general.html?highlight=x-bugzilla-api-key#authentication
        headers = kwargs.setdefault("headers", {})
        headers.setdefault("x-bugzilla-api-key", self.api_key)
        # Keep this well under the load balancer's ~30s request budget: a
        # slow upstream call must fail fast enough for the webhook handler
        # to still return a response (the failed event is parked in the
        # dead letter queue and retried later). If the handler exceeds the
        # budget instead, Bugzilla records a delivery failure and its
        # whole in-order queue stalls behind the event.
        kwargs.setdefault("timeout", 10)
        try:
            resp = self._client.request(verb, url, *args, **kwargs)
            resp.raise_for_status()
        except requests.HTTPError:
            # Bugzilla says *why* it refused in the body (`{"message": ...}`),
            # and a bare "400 Bad Request" hides exactly the part that explains
            # it, so log it with the status.
            logger.exception(
                "%s %s -> %s: %s",
                verb,
                url,
                resp.status_code,
                error_detail(resp),
            )
            raise
        parsed = resp.json()
        if parsed.get("error"):
            raise BugzillaClientError(parsed["message"])
        return parsed

    @instrumented_method
    def logged_in(self) -> bool:
        """Verify the API key validity."""
        # https://bugzilla.readthedocs.io/en/latest/api/core/v1/user.html#who-am-i
        try:
            resp = self._call("GET", f"{self.base_url}/rest/whoami")
        except (requests.HTTPError, BugzillaClientError):
            return False
        return "id" in resp

    @instrumented_method
    def whoami(self) -> dict:
        """Return the account the API key belongs to (`name` is its login)."""
        # https://bugzilla.readthedocs.io/en/latest/api/core/v1/user.html#who-am-i
        resp: dict = self._call("GET", f"{self.base_url}/rest/whoami")
        return resp

    @instrumented_method
    def get_bug(self, bugid) -> Bug:
        """Retrieve details about the specified bug id."""
        # https://bugzilla.readthedocs.io/en/latest/api/core/v1/bug.html#rest-single-bug
        url = f"{self.base_url}/rest/bug/{bugid}"

        try:
            bug_info = self._call("GET", url)
        except requests.HTTPError as err:
            if err.response is not None and err.response.status_code in (401, 403, 404):
                if self.logged_in():
                    # If bug returns 401 and credentials are valid.
                    msg = err.response.json().get("message", "bug not accessible")
                    raise BugNotAccessibleError(msg)
            raise

        parsed = ApiResponse.model_validate(bug_info)
        if not parsed.bugs:
            raise BugzillaClientError(
                f"Unexpected response content from 'GET {url}' (no 'bugs' field)"
            )
        bug = parsed.bugs[0]
        # If comment is private, then fetch it from server
        if bug.comment and bug.comment.is_private:
            comment_list = self.get_comments(bugid)
            matching_comments = [c for c in comment_list if c.id == bug.comment.id]
            # If no matching entry is found, set `bug.comment` to `None`.
            found = matching_comments[0] if matching_comments else None
            bug = bug.model_copy(update={"comment": found}, deep=True)
        return bug

    @instrumented_method
    def get_attachments(self, bugid) -> list[dict]:
        """Return the bug's attachments: id, content type, obsolete flag, flags.

        Attachment *data* is never requested -- only what deciding a review
        state needs.
        """
        # https://bugzilla.readthedocs.io/en/latest/api/core/v1/attachment.html#get-attachment
        url = (
            f"{self.base_url}/rest/bug/{bugid}/attachment"
            "?include_fields=id,content_type,is_obsolete,flags"
        )
        info = self._call("GET", url)
        return list((info.get("bugs") or {}).get(str(bugid)) or [])

    @instrumented_method
    def get_comments(self, bugid) -> list[Comment]:
        """Retrieve the list of comments of the specified bug id."""
        # https://bugzilla.readthedocs.io/en/latest/api/core/v1/comment.html#rest-comments
        url = f"{self.base_url}/rest/bug/{bugid}/comment"
        comments_info = self._call("GET", url)
        comments = comments_info.get("bugs", {}).get(str(bugid), {}).get("comments")
        if comments is None:
            raise BugzillaClientError(
                f"Unexpected response content from 'GET {url}' (no 'bugs' field)"
            )
        return BugzillaComments.validate_python(comments)

    @instrumented_method
    def update_bug(self, bugid, **fields) -> Bug:
        """Update the specified fields of the specified bug."""
        # https://bugzilla.readthedocs.io/en/latest/api/core/v1/bug.html#rest-update-bug
        url = f"{self.base_url}/rest/bug/{bugid}"
        updated_info = self._call("PUT", url, json=fields)
        # An audit trail of the write: what was sent, and what Bugzilla says it
        # changed. When the two disagree (or a field did not change), this is
        # the only place the discrepancy is visible.
        reported = [
            bug.get("changes")
            for bug in updated_info.get("bugs", [])
            if isinstance(bug, dict)
        ]
        logger.info(
            "PUT %s sent %s; Bugzilla reports changes %s",
            url,
            _redact_free_text(fields),
            [_redact_free_text(changes) for changes in reported],
            extra={"bug": {"id": bugid}},
        )
        parsed = ApiResponse.model_validate(updated_info)
        if not parsed.bugs:
            raise BugzillaClientError(
                f"Unexpected response content from 'PUT {url}' (no 'bugs' field)"
            )
        return parsed.bugs[0]

    @instrumented_method
    def list_webhooks(self):
        """List the currently configured webhooks, including their status."""
        url = f"{self.base_url}/rest/webhooks/list"
        webhooks_info = self._call("GET", url)
        parsed = WebhooksResponse.model_validate(webhooks_info)
        if parsed.webhooks is None:
            raise BugzillaClientError(
                f"Unexpected response content from 'GET {url}' (no 'webhooks' field)"
            )
        return [wh for wh in parsed.webhooks if "/bugzilla_webhook" in wh.url]
