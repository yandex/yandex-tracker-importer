import contextlib
import csv
import hashlib
import json
import logging
import os
import re
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

import yaml

from .dump_results import ProjectDumpError, ProjectDumpResult, ProjectDumpSuccess
from .dumpers import (
    BoardDumper,
    BoardPlan,
    Catalog,
    FieldRules,
    IssueContext,
    IssueDumper,
    MENTION_FAILURE,
    QueueDumper,
    GLOBAL_FIELD_PREFIX,
    QueuePlan,
    RESTRICTED_COMPONENT_NAME,
    SENDER_EMAIL_FIELD,
    SERVICE_DESK_TYPE,
    SENDER_FIELD,
    UserResolver,
    board_id,
    is_user_actor,
    local_field_schema,
    prepare_global_field,
    value_text,
)
from .fetcher import JiraDataFetcher
from .jira_client import SimpleJiraClient
from .utils import NameAllocator, clean_empty, dump_to_yaml, jira_datetime, normalize_name

logger = logging.getLogger(__name__)


def check_queue_keys(projects_mapper: Dict[str, str]) -> None:
    """Rejects a queue key that Tracker does not accept and a queue key of several projects, ignoring case."""
    invalid = [key for key in projects_mapper.values() if not re.fullmatch(r"[A-Za-z]{1,15}", key)]
    if invalid:
        raise ValueError(f"projects.cfg: a queue key is up to 15 Latin letters: {', '.join(invalid)}")
    projects_by_key: Dict[str, List[str]] = defaultdict(list)
    for project_key, queue_key in projects_mapper.items():
        projects_by_key[queue_key.upper()].append(project_key)
    repeated = {key: refs for key, refs in projects_by_key.items() if len(refs) > 1}
    if repeated:
        raise ValueError(
            "projects.cfg: one queue key for several projects: "
            + "; ".join(f"{key} — {', '.join(refs)}" for key, refs in sorted(repeated.items()))
        )


def issue_number(jira_key: str) -> Optional[int]:
    number = jira_key.rpartition("-")[2]
    return int(number) if number.isdigit() else None


@dataclass
class LoadedProject:
    project: Dict[str, Any]
    queue_key: str
    components: List[Dict[str, Any]]
    versions: List[Dict[str, Any]]
    roles: List[Dict[str, Any]]
    permission_scheme: Optional[Dict[str, Any]]
    statuses: List[Dict[str, Any]]
    workflow_scheme: Optional[Dict[str, Any]]
    options: Dict[str, List[Dict[str, Any]]]
    # light records of the issues: key, creation time, ids of the fields with a value
    index: List[Dict[str, Any]]
    plan: Optional[QueuePlan] = None
    warnings: List[str] = field(default_factory=list)
    # keys of the issues hidden from the account or not checked; warnings of roles without the account
    hidden_keys: List[str] = field(default_factory=list)
    role_warnings: List[str] = field(default_factory=list)
    queue_data: Dict[str, Any] = field(default_factory=dict)


class JiraDumper:
    def __init__(
        self,
        client: SimpleJiraClient,
        projects_mapper: Dict[str, str],
        users_mapping: Dict[str, str],
        field_rules: FieldRules,
        data_path: str,
        max_workers: Optional[int] = None,
        issue_filter: Optional[str] = None,
    ):
        self._data_path = data_path
        # issues written by previous runs: Tracker key -> signature of the run and problems of the issue
        self._state_path = os.path.join(os.path.dirname(os.path.abspath(data_path)), "state", "issues.cfg")
        self._state = load_issue_state(self._state_path)
        self._state_lock = threading.Lock()
        self._catalog_path = os.path.join(os.path.dirname(self._state_path), "catalog.cfg")
        # signature of the run by project key
        self._signatures: Dict[str, str] = {}
        self._users_mapping = users_mapping
        self._field_rules = field_rules
        self._kept_issues: Dict[str, Tuple[Set[str], Optional[str]]] = {}
        # rows of info/service_desk_customers.csv
        self.listed_customers = 0
        # boards of this run that failed to prepare
        self._failed_boards: Set[str] = set()
        # field id -> key and name of a global field of Tracker
        self._global_keys: Dict[str, Tuple[str, str]] = {}
        self._kept_links_lock = threading.Lock()
        self._projects_mapper = projects_mapper
        check_queue_keys(projects_mapper)
        self._max_workers = max_workers or os.cpu_count()

        self._fetcher = JiraDataFetcher(client, max_workers, issue_filter)
        self._fetcher.preload_reference_data()
        self._users = UserResolver(self._fetcher, users_mapping)
        self._users.begin_issue()
        owner = self._users.owner
        owner_failed = self._users.failed_in_issue()
        self._users.end_issue()
        if not owner:
            login = self._fetcher.current_user.get("name")
            if owner_failed:
                raise ValueError(f"The account of the export {login} is not loaded: check that Jira is available")
            raise ValueError(f"The account of the export {login} has no e-mail: add {login}:<e-mail> to configs/users.cfg")

        self._catalog_lock = threading.Lock()
        self._catalog = Catalog(load_issue_state(self._catalog_path), self._persist_catalog_item)
        self._queue_dumper = QueueDumper(self._catalog, self._fetcher, field_rules)
        self._board_dumper = BoardDumper(self._catalog)
        self._issue_dumper = IssueDumper(client, self._users, self._catalog)

    @property
    def failed_items(self) -> List[Tuple[str, str, str]]:
        return self._issue_dumper.failed_items

    @property
    def unknown_users(self) -> Set[str]:
        return self._users.unknown_users

    @property
    def customers(self) -> int:
        """Number of rows of `info/service_desk_customers.csv` after the run."""
        return self.listed_customers

    @property
    def failed_reference_data(self) -> List[str]:
        return self._fetcher.failed_reference_data

    def dump(self) -> Iterator[ProjectDumpResult]:
        # all projects are loaded and planned first: an issue links issues of other projects, a board shows several
        # projects
        loaded: Dict[str, Any] = {}
        # problems found in a project before its queue failed stay in the summary
        failed_warnings: Dict[str, List[str]] = {}
        for project_key, queue_key in self._projects_mapper.items():
            warnings: List[str] = []
            try:
                loaded[project_key] = self._load_project(project_key, queue_key, warnings)
            except Exception as exc:
                logger.exception(f"Failed to load project {project_key}")
                failed_warnings[project_key] = warnings
                loaded[project_key] = exc
        projects = {key: value for key, value in loaded.items() if isinstance(value, LoadedProject)}
        boards = self._fetcher.fetch_boards(list(projects))
        self._global_keys = self._allocate_global_keys(projects)
        for project_key, value in list(projects.items()):
            try:
                value.plan = self._plan_project(value, boards)
            except Exception as exc:
                logger.exception(f"Failed to plan project {project_key}")
                failed_warnings[project_key] = value.warnings
                loaded[project_key] = exc
                del projects[project_key]
        for project_key, value in list(projects.items()):
            try:
                self._users.begin_issue(value.plan.service_desk)
                known_warnings = len(value.plan.warnings)
                try:
                    value.queue_data = self._queue_dumper.prepare(
                        value.project, value.plan, self._users, value.components, value.versions, value.roles,
                        value.permission_scheme, value.statuses, value.workflow_scheme,
                    )
                    failed = sorted(self._users.failed_in_issue())
                finally:
                    self._users.end_issue()
                    # grants that are not exported
                    value.warnings.extend(value.plan.warnings[known_warnings:])
                if failed:
                    # a queue without some of its users (lead, team, access) is not written: a next run exports it
                    raise Exception(
                        f"users {', '.join(failed)} are not loaded: export again into the same directory or add "
                        f"{failed[0]}:<e-mail> to configs/users.cfg"
                    )
            except Exception as exc:
                logger.exception(f"Failed to prepare queue of project {project_key}")
                failed_warnings[project_key] = value.warnings
                loaded[project_key] = exc
                del projects[project_key]
        issue_keys = {
            record["key"]: f"{value.queue_key}-{issue_number(record['key'])}"
            for value in projects.values() for record in value.index if issue_number(record["key"]) is not None
        }
        created_by_key = {record["key"]: jira_datetime(record.get("created")) for value in projects.values() for record in value.index}
        updated_raw = {record["key"]: record.get("updated") for value in projects.values() for record in value.index}
        updated_by_key = {key: jira_datetime(value) for key, value in updated_raw.items()}
        queue_by_project = {key: value.queue_key for key, value in projects.items()}
        # the epic is a relative only while its link is exported: else a usual link to the epic goes as is
        relatives = {
            record["key"]: {
                key for key in (record.get("parent"), record.get("epic") if value.plan.epic_link_field else None) if key
            }
            for value in projects.values() for record in value.index
        }
        board_plan = self._plan_boards(boards, projects, issue_keys)
        self._signatures = self._run_signatures(projects)
        kept = {
            record["key"] for value in projects.values() for record in value.index
            if record["key"] in issue_keys and self._is_complete(
                os.path.join(self._data_path, "queues", value.queue_key, issue_keys[record["key"]]), record,
                value.plan, board_plan, self._signatures[value.project["key"]], issue_keys,
            )
        }
        unknown_rules = self._field_rules.unknown(self._fetcher.fields + [SENDER_FIELD, SENDER_EMAIL_FIELD])
        if unknown_rules:
            self._fetcher.failed_reference_data.append(
                f"configs/fields.cfg: no custom field {', '.join(unknown_rules)}"
            )
        conflicts = self._field_rules.conflicts(self._fetcher.fields)
        if conflicts:
            self._fetcher.failed_reference_data.append(
                f"configs/fields.cfg: fields {', '.join(conflicts)} have rules by id and by name, the rule by id applies"
            )

        for project_key, value in loaded.items():
            if isinstance(value, Exception):
                yield ProjectDumpError(project_key, value, failed_warnings.get(project_key, []))
                continue
            context = IssueContext(
                value.plan, signature=self._signatures[project_key], issue_keys=issue_keys, created_by_key=created_by_key,
                queue_by_project=queue_by_project, board_plan=board_plan, relatives=relatives, kept=kept,
                kept_links=lambda key: self._read_kept_issue(key)[0], kept_updated=lambda key: self._read_kept_issue(key)[1],
                updated_by_key=updated_by_key, updated_raw=updated_raw,
            )
            result = self._dump_project(value, context)
            # an interrupted run keeps the customers of the projects it exported
            self._save_customers()
            yield result
        # a project that failed before its boards were loaded keeps the boards of a previous run
        self._dump_reference_files(
            board_plan, keep_boards=len(projects) < len(self._projects_mapper), plans=[value.plan for value in projects.values()],
        )
        self._save_catalog()
        self._save_customers()

    def _run_signatures(self, projects: Dict[str, "LoadedProject"]) -> Dict[str, str]:
        """Everything the data of an issue depends on besides the issue itself, by project: an issue of a previous run
        is kept only when that run had the same signature of its project. Common part: the projects and their queues,
        boards loaded, issues hidden from the account or not checked in all projects (links refer to them), rules of
        fields, e-mails of users, the filter of issues. Part of a project: objects of its queue issues refer to (components, versions, local
        fields, roles of fields, issue types), its roles without the account. Boards and sprints of an issue are compared
        by the issue itself."""
        common = {
            "projects": {key: value.queue_key for key, value in sorted(projects.items())},
            "boards": "failed" if self._fetcher.boards_failed else "loaded",
            "hidden": {key: value.hidden_keys for key, value in sorted(projects.items())},
            "fields": self._field_rules.rules,
            "empty values": self._field_rules.empty_values,
            "users": self._users_mapping,
            "filter": self._fetcher.issue_filter,
        }
        result = {}
        for key, value in projects.items():
            data = {"common": common, "queue": issue_references(value), "roles": sorted(value.role_warnings)}
            result[key] = hashlib.sha1(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        return result

    def _read_kept_issue(self, tracker_key: str) -> Tuple[Set[str], Optional[str]]:
        """Tracker keys of the issues a kept issue links to and its ``updatedAt`` in the dump."""
        with self._kept_links_lock:
            if tracker_key not in self._kept_issues:
                queue = tracker_key.rpartition("-")[0]
                links: Set[str] = set()
                updated = None
                try:
                    with open(os.path.join(self._data_path, "queues", queue, tracker_key, "issue.yaml"), encoding="utf-8") as f:
                        data = yaml.safe_load(f) or {}
                    links = {link.get("issue") for link in data.get("links") or [] if isinstance(link, dict)}
                    updated = data.get("updatedAt")
                except (OSError, yaml.YAMLError):
                    pass
                self._kept_issues[tracker_key] = (links, updated)
            return self._kept_issues[tracker_key]

    def _persist_catalog_item(self, name: str, item: Dict[str, str]) -> None:
        with self._catalog_lock:
            append_line(self._catalog_path, f"{name}:{json.dumps(item, ensure_ascii=False)}")

    def _allocate_global_keys(self, projects: Dict[str, "LoadedProject"]) -> Dict[str, Tuple[str, str]]:
        """Keys and names of the global fields: a custom field of Jira with values in any project of the export is one
        field of Tracker."""
        used: Set[str] = set()
        for value in projects.values():
            for record in value.index:
                used |= record.get("used", set())
        jira_fields = list(self._fetcher.fields)
        if any(value.project.get("projectTypeKey") == SERVICE_DESK_TYPE for value in projects.values()):
            jira_fields += [SENDER_FIELD, SENDER_EMAIL_FIELD]
            used |= {SENDER_FIELD["id"], SENDER_EMAIL_FIELD["id"]}
        return self._queue_dumper.allocate_keys(
            [f for f in jira_fields if self._field_rules.is_global(f)], used, GLOBAL_FIELD_PREFIX, avoid_system=True,
        )

    def _plan_project(self, value: LoadedProject, boards: List[Dict[str, Any]]) -> QueuePlan:
        project_key = value.project["key"]
        # statuses of the projects get their keys before the columns of the boards refer to them
        for item in value.statuses:
            for status in item.get("statuses") or []:
                self._catalog.status(status)
        estimation_fields = {
            (((board.get("configuration") or {}).get("estimation") or {}).get("field") or {}).get("fieldId")
            for board in boards if project_key in board.get("projectKeys", [])
        } - {None}
        used: Set[str] = set()
        seen_values: Dict[str, List[str]] = {}
        for record in value.index:
            used |= record["used"]
            for field_id, values in record.get("values", {}).items():
                known = seen_values.setdefault(field_id, [])
                known.extend(v for v in values if v not in known)
        plan = self._queue_dumper.plan(
            value.project, value.queue_key, used, value.options, value.versions, estimation_fields, seen_values,
            self._global_keys,
        )
        self._plan_restricted_component(value, plan)
        value.warnings.extend(plan.warnings)
        return plan

    def _plan_restricted_component(self, value: LoadedProject, plan: QueuePlan) -> None:
        """The component of the issues with a security level keeps the name of its first run: a component of Jira that
        gets this name later goes to the queue with another name. The queue has the component if the project has
        issues with a security level."""
        saved_name = f"restricted-{value.queue_key}"
        jira_names = [c.get("name") or "" for c in value.components]
        name = (self._catalog.saved.get(saved_name) or {}).get("name")
        if name:
            names = NameAllocator(reserved=jira_names + [name])
            for jira_name in jira_names:
                if normalize_name(jira_name) == normalize_name(name):
                    plan.component_names[jira_name] = names.new_name(jira_name)
                    logger.warning(
                        f"Project {value.project['key']}: component {jira_name} goes to the queue as "
                        f"{plan.component_names[jira_name]}: its name is the name of the component of the issues with a "
                        f"security level"
                    )
        if not any(record.get("restricted") for record in value.index):
            return
        if not name:
            name = NameAllocator(reserved=jira_names).new_name(RESTRICTED_COMPONENT_NAME)
            self._catalog.remember(saved_name, {"name": name})
        plan.restricted_component = name

    def _load_project(self, project_key: str, queue_key: str, warnings: List[str]) -> LoadedProject:
        """`warnings` collects the problems of the project, they are kept if the project fails later."""
        fetcher = self._fetcher
        project = fetcher.fetch_project(project_key)
        if project.get("key") != project_key:
            raise Exception(f"Project {project_key} has key {project.get('key')}: use it in configs/projects.cfg")
        if not fetcher.can_browse(project_key):
            raise Exception(f"the account of the export has no Browse Projects permission in project {project_key}")
        try:
            options = fetcher.fetch_field_options(project_key)
        except Exception as exc:
            logger.exception(f"Failed to fetch options of the fields of project {project_key}")
            warnings.append(f"options of list fields are not loaded, lists get the values of the issues: {exc}")
            options = {}
        value = LoadedProject(
            project=project,
            queue_key=queue_key,
            components=fetcher.fetch_components(project_key),
            versions=fetcher.fetch_versions(project_key),
            roles=fetcher.fetch_roles(project_key),
            permission_scheme=fetcher.fetch_permission_scheme(project_key),
            statuses=fetcher.fetch_project_statuses(project_key),
            workflow_scheme=fetcher.fetch_workflow_scheme(project_key),
            options=options,
            index=[],
        )
        value.index, settled = fetcher.fetch_issue_index(project_key)
        if not settled:
            warnings.append("issues changed during the export: some of them may be missing, export again into the same directory")
        warnings.extend(self._check_access(value))
        value.warnings.extend(warnings)
        return value

    def _check_access(self, value: LoadedProject) -> List[str]:
        """Issues and comments the account of the export does not see: the API skips them without an error."""
        warnings = []
        project_key = value.project["key"]
        if self._fetcher.issue_filter:
            numbers = self._fetcher.visible_numbers(project_key)
        else:
            numbers = [n for n in (issue_number(record["key"]) for record in value.index) if n is not None]
        hidden, unchecked = self._fetcher.find_hidden_issues(project_key, numbers)
        # a number that is not checked counts as hidden in the signature: a failed check keeps the signature of a run
        # that found it hidden
        value.hidden_keys = sorted(hidden + unchecked)
        if unchecked:
            warnings.append(
                f"issues {', '.join(unchecked)} are not checked for access of the account of the export: export again"
            )
        if hidden:
            warnings.append(
                f"issues {', '.join(hidden)} are not visible to the account of the export (issue security): "
                f"add the account to their security levels and export again"
            )
        login = self._fetcher.current_user.get("name")
        groups = set(self._fetcher.current_user_groups())
        service_desk = value.project.get("projectTypeKey") == SERVICE_DESK_TYPE
        for role in value.roles:
            actors = role.get("actors") or []
            if not actors:
                continue
            # a role of customers of Service Desk: the account of the export is an agent, not a customer
            if service_desk and all(is_user_actor(a) for a in actors) and all(self._customer_actor(a) for a in actors):
                continue
            member = any(
                (is_user_actor(actor) and actor.get("name") == login) or (not is_user_actor(actor) and actor.get("name") in groups)
                for actor in actors
            )
            if not member:
                warning = (
                    f"the account of the export is not in project role {role.get('name')}: comments visible to this role "
                    f"are not exported; add the account to the role and export again"
                )
                value.role_warnings.append(warning)
                warnings.append(warning)
        return warnings

    def _customer_actor(self, actor: Dict[str, Any]) -> bool:
        """Whether a role actor is a customer of Service Desk; a failed request fails the project: the roles are a part
        of the signature of the run."""
        if actor.get("name") in self._users_mapping:
            return False
        customer, failed = self._fetcher.is_customer(actor.get("name"))
        if failed:
            raise Exception(f"user {actor.get('name')} is not loaded: export again into the same directory")
        return customer

    def _plan_boards(self, boards: List[Dict[str, Any]], projects: Dict[str, LoadedProject], issue_keys: Dict[str, str]) -> BoardPlan:
        result = BoardPlan()
        exported_boards = {board.get("id") for board in boards}
        # a sprint goes to its own board when the board is exported, else to the first board of the export that shows it
        sprint_boards: Dict[Any, Any] = {}
        for board in boards:
            for sprint in board.get("sprints") or []:
                origin = sprint.get("originBoardId")
                if origin in exported_boards:
                    sprint_boards[sprint.get("id")] = origin
                else:
                    sprint_boards.setdefault(sprint.get("id"), board.get("id"))
        for board in boards:
            plans = [projects[key].plan for key in board.get("projectKeys", []) if key in projects]
            try:
                prepared, sprint_by_issue = self._board_dumper.prepare(board, plans, issue_keys, sprint_boards)
            except Exception as exc:
                logger.exception(f"Failed to prepare board {board.get('name')}")
                self._fetcher.failed_reference_data.append(
                    f"board {board.get('name')} is not exported, its sprints and the sprints of its issues too: {exc}"
                )
                # the board of a previous run stays: issues that are not written again refer to it
                self._failed_boards.add(board_id(board))
                continue
            result.boards.append(prepared)
            for jira_key in board.get("issueKeys") or []:
                if jira_key in issue_keys and prepared["id"] not in result.boards_by_issue.get(jira_key, []):
                    result.boards_by_issue.setdefault(jira_key, []).append(prepared["id"])
            for jira_key, sprint in sprint_by_issue.items():
                result.sprints_by_issue.setdefault(jira_key, []).append(sprint)
        return result

    def _dump_project(self, value: LoadedProject, context: IssueContext) -> ProjectDumpResult:
        project_key = value.project["key"]
        result = ProjectDumpSuccess(project_key, value.queue_key, warnings=list(value.warnings))
        try:
            queue_path = os.path.join(self._data_path, "queues", value.queue_key)
            self._queue_dumper.dump(value.queue_data, queue_path)
            todo = []
            for record in value.index:
                if record["key"] not in context.kept:
                    todo.append(record)
                    continue
                # a kept issue is not read again; its problems stay in the summary of every run
                result.kept += 1
                key = context.issue_keys[record["key"]]
                state = self._state.get(key) or {}
                for item, error in state.get("failures", []):
                    self._issue_dumper.failed_items.append((key, item, error))
                self._users.unknown_users.update(state.get("unknown_users", []))
                for login, row in (state.get("customers") or {}).items():
                    self._users.customers[login] = merge_customer(self._users.customers.get(login), tuple(row))
            page: List[Dict[str, Any]] = []
            seen: Set[str] = set()
            for issue in self._fetcher.iter_issues(project_key, todo):
                seen.add(issue["key"])
                page.append(issue)
                if len(page) >= self._max_workers * 4:
                    self._dump_page(page, queue_path, context, result)
                    page = []
            self._dump_page(page, queue_path, context, result)
            for record in todo:
                if record["key"] not in seen:
                    result.issue_errors.append((
                        record["key"], f"not exported: {self._fetcher.issue_state(record['key'])} during the export",
                    ))
            return result
        except Exception as exc:
            logger.exception(f"Failed to dump project {project_key}")
            # problems found before the error stay in the summary
            return ProjectDumpError(
                project_key, exc, result.warnings + [f"issue {key}: {error}" for key, error in result.issue_errors],
            )

    def _dump_page(self, issues: List[Dict[str, Any]], queue_path: str, context: IssueContext, result: ProjectDumpSuccess) -> None:
        if not issues:
            return
        self._fetcher.fetch_issue_details(issues)
        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            for key, error in executor.map(lambda issue: self._dump_issue(issue, queue_path, context), issues):
                if error is None:
                    result.exported += 1
                else:
                    result.issue_errors.append((key, error))

    def _is_complete(
        self, issue_path: str, record: Dict[str, Any], plan: QueuePlan, board_plan: BoardPlan, signature: str,
        issue_keys: Optional[Dict[str, str]] = None,
    ) -> bool:
        """The issue is not changed in Jira since it was written by a run with the same signature, has no mention whose
        user is not loaded, its directory has ``issue.yaml`` and the files of its attachments, its boards and sprints
        are the boards and sprints of this run, and it links to its parent and its epic of the export: a parent that
        joined the export later (e.g. by the filter) gets the link from the child."""
        jira_key = record["key"]
        state = self._state.get(os.path.basename(issue_path)) or {}
        if state.get("signature") != signature or state.get("updated") != record.get("updated"):
            return False
        # an issue with a mention whose user is not loaded is exported again
        if any(item.startswith(MENTION_FAILURE) for item, _ in state.get("failures") or []):
            return False
        try:
            with open(os.path.join(issue_path, "issue.yaml"), encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except (OSError, yaml.YAMLError):
            return False
        files = [a.get("filename") for a in data.get("attachments") or [] if isinstance(a, dict)]
        if not all(name and os.path.isfile(os.path.join(issue_path, "attachments", name)) for name in files):
            return False
        linked = {link.get("issue") for link in data.get("links") or [] if isinstance(link, dict)}
        relatives = [record.get("parent")] + ([record.get("epic")] if plan.epic_link_field else [])
        if any(key in (issue_keys or {}) and issue_keys[key] not in linked for key in relatives if key):
            return False
        sprints = [] if plan.sprints_skipped else board_plan.sprints_by_issue.get(jira_key, [])
        return (
            sorted(data.get("boards") or []) == sorted(board_plan.boards_by_issue.get(jira_key, []))
            and sorted(data.get("sprint") or []) == sorted(sprints)
        )

    def _dump_issue(self, issue: Dict[str, Any], queue_path: str, context: IssueContext) -> Tuple[str, Optional[str]]:
        try:
            issue_key = context.issue_keys.get(issue["key"])
            if issue_key is None:
                # an issue created after the light pass: its number is its key in the queue
                number = issue_number(issue["key"])
                if number is None:
                    raise Exception(f"key {issue['key']} has no number")
                issue_key = f"{context.plan.queue_key}-{number}"
            problems = self._issue_dumper.dump(issue, os.path.join(queue_path, issue_key), issue_key, context)
            # the time of the change of the light pass: a change after it makes the issue be exported again
            problems["updated"] = context.updated_raw.get(issue["key"])
            self._save_issue_state(issue_key, problems, context.signature)
            return issue["key"], None
        except Exception as exc:
            logger.exception(f"Failed to dump issue {issue.get('key')}")
            return issue.get("key"), str(exc)

    def _save_catalog(self) -> None:
        """Keys and names of statuses, issue types, resolutions, fields and components of the issues with a security
        level for the next run."""
        os.makedirs(os.path.dirname(self._catalog_path), exist_ok=True)
        part_path = self._catalog_path + ".part"
        with open(part_path, "w", encoding="utf-8") as f:
            for name, item in sorted(self._catalog.saved.items()):
                f.write(f"{name}:{json.dumps(item, ensure_ascii=False)}\n")
        os.replace(part_path, self._catalog_path)

    def _save_issue_state(self, issue_key: str, problems: Dict[str, Any], signature: str) -> None:
        record = {"signature": signature, **problems}
        with self._state_lock:
            self._state[issue_key] = record
            append_line(self._state_path, f"{issue_key}:{json.dumps(record, ensure_ascii=False)}")

    def _save_customers(self) -> None:
        """`info/service_desk_customers.csv`: users taken for customers of Service Desk in this run and in the kept
        issues; the file is written anew. A former employee without access to Jira applications looks like a customer:
        add the user to `configs/users.cfg`."""
        path = os.path.join(os.path.dirname(os.path.abspath(self._data_path)), "info", "service_desk_customers.csv")
        rows = {login: row for login, row in self._users.customers.items() if login not in self._users_mapping}
        self.listed_customers = 0
        if not rows and not os.path.exists(path):
            return
        part_path = path + ".part"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # the BOM makes spreadsheets read the file as UTF-8
            with open(part_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["login", "name", "email"])
                for login, (name, email) in sorted(rows.items()):
                    writer.writerow([spreadsheet_text(login), spreadsheet_text(name), spreadsheet_text(email)])
            os.replace(part_path, path)
            self.listed_customers = len(rows)
            # a file written after a failure: the failure is gone
            self._fetcher.failed_reference_data[:] = [
                m for m in self._fetcher.failed_reference_data if not m.startswith("info/service_desk_customers.csv is not written")
            ]
        except OSError as exc:
            # a spreadsheet may hold the file open: the export goes on, the summary tells
            logger.warning(f"{path} is not written: {exc}")
            with contextlib.suppress(OSError):
                os.remove(part_path)
            message = f"info/service_desk_customers.csv is not written ({exc}): close the file and export again"
            if message not in self._fetcher.failed_reference_data:
                self._fetcher.failed_reference_data.append(message)

    @staticmethod
    def _global_fields(plans: List[QueuePlan]) -> List[Dict[str, Any]]:
        """Global fields of the queues of this run: one field of Tracker per custom field of Jira; the list has the
        options of all projects, also of a project without values of the field in its issues."""
        by_id: Dict[str, List[Any]] = {}
        for plan in plans:
            for field_id, local_field in plan.fields.items():
                if local_field.is_global:
                    by_id.setdefault(field_id, []).append(local_field)
        result = []
        for field_id, fields in by_id.items():
            result.append(prepare_global_field(fields, [v for plan in plans for v in plan.global_options.get(field_id, [])]))
        return result

    def _dump_reference_files(self, board_plan: BoardPlan, keep_boards: bool = False, plans: Optional[List[QueuePlan]] = None) -> None:
        """Boards, statuses, resolutions and issue types of all queues. Boards of a previous run stay when boards are not
        loaded now or `keep_boards`, a board that failed to prepare keeps its previous version: issues of a previous run
        that are not written again in this run refer to them; otherwise the boards of this run replace them."""
        boards = clean_empty(board_plan.boards)
        kept = {x["id"] for x in boards}
        # a sprint belongs to one board: a board of a previous run loses the sprints of the boards of this run
        sprints = {s.get("id") for x in boards for s in x.get("sprints") or []}
        for board in self._previous("boards.yaml", "id"):
            if board.get("id") not in kept and (self._fetcher.boards_failed or keep_boards or board.get("id") in self._failed_boards):
                board["sprints"] = [s for s in board.get("sprints") or [] if s.get("id") not in sprints]
                boards.append(clean_empty(board))
        dump_to_yaml(boards, os.path.join(self._data_path, "boards.yaml"))
        global_fields = self._global_fields(plans or [])
        # global fields of previous runs stay with their values: issues of a project that is not exported now refer to
        # them
        previous = {item.get("key"): item for item in self._previous("global_fields.yaml", "key")}
        for item in global_fields:
            old = ((previous.get(item["key"]) or {}).get("optionsProvider") or {}).get("values") or []
            new = (item.get("optionsProvider") or {}).get("values") or []
            # a field of the same key has the same type: options of a previous run are options of the field
            values = new + [value for value in old if value not in new and value_text(value) not in self._field_rules.empty_values]
            if values:
                item["optionsProvider"] = {"type": "FixedListOptionsProvider", "values": values}
        keys = {item["key"] for item in global_fields}
        global_fields += [item for key, item in previous.items() if key not in keys]
        dump_to_yaml(global_fields, os.path.join(self._data_path, "global_fields.yaml"))
        for filename, items in (
            ("statuses.yaml", [clean_empty({"key": key, **status}) for key, status in self._catalog.statuses.items()]),
            ("resolutions.yaml", [{"key": key, "name": name} for key, name in self._catalog.resolutions.items()]),
            ("issue_types.yaml", [{"key": key, "name": name} for key, name in self._catalog.issue_types.items()]),
        ):
            # objects of the queues of previous runs stay: a project that is not loaded now keeps its files
            keys = {item["key"] for item in items}
            items += [item for item in self._previous(filename, "key") if item.get("key") not in keys]
            dump_to_yaml(items, os.path.join(self._data_path, filename))

    def _previous(self, filename: str, key: str) -> List[Dict[str, Any]]:
        try:
            with open(os.path.join(self._data_path, filename), encoding="utf-8") as f:
                items = yaml.safe_load(f) or []
        except (OSError, yaml.YAMLError):
            return []
        return [item for item in items if isinstance(item, dict) and item.get(key)] if isinstance(items, list) else []


# first characters a spreadsheet reads as a formula
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def spreadsheet_text(text: str) -> str:
    """A cell a spreadsheet shows as text: a name a customer chose may start like a formula."""
    return "'" + text if text[:1] in FORMULA_STARTS else text


def merge_customer(known: Optional[Tuple[str, str]], found: Tuple[str, str]) -> Tuple[str, str]:
    """A customer row with the e-mail found by any check: an empty e-mail does not replace a found one."""
    if known and known[1] and not found[1]:
        return found[0] or known[0], known[1]
    return found


def append_line(path: str, line: str) -> None:
    """Appends a line to a state file; a broken last line of an interrupted run stays a line of its own."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    start = ""
    if os.path.exists(path) and os.path.getsize(path):
        with open(path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            start = "" if f.read(1) == b"\n" else "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{start}{line}\n")


def load_issue_state(path: str) -> Dict[str, Dict[str, Any]]:
    """`state/issues.cfg`: lines ``<issue key>:<JSON>``, a later line of a key replaces an earlier one; a broken line
    of an interrupted run is skipped, also one that ends inside a character."""
    state: Dict[str, Dict[str, Any]] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                key, _, value = line.rstrip("\n").partition(":")
                try:
                    state[key] = json.loads(value)
                except ValueError:
                    continue
    except OSError:
        pass
    return state


def issue_references(value: "LoadedProject") -> Dict[str, Any]:
    """Objects of a queue an issue refers to: names of components and versions, keys and types of fields, the
    fields with a role, the component of the issues with a security level, the issue types."""
    plan = value.plan
    return {
        "components": sorted(
            [str(c.get("id")), plan.component_names.get(c.get("name") or "", c.get("name") or "")] for c in value.components
        ),
        "versions": sorted([str(v.get("id")), v.get("name") or ""] for v in value.versions),
        "fields": {
            field_id: [f.key, f.jira_field.get("schema"), local_field_schema(f), f.config_options, f.is_global]
            for field_id, f in sorted(plan.fields.items())
        },
        "roles": [plan.sprint_field, plan.sprints_skipped, plan.epic_link_field, plan.story_points_field,
                  sorted(f.get("id") for f in plan.dumped_fields), plan.restricted_component],
        "types": plan.type_by_id,
    }
