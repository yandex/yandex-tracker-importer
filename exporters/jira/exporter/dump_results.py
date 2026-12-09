import logging
from dataclasses import dataclass, field
from typing import Iterable, List, Tuple, Union

logger = logging.getLogger(__name__)


ProjectDumpResult = Union['ProjectDumpSuccess', 'ProjectDumpError']


@dataclass
class ProjectDumpSuccess:
    project_key: str
    queue_key: str
    exported: int = 0
    # issues of a previous run that are complete
    kept: int = 0
    # (issue key, error)
    issue_errors: List[Tuple[str, str]] = field(default_factory=list)
    # problems of the project that are not errors of one issue
    warnings: List[str] = field(default_factory=list)

    def log(self) -> None:
        total = self.exported + self.kept + len(self.issue_errors)
        message = (
            f"Project {self.project_key} ({self.queue_key}): exported {self.exported} of {total} issues, "
            f"{self.kept} kept from a previous run"
        )
        if self.issue_errors:
            logger.warning(message)
        else:
            logger.info(message)
        for issue_key, error in self.issue_errors:
            logger.error(f"Issue {issue_key} export failed: {error}")


@dataclass
class ProjectDumpError:
    project_key: str
    error: Exception
    # problems of the project found before the error
    warnings: List[str] = field(default_factory=list)

    def log(self) -> None:
        logger.error(f"Project {self.project_key} dump failed: {self.error}")


def build_summary(
    results: Iterable[ProjectDumpResult],
    failed_items: Iterable[Tuple[str, str, str]],
    unknown_users: Iterable[str],
    failed_reference_data: Iterable[str] = (),
) -> List[str]:
    """One line per export error and per user without an e-mail."""
    lines = [f"Jira: {error}" for error in failed_reference_data]
    for result in results:
        if isinstance(result, ProjectDumpError):
            lines.append(f"Project {result.project_key}: {result.error}")
            lines.extend(f"Project {result.project_key}: {warning}" for warning in result.warnings)
            continue
        lines.extend(f"Project {result.project_key}: {warning}" for warning in result.warnings)
        lines.extend(f"Project {result.project_key}, issue {key}: {error}" for key, error in result.issue_errors)
    for issue_key, item, error in sorted(failed_items):
        lines.append(f"{issue_key}, {item}: {error}")
    for login in sorted(unknown_users):
        lines.append(f"User {login} has no e-mail: add {login}:<e-mail> to configs/users.cfg")
    return lines
