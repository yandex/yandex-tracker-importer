import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from .jira_client import JiraApiError, SimpleJiraClient

logger = logging.getLogger(__name__)

API = "rest/api/2"
AGILE = "rest/agile/1.0"
# internal APIs of the project settings pages: the public API of Jira Server gives no transitions of a workflow
WORKFLOW_DESIGNER = "rest/workflowDesigner/1.0/workflows"
PROJECT_CONFIG = "rest/projectconfig/latest"

# missing numbers of a project are probed up to this many numbers after the last visible issue
HIDDEN_TAIL_PROBES = 50
# numbers of the issues probed at once
HIDDEN_PROBE_CHUNK = 500
# issues with the history are heavy: a smaller page keeps the memory of the export low
ISSUE_PAGE_SIZE = 50
# attempts of the light pass while the issues of a project change
INDEX_ATTEMPTS = 3
# system fields of the light pass
INDEX_FIELDS = ["created", "updated", "parent", "security"]


def option_values(value: Any) -> List[str]:
    """Values of a list field: options, both levels of a cascading list."""
    values = value if isinstance(value, list) else [value]
    result = []
    for item in values:
        if isinstance(item, dict) and isinstance(item.get("value"), str):
            result.append(item["value"])
            child = item.get("child")
            if isinstance(child, dict) and isinstance(child.get("value"), str):
                result.append(child["value"])
    return result


class JiraDataFetcher:
    """Reads projects, issues and boards from the Jira REST API.

    Issues of a project come from the search with all fields and the history; comments, work logs, watchers, voters
    and remote links of an issue are fetched with requests per issue, parallelised over a thread pool.
    """

    def __init__(self, client: SimpleJiraClient, max_workers: Optional[int] = None, issue_filter: Optional[str] = None):
        """`issue_filter` is a JQL condition of the issues of every project: `configs/filter.cfg`."""
        self._client = client
        self._issue_filter = issue_filter
        self._max_workers = max_workers or os.cpu_count()
        self._current_user: Optional[Dict[str, Any]] = None
        self._users: Dict[str, Optional[Dict[str, Any]]] = {}
        # login -> the user is a customer of Service Desk
        self._customers: Dict[str, bool] = {}
        self._customer_emails: Dict[str, str] = {}
        self._users_lock = threading.Lock()
        self._workflows: Dict[str, Optional[Dict[str, Any]]] = {}
        self._permission_schemes: Dict[str, Dict[str, Any]] = {}
        self.fields: List[Dict[str, Any]] = []
        self.link_types: List[Dict[str, Any]] = []
        self.priorities: List[Dict[str, Any]] = []
        self.resolutions: List[Dict[str, Any]] = []
        self.configuration: Dict[str, Any] = {}
        # boards of a project or a board are not loaded in this run
        self.boards_failed = False
        # reference data that is not loaded: workflows, boards, permissions
        self.failed_reference_data: List[str] = []

    # -- reference data -------------------------------------------------------

    def preload_reference_data(self) -> None:
        self._current_user = self._client.get(f"{API}/myself", params={"expand": "groups"})
        if not self._current_user or not self._current_user.get("name"):
            raise Exception("Failed to fetch the account of the export")
        self.fields = self._client.get(f"{API}/field") or []
        self.priorities = self._client.get(f"{API}/priority") or []
        self.resolutions = self._client.get(f"{API}/resolution") or []
        self.link_types = (self._client.get(f"{API}/issueLinkType") or {}).get("issueLinkTypes") or []
        # voting, watching and issue linking may be turned off: the API answers 404 or 403 for them
        self.configuration = self._client.get(f"{API}/configuration") or {}

    @property
    def current_user(self) -> Dict[str, Any]:
        return self._current_user or {}

    def current_user_groups(self) -> List[str]:
        return [group.get("name") for group in (self.current_user.get("groups") or {}).get("items") or [] if group.get("name")]

    def is_customer(self, name: str) -> Tuple[bool, bool]:
        """Whether a user is a customer of Service Desk — a user without access to any application of Jira, a former
        employee looks the same — and whether the request failed. A result is cached; a failed request is not."""
        with self._users_lock:
            if name in self._customers:
                return self._customers[name], False
        try:
            user = self._client.get(f"{API}/user", params={"username": name, "expand": "applicationRoles"}) or {}
        except Exception as exc:
            if not (isinstance(exc, JiraApiError) and exc.status_code == 404):
                logger.warning(f"Failed to fetch applications of user {name}: {exc}")
                return False, True
            user = None
        customer = user is not None and not (user.get("applicationRoles") or {}).get("items")
        with self._users_lock:
            self._customers[name] = customer
            if user is not None:
                self._customer_emails[name] = user.get("emailAddress") or ""
        return customer, False

    def customer_email(self, name: str) -> str:
        """E-mail of a user checked by `is_customer`: the same answer of the API."""
        with self._users_lock:
            return self._customer_emails.get(name, "")

    def user_lookup(self, name: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """A user by login and whether the request failed. A found or missing user is cached; a failed request is not:
        the user is requested again."""
        with self._users_lock:
            if name in self._users:
                return self._users[name], False
        try:
            user = self._client.get(f"{API}/user", params={"username": name})
        except Exception as exc:
            if not (isinstance(exc, JiraApiError) and exc.status_code == 404):
                logger.warning(f"Failed to fetch user {name}: {exc}")
                return None, True
            user = None
        with self._users_lock:
            self._users[name] = user
        return user, False

    # -- projects -------------------------------------------------------------

    def fetch_project(self, project_key: str) -> Dict[str, Any]:
        try:
            return self._client.get(f"{API}/project/{project_key}", params={"expand": "description,lead,issueTypes,url"})
        except JiraApiError as exc:
            if exc.status_code == 404:
                raise Exception(f"Project {project_key} is not found or is not visible to the account of the export") from None
            raise

    def can_browse(self, project_key: str) -> bool:
        """The account of the export sees the issues of a project; an administrator of Jira sees projects without it."""
        permissions = (self._client.get(f"{API}/mypermissions", params={"projectKey": project_key}) or {}).get("permissions") or {}
        browse = permissions.get("BROWSE_PROJECTS") or permissions.get("BROWSE") or {}
        return bool(browse.get("havePermission"))

    def fetch_project_statuses(self, project_key: str) -> List[Dict[str, Any]]:
        """Issue types of a project with the statuses of their workflows."""
        return self._client.get(f"{API}/project/{project_key}/statuses") or []

    def fetch_components(self, project_key: str) -> List[Dict[str, Any]]:
        return self._client.get(f"{API}/project/{project_key}/components") or []

    def fetch_versions(self, project_key: str) -> List[Dict[str, Any]]:
        return self._client.get(f"{API}/project/{project_key}/versions") or []

    def fetch_roles(self, project_key: str) -> List[Dict[str, Any]]:
        """Project roles with their actors: users and groups."""
        roles = self._client.get(f"{API}/project/{project_key}/role") or {}
        result = []
        for url in roles.values():
            role_id = str(url).rstrip("/").rsplit("/", 1)[-1]
            result.append(self._client.get(f"{API}/project/{project_key}/role/{role_id}"))
        return result

    def fetch_permission_scheme(self, project_key: str) -> Optional[Dict[str, Any]]:
        """Permission scheme of a project with its grants. A scheme that is not loaded fails the project: a queue
        without permissions gets the permissions of Tracker by default, open to all users."""
        try:
            scheme_id = str((self._client.get(f"{API}/project/{project_key}/permissionscheme") or {}).get("id"))
            if scheme_id not in self._permission_schemes:
                scheme = self._client.get(
                    f"{API}/permissionscheme/{scheme_id}", params={"expand": "permissions,user,group,projectRole"}
                )
                if not isinstance(scheme, dict) or "permissions" not in scheme:
                    raise Exception(f"permission scheme {scheme_id} has no permissions in the response")
                self._permission_schemes[scheme_id] = scheme
            return self._permission_schemes[scheme_id]
        except Exception as exc:
            logger.exception(f"Failed to fetch the permission scheme of project {project_key}")
            raise Exception(f"permissions of the project are not loaded: {exc}: export again into the same directory") from exc

    def fetch_field_options(self, project_key: str) -> Dict[str, List[Dict[str, Any]]]:
        """Allowed values of the fields of a project by field id, over all its issue types. Jira 9 and later give
        the form of creating an issue only per issue type."""
        try:
            meta = self._client.get(
                f"{API}/issue/createmeta", params={"projectKeys": project_key, "expand": "projects.issuetypes.fields"}
            ) or {}
            fields_by_type = [
                (issue_type.get("fields") or {}).items()
                for project in meta.get("projects") or [] for issue_type in project.get("issuetypes") or []
            ]
        except JiraApiError as exc:
            if exc.status_code != 404:
                raise
            types = self._client.get_pages(f"{API}/issue/createmeta/{project_key}/issuetypes", "values")
            fields_by_type = [
                ((field.get("fieldId"), field) for field in self._client.get_pages(
                    f"{API}/issue/createmeta/{project_key}/issuetypes/{issue_type['id']}", "values"
                ))
                for issue_type in types
            ]
        options: Dict[str, List[Dict[str, Any]]] = {}
        for fields in fields_by_type:
            for field_id, field in fields:
                known = {str(value.get("id")) for value in options.get(field_id, [])}
                for value in field.get("allowedValues") or []:
                    if isinstance(value, dict) and str(value.get("id")) not in known:
                        options.setdefault(field_id, []).append(value)
                        known.add(str(value.get("id")))
        return options

    # -- workflows ------------------------------------------------------------

    def fetch_workflow_scheme(self, project_key: str) -> Optional[Dict[str, Any]]:
        """Workflows of a project by issue type: ``mappings`` with ``name``, ``issueTypes`` and ``default`` for the
        workflow of the issue types without their own."""
        try:
            return self._client.get(f"{PROJECT_CONFIG}/workflowscheme/{project_key}")
        except Exception as exc:
            logger.exception(f"Failed to fetch the workflow scheme of project {project_key}")
            self.failed_reference_data.append(
                f"workflow scheme of project {project_key} is not loaded, the queue gets transitions between all statuses: {exc}"
            )
            return None

    def fetch_workflow(self, name: str) -> Optional[Dict[str, Any]]:
        """Statuses and transitions of a workflow: ``statuses`` and ``transitions`` of its layout; None when it is not
        loaded."""
        if name not in self._workflows:
            try:
                self._workflows[name] = (self._client.get(WORKFLOW_DESIGNER, params={"name": name}) or {}).get("layout")
            except Exception as exc:
                logger.exception(f"Failed to fetch workflow {name}")
                self.failed_reference_data.append(
                    f"workflow {name} is not loaded, its queues get transitions between all statuses: {exc}"
                )
                self._workflows[name] = None
        return self._workflows[name]

    # -- issues ---------------------------------------------------------------

    def fetch_issue_index(self, project_key: str) -> Tuple[List[Dict[str, Any]], bool]:
        """Issues of a project with the key, the creation time, the parent, the epic, the security level and the custom fields: a light
        pass over all issues before the export of their data. ``used`` are the ids of the custom fields with a value,
        ``values`` — the values of list fields by field id. The pass is repeated while the number of issues changes
        between its pages; the flag is False when it did not settle."""
        custom_ids = [f["id"] for f in self.fields if f.get("custom") and f.get("id")]
        epic_ids = {f["id"] for f in self.fields if ((f.get("schema") or {}).get("custom") or "").endswith(":gh-epic-link")}
        body = {"jql": self._project_jql(project_key), "fields": INDEX_FIELDS + custom_ids}
        for _ in range(INDEX_ATTEMPTS):
            records: Dict[str, Dict[str, Any]] = {}
            totals = set()
            start = 0
            while True:
                page = self._client.search_page(body, start=start)
                issues = page.get("issues") or []
                totals.add(page.get("total"))
                for issue in issues:
                    records[issue["id"]] = self._index_record(issue, epic_ids)
                start += len(issues)
                if not issues or start >= (page.get("total") or 0):
                    break
            if len(totals) == 1 and len(records) == next(iter(totals)):
                return list(records.values()), True
            logger.warning(f"Issues of project {project_key} changed during the light pass")
        return list(records.values()), False

    def _project_jql(self, project_key: str, filtered: bool = True) -> str:
        condition = f'project = "{project_key}"'
        if filtered and self._issue_filter:
            condition += f" AND ({self._issue_filter})"
        return f"{condition} ORDER BY key ASC"

    def visible_numbers(self, project_key: str) -> List[int]:
        """Numbers of all issues of a project the account sees, the filter aside: an issue the filter leaves out is not
        hidden. A light search of keys only."""
        body = {"jql": self._project_jql(project_key, filtered=False), "fields": ["key"]}
        numbers: List[int] = []
        while True:
            page = self._client.search_page(body, start=len(numbers))
            issues = page.get("issues") or []
            numbers += [int(n) for n in (issue["key"].rpartition("-")[2] for issue in issues) if n.isdigit()]
            if not issues or len(numbers) >= (page.get("total") or 0):
                return numbers

    @property
    def issue_filter(self) -> Optional[str]:
        return self._issue_filter

    @staticmethod
    def _index_record(issue: Dict[str, Any], epic_ids: Set[str]) -> Dict[str, Any]:
        fields = issue.get("fields") or {}
        custom = {k: v for k, v in fields.items() if k not in INDEX_FIELDS and v not in (None, "", [], {})}
        return {
            "id": issue["id"],
            "key": issue["key"],
            "created": fields.get("created"),
            "updated": fields.get("updated"),
            "parent": (fields.get("parent") or {}).get("key"),
            "restricted": bool(fields.get("security")),
            "epic": next((v for k, v in custom.items() if k in epic_ids and isinstance(v, str)), None),
            "used": set(custom),
            "values": {k: option_values(v) for k, v in custom.items() if option_values(v)},
        }

    def iter_issues(self, project_key: str, records: List[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
        """Issues of the light pass with all fields and the history of changes, by pages of ids. An issue deleted,
        hidden or moved to another project since the light pass is not given."""
        ids = [record["id"] for record in records]
        for start in range(0, len(ids), ISSUE_PAGE_SIZE):
            chunk = ids[start:start + ISSUE_PAGE_SIZE]
            body = {"jql": f"id in ({', '.join(chunk)}) ORDER BY key ASC", "fields": ["*all"], "expand": ["changelog"]}
            try:
                issues = []
                # the server may give fewer issues than asked: the chunk is read up to its total
                while True:
                    page = self._client.search_page(body, start=len(issues), page_size=len(chunk))
                    part = page.get("issues") or []
                    issues += part
                    if not part or len(issues) >= (page.get("total") or 0):
                        break
            except JiraApiError as exc:
                # an id that no longer exists fails the whole search: the issues are read one by one
                if exc.status_code != 400:
                    raise
                issues = [issue for issue in map(self._issue_by_id, chunk) if issue]
            for issue in issues:
                if issue.get("key", "").rpartition("-")[0] == project_key:
                    yield issue

    def _issue_by_id(self, issue_id: str) -> Optional[Dict[str, Any]]:
        try:
            return self._client.get(f"{API}/issue/{issue_id}", params={"fields": "*all", "expand": "changelog"})
        except JiraApiError as exc:
            if exc.status_code in (403, 404):
                return None
            raise

    def issue_state(self, issue_key: str) -> str:
        """Why an issue of the light pass is not exported: deleted, hidden from the account or moved."""
        try:
            issue = self._client.get(f"{API}/issue/{issue_key}", params={"fields": "project"}) or {}
        except JiraApiError as exc:
            return {403: "hidden from the account of the export", 404: "deleted"}.get(exc.status_code, str(exc))
        except Exception as exc:
            return f"not checked ({exc})"
        if issue.get("key") and issue["key"] != issue_key:
            return f"moved to {issue['key']}"
        return "not given by the search"

    def find_hidden_issues(self, project_key: str, visible_numbers: List[int]) -> Tuple[List[str], List[str]]:
        """Keys of issues of a project the account of the export does not see and keys that are not checked: the API
        answers 403 for a hidden issue and 404 for a deleted one. Missing numbers below the last visible issue and a few
        numbers after it are probed."""
        last = max(visible_numbers, default=0)
        visible = set(visible_numbers)
        candidates = [n for n in range(1, last + HIDDEN_TAIL_PROBES + 1) if n not in visible]

        def probe(number: int) -> Tuple[str, Optional[str]]:
            key = f"{project_key}-{number}"
            try:
                # a visible issue is not hidden; a moved one answers by its old key with its new key
                self._client.get(f"{API}/issue/{key}", params={"fields": "project"})
                return key, None
            except JiraApiError as exc:
                if exc.status_code in (403, 404):
                    return key, "hidden" if exc.status_code == 403 else None
                logger.warning(f"Failed to check issue {key}: {exc}")
                return key, "unchecked"
            except Exception:
                logger.exception(f"Failed to check issue {key}")
                return key, "unchecked"

        hidden: List[str] = []
        unchecked: List[str] = []
        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            # numbers go by chunks: a project with many deleted issues does not queue a task per number at once
            for start in range(0, len(candidates), HIDDEN_PROBE_CHUNK):
                for key, state in executor.map(probe, candidates[start:start + HIDDEN_PROBE_CHUNK]):
                    if state == "hidden":
                        hidden.append(key)
                    elif state == "unchecked":
                        unchecked.append(key)
        return hidden, unchecked

    def fetch_issue_details(self, issues: List[Dict[str, Any]]) -> None:
        """Sets ``comments``, ``worklogs``, ``watchers``, ``voters`` and ``remotelinks`` of every issue; a collection
        that is not loaded is None."""
        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            list(executor.map(self._issue_details, issues))

    def _issue_details(self, issue: Dict[str, Any]) -> None:
        key = issue["key"]
        configuration = self.configuration
        issue["comments"] = self._collection(key, "comments", lambda: list(
            # properties tell the internal comments of Service Desk
            self._client.get_pages(f"{API}/issue/{key}/comment", "comments", params={"expand": "properties"})
        ))
        issue["worklogs"] = self._collection(key, "work logs", lambda: list(
            self._client.get_pages(f"{API}/issue/{key}/worklog", "worklogs")
        ))
        issue["watchers"] = self._collection(key, "watchers", lambda: (
            self._client.get(f"{API}/issue/{key}/watchers") or {}
        ).get("watchers") or []) if configuration.get("watchingEnabled", True) else []
        issue["voters"] = self._collection(key, "voters", lambda: (
            self._client.get(f"{API}/issue/{key}/votes") or {}
        ).get("voters") or []) if configuration.get("votingEnabled", True) else []
        issue["remotelinks"] = self._collection(
            key, "remote links", lambda: self._client.get(f"{API}/issue/{key}/remotelink") or [],
        ) if configuration.get("issueLinkingEnabled", True) else []

    @staticmethod
    def _collection(issue_key: str, name: str, load) -> Optional[List[Any]]:
        try:
            return load()
        except Exception:
            logger.exception(f"Failed to fetch {name} of issue {issue_key}")
            return None

    # -- boards ---------------------------------------------------------------

    def fetch_boards(self, project_keys: List[str]) -> List[Dict[str, Any]]:
        """Agile boards of the projects with their configuration, sprints and issues: a board has the keys of the
        projects of the export it shows in ``projectKeys`` and the keys of all its issues in ``issueKeys``, a sprint —
        the keys of its issues in ``issueKeys``. A board that is not loaded is skipped and reported."""
        boards: Dict[int, Dict[str, Any]] = {}
        for project_key in project_keys:
            try:
                for board in self._client.get_pages(f"{AGILE}/board", "values", params={"projectKeyOrId": project_key}):
                    boards.setdefault(board["id"], {**board, "projectKeys": []})["projectKeys"].append(project_key)
            except Exception as exc:
                if isinstance(exc, JiraApiError) and exc.status_code == 404:
                    logger.warning(f"Jira gives no boards: {exc}")
                    return []
                logger.exception(f"Failed to fetch boards of project {project_key}")
                self.boards_failed = True
                self.failed_reference_data.append(f"boards of project {project_key} are not loaded: {exc}")
        result = []
        for board in boards.values():
            try:
                board["configuration"] = self._client.get(f"{AGILE}/board/{board['id']}/configuration") or {}
                board["issueKeys"] = [
                    issue["key"] for issue in self._client.get_pages(
                        f"{AGILE}/board/{board['id']}/issue", "issues", params={"fields": "key"}
                    )
                ]
                board["sprints"] = []
                if board.get("type") == "scrum":
                    board["sprints"] = list(self._client.get_pages(f"{AGILE}/board/{board['id']}/sprint", "values"))
                for sprint in board["sprints"]:
                    sprint["issueKeys"] = [
                        issue["key"] for issue in self._client.get_pages(
                            f"{AGILE}/sprint/{sprint['id']}/issue", "issues", params={"fields": "key"}
                        )
                    ]
                board["filter"] = self._board_filter(board)
            except Exception as exc:
                logger.exception(f"Failed to fetch board {board.get('name')}")
                self.boards_failed = True
                self.failed_reference_data.append(f"board {board.get('name')} is not loaded: {exc}")
                continue
            result.append(board)
        return result

    def _board_filter(self, board: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The saved filter of a board; None when it is not shared with the account of the export."""
        filter_id = (board["configuration"].get("filter") or {}).get("id")
        if not filter_id:
            return None
        try:
            return self._client.get(f"{API}/filter/{filter_id}")
        except JiraApiError as exc:
            logger.warning(f"Filter of board {board.get('name')} is not loaded, the board gets no rule of adding issues: {exc}")
            return None
