import copy
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from .fetcher import JiraDataFetcher
from .jira_client import DownloadError, SimpleJiraClient
from .markup import escape_markdown, links_block, to_markdown, values_table
from .tracker_fields import SYSTEM_FIELD_KEYS, SYSTEM_FIELD_NAMES
from .utils import (
    NAME_MAX_LENGTH,
    KeyAllocator,
    NameAllocator,
    clean_empty,
    dump_to_yaml,
    jira_date,
    jira_datetime,
    earliest_tracker_datetime,
    latest_tracker_datetime,
    moment,
    normalize_name,
    prepare_attachment_filename,
    title_to_key,
)

logger = logging.getLogger(__name__)

# standard category of Tracker fields, referred to by its Russian name
FIELD_CATEGORY = "Системные"

DEFAULT_TYPE = "task"
DEFAULT_PRIORITY = "normal"

# Jira status category -> type of a Tracker status
STATUS_TYPES = {"new": "new", "indeterminate": "inProgress", "done": "done"}

# names of Jira values (lower case) in English and in Russian -> Tracker keys
TYPE_KEYS = {
    "bug": "bug", "ошибка": "bug",
    "task": "task", "задача": "task",
    "story": "story", "история": "story",
    "epic": "epic", "эпик": "epic",
    "new feature": "newFeature", "новая функция": "newFeature", "новая возможность": "newFeature",
    "improvement": "improvement", "улучшение": "improvement",
    "sub-task": "subTask", "подзадача": "subTask",
}
# component of the issues with a security level: Jira gives no members of a level, the issue is available to its author,
# assignee and the users of its field «Доступ»
RESTRICTED_COMPONENT_NAME = "Ограниченная видимость"
RESTRICTED_COMPONENT_DESCRIPTION = "Задачи с уровнем безопасности Jira: доступны автору, исполнителю и пользователям поля «Доступ»"
# the role `access`: the issue field «Доступ» gives access to such an issue
RESTRICTED_COMPONENT_ROLES = ["author", "assignee", "access"]
# names of the standard issue types of Tracker: the importer matches a type by name
TRACKER_TYPE_NAMES = [
    "Bug", "Ошибка", "Task", "Задача", "New Feature", "Новая возможность", "Improvement", "Улучшение",
    "Epic", "Story", "Sub-task",
]
PRIORITY_KEYS = {
    "highest": "blocker", "blocker": "blocker", "наивысший": "blocker", "блокирующий": "blocker",
    "high": "critical", "critical": "critical", "высокий": "critical", "критичный": "critical", "критический": "critical",
    "medium": "normal", "major": "normal", "normal": "normal", "средний": "normal", "обычный": "normal",
    "low": "minor", "minor": "minor", "низкий": "minor",
    "lowest": "trivial", "trivial": "trivial", "самый низкий": "trivial", "незначительный": "trivial",
}
RESOLUTION_KEYS = {
    "done": "fixed", "готово": "fixed",
    "fixed": "fixed", "исправлено": "fixed", "решено": "fixed",
    "won't fix": "wontFix", "не будет исправлено": "wontFix",
    "won't do": "dontDo", "не будет сделано": "dontDo",
    "duplicate": "duplicate", "дубликат": "duplicate",
    "cannot reproduce": "cantReproduce", "не воспроизводится": "cantReproduce",
}

# Jira link type (lower case) -> relationship of the importer by the side of the issue: outward — the issue is the
# subject of the outward phrase («blocks», «duplicates», «clones»)
LINK_RELATIONSHIPS = {
    ("blocks", "outward"): "is dependent by",
    ("blocks", "inward"): "depends on",
    ("duplicate", "outward"): "duplicates",
    ("duplicate", "inward"): "is duplicated by",
    ("cloners", "outward"): "clone",
    ("cloners", "inward"): "original",
    ("problem/incident", "outward"): "is dependent by",
    ("problem/incident", "inward"): "depends on",
}
RELATES = "relates"
SUBTASK = "is subtask for"
HAS_EPIC = "has epic"

# permissions of a Jira permission scheme -> permissions of a Tracker queue
QUEUE_PERMISSIONS = {"read": "BROWSE_PROJECTS", "create": "CREATE_ISSUES", "write": "EDIT_ISSUES", "grant": "ADMINISTER_PROJECTS"}
ALL_EMPLOYEES_GROUP = "Все сотрудники"
# holders of a permission in Jira that mean all users with access to Jira
EVERYONE_HOLDERS = ("applicationRole", "anyone")
HOLDER_ROLES = {"reporter": "author", "assignee": "assignee"}

# custom field types (the part after «:») by their role in the export
SPRINT_TYPE = "gh-sprint"
EPIC_LINK_TYPE = "gh-epic-link"
# service fields of Jira Software without data of the issue
SKIPPED_TYPES = {"gh-lexo-rank", "gh-epic-color", "gh-epic-status", "devsummary", "sd-sla-field"}

# Service Desk: the request type, the participants; the sender of a request — fields of the exporter
SERVICE_DESK_TYPE = "service_desk"
REQUEST_TYPE = "vp-origin"
PARTICIPANTS_TYPE = "sd-request-participants"
SENDER_FIELD = {"id": "sd-sender", "name": "Отправитель", "custom": True, "schema": {"type": "string", "custom": "jira-exporter:sd-sender"}}
SENDER_EMAIL_FIELD = {"id": "sd-sender-email", "name": "Email отправителя", "custom": True,
                      "schema": {"type": "string", "custom": "jira-exporter:sd-sender-email"}}
# permission holder of Service Desk: customers on the portal
PORTAL_HOLDER = "sd.customer.portal.only"
INTERNAL_COMMENT_NOTE = "Внутренний комментарий"
STORY_POINTS_NAME = "story points"

# first line of a comment or a work log of a user without an e-mail
UNKNOWN_AUTHOR_NOTE = "Автор: {name}"
# item of an issue failure: a mention whose user is not loaded
MENTION_FAILURE = "mention "
ENVIRONMENT_TITLE = "**Environment**"

# values of `configs/fields.cfg`
SKIP_FIELD = "SKIP!"
DUMP_FIELD = "DUMP!"
# a field of several values gets the first one or the values joined by «, »
FIRST_VALUE = "FIRST!"
JOIN_VALUES = "JOIN!"
VALUE_MODES = (FIRST_VALUE, JOIN_VALUES)
# a custom field becomes a local field of the queue, not a global field
LOCAL_FIELD = "LOCAL!"
# a global field whose key or name is of a system field of Tracker gets the prefix
SYSTEM_CLASH_PREFIX = "jira_"
SYSTEM_CLASH_SUFFIX = " (Jira)"


def field_order(jira_field: Dict[str, Any]) -> Tuple[int, str]:
    """Custom fields in the order of their creation: ``customfield_10010`` before ``customfield_10100``."""
    number = (jira_field.get("id") or "").rpartition("_")[2]
    return (int(number) if number.isdigit() else 0, jira_field.get("id") or "")


def custom_type(jira_field: Dict[str, Any]) -> str:
    """Short type of a custom field: ``select`` for ``com.atlassian.jira.plugin.system.customfieldtypes:select``."""
    return ((jira_field.get("schema") or {}).get("custom") or "").rsplit(":", 1)[-1]


class UserResolver:
    """E-mails of Jira users: `configs/users.cfg` (``<login>:<e-mail>``), the e-mail in the data, the user from the API.
    A user without an e-mail is replaced by the account of the export and recorded in `unknown_users`."""

    def __init__(self, fetcher: JiraDataFetcher, users_mapping: Dict[str, str]):
        self._fetcher = fetcher
        self._users_mapping = users_mapping
        self.unknown_users: Set[str] = set()
        # login -> (name, e-mail) of the users taken for customers of Service Desk
        self.customers: Dict[str, Tuple[str, str]] = {}
        # unknown users of the issue a thread dumps
        self._issue = threading.local()

    def begin_issue(self, service_desk: bool = False) -> None:
        """Starts the users of an issue or a queue a thread exports; in a project of Service Desk customers are not
        users of Tracker."""
        self._issue.service_desk = service_desk
        self._issue.customers = {}
        self._issue.unknown = set()
        self._issue.failed = set()
        self._issue.kept_mentions = set()

    def failed_in_issue(self) -> Set[str]:
        """Users of the issue or the queue a thread exports whose request failed."""
        return getattr(self._issue, "failed", None) or set()

    def kept_mentions_in_issue(self) -> Set[str]:
        """Logins of `configs/users.cfg` whose request failed: their mentions in the issue stay as is."""
        return getattr(self._issue, "kept_mentions", None) or set()

    def end_issue(self) -> Set[str]:
        unknown = getattr(self._issue, "unknown", set())
        self._issue.unknown = None
        self._issue.failed = None
        self._issue.kept_mentions = None
        self._issue.service_desk = False
        return unknown

    @property
    def owner(self) -> Optional[str]:
        """E-mail of the account of the export."""
        return self.email(self._fetcher.current_user)

    def email(self, user: Optional[Dict[str, Any]]) -> Optional[str]:
        """E-mail of a user; None for an empty user and for a user without an e-mail."""
        if not user or not user.get("name"):
            return None
        login = user["name"]
        if login in self._users_mapping:
            return self._users_mapping[login]
        if self.is_customer(user):
            return None
        email = user.get("emailAddress")
        if not email:
            looked_up, failed = self._fetcher.user_lookup(login)
            if failed:
                # a failed request is not a user without an e-mail: the issue or the queue is not written
                if getattr(self._issue, "failed", None) is not None:
                    self._issue.failed.add(login)
                return None
            email = (looked_up or {}).get("emailAddress")
        if email:
            return email
        self.unknown_users.add(login)
        if getattr(self._issue, "unknown", None) is not None:
            self._issue.unknown.add(login)
        return None

    def contact_email(self, user: Optional[Dict[str, Any]]) -> Optional[str]:
        """E-mail of a user also when the user is a customer: `configs/users.cfg`, the data, the user from the API. A
        failed request fails the issue."""
        if not user or not user.get("name"):
            return None
        login = user["name"]
        if login in self._users_mapping:
            return self._users_mapping[login]
        if user.get("emailAddress"):
            return user["emailAddress"]
        looked_up, failed = self._fetcher.user_lookup(login)
        if failed and getattr(self._issue, "failed", None) is not None:
            self._issue.failed.add(login)
        return (looked_up or {}).get("emailAddress")

    def is_customer(self, user: Optional[Dict[str, Any]]) -> bool:
        """A customer of Service Desk in a project of Service Desk: not a user of Tracker, unless `configs/users.cfg`
        maps the user."""
        if not getattr(self._issue, "service_desk", False) or not user or not user.get("name"):
            return False
        login = user["name"]
        if login in self._users_mapping:
            return False
        customer, failed = self._fetcher.is_customer(login)
        if failed and getattr(self._issue, "failed", None) is not None:
            self._issue.failed.add(login)
        if customer and not (self.customers.get(login) or ("", ""))[1]:
            # a member of a role comes without an e-mail: the answer of the check has it
            self.customers[login] = (user.get("displayName") or login, user.get("emailAddress") or self._fetcher.customer_email(login))
        if customer and getattr(self._issue, "customers", None) is not None:
            self._issue.customers[login] = self.customers[login]
        return customer

    def customers_in_issue(self) -> Dict[str, Tuple[str, str]]:
        """Customers of the issue a thread exports: the state of the issue keeps them for the list of customers."""
        return dict(getattr(self._issue, "customers", None) or {})

    def display_name(self, login: str) -> Optional[str]:
        """Display name of a user by login; None for an unknown login. A failed request fails the issue; for a login of
        `configs/users.cfg` the mention stays as is."""
        user, failed = self._fetcher.user_lookup(login)
        if failed and getattr(self._issue, "failed", None) is not None:
            # Jira compares logins of mentions ignoring case
            if login.lower() in {name.lower() for name in self._users_mapping}:
                self._issue.kept_mentions.add(login)
            else:
                self._issue.failed.add(login)
        return (user or {}).get("displayName") or None

    def email_by_login(self, login: Optional[str]) -> Optional[str]:
        if not login:
            return None
        return self.email({"name": login})

    def emails(self, users: Optional[List[Dict[str, Any]]]) -> List[str]:
        return [email for email in dict.fromkeys(self.email(user) for user in users or []) if email]

    def author(self, user: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
        """E-mail of an author and the note of an unknown author; an unknown or empty author is the account of the
        export."""
        email = self.email(user)
        if email:
            return email, None
        if not user or not user.get("name"):
            return self.owner, None
        return self.owner, UNKNOWN_AUTHOR_NOTE.format(name=user.get("displayName") or user["name"])


class Catalog:
    """Statuses, issue types and resolutions of all queues: one Tracker object per Jira object. `saved` are the keys
    and names of the objects of previous runs (``status-<id>``, ``type-<id>``, ``resolution-<id>`` -> ``{key, name}``):
    an object keeps them, new objects get other keys and names, so kept issues refer to the same objects."""

    def __init__(
        self, saved: Optional[Dict[str, Dict[str, str]]] = None,
        persist: Optional[Callable[[str, Dict[str, str]], None]] = None,
    ):
        """`persist` writes a new key at once: issues written before the end of the run refer to it."""
        # issues are dumped in threads
        self._lock = threading.RLock()
        self.saved = dict(saved or {})
        self._persist = persist
        self.statuses: Dict[str, Dict[str, Any]] = {}
        self.issue_types: Dict[str, Dict[str, str]] = {}
        self.resolutions: Dict[str, Dict[str, str]] = {}
        # Jira id -> Tracker key
        self._status_keys: Dict[str, str] = {}
        self._type_keys: Dict[str, str] = {}
        self._resolution_keys: Dict[str, str] = {}

        def reserved(kind: str, field: str) -> List[str]:
            return [item[field] for name, item in self.saved.items() if name.startswith(kind + "-") and item.get(field)]

        self._status_key_allocator = KeyAllocator(reserved=reserved("status", "key"))
        self._status_names = NameAllocator(reserved=reserved("status", "name"))
        self._type_key_allocator = KeyAllocator(reserved=list(TYPE_KEYS.values()) + reserved("type", "key"))
        self._type_names = NameAllocator(reserved=TRACKER_TYPE_NAMES + reserved("type", "name"))
        self._resolution_key_allocator = KeyAllocator(reserved=list(RESOLUTION_KEYS.values()) + reserved("resolution", "key"))

    def _remember(self, kind: str, jira_id: str, key: str, name: str) -> None:
        self.remember(f"{kind}-{jira_id}", {"key": key, "name": name})

    def remember(self, name: str, item: Dict[str, str]) -> None:
        with self._lock:
            self.saved[name] = item
            if self._persist:
                self._persist(name, item)

    def status(self, status: Dict[str, Any]) -> str:
        """Key of a Jira status ``{id, name, statusCategory}``; the type follows the status category."""
        status_id = str(status.get("id"))
        with self._lock:
            return self._status(status, status_id)

    def _status(self, status: Dict[str, Any], status_id: str) -> str:
        if status_id not in self._status_keys:
            name = (status.get("name") or "").strip() or f"Status {status_id}"
            saved = self.saved.get(f"status-{status_id}")
            if saved:
                key, unique_name = saved["key"], saved["name"]
            else:
                key = self._status_key_allocator.new_key(_without_apostrophes(name), f"status{status_id}")
                # Tracker matches statuses by name: names of different statuses differ
                unique_name = self._status_names.new_name(name)
                self._remember("status", status_id, key, unique_name)
            self._status_keys[status_id] = key
            category = (status.get("statusCategory") or {}).get("key")
            self.statuses[key] = {
                "name": {"en": unique_name, "ru": unique_name},
                "type": STATUS_TYPES.get(category, "inProgress"),
                "description": status.get("description"),
            }
        return self._status_keys[status_id]

    def status_by_id(self, status_id: str) -> Optional[str]:
        return self._status_keys.get(str(status_id))

    def issue_type(self, issue_type: Dict[str, Any]) -> str:
        with self._lock:
            return self._issue_type(issue_type)

    def _issue_type(self, issue_type: Dict[str, Any]) -> str:
        type_id = str(issue_type.get("id"))
        if type_id not in self._type_keys:
            name = (issue_type.get("name") or "").strip() or f"Type {type_id}"
            saved = self.saved.get(f"type-{type_id}")
            if saved:
                key, unique_name = saved["key"], saved["name"]
            else:
                key = TYPE_KEYS.get(name.lower())
                taken = set(self._type_keys.values()) | {
                    item["key"] for n, item in self.saved.items() if n.startswith("type-") and n != f"type-{type_id}"
                }
                if key is None:
                    key = self._type_key_allocator.new_key(_without_apostrophes(name), f"type{type_id}")
                    unique_name = self._type_names.new_name(name)
                elif key in taken:
                    # types of one meaning («Task», «Задача») are one type of Tracker: an issue type is a global object
                    unique_name = self.issue_types.get(key, {}).get("en") or next(
                        (item["name"] for n, item in self.saved.items() if n.startswith("type-") and item["key"] == key), name,
                    )
                else:
                    unique_name = self._type_names.take(name)
                self._remember("type", type_id, key, unique_name)
            self._type_keys[type_id] = key
            self.issue_types.setdefault(key, {"en": unique_name, "ru": unique_name})
        return self._type_keys[type_id]

    def resolution(self, resolution: Dict[str, Any]) -> str:
        with self._lock:
            return self._resolution(resolution)

    def _resolution(self, resolution: Dict[str, Any]) -> str:
        resolution_id = str(resolution.get("id"))
        if resolution_id not in self._resolution_keys:
            name = (resolution.get("name") or "").strip() or f"Resolution {resolution_id}"
            saved = self.saved.get(f"resolution-{resolution_id}")
            if saved:
                key, name = saved["key"], saved["name"]
            else:
                key = RESOLUTION_KEYS.get(name.lower()) or self._resolution_key_allocator.new_key(
                    _without_apostrophes(name), f"resolution{resolution_id}"
                )
                self._remember("resolution", resolution_id, key, name)
            self._resolution_keys[resolution_id] = key
            self.resolutions.setdefault(key, {"en": name, "ru": name})
        return self._resolution_keys[resolution_id]


def priority_key(priority: Optional[Dict[str, Any]]) -> str:
    """Tracker priority of a Jira priority: by its name, else by the name of its icon, else normal."""
    if not priority:
        return DEFAULT_PRIORITY
    by_name = PRIORITY_KEYS.get((priority.get("name") or "").strip().lower())
    if by_name:
        return by_name
    icon = os.path.splitext(os.path.basename(priority.get("iconUrl") or ""))[0].lower()
    return PRIORITY_KEYS.get(icon, DEFAULT_PRIORITY)


@dataclass
class LocalField:
    key: str
    name: str
    jira_field: Dict[str, Any]
    options: List[str] = field(default_factory=list)
    # options of the settings of Jira, without the values found in issues
    config_options: List[str] = field(default_factory=list)
    # FIRST! or JOIN! of `configs/fields.cfg`
    mode: Optional[str] = None
    # a global field of Tracker: a custom field of Jira belongs to the instance
    is_global: bool = False


@dataclass
class FieldRules:
    """`configs/fields.cfg`: a field by its name or id is skipped, dumped into the description, renamed or gets one
    value of several. `empty_values` of `configs/empty_values.cfg` are values that mean no value."""
    rules: Dict[str, str] = field(default_factory=dict)
    empty_values: List[str] = field(default_factory=list)

    def rule(self, jira_field: Dict[str, Any]) -> Optional[str]:
        return self.rules.get(jira_field.get("id")) or self.rules.get((jira_field.get("name") or "").strip())

    def mode(self, jira_field: Dict[str, Any]) -> Optional[str]:
        rule = self.rule(jira_field)
        return rule if rule in VALUE_MODES else None

    def name(self, jira_field: Dict[str, Any]) -> Optional[str]:
        """Name of the field of Tracker of the rules."""
        rule = self.rule(jira_field)
        return None if rule in (SKIP_FIELD, DUMP_FIELD, LOCAL_FIELD, *VALUE_MODES) else rule

    def is_global(self, jira_field: Dict[str, Any]) -> bool:
        """A custom field of Jira belongs to the instance and becomes a global field of Tracker, unless ``LOCAL!``; a value
        of a field of versions is a version of the queue of the issue."""
        return self.rule(jira_field) != LOCAL_FIELD

    def conflicts(self, jira_fields: List[Dict[str, Any]]) -> List[str]:
        """Fields with a rule by id and another rule by name: the rule by id acts."""
        return sorted(
            f"{f.get('id')} ({(f.get('name') or '').strip()})" for f in jira_fields
            if f.get("custom") and f.get("id") in self.rules and (f.get("name") or "").strip() in self.rules
            and self.rules[f["id"]] != self.rules[(f.get("name") or "").strip()]
        )

    def unknown(self, jira_fields: List[Dict[str, Any]]) -> List[str]:
        """Fields of the rules that are not custom fields of Jira: a typo or a system field."""
        known = {value for f in jira_fields if f.get("custom") for value in (f.get("id"), (f.get("name") or "").strip())}
        return sorted(name for name in self.rules if name not in known)


@dataclass
class QueuePlan:
    """Fields of a project and the Tracker objects of its queue."""
    project_key: str
    queue_key: str
    # field id -> global or local field
    fields: Dict[str, LocalField] = field(default_factory=dict)
    # field ids of the values written into the description
    dumped_fields: List[Dict[str, Any]] = field(default_factory=list)
    sprint_field: Optional[str] = None
    # `configs/fields.cfg` skips or dumps the sprint field: issues get no sprints
    sprints_skipped: bool = False
    epic_link_field: Optional[str] = None
    story_points_field: Optional[str] = None
    # Jira issue type id -> Tracker key
    type_by_id: Dict[str, str] = field(default_factory=dict)
    default_type: str = DEFAULT_TYPE
    # name of the component of the issues with a security level; None if the project has no such issues
    restricted_component: Optional[str] = None
    # Jira component name -> queue component name, for the names that differ
    component_names: Dict[str, str] = field(default_factory=dict)
    # values of `configs/empty_values.cfg`
    empty_values: List[str] = field(default_factory=list)
    # a project of Service Desk: customers are not users of Tracker, requests have a sender
    service_desk: bool = False
    # names of the versions of the queue
    version_names: Set[str] = field(default_factory=set)
    # field id -> options of a global field in the project, also of a field without values in its issues
    global_options: Dict[str, List[str]] = field(default_factory=dict)
    # problems of the project: lines of the summary
    warnings: List[str] = field(default_factory=list)


class QueueDumper:
    """Jira project -> Tracker queue: statuses, issue types and resolutions go to the catalog, workflows keep their
    transitions, custom fields with values become fields of Tracker."""

    def __init__(self, catalog: Catalog, fetcher: JiraDataFetcher, field_rules: FieldRules):
        self._catalog = catalog
        self._fetcher = fetcher
        self._field_rules = field_rules

    def plan(
        self, project: Dict[str, Any], queue_key: str, used: Set[str], options: Dict[str, List[Dict[str, Any]]],
        versions: List[Dict[str, Any]], estimation_fields: Set[str], seen_values: Optional[Dict[str, List[str]]] = None,
        global_keys: Optional[Dict[str, Tuple[str, str]]] = None,
    ) -> QueuePlan:
        """`used` are the ids of the custom fields with a value in issues of the project, `seen_values` — the values of
        list fields in its issues; `estimation_fields` are the fields the boards of the project estimate by;
        `global_keys` — keys and names of the global fields of the export (`allocate_keys`). A rule of `configs/fields.cfg` goes before the roles of the fields."""
        plan = QueuePlan(
            project_key=project["key"], queue_key=queue_key, empty_values=list(self._field_rules.empty_values),
            service_desk=project.get("projectTypeKey") == SERVICE_DESK_TYPE,
            version_names={v["name"] for v in versions if v.get("name")},
        )
        jira_fields = self._fetcher.fields
        if plan.service_desk:
            jira_fields = jira_fields + [SENDER_FIELD, SENDER_EMAIL_FIELD]
            used = used | {SENDER_FIELD["id"], SENDER_EMAIL_FIELD["id"]}
        for issue_type in project.get("issueTypes") or []:
            plan.type_by_id[str(issue_type.get("id"))] = self._catalog.issue_type(issue_type)
        types = [plan.type_by_id[str(t.get("id"))] for t in project.get("issueTypes") or [] if not t.get("subtask")]
        types = types or list(plan.type_by_id.values())
        plan.default_type = DEFAULT_TYPE if DEFAULT_TYPE in types else (types[0] if types else DEFAULT_TYPE)

        if global_keys is None:
            global_keys = self.allocate_keys(
                [f for f in jira_fields if self._field_rules.is_global(f)], used, GLOBAL_FIELD_PREFIX, avoid_system=True,
            )
        # a local field may have the name of a global field: Tracker accepts it, the issue refers to it with `local_`
        local_keys = self.allocate_keys(
            [f for f in jira_fields if not self._field_rules.is_global(f)], used, f"field-{queue_key}-",
        )
        for jira_field in sorted(jira_fields, key=field_order):
            field_id = jira_field.get("id")
            if not jira_field.get("custom"):
                continue
            kind = custom_type(jira_field)
            rule = self._field_rules.rule(jira_field)
            exported = rule not in (SKIP_FIELD, DUMP_FIELD) and local_schema(jira_field) is not None and kind not in (
                SPRINT_TYPE, EPIC_LINK_TYPE, *SKIPPED_TYPES,
            )
            key, name = (global_keys.get(field_id) if self._field_rules.is_global(jira_field) else None) or local_keys.get(field_id) or (None, None)
            if field_id not in used:
                if exported and self._field_rules.is_global(jira_field) and options.get(field_id):
                    # the global field of the export gets the options of every project
                    plan.global_options[field_id] = [
                        v for v in field_options(jira_field, options[field_id], versions) if v not in plan.empty_values
                    ]
                continue
            if rule in (SKIP_FIELD, DUMP_FIELD):
                if rule == DUMP_FIELD:
                    plan.dumped_fields.append(jira_field)
                if kind == SPRINT_TYPE:
                    plan.sprints_skipped = True
                continue
            if kind == SPRINT_TYPE:
                plan.sprint_field = field_id
                continue
            if kind == EPIC_LINK_TYPE:
                plan.epic_link_field = field_id
                continue
            if kind in SKIPPED_TYPES:
                continue
            is_number = (jira_field.get("schema") or {}).get("type") == "number"
            if is_number and plan.story_points_field is None and (
                field_id in estimation_fields or (jira_field.get("name") or "").strip().lower() == STORY_POINTS_NAME
            ):
                plan.story_points_field = field_id
                continue
            if not exported:
                plan.warnings.append(
                    f"field {jira_field.get('name')} ({field_id}) of type {kind or (jira_field.get('schema') or {}).get('type')} "
                    f"is not exported: add {field_id}:DUMP! to configs/fields.cfg to keep its values in the description"
                )
                continue
            config_values = [v for v in field_options(jira_field, options.get(field_id, []), versions) if v not in plan.empty_values]
            # a disabled option or an option of another context is not in the form of creating an issue
            values = config_values + [
                v for v in (seen_values or {}).get(field_id, []) if v not in config_values and v not in plan.empty_values
            ]
            plan.fields[field_id] = LocalField(
                key, name, jira_field, values, config_values, self._field_rules.mode(jira_field), self._field_rules.is_global(jira_field),
            )
        return plan

    def allocate_keys(
        self, jira_fields: List[Dict[str, Any]], used: Set[str], prefix: str, avoid_system: bool = False,
    ) -> Dict[str, Tuple[str, str]]:
        """Keys and names of the fields of `jira_fields` with values (`used`) that are exported, by field id. A field keeps
        the key and the name of a previous run (``<prefix><field id>`` of the catalog), new fields get others: kept
        issues refer to them. With `avoid_system` a name of a system field of Tracker gets the suffix `` (Jira)``, a
        key of a system field or of a field with a system name gets the prefix ``jira_``."""
        saved = {n[len(prefix):]: item for n, item in self._catalog.saved.items() if n.startswith(prefix)}
        # a field keeps the keys and names of its other types: Tracker has fields of these types
        keys = KeyAllocator(reserved=[
            entry["key"] for item in saved.values() for entry in [item] + list(item.get("previous") or [])
        ])
        # a field of the other kind (LOCAL! changed) keeps its entry: Tracker keeps that field with its name
        ids = {f.get("id") for f in jira_fields}
        # a field whose name source changed gets a new name
        changed = {
            field_id for field_id, item in saved.items()
            if field_id in used and field_id in ids and self._exported(field_id)
            and item.get("source", item["name"]) != self._name_source(field_id)
        }
        # a field whose type changed by FIRST! or JOIN! is a new field: Tracker keeps the field of the old type
        retyped = {
            field_id for field_id, item in saved.items()
            if field_id in used and field_id in ids and self._exported(field_id)
            and (item.get("schema") or self._base_schema(field_id)) != self._schema(field_id)
        }
        # former names stay taken: the import does not rename a field of Tracker
        names = NameAllocator(reserved=[
            name for item in saved.values() for entry in [item] + list(item.get("previous") or [])
            for name in [entry["name"]] + list(entry.get("former") or [])
        ])
        system_names = {normalize_name(n) for n in SYSTEM_FIELD_NAMES} if avoid_system else set()
        system_keys = {k.lower() for k in SYSTEM_FIELD_KEYS} if avoid_system else set()

        def new_name(source: str) -> str:
            if normalize_name(source) in system_names:
                return names.new_name(source[:NAME_MAX_LENGTH - len(SYSTEM_CLASH_SUFFIX)].rstrip() + SYSTEM_CLASH_SUFFIX)
            return names.new_name(source)

        def new_key(source: str, fallback: str) -> str:
            clash = normalize_name(source) in system_names or (title_to_key(source) or fallback).lower() in system_keys
            return keys.new_key(source, fallback, SYSTEM_CLASH_PREFIX if clash else "")

        result: Dict[str, Tuple[str, str]] = {}
        for jira_field in sorted(jira_fields, key=field_order):
            field_id = jira_field.get("id")
            if not jira_field.get("custom") or field_id not in used:
                continue
            rule = self._field_rules.rule(jira_field)
            if rule in (SKIP_FIELD, DUMP_FIELD) or local_schema(jira_field) is None or custom_type(jira_field) in (
                SPRINT_TYPE, EPIC_LINK_TYPE, *SKIPPED_TYPES,
            ):
                continue
            source = self._field_rules.name(jira_field) or (jira_field.get("name") or "").strip() or field_id
            schema = self._schema(field_id)
            if field_id in saved and field_id not in retyped:
                key, name = saved[field_id]["key"], saved[field_id]["name"]
                # a field keeps its key; a new name of configs/fields.cfg or of Jira gives it a new name
                if field_id in changed:
                    name = new_name(source)
                    former = list(saved[field_id].get("former") or []) + [saved[field_id]["name"]]
                    self._catalog.remember(prefix + field_id, {**saved[field_id], "name": name, "source": source, "former": former})
            else:
                previous: List[Dict[str, Any]] = []
                if field_id in retyped:
                    prior = saved[field_id]
                    previous = list(prior.get("previous") or []) + [clean_empty({
                        "key": prior["key"], "name": prior["name"], "source": prior.get("source", prior["name"]),
                        "schema": prior.get("schema") or self._base_schema(field_id), "former": prior.get("former"),
                    })]
                # a field back to a type of a previous run gets the key and the name of that type
                match = next((entry for entry in previous if entry["schema"] == schema), None)
                former: List[str] = []
                if match:
                    previous.remove(match)
                    key, name = match["key"], match["name"]
                    former = list(match.get("former") or [])
                    if match.get("source", match["name"]) != source:
                        former.append(name)
                        name = new_name(source)
                else:
                    name = new_name(source)
                    key = new_key(source, f"field{field_id.rpartition('_')[2]}")
                item = {"key": key, "name": name, "source": source, "schema": schema}
                if former:
                    item["former"] = former
                if previous:
                    item["previous"] = previous
                self._catalog.remember(prefix + field_id, item)
            result[field_id] = (key, name)
        return result

    def _exported(self, field_id: str) -> bool:
        """The field becomes a field of Tracker."""
        jira_field = next((f for f in self._fetcher.fields + [SENDER_FIELD, SENDER_EMAIL_FIELD] if f.get("id") == field_id), None)
        if jira_field is None:
            return False
        rule = self._field_rules.rule(jira_field)
        return rule not in (SKIP_FIELD, DUMP_FIELD) and local_schema(jira_field) is not None and custom_type(jira_field) not in (
            SPRINT_TYPE, EPIC_LINK_TYPE, *SKIPPED_TYPES,
        )

    def _name_source(self, field_id: str) -> Optional[str]:
        jira_field = next((f for f in self._fetcher.fields + [SENDER_FIELD, SENDER_EMAIL_FIELD] if f.get("id") == field_id), None)
        if jira_field is None:
            return None
        return self._field_rules.name(jira_field) or (jira_field.get("name") or "").strip() or field_id

    def _base_schema(self, field_id: str) -> Optional[Dict[str, str]]:
        jira_field = next((f for f in self._fetcher.fields + [SENDER_FIELD, SENDER_EMAIL_FIELD] if f.get("id") == field_id), None)
        return local_schema(jira_field) if jira_field else None

    def _schema(self, field_id: str) -> Optional[Dict[str, Any]]:
        """Schema of the local field with the mode of `configs/fields.cfg`; joined values are marked: a string of joined
        values has no list of options, a first value has it."""
        jira_field = next((f for f in self._fetcher.fields + [SENDER_FIELD, SENDER_EMAIL_FIELD] if f.get("id") == field_id), None)
        if jira_field is None:
            return None
        base, mode = local_schema(jira_field), self._field_rules.mode(jira_field)
        schema = mode_schema(base, mode)
        if mode == JOIN_VALUES and (base or {}).get("type") == "array":
            schema = {**schema, "joined": True}
        return schema

    def prepare(
        self, project: Dict[str, Any], plan: QueuePlan, users: UserResolver,
        components: List[Dict[str, Any]], versions: List[Dict[str, Any]], roles: List[Dict[str, Any]],
        permission_scheme: Optional[Dict[str, Any]], project_statuses: List[Dict[str, Any]],
        workflow_scheme: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Data of `queue.yaml`."""
        workflows, issue_types_config = self._prepare_workflows(plan, project, project_statuses, workflow_scheme)
        prepared_data = {
            "key": plan.queue_key,
            "name": project.get("name") or plan.queue_key,
            "lead": users.email(project.get("lead")) or users.owner,
            "defaultType": plan.default_type,
            "defaultPriority": DEFAULT_PRIORITY,
            "description": project.get("description"),
            "teamUsers": users.emails([actor_user(a) for role in roles for a in role.get("actors") or [] if is_user_actor(a)]),
            "workflows": workflows,
            "issueTypesConfig": issue_types_config,
            "components": [
                {
                    "name": plan.component_names.get(component["name"], component["name"]),
                    "description": component.get("description") or component.get("name"),
                    "lead": users.email(component.get("lead")),
                    "assignAuto": component.get("assigneeType") == "COMPONENT_LEAD" or None,
                }
                for component in components if component.get("name")
            ] + ([{
                "name": plan.restricted_component,
                "description": RESTRICTED_COMPONENT_DESCRIPTION,
                "permissions": {"read": {"roles": RESTRICTED_COMPONENT_ROLES}, "write": {"roles": RESTRICTED_COMPONENT_ROLES}},
            }] if plan.restricted_component else []),
            "versions": [
                {
                    "name": version.get("name"),
                    "description": version.get("description"),
                    "startDate": jira_date(version.get("startDate")),
                    "released": bool(version.get("released")),
                    "releasedAt": jira_date(version.get("releaseDate")) if version.get("released") else None,
                    "dueDate": None if version.get("released") else jira_date(version.get("releaseDate")),
                    "archived": bool(version.get("archived")),
                }
                for version in versions if version.get("name")
            ],
            "local_fields": [prepare_local_field(local_field) for local_field in plan.fields.values() if not local_field.is_global],
            "permissions": queue_permissions(permission_scheme, roles, users, project, plan.warnings) if permission_scheme else None,
        }
        return clean_empty(prepared_data)

    @staticmethod
    def dump(queue_data: Dict[str, Any], dump_path: str) -> None:
        os.makedirs(dump_path, exist_ok=True)
        dump_to_yaml(queue_data, os.path.join(dump_path, "queue.yaml"))

    def _prepare_workflows(
        self, plan: QueuePlan, project: Dict[str, Any], project_statuses: List[Dict[str, Any]],
        workflow_scheme: Optional[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """One Tracker workflow per Jira workflow of the project and the workflow of every issue type. A workflow that
        is not loaded becomes transitions between all statuses of its issue types."""
        statuses_by_type = {
            str(item.get("id")): [self._catalog.status(status) for status in item.get("statuses") or []]
            for item in project_statuses
        }
        workflow_by_type: Dict[str, str] = {}
        default_workflow = None
        for mapping in (workflow_scheme or {}).get("mappings") or []:
            if mapping.get("default"):
                default_workflow = mapping.get("name")
            for type_id in mapping.get("issueTypes") or []:
                workflow_by_type[str(type_id)] = mapping.get("name")
        resolutions = [self._catalog.resolution(r) for r in self._fetcher.resolutions] or ["fixed"]

        workflows: Dict[str, Dict[str, Any]] = {}
        # workflow names of the types of one meaning: they share the type of the queue
        names_by_type: Dict[str, List[str]] = {}
        for type_id, type_key in plan.type_by_id.items():
            name = workflow_by_type.get(type_id) or default_workflow
            layout = self._fetcher.fetch_workflow(name) if name else None
            workflow_name = name if layout else f"Все переходы: {','.join(sorted(statuses_by_type.get(type_id, [])))}"
            if workflow_name not in workflows:
                key = f"W_{plan.queue_key}_{len(workflows) + 1}"
                if layout:
                    workflows[workflow_name] = self._workflow(key, name, plan, layout)
                else:
                    workflows[workflow_name] = self._open_workflow(key, plan, statuses_by_type.get(type_id, []))
            names = names_by_type.setdefault(type_key, [])
            if workflow_name not in names:
                names.append(workflow_name)
        config = []
        merged: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        for type_key, names in names_by_type.items():
            workflow = workflows[names[0]]
            if len(names) > 1:
                # the type of the queue gets one workflow with the statuses and the transitions of all of them; the
                # workflows stay for the other types
                if tuple(names) not in merged:
                    workflow = copy.deepcopy(workflow)
                    for other in names[1:]:
                        merge_workflow(workflow, workflows[other])
                    workflow.pop(EXPANDED_META_ACTIONS, None)
                    workflow["key"] = f"W_{plan.queue_key}_{len(workflows) + len(merged) + 1}"
                    workflow["name"] = f"{' + '.join(dict.fromkeys(workflow_title(workflows[n], plan) for n in names))} ({plan.queue_key})"
                    merged[tuple(names)] = workflow
                    logger.warning(
                        f"Issue types of one meaning ({type_key}) of project {plan.project_key} have different workflows: "
                        f"they get workflow {workflow['name']} with the statuses and the transitions of all of them"
                    )
                workflow = merged[tuple(names)]
            config.append({"issueType": type_key, "workflow": workflow["key"], "resolutions": resolutions})
        used = {item["workflow"] for item in config}
        return [w for w in list(workflows.values()) + list(merged.values()) if w["key"] in used], config

    def _workflow(self, key: str, name: str, plan: QueuePlan, layout: Dict[str, Any]) -> Dict[str, Any]:
        """Workflow of the designer layout: a transition of a status is an action of its step, a global transition is
        the meta action of the step of its target."""
        status_by_node: Dict[str, str] = {}
        for node in layout.get("statuses") or []:
            if node.get("statusId"):
                status_by_node[node["id"]] = self._catalog.status({
                    "id": node["statusId"],
                    "name": node.get("name"),
                    "statusCategory": {"key": {2: "new", 4: "indeterminate", 3: "done"}.get((node.get("statusCategory") or {}).get("id"))},
                })
        steps: Dict[str, Dict[str, Any]] = {status: {"status": status, "actions": []} for status in status_by_node.values()}
        initial = None
        action_keys = KeyAllocator()
        # a common transition of Jira goes from several statuses with one action id: one key
        key_by_action: Dict[Any, str] = {}
        for transition in sorted(layout.get("transitions") or [], key=lambda t: t.get("actionId") or 0):
            action_id = transition.get("actionId") if transition.get("actionId") is not None else transition.get("id")
            if transition.get("loopedTransition"):
                # a looped transition of Jira keeps the status of the issue: a transition of every status to itself
                transition_name = transition.get("name") or "Loop"
                if action_id not in key_by_action:
                    key_by_action[action_id] = action_keys.new_key(transition_name, f"action{action_id}")
                for status, step in steps.items():
                    step["actions"].append({
                        "key": key_by_action[action_id],
                        "name": {"en": transition_name, "ru": transition_name},
                        "target": status,
                    })
                continue
            target = status_by_node.get(transition.get("targetId"))
            if target is None:
                continue
            transition_name = transition.get("name") or target
            if action_id not in key_by_action:
                key_by_action[action_id] = action_keys.new_key(transition_name, f"action{action_id}")
            action = {
                "key": key_by_action[action_id],
                "name": {"en": transition_name, "ru": transition_name},
                "target": target,
            }
            if transition.get("initial") or str(transition.get("sourceId", "")).startswith("I<"):
                initial = initial or {"name": action["name"], "target": target}
            elif transition.get("globalTransition"):
                if "metaAction" in steps[target]:
                    logger.warning(f"Workflow {name}: several global transitions to {target}, the first one is exported")
                    continue
                steps[target]["metaAction"] = action
            else:
                source = status_by_node.get(transition.get("sourceId"))
                if source is not None:
                    steps[source]["actions"].append(action)
        if initial is None:
            first = next(iter(steps), None)
            initial = {"name": {"en": "Create", "ru": "Создать"}, "target": first}
        return {
            "key": key,
            "name": f"{name} ({plan.queue_key})",
            # meta actions exist only in visual workflows
            "type": "visual",
            "initialAction": initial,
            "steps": list(steps.values()),
        }

    def _open_workflow(self, key: str, plan: QueuePlan, statuses: List[str]) -> Dict[str, Any]:
        statuses = statuses or [self._catalog.status({"id": "open", "name": "Open", "statusCategory": {"key": "new"}})]
        return {
            "key": key,
            "name": open_workflow_name(plan),
            "type": "visual",
            "initialAction": {"name": {"en": "Create", "ru": "Создать"}, "target": statuses[0]},
            "steps": [
                {"status": status, "metaAction": {"name": self._catalog.statuses[status]["name"], "target": status}}
                for status in statuses
            ],
        }


def is_user_actor(actor: Dict[str, Any]) -> bool:
    return actor.get("type") == "atlassian-user-role-actor"


def actor_user(actor: Dict[str, Any]) -> Dict[str, Any]:
    return {"name": actor.get("name"), "displayName": actor.get("displayName")}


def queue_permissions(
    scheme: Dict[str, Any], roles: List[Dict[str, Any]], users: UserResolver, project: Dict[str, Any],
    warnings: Optional[List[str]] = None,
) -> Optional[Dict[str, Dict[str, List[str]]]]:
    """Access to the queue by the grants of the permission scheme: users, groups, project roles (their actors),
    the reporter and the assignee, the project lead. A grant to all users (also a group without a name) is the group
    «Все сотрудники»; None when all users may read, create and edit issues and nobody has the access to the settings of
    the queue. A grant to a holder that is not exported goes to `warnings`; when no kind has subjects, the account of
    the export gets the access to read."""
    roles_by_id = {str(role.get("id")): role for role in roles}
    access: Dict[str, Dict[str, List[str]]] = {permission: {"users": [], "groups": [], "roles": []} for permission in QUEUE_PERMISSIONS}
    everyone = set()
    for grant in scheme.get("permissions") or []:
        permission = next((p for p, key in QUEUE_PERMISSIONS.items() if key == grant.get("permission")), None)
        if permission is None:
            continue
        holder = grant.get("holder") or {}
        kind = holder.get("type")
        subjects = access[permission]
        group_name = (holder.get("group") or {}).get("name") or holder.get("parameter")
        if kind == PORTAL_HOLDER:
            # customers of Service Desk work on the portal, they are not users of Tracker
            continue
        if kind in EVERYONE_HOLDERS or (kind == "group" and not group_name):
            everyone.add(permission)
            subjects["groups"].append(ALL_EMPLOYEES_GROUP)
        elif kind == "group":
            subjects["groups"].append((holder.get("group") or {}).get("name") or holder.get("parameter"))
        elif kind == "user":
            subjects["users"].append(users.email(holder.get("user")) or users.email_by_login(holder.get("parameter")))
        elif kind == "projectRole":
            role = roles_by_id.get(str(holder.get("parameter")))
            for actor in (role or {}).get("actors") or []:
                if is_user_actor(actor):
                    subjects["users"].append(users.email(actor_user(actor)))
                else:
                    subjects["groups"].append(actor.get("name"))
        elif kind in HOLDER_ROLES:
            subjects["roles"].append(HOLDER_ROLES[kind])
        elif kind == "projectLead":
            subjects["users"].append(users.email(project.get("lead")))
        else:
            message = f"permission {grant.get('permission')} of holder {kind} is not exported"
            logger.warning(f"Project {project.get('key')}: {message}")
            if warnings is not None and message not in warnings:
                warnings.append(message)
    result = {
        permission: {kind: list(dict.fromkeys(v for v in values if v)) for kind, values in subjects.items()}
        for permission, subjects in access.items()
    }
    # the import takes the group «Все сотрудники» off the kinds of access missing in the dump: with subjects of the
    # access to the settings of the queue all kinds of access go to the dump, the access of all users included
    if {"read", "create", "write"} <= everyone and not any(result["grant"].values()):
        return None
    if not any(subjects for kinds in result.values() for subjects in kinds.values()):
        # a dump without subjects of all kinds has no permissions and the queue stays open to all users: the account
        # of the export reads it, other kinds keep only the service roles of Tracker
        result["read"]["users"] = [users.owner]
    return result


def local_schema(jira_field: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Schema of the local field of a custom field; None for a field that is not exported."""
    kind = custom_type(jira_field)
    schema = jira_field.get("schema") or {}
    single = {
        "textfield": "string", "readonlyfield": "string", "textarea": "text", "url": "uri",
        "select": "string", "radiobuttons": "string", "userpicker": "user", "datepicker": "date",
        "datetime": "datetime", "float": "float", "version": "version", "project": "string", "gh-epic-label": "string",
        REQUEST_TYPE: "string", "sd-sender": "string", "sd-sender-email": "string",
    }
    multiple = {
        "multiselect": "string", "multicheckboxes": "string", "cascadingselect": "string", "multiuserpicker": "user",
        "labels": "string", "multiversion": "version", PARTICIPANTS_TYPE: "string",
    }
    if kind in single:
        return {"type": single[kind]}
    if kind in multiple:
        return {"type": "array", "items": multiple[kind]}
    # fields of apps: by the type of the value
    value_types = {"string": "string", "number": "float", "date": "date", "datetime": "datetime", "user": "user", "option": "string"}
    if schema.get("type") == "array" and schema.get("items") in value_types:
        return {"type": "array", "items": value_types[schema["items"]]}
    if schema.get("type") in value_types:
        return {"type": value_types[schema["type"]]}
    return None


# catalog entries of the keys of the global fields
GLOBAL_FIELD_PREFIX = "field-global-"


# meta actions of merged workflows that are transitions from each status: a workflow keeps them between merges
EXPANDED_META_ACTIONS = "expandedMetaActions"


def workflow_title(workflow: Dict[str, Any], plan: QueuePlan) -> str:
    """Name of a workflow without the key of the queue; a workflow that is not loaded is «Все переходы»."""
    suffix = f" ({plan.queue_key})"
    name = workflow.get("name") or ""
    if name == open_workflow_name(plan):
        return "Все переходы"
    return name[:-len(suffix)] if name.endswith(suffix) else name


def open_workflow_name(plan: QueuePlan) -> str:
    return f"Рабочий процесс очереди {plan.queue_key}"


def merge_workflow(target: Dict[str, Any], other: Dict[str, Any]) -> None:
    """Adds the statuses and the transitions of `other` to `target`: issues of the types of both are in `target`."""
    steps = {step["status"]: step for step in target.get("steps") or []}
    # a key of a transition is unique in the workflow: a transition of `other` keeps its key when the key leads to the
    # same target; a looped transition leads to the status of the issue, the loops of one key are one transition; a meta
    # action leads to its own status from any status

    def aim_of(action: Dict[str, Any], status: Any, meta: bool = False) -> Any:
        return ("meta", status) if meta else "loop" if action.get("target") == status else action.get("target")

    targets_by_key: Dict[str, Set[Any]] = {}
    for own_step in target.get("steps") or []:
        for action in own_step.get("actions") or []:
            if action.get("key"):
                targets_by_key.setdefault(action["key"], set()).add(aim_of(action, own_step.get("status")))
        meta_action = own_step.get("metaAction") or {}
        if meta_action.get("key"):
            targets_by_key.setdefault(meta_action["key"], set()).add(aim_of(meta_action, own_step.get("status"), meta=True))
    keys = KeyAllocator(reserved=list(targets_by_key))
    renamed: Dict[Tuple[Any, Any], str] = {}

    def key_of(action: Dict[str, Any], status: Any, meta: bool = False) -> Optional[str]:
        key, aim = action.get("key"), aim_of(action, status, meta)
        if not key:
            return key
        if targets_by_key.get(key, {aim}) == {aim}:
            targets_by_key.setdefault(key, set()).add(aim)
            keys.take(key)
            return key
        if (key, aim) not in renamed:
            renamed[(key, aim)] = keys.new_raw_key(key)
            targets_by_key[renamed[(key, aim)]] = {aim}
        return renamed[(key, aim)]

    def same(first: Dict[str, Any], second: Dict[str, Any]) -> bool:
        return first.get("key") == second.get("key") or first.get("name") == second.get("name")

    # the same transition is in `target` once; other transitions to the same status stay
    original = {status: list(step.get("actions") or []) for status, step in steps.items()}
    # a step has one meta action: another meta action to the same status is a transition from each other status, also
    # from the statuses of the next merges; a meta action without a key (a workflow that is not loaded) leads to a
    # status that is reachable from each status already
    expanded: List[Tuple[Any, Dict[str, Any]]] = target.setdefault(EXPANDED_META_ACTIONS, [])
    for step in other.get("steps") or []:
        own = steps.get(step["status"])
        if own is None:
            own = {"status": step["status"]}
            target.setdefault("steps", []).append(own)
            steps[step["status"]] = own
        for action in step.get("actions") or []:
            if any(a.get("target") == action.get("target") and same(a, action) for a in original.get(step["status"], [])):
                continue
            own.setdefault("actions", []).append(dict(action, key=key_of(action, step["status"])))
        meta_action = step.get("metaAction")
        if meta_action and not own.get("metaAction"):
            own["metaAction"] = dict(meta_action, key=key_of(meta_action, step["status"], meta=True))
        elif meta_action and meta_action.get("key") and own["metaAction"].get("key") and not same(own["metaAction"], meta_action):
            # one key for the transitions from all statuses, also in the next merges
            expanded.append((step["status"], dict(meta_action, key=key_of(meta_action, None))))
    for status, meta_action in expanded:
        for own in steps.values():
            if own["status"] != status and not any(
                a.get("target") == status and same(a, meta_action) for a in own.get("actions") or []
            ):
                own.setdefault("actions", []).append(dict(meta_action, key=key_of(meta_action, own["status"])))


def mode_schema(schema: Optional[Dict[str, str]], mode: Optional[str]) -> Optional[Dict[str, str]]:
    """Schema of a field of several values with FIRST! (one value) or JOIN! (a string)."""
    if not schema or schema.get("type") != "array" or mode not in VALUE_MODES:
        return schema
    return {"type": schema["items"]} if mode == FIRST_VALUE else {"type": "string"}


def field_options(jira_field: Dict[str, Any], allowed: List[Dict[str, Any]], versions: List[Dict[str, Any]]) -> List[str]:
    """Values of a list field: options of the project, both levels of a cascading list, versions of the project."""
    kind = custom_type(jira_field)
    if kind in ("version", "multiversion"):
        return [v["name"] for v in versions if v.get("name")]
    values: List[str] = []
    for option in allowed:
        if option.get("value"):
            values.append(option["value"])
        for child in option.get("children") or []:
            if child.get("value"):
                values.append(child["value"])
    return list(dict.fromkeys(values))


def prepare_global_field(fields: List[LocalField], options: Iterable[Any] = ()) -> Dict[str, Any]:
    """Global field of the same custom field in several queues: the values of the list are of all of them and
    `options`."""
    data = clean_empty(prepare_local_field(fields[0]))
    values = list(dict.fromkeys([value for local_field in fields for value in local_field.options] + list(options)))
    if values and prepare_local_field(replace(fields[0], options=values)).get("optionsProvider"):
        data["optionsProvider"] = {"type": "FixedListOptionsProvider", "values": values}
    return data


def prepare_local_field(local_field: LocalField) -> Dict[str, Any]:
    schema = local_field_schema(local_field)
    items = schema.get("items", schema["type"])
    joined = schema != (local_schema(local_field.jira_field) or {"type": "string"}) and local_field.mode == JOIN_VALUES
    return {
        "category": FIELD_CATEGORY,
        "key": local_field.key,
        "name": {"en": local_field.name, "ru": local_field.name},
        "schema": schema,
        # joined values are not options
        "optionsProvider": {"type": "FixedListOptionsProvider", "values": local_field.options}
        if local_field.options and items == "string" and not joined else None,
    }


def local_field_schema(local_field: LocalField) -> Dict[str, str]:
    return mode_schema(local_schema(local_field.jira_field), local_field.mode) or {"type": "string"}


def field_value(
    local_field: LocalField, value: Any, users: UserResolver, queue_by_project: Dict[str, str], empty_values: List[str] = (),
    skipped: Optional[List[str]] = None,
) -> Any:
    """Value of a local field in the importer format; a value of `empty_values` is no value. A version that is not a
    version of the queue (a version of another project of a moved issue) is skipped and added to `skipped`."""
    if value in (None, "", []):
        return None
    kind = custom_type(local_field.jira_field)
    schema = local_schema(local_field.jira_field) or {}
    items = schema.get("items", schema.get("type"))
    if kind == "project" and isinstance(value, dict):
        if value.get("key") in empty_values:
            return None
        return queue_by_project.get(value.get("key"), value.get("key"))
    if kind == REQUEST_TYPE and isinstance(value, dict):
        value = (value.get("requestType") or {}).get("name")
    if kind == PARTICIPANTS_TYPE:
        # customers are not users of Tracker: a participant is a name and an e-mail
        value_ = value
        value = []
        for item in (value_ if isinstance(value_, list) else [value_]):
            if isinstance(item, dict):
                value.append(participant(item, users))
                # FIRST! needs the first participant that is not empty
                if local_field.mode == FIRST_VALUE and value[-1] not in (None, "") and value_text(value[-1]) not in empty_values:
                    break
    if kind == "cascadingselect" and isinstance(value, dict):
        # both levels: the parent and the child
        values = [v for v in (value.get("value"), (value.get("child") or {}).get("value")) if v]
    else:
        values = value if isinstance(value, list) else [value]
    if items == "user" and local_field.mode == JOIN_VALUES and schema.get("type") == "array":
        # users are joined by their names: their e-mails are not needed
        names = [(item.get("displayName") or item.get("name")) if isinstance(item, dict) else item for item in values]
        return ", ".join(str(n) for n in names if n not in (None, "") and str(n) not in empty_values) or None
    final = local_field_schema(local_field)
    versions_only = final.get("items", final.get("type")) == "version"
    result = []
    for item in values:
        if local_field.mode == FIRST_VALUE and result and result[-1] not in (None, "") and value_text(result[-1]) not in empty_values:
            # the first value is found: the others are not resolved
            break
        if versions_only and isinstance(item, dict) and item.get("name") and item["name"] not in local_field.options \
                and item["name"] not in empty_values:
            # a field of versions takes the versions of the queue
            if skipped is not None:
                skipped.append(item["name"])
            continue
        if items == "user":
            result.append(users.email(item) if isinstance(item, dict) else users.email_by_login(item))
        elif items == "date":
            result.append(jira_date(item))
        elif items == "datetime":
            result.append(jira_datetime(item))
        elif items == "float":
            result.append(item if isinstance(item, (int, float)) and not isinstance(item, bool) else None)
        elif isinstance(item, dict):
            result.append(item.get("value") or item.get("name") or item.get("key"))
        else:
            result.append(str(item))
    result = [item for item in result if item not in (None, "") and value_text(item) not in empty_values]
    if schema.get("type") == "array":
        if local_field.mode == FIRST_VALUE:
            return result[0] if result else None
        if local_field.mode == JOIN_VALUES:
            return ", ".join(str(item) for item in result) or None
        return result
    return result[0] if result else None


_SPRINT_NAME = re.compile(r"\[.*?\bname=([^,\]]*)")


def is_internal(comment: Dict[str, Any]) -> bool:
    """An internal comment of Service Desk: customers do not see it."""
    return any(
        item.get("key") == "sd.public.comment" and (item.get("value") or {}).get("internal")
        for item in comment.get("properties") or [] if isinstance(item, dict)
    )


def value_text(value: Any) -> str:
    """A value as `configs/empty_values.cfg` writes it: a whole number without a fraction."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def participant(user: Dict[str, Any], users: UserResolver) -> str:
    name = user.get("displayName") or user.get("name") or ""
    email = users.contact_email(user)
    return f"{name} ({email})" if email and email != name else name


def display_value(value: Any, empty_values: List[str] = ()) -> str:
    """Value of a field for the table in the description; a cascading list is «parent / child», a sprint is its
    name; a value of `empty_values` is no value."""
    if isinstance(value, dict) and isinstance(value.get("child"), dict):
        return " / ".join(str(v) for v in (value.get("value"), value["child"].get("value")) if v and value_text(v) not in empty_values)
    values = value if isinstance(value, list) else [value]
    shown = []
    for item in values:
        if isinstance(item, dict):
            # an object of an app without a known name is shown whole
            item = item.get("value") or item.get("displayName") or item.get("name") or item.get("key") or (
                json.dumps(item, ensure_ascii=False, sort_keys=True) if item else None
            )
        elif isinstance(item, str) and "greenhopper" in item and _SPRINT_NAME.search(item):
            item = _SPRINT_NAME.search(item).group(1)
        if item not in (None, "") and value_text(item) not in empty_values:
            shown.append(value_text(item))
    return ", ".join(shown)


@dataclass
class BoardPlan:
    """Boards and sprints of the issues: issue key -> board ids and sprint ids."""
    boards: List[Dict[str, Any]] = field(default_factory=list)
    boards_by_issue: Dict[str, List[str]] = field(default_factory=dict)
    sprints_by_issue: Dict[str, List[str]] = field(default_factory=dict)


SPRINT_STATUSES = {"future": "draft", "active": "in_progress", "closed": "archived"}


def board_id(board: Dict[str, Any]) -> str:
    """Id of a board in the dump: ids of the boards of different systems in one organization differ."""
    return f"jira-{board.get('id')}"


def sprint_id(sprint: Dict[str, Any]) -> str:
    return f"jira-{sprint.get('id')}"


class BoardDumper:
    """Jira agile board -> board of `boards.yaml`. Columns hold their statuses; sprints with dates become sprints;
    an issue is on a board when the board shows it."""

    def __init__(self, catalog: Catalog):
        self._catalog = catalog

    def prepare(
        self, board: Dict[str, Any], plans: List[QueuePlan], issue_keys: Dict[str, str],
        sprint_boards: Optional[Dict[Any, Any]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
        """The board and the sprint of every issue on it by the Jira key of the issue. `plans` are the queues of the
        projects of the board in the export; `issue_keys` are the Tracker keys of the issues of the export by their Jira
        keys; `sprint_boards` is the board of every sprint in the export."""
        configuration = board.get("configuration") or {}
        columns = []
        used: Set[str] = set()
        for number, column in enumerate((configuration.get("columnConfig") or {}).get("columns") or [], start=1):
            statuses = []
            for status in column.get("statuses") or []:
                key = self._catalog.status_by_id(status.get("id"))
                if key and key not in used:
                    statuses.append(key)
                    used.add(key)
            if statuses:
                columns.append({"id": str(number), "name": column.get("name"), "statuses": statuses, "limit": column.get("max")})
        scrum = board.get("type") == "scrum"
        sprints = []
        sprint_by_issue: Dict[str, Tuple[str, str]] = {}
        for sprint in board.get("sprints") or []:
            # a board lists the sprints of other boards with its issues: a Tracker sprint belongs to one board, see
            # `sprint_boards`
            if (sprint_boards or {}).get(sprint.get("id"), board.get("id")) != board.get("id"):
                continue
            start, end = jira_datetime(sprint.get("startDate")), jira_datetime(sprint.get("endDate"))
            if not start or not end:
                if sprint.get("issueKeys"):
                    logger.warning(f"Sprint {sprint.get('name')} of board {board.get('name')} has no dates, its issues are on the board without a sprint")
                continue
            sprints.append({
                "id": sprint_id(sprint),
                "name": sprint.get("name"),
                "status": SPRINT_STATUSES.get(sprint.get("state"), "draft"),
                "startDateTime": start,
                "endDateTime": end,
            })
            board_issues = None if board.get("issueKeys") is None else set(board["issueKeys"])
            hidden = []
            for jira_key in sprint.get("issueKeys") or []:
                if jira_key not in issue_keys:
                    continue
                # a sprint lists its issues of all boards: an issue is in the sprint of the boards that show it
                if board_issues is not None and jira_key not in board_issues:
                    hidden.append(jira_key)
                    continue
                # an issue is in one sprint of a board in Tracker: the latest one
                previous = sprint_by_issue.get(jira_key)
                if previous is None or moment(previous[1]) <= moment(start):
                    sprint_by_issue[jira_key] = (sprint_id(sprint), start)
            if hidden:
                logger.warning(f"Issues {', '.join(hidden)} of sprint {sprint.get('name')} are not shown by board {board.get('name')}, they are not in the sprint")
        estimate_id = ((configuration.get("estimation") or {}).get("field") or {}).get("fieldId")
        prepared = {
            "id": board_id(board),
            "name": board.get("name"),
            "sprintsAvailable": scrum,
            "estimateBy": "storyPoints" if estimate_id and any(plan.story_points_field == estimate_id for plan in plans) else None,
            "columns": columns,
            "autoFilters": self._add_filter(board, plans) if not scrum else None,
            "sprints": sprints,
        }
        return prepared, {key: value[0] for key, value in sprint_by_issue.items()}

    @staticmethod
    def _add_filter(board: Dict[str, Any], plans: List[QueuePlan]) -> Optional[Dict[str, Any]]:
        """A kanban board whose filter selects projects of the export gets the rule of adding issues of their queues."""
        jql = ((board.get("filter") or {}).get("jql") or "").strip()
        match = re.fullmatch(
            r'project\s*(?:=\s*"?([\w-]+)"?|in\s*\(([^)]*)\))\s*(?:ORDER\s+BY\s+.*)?', jql, flags=re.IGNORECASE | re.DOTALL,
        )
        if not match:
            return None
        projects = [match.group(1)] if match.group(1) else [p.strip().strip('"') for p in match.group(2).split(",")]
        queues = [plan.queue_key for plan in plans if plan.project_key.upper() in {p.upper() for p in projects}]
        if len(queues) != len(projects):
            return None
        return {"addFilter": {"enabled": True, "fieldValues": {"queue": [{"fixed": q, "invert": False} for q in queues]}}}


@dataclass
class IssueContext:
    """Data of the export an issue refers to."""
    plan: QueuePlan
    # Jira issue key -> Tracker issue key
    issue_keys: Dict[str, str]
    created_by_key: Dict[str, Optional[str]]
    queue_by_project: Dict[str, str]
    board_plan: BoardPlan
    # Jira issue key -> keys of its parent and its epic
    relatives: Dict[str, Set[str]] = field(default_factory=dict)
    # Jira keys of the issues kept from a previous run and the Tracker keys their links refer to
    kept: Set[str] = field(default_factory=set)
    kept_links: Callable[[str], Set[str]] = lambda tracker_key: set()
    # Jira issue key -> time of the last change of the issue in the light pass, as Jira gives it
    updated_raw: Dict[str, Optional[str]] = field(default_factory=dict)
    # Tracker key of a kept issue -> its ``updatedAt`` in the dump
    kept_updated: Callable[[str], Optional[str]] = lambda tracker_key: None
    # Jira issue key -> time of the last change of the issue in the light pass
    updated_by_key: Dict[str, Optional[str]] = field(default_factory=dict)
    # signature of the run for the project of the issue
    signature: str = ""


class IssueDumper:
    """Jira issue -> directory of the issue with ``issue.yaml`` and its attachments. ``issue.yaml`` is written last:
    a directory with it is complete, a next run skips it."""

    def __init__(self, client: SimpleJiraClient, users: UserResolver, catalog: Catalog):
        self._client = client
        self._users = users
        self._catalog = catalog
        # (issue key, item, error) of files and collections that are not exported
        self.failed_items: List[Tuple[str, str, str]] = []
        self._lock = threading.Lock()
        # problems of the issue a thread dumps
        self._issue = threading.local()

    def _fail(self, issue_key: str, item: str, error: str) -> None:
        self._issue.failures.append([item, error])
        with self._lock:
            self.failed_items.append((issue_key, item, error))

    def dump(self, issue: Dict[str, Any], dump_path: str, issue_key: str, context: IssueContext) -> Dict[str, Any]:
        """Writes the issue; returns its problems for the state of the export: ``failures`` (item, error) and
        ``unknown_users``, ``customers`` of Service Desk."""
        self._issue.failures = []
        self._issue.skipped_versions = []
        self._users.begin_issue(context.plan.service_desk)
        try:
            self._dump(issue, dump_path, issue_key, context)
            customers = self._users.customers_in_issue()
        finally:
            unknown = self._users.end_issue()
        problems: Dict[str, Any] = {"failures": self._issue.failures, "unknown_users": sorted(unknown)}
        if customers:
            problems["customers"] = {login: list(row) for login, row in sorted(customers.items())}
        return problems

    def _dump(self, issue: Dict[str, Any], dump_path: str, issue_key: str, context: IssueContext) -> None:
        # an issue without a part of its data is not written: a next run exports it whole
        missing = [name for collection, name in (
            ("comments", "comments"), ("worklogs", "work logs"), ("watchers", "watchers"), ("voters", "voters"),
            ("remotelinks", "remote links"),
        ) if issue.get(collection) is None]
        if missing:
            raise Exception(f"{', '.join(missing)} are not loaded: export again into the same directory")
        fields = issue.get("fields") or {}
        plan = context.plan
        author = fields.get("reporter") or fields.get("creator")
        if plan.service_desk:
            reporter = fields.get("reporter") or {}
            # the sender of a request; a request a customer sent belongs to the agent who created it
            wanted = set(plan.fields) | {f.get("id") for f in plan.dumped_fields}
            fields = {
                **fields, SENDER_FIELD["id"]: reporter.get("displayName"),
                SENDER_EMAIL_FIELD["id"]: self._users.contact_email(reporter) if SENDER_EMAIL_FIELD["id"] in wanted else None,
            }
            # the fields of the sender are fields of the issue, also for DUMP!
            issue = {**issue, "fields": fields}
            if self._users.is_customer(reporter):
                author = fields.get("creator")
        created_by, _ = self._users.author(author)
        files, empty_files = self._stored_files(issue)
        filenames = {file["filename"]: file["local"] for file in files}
        histories = (issue.get("changelog") or {}).get("histories") or []
        comments = self._prepare_comments(issue, filenames)
        links = self._prepare_links(issue, issue_key, context, created_by, histories)

        prepared_data = {
            "key": issue_key,
            "summary": fields.get("summary"),
            "createdAt": jira_datetime(fields.get("created")),
            "createdBy": created_by,
            "updatedAt": latest_tracker_datetime(
                [jira_datetime(fields.get("updated")), jira_datetime(fields.get("created"))]
                + [comment.get("updatedAt") or comment.get("createdAt") for comment in comments]
                + [jira_datetime(file.get("created")) for file in files]
                + [link.get("createdAt") for link in links]
                + [jira_datetime(history.get("created")) for history in histories]
            ),
            "updatedBy": self._users.author(histories[-1].get("author"))[0] if histories and histories[-1].get("author") else created_by,
            **self._prepare_status(fields, histories, created_by),
            "type": plan.type_by_id.get(str((fields.get("issuetype") or {}).get("id")))
            or (self._catalog.issue_type(fields["issuetype"]) if fields.get("issuetype") else plan.default_type),
            "priority": priority_key(fields.get("priority")),
            "description": self._prepare_description(issue, plan, filenames) or None,
            "assignee": self._users.email(fields.get("assignee")),
            "followers": [e for e in self._users.emails(issue.get("watchers")) if e != self._users.email(fields.get("assignee"))],
            "votedBy": self._users.emails(issue.get("voters")),
            "tags": list(dict.fromkeys(fields.get("labels") or [])),
            "components": [plan.component_names.get(c["name"], c["name"]) for c in fields.get("components") or [] if c.get("name")] + (
                [plan.restricted_component] if fields.get("security") and plan.restricted_component else []
            ),
            "fixVersions": self._queue_versions(fields.get("fixVersions"), plan, "Fix Version/s"),
            "affectedVersions": self._queue_versions(fields.get("versions"), plan, "Affects Version/s"),
            "deadline": jira_date(fields.get("duedate")),
            "storyPoints": _number(fields.get(plan.story_points_field)) if plan.story_points_field else None,
            "originalEstimation": _milliseconds(fields.get("timeoriginalestimate")),
            "estimation": _milliseconds(fields.get("timeestimate"), zero=True),
            "spent": _milliseconds(fields.get("timespent")),
            "comments": comments,
            "attachments": [
                {"filename": file["local"], "createdAt": jira_datetime(file.get("created")), "createdBy": self._users.author(file.get("author"))[0]}
                for file in files
            ],
            "worklogs": self._prepare_worklogs(issue),
            "links": links,
            "boards": context.board_plan.boards_by_issue.get(issue["key"], []),
            "sprint": [] if plan.sprints_skipped else context.board_plan.sprints_by_issue.get(issue["key"], []),
            **self._prepare_local_fields(fields, plan, context),
        }
        failed_users = sorted(self._users.failed_in_issue())
        if failed_users:
            # an issue without some of its users is not written: a next run exports it whole
            raise Exception(
                f"users {', '.join(failed_users)} are not loaded: export again into the same directory or add "
                f"{failed_users[0]}:<e-mail> to configs/users.cfg"
            )
        for login in sorted(self._users.kept_mentions_in_issue()):
            self._fail(issue_key, f"{MENTION_FAILURE}{login}", "user is not loaded, the mention stays as is: export again into the same directory")
        for name, versions in self._issue.skipped_versions:
            self._fail(issue_key, f"field {name}", f"versions {', '.join(versions)} are not versions of the project, they are not exported")
        for local in empty_files:
            self._fail(issue_key, f"file {local}", "file is empty, Tracker does not accept empty files")
        if fields.get("security") and not plan.restricted_component:
            # the issue got its security level after the light pass: a next run gives it the restricted component
            raise Exception(
                f"issue has security level {fields['security'].get('name')}, the queue has no component for it yet: "
                "export again into the same directory"
            )
        os.makedirs(dump_path, exist_ok=True)
        self._download_attachments(files, dump_path, issue_key)
        dump_to_yaml(clean_empty(prepared_data), os.path.join(dump_path, "issue.yaml"))

    @staticmethod
    def _stored_files(issue: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Attachments with the name of their file in the dump and the names of empty files: Tracker rejects them."""
        files, empty = [], []
        for attachment in (issue.get("fields") or {}).get("attachment") or []:
            local = prepare_attachment_filename(attachment.get("filename") or "file", str(attachment.get("id")))
            if attachment.get("size") == 0:
                empty.append(local)
                continue
            files.append({**attachment, "local": local})
        return files, empty

    def _prepare_status(self, fields: Dict[str, Any], histories: List[Dict[str, Any]], created_by: Optional[str]) -> Dict[str, Any]:
        result: Dict[str, Any] = {"status": self._catalog.status(fields["status"]) if fields.get("status") else None}
        resolution = fields.get("resolution")
        if resolution:
            resolver = next(
                (h.get("author") for h in reversed(histories)
                 if any(item.get("field") == "resolution" and item.get("to") for item in h.get("items") or [])),
                None,
            )
            result.update({
                "resolution": self._catalog.resolution(resolution),
                "resolvedAt": jira_datetime(fields.get("resolutiondate")),
                "resolvedBy": self._users.author(resolver)[0] if resolver else created_by,
            })
        return result

    def _prepare_description(self, issue: Dict[str, Any], plan: QueuePlan, filenames: Dict[str, str]) -> str:
        """Description with the environment, the remote links and the values of the fields marked ``DUMP!``."""
        fields = issue.get("fields") or {}
        parts = [to_markdown(fields.get("description"), filenames, self._users.display_name)]
        if fields.get("environment"):
            parts.append(f"{ENVIRONMENT_TITLE}\n\n{to_markdown(fields['environment'], filenames, self._users.display_name)}")
        links_by_relation: Dict[str, List[Dict[str, str]]] = {}
        for remote in issue.get("remotelinks") or []:
            target = remote.get("object") or {}
            if target.get("url"):
                links_by_relation.setdefault(remote.get("relationship") or "", []).append(
                    {"url": target["url"], "title": target.get("title") or ""}
                )
        if links_by_relation:
            parts.append(links_block(links_by_relation))
        names = [f.get("name") for f in plan.dumped_fields]
        dumped = [
            (f.get("name") if names.count(f.get("name")) == 1 else f"{f.get('name')} ({f.get('id')})", display_value(fields.get(f.get("id")), plan.empty_values))
            for f in plan.dumped_fields
        ]
        dumped = [(name, value) for name, value in dumped if value]
        if dumped:
            parts.append(values_table(dumped))
        return "\n\n".join(part for part in parts if part)

    def _prepare_comments(self, issue: Dict[str, Any], filenames: Dict[str, str]) -> List[Dict[str, Any]]:
        """Comments of all visibility levels: Tracker shows a comment to everybody who sees the issue."""
        result = []
        created = jira_datetime((issue.get("fields") or {}).get("created"))
        for comment in sorted(issue.get("comments") or [], key=lambda c: (c.get("created") or "", str(c.get("id")))):
            text = to_markdown(comment.get("body"), filenames, self._users.display_name).strip()
            if not text:
                logger.warning(f"Comment {comment.get('id')} of {issue.get('key')} has no text, it is not exported")
                continue
            author, note = self._users.author(comment.get("author"))
            # the text of a comment is markdown
            note = escape_markdown(note) if note else note
            data = {
                "text": "\n\n".join(part for part in (INTERNAL_COMMENT_NOTE if is_internal(comment) else None, note, text) if part),
                "createdBy": author,
                "createdAt": latest_tracker_datetime([jira_datetime(comment.get("created")), created]),
            }
            if comment.get("updated") and comment.get("updated") != comment.get("created"):
                data["updatedBy"] = self._users.author(comment.get("updateAuthor") or comment.get("author"))[0]
                data["updatedAt"] = latest_tracker_datetime([jira_datetime(comment.get("updated")), created])
            result.append(data)
        return result

    def _prepare_worklogs(self, issue: Dict[str, Any]) -> List[Dict[str, Any]]:
        result = []
        for worklog in sorted(issue.get("worklogs") or [], key=lambda w: (w.get("started") or "", str(w.get("id")))):
            seconds = worklog.get("timeSpentSeconds") or 0
            if seconds <= 0:
                logger.warning(f"Work log {worklog.get('id')} of {issue.get('key')} has no duration, it is not exported")
                continue
            author, note = self._users.author(worklog.get("author"))
            start = jira_datetime(worklog.get("started"))
            result.append({
                "start": start,
                "duration": seconds * 1000,
                "comment": "\n".join(part for part in (note, worklog.get("comment")) if part),
                "createdAt": jira_datetime(worklog.get("created")) or start,
                "createdBy": author,
            })
        return result

    def _prepare_links(
        self, issue: Dict[str, Any], own_key: str, context: IssueContext, created_by: Optional[str],
        histories: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Links to issues of the export, each pair once. A link between issues is exported from the issue that is
        earlier in the export, or from the later one when the earlier issue is kept from a previous run without the
        link; the parent and the epic — from the child issue. The time and the author of a link come
        from the history of the issue, else the time is the later creation of the two issues."""
        fields = issue.get("fields") or {}
        added = self._link_history(histories)
        links: Dict[str, Dict[str, Any]] = {}

        def add(other_jira_key: Optional[str], relationship: str, always: bool = False) -> None:
            other_key = context.issue_keys.get(other_jira_key or "")
            if not other_key or other_key == own_key or other_key in links:
                return
            if not always and _key_order(other_key) < _key_order(own_key):
                # a kept issue is not written again: a link it does not have goes from this issue
                if other_jira_key not in context.kept or own_key in context.kept_links(other_key):
                    return
            timestamp, author = added.get(other_jira_key, (None, None))
            created = latest_tracker_datetime([jira_datetime(fields.get("created")), context.created_by_key.get(other_jira_key)])
            # Jira writes a link into the histories of both issues a moment apart: a link is not later than the last
            # change of the other issue, else the import rejects it
            # a kept issue is not written again: the link is not later than its change in the dump
            limit = context.kept_updated(other_key) if other_jira_key in context.kept else context.updated_by_key.get(other_jira_key)
            timestamp = earliest_tracker_datetime([timestamp, limit]) if timestamp else None
            links[other_key] = {
                "issue": other_key,
                "relationship": relationship,
                "createdAt": latest_tracker_datetime([timestamp, created]) if timestamp else created,
                "createdBy": self._users.author(author)[0] if author else created_by,
            }

        add((fields.get("parent") or {}).get("key"), SUBTASK, always=True)
        if context.plan.epic_link_field:
            add(fields.get(context.plan.epic_link_field), HAS_EPIC, always=True)
        own_relatives = context.relatives.get(issue["key"], set())
        for link in fields.get("issuelinks") or []:
            other = (link.get("outwardIssue") or link.get("inwardIssue") or {}).get("key")
            # Tracker keeps one link of a pair: the parent and the epic go from the child issue
            if other in own_relatives or issue["key"] in context.relatives.get(other, set()):
                continue
            type_name = ((link.get("type") or {}).get("name") or "").strip().lower()
            if link.get("outwardIssue"):
                add(link["outwardIssue"].get("key"), LINK_RELATIONSHIPS.get((type_name, "outward"), RELATES))
            elif link.get("inwardIssue"):
                add(link["inwardIssue"].get("key"), LINK_RELATIONSHIPS.get((type_name, "inward"), RELATES))
        return list(links.values())

    @staticmethod
    def _link_history(histories: List[Dict[str, Any]]) -> Dict[str, Tuple[Optional[str], Dict[str, Any]]]:
        """Jira key of a linked issue -> time and author of the latest addition of a link to it, the epic included."""
        result: Dict[str, Tuple[Optional[str], Dict[str, Any]]] = {}
        for history in histories:
            for item in history.get("items") or []:
                if item.get("field") in ("Link", "Epic Link", "Epic Child") and item.get("to"):
                    target = item["to"]
                    if not re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", target or ""):
                        target = item.get("toString") or ""
                    result[target] = (jira_datetime(history.get("created")), history.get("author") or {})
        return result

    def _queue_versions(self, versions: Optional[List[Dict[str, Any]]], plan: QueuePlan, name: str) -> List[str]:
        """Names of versions of the queue; a version of another project (of a moved issue) is skipped and reported."""
        names = [v.get("name") for v in versions or [] if v.get("name")]
        foreign = [n for n in names if n not in plan.version_names]
        if foreign:
            self._issue.skipped_versions.append((name, foreign))
        return [n for n in names if n in plan.version_names]

    def _prepare_local_fields(self, fields: Dict[str, Any], plan: QueuePlan, context: IssueContext) -> Dict[str, Any]:
        result = {}
        for field_id, local_field in plan.fields.items():
            skipped: List[str] = []
            value = field_value(local_field, fields.get(field_id), self._users, context.queue_by_project, plan.empty_values, skipped)
            if skipped:
                self._issue.skipped_versions.append((local_field.name, skipped))
            if value not in (None, "", []):
                # a global field of Tracker goes by its key, a local one — with the prefix of the importer
                result[local_field.key if local_field.is_global else f"local_{local_field.key}"] = value
        return result

    def _download_attachments(self, files: List[Dict[str, Any]], issue_path: str, issue_key: str) -> None:
        if not files:
            return
        attachments_path = os.path.join(issue_path, "attachments")
        os.makedirs(attachments_path, exist_ok=True)
        for file in files:
            file_path = os.path.join(attachments_path, file["local"])
            size = file.get("size")
            # a file of a previous run is kept when its size matches the size in Jira
            if size is not None and os.path.isfile(file_path):
                if os.path.getsize(file_path) == size:
                    continue
                os.remove(file_path)
            try:
                url = self._client.attachment_url(file.get("id"), file.get("filename") or "file")
                self._client.download_file(url, file_path, expected_size=size)
            except (DownloadError, OSError) as exc:
                logger.error(f"Failed to download {file['local']} of {issue_key}: {exc}")
                self._fail(issue_key, f"file {file['local']}", str(exc))


def _number(value: Any) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _milliseconds(seconds: Any, zero: bool = False) -> Optional[int]:
    """Milliseconds of a Jira time in seconds; zero is kept if `zero`: the remaining estimate of a finished work is
    zero."""
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 0 or (seconds == 0 and not zero):
        return None
    return seconds * 1000


def _without_apostrophes(name: str) -> str:
    """An apostrophe does not split words of a key: «Won't Do» -> ``wontDo``."""
    return re.sub(r"['’]", "", name)


def _key_order(issue_key: str) -> Tuple[str, int]:
    queue, _, number = issue_key.rpartition("-")
    return queue, int(number) if number.isdigit() else 0
