import argparse
import re
import logging
import os
import sys
from datetime import datetime
from typing import Dict, List, Optional

from tqdm import tqdm

from .config import get_config_content, get_config_file, get_generic_keys_mapping
from .dump_results import build_summary
from .dumpers import FieldRules
from .jira_client import SimpleJiraClient
from .jira_dumper import JiraDumper
from .migration import write_migration


logger = logging.getLogger(__name__)


def init_logging(dump_path: str) -> None:
    logs_path = os.path.join(dump_path, "logs")
    os.makedirs(logs_path, exist_ok=True)

    root_logger = logging.getLogger()
    # the log file gets debug records; HTTP libraries log warnings only
    root_logger.setLevel(logging.DEBUG)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    formatter = logging.Formatter("%(asctime)s - %(process)d - %(name)s - %(levelname)s - %(message)s")

    file_handler = logging.FileHandler(
        os.path.join(logs_path, f"export-{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.log")
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    root_logger.addHandler(file_handler)


def get_jira_client(project_path: str) -> SimpleJiraClient:
    """A personal access token from `source_jira_token.cfg`, else a login and a password from `source_jira_login.cfg`
    and `source_jira_password.cfg`."""
    url = get_config_content(project_path, "source_jira_url")
    token = get_config_content(project_path, "source_jira_token", validate_file_exist=False)
    if token:
        return SimpleJiraClient(base_url=url, token=token)
    login = get_config_content(project_path, "source_jira_login", validate_file_exist=False)
    password_path = get_config_file(project_path, "source_jira_password")
    if not login or not password_path:
        raise Exception("source_jira_token.cfg or source_jira_login.cfg and source_jira_password.cfg are required")
    with open(password_path, encoding="utf-8-sig") as f:
        # a password may begin or end with spaces: only the line break is cut
        password = f.read().rstrip("\r\n")
    return SimpleJiraClient(base_url=url, login=login, password=password)


def get_field_rules(project_path: str) -> FieldRules:
    """`configs/fields.cfg`: ``<field name or id>:SKIP!``, ``<field name or id>:DUMP!`` or ``<field name or id>:<name in
    Tracker>``; the last colon of a line separates the value."""
    path = get_config_file(project_path, "fields")
    rules: Dict[str, str] = {}
    if not path:
        return FieldRules(rules, get_empty_values(project_path))
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, separator, value = line.rpartition(":")
            if not separator or not name.strip() or not value.strip():
                raise ValueError(f"fields.cfg: invalid line {line}. Expected format: <field>:SKIP!, DUMP!, FIRST!, JOIN!, LOCAL! or <name>")
            if name.strip() in rules:
                raise ValueError(f"fields.cfg: {name.strip()} is listed more than once")
            rules[name.strip()] = value.strip()
    return FieldRules(rules, get_empty_values(project_path))


def get_empty_values(project_path: str) -> List[str]:
    """`configs/empty_values.cfg`: values of fields that mean no value, one per line."""
    path = get_config_file(project_path, "empty_values")
    if not path:
        return []
    with open(path, encoding="utf-8-sig") as f:
        return [line.strip() for line in f if line.strip()]


def get_issue_filter(project_path: str) -> Optional[str]:
    """`configs/filter.cfg`: a JQL condition the issues of every project meet; lines starting with ``#`` are skipped."""
    path = get_config_file(project_path, "filter")
    if not path:
        return None
    with open(path, encoding="utf-8-sig") as f:
        lines = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
    return without_order(" ".join(lines)) or None


def without_order(condition: str) -> str:
    """A JQL condition without its `ORDER BY`: the issues are ordered by key. An `ORDER BY` in quotes is text."""
    quote, index = None, 0
    while index < len(condition):
        char = condition[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        else:
            match = re.match(r"ORDER\s+BY\s", condition[index:], flags=re.IGNORECASE)
            if match and (index == 0 or condition[index - 1].isspace() or condition[index - 1] in ")\"'"):
                logger.info(f"filter.cfg: the order of the condition is dropped: {condition[index:].strip()}")
                return condition[:index].strip()
        index += 1
    return condition.strip()


def parse_args():
    parser = argparse.ArgumentParser(description="Jira data exporter")
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Number of worker threads to use (default: number of CPU cores)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    project_path = os.getcwd()

    init_logging(project_path)
    data_path = os.path.join(project_path, "data")
    os.makedirs(data_path, exist_ok=True)

    source_client = get_jira_client(project_path)
    projects_mapper = get_generic_keys_mapping(project_path, "projects")
    users_mapping = get_generic_keys_mapping(project_path, "users", validate_file_exist=False)
    field_rules = get_field_rules(project_path)

    write_migration(data_path, "Jira", "jira", "jira-exporter")
    dumper = JiraDumper(
        source_client, projects_mapper, users_mapping, field_rules, data_path, max_workers=args.workers,
        issue_filter=get_issue_filter(project_path),
    )
    results = []
    for result in tqdm(dumper.dump(), total=len(projects_mapper), desc="Projects"):
        result.log()
        results.append(result)
    summary = build_summary(results, dumper.failed_items, dumper.unknown_users, dumper.failed_reference_data)
    if summary:
        message = "Export finished with errors:\n" + "\n".join(summary)
        logger.error(message)
    else:
        message = "Export finished without errors"
        logger.info(message)
    print(message)
    if dumper.customers:
        # a former employee without access to Jira applications looks like a customer
        notice = (
            f"{dumper.customers} users of Service Desk projects are taken for customers in this export: "
            f"see info/service_desk_customers.csv, add employees to configs/users.cfg"
        )
        logger.info(notice)
        print(notice)
    if summary:
        sys.exit(1)


if __name__ == "__main__":
    main()
