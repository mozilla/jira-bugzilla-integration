"""
Python Module for Pydantic Models and validation
"""

import functools
import logging
import warnings
from collections import defaultdict
from copy import copy
from typing import DefaultDict, Literal, Mapping, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    field_validator,
    model_validator,
)

from jbi import Operation, steps
from jbi.bugzilla.models import Bug, BugId, WebhookEvent

logger = logging.getLogger(__name__)

JIRA_HOSTNAMES = ("jira", "atlassian")

# Defaults applied to every action onboarded to bidirectional sync
# (`jira_inbound_enabled: true`), so a team gets D4, D5, D15 and Jira -> BMO
# comment copying without writing per-team config. An action can still
# override any of them, or set one to `null` (`false` for the comment switch)
# to turn that feature off. Actions that are not onboarded are
# untouched, so existing forward-only behavior does not change.
BIDIRECTIONAL_DEFAULTS: dict[str, str | bool] = {
    "phabricator_review_status": "In Review",
    "phabricator_changes_requested_status": "In Progress",
    "sync_stop_label": "jbi-sync-stop",
    "reverse_comment_sync_enabled": True,
    # Phase 2 is core behavior for onboarded teams; a project file can set
    # either flag to `false` to switch that feature off.
    "metabug_epics_enabled": True,
    "release_data_enabled": True,
}
BIDIRECTIONAL_ATTACHMENT_STEPS = [
    "maybe_update_issue_status_on_patch",
    "sync_phabricator_review_state",
]

# Default mappings for onboarded actions that do not define their own: the
# `basic-status-map` / `basic-resolution-map` already used by most production
# actions. Without them an onboarded team could be missing a direction -- no
# `resolution_map` meant a Jira close could never close the bug (BMO requires
# a resolution), and an empty `status_map` meant no status sync to Jira. An
# action's own map, or its project file's, always wins; maps are replaced,
# never merged. A status the team's workflow lacks is skipped with a warning.
DEFAULT_STATUS_MAP: dict[str, str] = {
    "UNCONFIRMED": "Backlog",
    "NEW": "Backlog",
    "ASSIGNED": "In Progress",
    "REOPENED": "In Progress",
    "RESOLVED": "Done",
    "VERIFIED": "Done",
    "FIXED": "Done",
    "INVALID": "Done",
    "WONTFIX": "Done",
    "INACTIVE": "Done",
    "DUPLICATE": "Done",
    "WORKSFORME": "Done",
    "INCOMPLETE": "Done",
    "MOVED": "Done",
}
DEFAULT_RESOLUTION_MAP: dict[str, str] = {
    "FIXED": "Done",
    "INVALID": "Invalid",
    "WONTFIX": "Won't Do",
    "INACTIVE": "Inactive",
    "DUPLICATE": "Duplicate",
    "WORKSFORME": "Cannot Reproduce",
    "INCOMPLETE": "Incomplete",
    "MOVED": "Moved",
}
ONBOARDED_DEFAULT_MAPS = {
    "status_map": DEFAULT_STATUS_MAP,
    "resolution_map": DEFAULT_RESOLUTION_MAP,
}
# A Jira resolution the map does not cover (eg. "Completed") still closes the
# bug, as FIXED -- the plan's proposed default (section 4.1). `null` opts out,
# leaving such a close for a person, as the reconciliation report flags.
DEFAULT_REVERSE_RESOLUTION = "FIXED"

# The core field steps every onboarded team gets in `new` and `existing`, so
# status, priority and assignee always sync from BMO to Jira -- including for
# an action on the default step list, which has none of them.
ONBOARDED_FIELD_STEPS = [
    "maybe_update_issue_status",
    "maybe_update_issue_priority",
    "maybe_assign_jira_user",
]

# Steps each Phase 2 feature needs, appended to an onboarded action's `new`
# and `existing` lists when the feature is on and the step is not already
# listed. Appended at the end because each needs the linked issue, which
# `create_issue` / `add_link_to_jira` establish earlier in `new`.
# `sync_dependencies` carries the metabug links: an issue has one parent, so
# every other metabug a bug blocks is represented as a link (plan 10.1).
PHASE2_STEPS: dict[str, dict[str, list[str]]] = {
    "metabug_epics_enabled": {
        "new": ["maybe_seed_epic_parent", "sync_dependencies"],
        "existing": ["maybe_seed_epic_parent", "sync_dependencies"],
    },
    "release_data_enabled": {
        "new": ["mirror_release_flags", "mirror_target_milestone"],
        "existing": ["mirror_release_flags", "mirror_target_milestone"],
    },
}


class ActionSteps(BaseModel, frozen=True):
    """Step functions to run for each type of Bugzilla webhook payload"""

    new: list[str] = [
        "create_issue",
        "maybe_delete_duplicate",
        "add_link_to_bugzilla",
        "add_link_to_jira",
        "sync_whiteboard_labels",
    ]
    existing: list[str] = [
        "update_issue_summary",
        "sync_whiteboard_labels",
        "add_jira_comments_for_changes",
    ]
    comment: list[str] = [
        "create_comment",
    ]
    attachment: list[str] = [
        "create_comment",
        "maybe_add_phabricator_link",
    ]

    @field_validator("*")
    @classmethod
    def validate_steps(cls, function_names: list[str]):
        """Validate that all configure step functions exist in the steps module"""
        invalid_functions = [
            func_name for func_name in function_names if not hasattr(steps, func_name)
        ]
        if invalid_functions:
            raise ValueError(
                f"The following functions are not available in the `steps` module: {', '.join(invalid_functions)}"
            )

        # Make sure `maybe_update_resolution` comes after `maybe_update_status`.
        try:
            idx_resolution = function_names.index("maybe_update_issue_resolution")
            idx_status = function_names.index("maybe_update_issue_status")
            assert idx_resolution > idx_status, (
                "Step `maybe_update_resolution` should be put after `maybe_update_issue_status`"
            )
        except ValueError:
            # One of these 2 steps not listed.
            pass

        return function_names


class JiraComponents(BaseModel, frozen=True):
    """Controls how Jira components are set on issues in the `maybe_update_components` step."""

    use_bug_component: bool = True
    use_bug_product: bool = False
    use_bug_component_with_product_prefix: bool = False
    create_components: bool = False
    set_custom_components: list[str] = []


def _with_field_steps(steps: list[str]) -> list[str]:
    """Add the onboarded field steps a list lacks, keeping the ordering rule
    that `maybe_update_issue_resolution` comes after `maybe_update_issue_status`."""
    steps = list(steps)
    for step in ONBOARDED_FIELD_STEPS:
        if step in steps:
            continue
        if (
            step == "maybe_update_issue_status"
            and "maybe_update_issue_resolution" in steps
        ):
            steps.insert(steps.index("maybe_update_issue_resolution"), step)
        else:
            steps.append(step)
    return steps


def _seed_before_links(steps: list[str]) -> list[str]:
    """Run `maybe_seed_epic_parent` before `sync_dependencies`.

    The seed step creates the metabugs' Epics; `sync_dependencies` can only
    link to an issue that exists. A team list that already has
    `sync_dependencies` (as `&genai-steps` does) would otherwise run it first
    and miss the links on the child's first sync.
    """
    seed, links = "maybe_seed_epic_parent", "sync_dependencies"
    if seed in steps and links in steps and steps.index(seed) > steps.index(links):
        steps = [s for s in steps if s != seed]
        steps.insert(steps.index(links), seed)
    return steps


class ActionParams(BaseModel, frozen=True):
    """Params passed to Action step functions"""

    jira_project_key: str
    steps: ActionSteps = ActionSteps()
    jira_char_limit: int = 32667
    jira_components: JiraComponents = JiraComponents()
    jira_cf_fx_points_field: str = "customfield_10037"
    jira_severity_field: str = "customfield_10319"
    jira_priority_field: str = "priority"
    jira_resolution_field: str = "resolution"
    labels_brackets: Literal["yes", "no", "both"] = "no"
    status_map: dict[str, str] = {}
    priority_map: dict[str, str] = {
        "": "None",
        "--": "None",
        "P1": "P1",
        "P2": "P2",
        "P3": "P3",
        "P4": "P4",
        "P5": "P5",
    }
    resolution_map: dict[str, str] = {}
    severity_map: dict[str, str | None] = {
        "": None,
        "--": None,
        "S1": "S1",
        "S2": "S2",
        "S3": "S3",
        "S4": "S4",
        "N/A": "N/A",
    }
    cf_fx_points_map: dict[str, int] = {
        "---": 0,
        "": 0,
        "?": 0,
        "1": 1,
        "2": 2,
        "3": 3,
        "5": 5,
        "7": 7,
        "8": 8,
        "12": 12,
        "13": 13,
        "15": 15,
    }
    issue_type_map: dict[str, str] = {"task": "Task", "defect": "Bug"}
    linked_project_excludes: list[str] = ["BZFFX"]

    # --- Bidirectional sync scaffolding (docs/bmo-jira-bidirectional-integration-plan.md) ---
    # These are intentionally no-ops until the deliverables that consume them
    # land (see the plan's Phase 1 D1-D12). Every field defaults so that
    # existing `config.*.yaml` files keep parsing unchanged and existing
    # actions keep their current behavior.

    # R-01: restrict sync to a Product/Component allowlist. `None` means
    # "no restriction", i.e. today's behavior (every bug matching the
    # whiteboard tag is synced, regardless of Product/Component).
    sync_products_components: Optional[list[str]] = None

    # R-04: ignore bugs below a priority/severity threshold. `None` means
    # "no threshold", i.e. today's behavior (every bug is synced regardless
    # of priority/severity).
    min_priority: Optional[str] = None
    min_severity: Optional[str] = None

    # R-11: enable identity-map-based resolution (YAML override + email
    # fallback) for assignee sync and comment attribution. Defaults to off,
    # which preserves today's email-only lookup in `find_jira_user`.
    identity_map_enabled: bool = False

    # Reverse (Jira -> BMO) status/resolution mapping, see plan section 4.1.
    # `status_map` is many-to-one and therefore NOT invertible, so reverse
    # status derives from Jira's built-in status category instead. These two
    # settings only override that default behavior.
    reverse_status_overrides: dict[str, str] = {}
    default_reverse_resolution: Optional[str] = None

    # What to do when an inbound Jira payload carries no changelog, so JBI
    # can see the issue's current state but not which field moved. Default
    # off: "sync only what changed" is what stops a Jira event overwriting a
    # BMO field a human just edited, and without a changelog there is also no
    # previous value for the conflict rule to compare against. Turning this on
    # accepts a full-state push from Jira on every event.
    reverse_sync_without_changelog: bool = False

    # An escape hatch for humans: adding this label to a Jira issue halts
    # syncing for that bug/issue pair in BOTH directions, and removing it
    # resumes. Unset means the feature is off for this action, except that
    # onboarded actions default to `jbi-sync-stop` (BIDIRECTIONAL_DEFAULTS).
    sync_stop_label: Optional[str] = None

    # R-05/R-06: mirror BMO metabugs as Jira Epics and seed the parent of
    # newly created issues. R-09/R-10: mirror release flags and Target
    # Milestone as labels. Off for actions that are not onboarded; on by
    # default for onboarded ones (BIDIRECTIONAL_DEFAULTS), which also adds
    # the steps each needs (PHASE2_STEPS).
    metabug_epics_enabled: bool = False
    release_data_enabled: bool = False

    # P3-2: the Epic a new issue goes under when no metabug claims it (eg. a
    # team's triage epic). Provisional: a metabug relationship added later
    # replaces it, while a parent a person chose is never replaced. Needs
    # `metabug_epics_enabled`. Unset means new issues stay unparented.
    default_parent_epic: Optional[str] = None

    # R-02 / R-03: Jira statuses used by the Phabricator review steps. `None`
    # (the default) means the corresponding step does nothing, so adding the
    # steps to an action's config without setting these is inert. Onboarded
    # actions get "In Review" / "In Progress" (BIDIRECTIONAL_DEFAULTS).
    phabricator_review_status: Optional[str] = None
    phabricator_changes_requested_status: Optional[str] = None

    # Copying Jira free text -- comments and the summary -- onto a bug is
    # gated separately from field sync. A field value is a small, enumerable thing; a comment is free text
    # that may quote an embargoed issue, and publishing it onto a
    # world-readable bug cannot be undone. Off for actions that are not
    # onboarded; on by default for onboarded ones (BIDIRECTIONAL_DEFAULTS).
    # That is safe because every onboarded project's events come from the
    # Jira webhook, whose standard payload carries `comment.visibility` and
    # `fields.security` whenever they are set, and the guard fails closed --
    # blocks the copy -- on a restricted comment or issue (R-12).
    reverse_comment_sync_enabled: bool = False

    # Enables the Jira -> BMO inbound path (the `/jira_webhook` spine and its
    # reverse field writers) for this action. Defaults to off: no inbound
    # Jira event has any effect until an action opts in.
    jira_inbound_enabled: bool = False

    @model_validator(mode="before")
    @classmethod
    def apply_bidirectional_defaults(cls, data):
        """Fill in the defaults for actions onboarded to bidirectional sync.

        Only keys the action leaves out are filled, so an explicit value --
        including `null`/`false`, to opt out -- always wins.

        Steps:
        - the two review steps (D4/D5) are added to `attachment` only when
          the action does not list its own `attachment` steps;
        - the Phase 2 steps are appended to `new` and `existing` -- the
          action's own lists or the defaults -- for each feature that is on,
          skipping any step already listed. Every onboarded team has custom
          lists, so leaving those alone would leave Phase 2 off for all of
          them.
        """
        if not isinstance(data, dict) or not data.get("jira_inbound_enabled"):
            return data

        data = dict(data)
        for key, value in BIDIRECTIONAL_DEFAULTS.items():
            data.setdefault(key, value)
        for key, value in ONBOARDED_DEFAULT_MAPS.items():
            if not data.get(key):  # unset or empty: an empty map maps nothing
                data[key] = dict(value)
        data.setdefault("default_reverse_resolution", DEFAULT_REVERSE_RESOLUTION)

        raw_steps = data.get("steps")
        if raw_steps is None:
            steps: dict = {}
        elif isinstance(raw_steps, ActionSteps):
            steps = raw_steps.model_dump(include=raw_steps.model_fields_set)
        elif isinstance(raw_steps, dict):
            steps = dict(raw_steps)
        else:
            return data

        defaults = ActionSteps()
        if "attachment" not in steps:
            steps["attachment"] = [
                *defaults.attachment,
                *BIDIRECTIONAL_ATTACHMENT_STEPS,
            ]

        for group in ("new", "existing"):
            current = list(steps.get(group, getattr(defaults, group)))
            steps[group] = _with_field_steps(current)

        for flag, groups in PHASE2_STEPS.items():
            if not data.get(flag):
                continue
            for group, extra in groups.items():
                current = list(steps.get(group, getattr(defaults, group)))
                current += [step for step in extra if step not in current]
                steps[group] = _seed_before_links(current)

        data["steps"] = steps
        return data

    @model_validator(mode="after")
    def validate_default_parent_epic(self):
        """Jira parents within a project, so the default Epic must be one of
        the action's own issues -- a typo'd key would otherwise fail on every
        new issue instead of once, in CI."""
        key = self.default_parent_epic
        if key is not None:
            prefix = f"{self.jira_project_key.upper()}-"
            if not (key.upper().startswith(prefix) and key[len(prefix) :].isdigit()):
                raise ValueError(
                    f"default_parent_epic {key!r} must be an issue key in "
                    f"{self.jira_project_key}, like {prefix}123"
                )
        return self

    @field_validator("resolution_map")
    @classmethod
    def validate_resolution_map_is_invertible(cls, value: dict[str, str]):
        """Reject a `resolution_map` that cannot be inverted (plan section 4.1).

        The reverse direction recovers a BMO resolution by inverting this map,
        which is only sound while it is injective. Every `resolution_map` in
        config today is, so this codifies an existing property rather than
        imposing a new one -- and a future many-to-one map fails loudly at
        load instead of silently writing the wrong resolution to a bug.
        """
        seen: dict[str, str] = {}
        collisions = []
        for bmo_resolution, jira_resolution in value.items():
            if jira_resolution in seen:
                collisions.append(
                    f"{jira_resolution!r} <- "
                    f"{seen[jira_resolution]!r} and {bmo_resolution!r}"
                )
            else:
                seen[jira_resolution] = bmo_resolution
        if collisions:
            raise ValueError(
                "`resolution_map` must be invertible for reverse sync, but "
                "these Jira resolutions map from several BMO resolutions: "
                + "; ".join(collisions)
            )
        return value

    @field_validator("reverse_status_overrides")
    @classmethod
    def validate_reverse_status_overrides(cls, value: dict[str, str]):
        """Overrides are keyed by Jira status category, not status name."""
        allowed = {"new", "indeterminate", "done"}
        unknown = set(value) - allowed
        if unknown:
            raise ValueError(
                "`reverse_status_overrides` keys must be Jira status "
                f"categories {sorted(allowed)}, got {sorted(unknown)}"
            )
        return value

    @field_validator("min_priority")
    @classmethod
    def validate_min_priority(cls, value: Optional[str]):
        """`min_priority` must be a BMO priority (R-04)."""
        if value is not None and value not in ("P1", "P2", "P3", "P4", "P5"):
            raise ValueError(f"`min_priority` must be one of P1..P5, got {value!r}")
        return value

    @field_validator("min_severity")
    @classmethod
    def validate_min_severity(cls, value: Optional[str]):
        """`min_severity` must be a BMO severity (R-04)."""
        if value is not None and value not in ("S1", "S2", "S3", "S4"):
            raise ValueError(f"`min_severity` must be one of S1..S4, got {value!r}")
        return value


class Action(BaseModel, frozen=True):
    """
    Action is the inner model for each action in the configuration file"""

    whiteboard_tag: str
    bugzilla_user_id: int | list[int] | Literal["tbd"]
    description: str
    enabled: bool = True
    parameters: ActionParams

    @property
    def jira_project_key(self):
        """Return the configured project key."""
        return self.parameters.jira_project_key


class Actions(RootModel):
    """
    Actions is the container model for the list of actions in the configuration file
    """

    root: list[Action] = Field(..., min_length=1)

    @functools.cached_property
    def by_tag(self) -> Mapping[str, Action]:
        """Build mapping of actions by lookup tag."""

        return {action.whiteboard_tag: action for action in self.root}

    def __iter__(self):
        return iter(self.root)

    def __len__(self):
        return len(self.root)

    def __getitem__(self, item):
        return self.by_tag[item]

    def get(self, tag: Optional[str]) -> Optional[Action]:
        """Lookup actions by whiteboard tag"""
        return self.by_tag.get(tag.lower()) if tag else None

    @functools.cached_property
    def configured_jira_projects_keys(self) -> set[str]:
        """Return the list of Jira project keys from all configured actions"""

        return {action.jira_project_key for action in self.root}

    @field_validator("root")
    @classmethod
    def validate_actions(cls, actions: list[Action]):
        """
        Inspect the list of actions:
         - Validate that lookup tags are uniques
         - Ensure we haven't exceeded our maximum configured project limit (see error below)
         - If the action's bugzilla_user_id is "tbd", emit a warning.
        """
        tags = [action.whiteboard_tag.lower() for action in actions]
        duplicated_tags = [t for i, t in enumerate(tags) if t in tags[:i]]
        if duplicated_tags:
            raise ValueError(f"actions have duplicated lookup tags: {duplicated_tags}")

        if len(tags) > 50:
            raise ValueError(
                "The Jira client's `paginated_projects` method assumes we have "
                "up to 50 projects configured. Adjust that implementation before "
                "removing this validation check."
            )

        for action in actions:
            if action.bugzilla_user_id == "tbd":
                warnings.warn(
                    f"Provide bugzilla_user_id data for `{action.whiteboard_tag}` action."
                )

            assert action.parameters.status_map or (
                "maybe_update_issue_status" not in action.parameters.steps.new
                and "maybe_update_issue_status" not in action.parameters.steps.existing
            ), "`maybe_update_issue_status` was used without `status_map`"
            assert action.parameters.resolution_map or (
                "maybe_update_issue_resolution" not in action.parameters.steps.new
                and "maybe_update_issue_resolution"
                not in action.parameters.steps.existing
            ), "`maybe_update_issue_resolution` was used without `resolution_map`"

        return actions

    model_config = ConfigDict(ignored_types=(functools.cached_property,))


class Context(BaseModel, frozen=True):
    """Generic log context throughout JBI"""

    def update(self, **kwargs):
        """Return a copy with updated fields."""
        return self.model_copy(update=kwargs, deep=True)


class JiraContext(Context):
    """Logging context about Jira"""

    project: str
    issue: Optional[str] = None
    labels: Optional[list[str]] = None


class RunnerContext(Context, extra="forbid"):
    """Logging context from runner"""

    operation: Operation
    event: WebhookEvent
    actions: Optional[list[Action]] = None
    bug: BugId | Bug


class ActionContext(Context, extra="forbid"):
    """Logging context from actions"""

    action: Action
    operation: Operation
    current_step: Optional[str] = None
    event: WebhookEvent
    jira: JiraContext
    bug: Bug
    extra: dict[str, str] = {}
    responses_by_step: DefaultDict[str, list] = defaultdict(list)

    def append_responses(self, *responses):
        """Shortcut function to add responses to the existing list."""
        if not self.current_step:
            raise ValueError("`current_step` unset in context.")
        copied = copy(self.responses_by_step)
        copied[self.current_step].extend(responses)
        return self.update(responses_by_step=copied)


# Settings a team may supply in its own `config/projects/<JIRA_KEY>.yaml`.
# Mappings and Jira field ids only: anything that decides *whether* JBI syncs
# a team (onboarding, steps, comment copying) stays in the reviewed main
# config, because getting it wrong can leak data or flood a project.
PROJECT_CONFIG_FIELDS = (
    "status_map",
    "resolution_map",
    "priority_map",
    "severity_map",
    "issue_type_map",
    "cf_fx_points_map",
    "reverse_status_overrides",
    "default_reverse_resolution",
    "phabricator_review_status",
    "phabricator_changes_requested_status",
    "sync_stop_label",
    "reverse_comment_sync_enabled",
    "metabug_epics_enabled",
    "release_data_enabled",
    "default_parent_epic",
    "jira_priority_field",
    "jira_resolution_field",
    "jira_severity_field",
    "jira_cf_fx_points_field",
)


class ProjectConfig(BaseModel):
    """A team's own Bugzilla <-> Jira mappings for one Jira project.

    Applied to every action whose `jira_project_key` matches, and wins over
    the action's own values. Maps replace the action's map wholesale rather
    than merging key by key: a `status_map` is read as a whole, and
    `resolution_map` must stay invertible as a whole.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    jira_project_key: str
    status_map: Optional[dict[str, str]] = None
    resolution_map: Optional[dict[str, str]] = None
    priority_map: Optional[dict[str, str]] = None
    severity_map: Optional[dict[str, str | None]] = None
    issue_type_map: Optional[dict[str, str]] = None
    cf_fx_points_map: Optional[dict[str, int]] = None
    reverse_status_overrides: Optional[dict[str, str]] = None
    default_reverse_resolution: Optional[str] = None
    phabricator_review_status: Optional[str] = None
    phabricator_changes_requested_status: Optional[str] = None
    sync_stop_label: Optional[str] = None
    # Off only. Copying Jira text onto bugs is on by default for onboarded
    # teams; a team may switch it off here, but switching it *on* for a team
    # that had it off is a confidentiality decision for the reviewed main
    # config.
    reverse_comment_sync_enabled: Optional[Literal[False]] = None
    metabug_epics_enabled: Optional[bool] = None
    release_data_enabled: Optional[bool] = None
    default_parent_epic: Optional[str] = None
    jira_priority_field: Optional[str] = None
    jira_resolution_field: Optional[str] = None
    jira_severity_field: Optional[str] = None
    jira_cf_fx_points_field: Optional[str] = None

    def overrides(self) -> dict:
        """Return the settings this file actually sets.

        Explicitly set keys only, so a file can still write `null` -- for
        instance `sync_stop_label: null` to turn the stop label off for the
        whole project.
        """
        return {
            key: getattr(self, key)
            for key in PROJECT_CONFIG_FIELDS
            if key in self.model_fields_set
        }
