import os
from dataclasses import dataclass
from typing import Dict, Optional

from tqdm import tqdm

from .constants import FEEDBACK_FORM_URL
from .counter import KINDS, OUTCOMES

SUMMARY_COLUMNS = ("Создано", "Уже было", "Не перенесено")
MATCHED_TITLES = {"statuses": "статус", "issue_types": "тип задачи"}


@dataclass
class ImportStatistics:
    queues_imported: int = 0
    queues_failed: int = 0

    issues_imported: int = 0
    issues_failed: int = 0

    projects_imported: int = 0
    projects_failed: int = 0

    goals_imported: int = 0
    goals_failed: int = 0

    portfolios_imported: int = 0
    portfolios_failed: int = 0


class ImportProgressTracker:
    def __init__(self, data_path: str):
        self.statistics = ImportStatistics()

        self.entity_pbar = None
        self.queue_pbar = None
        self.issue_pbar = None
        self._init_progress_bars(data_path)

    def _count_items(self, path: str) -> int:
        if not os.path.exists(path):
            return 0

        total = 0
        with os.scandir(path) as it:
            total += sum(
                1 if entry.is_dir(follow_symlinks=False) else 0
                for entry in it
            )
        return total

    def _init_progress_bars(self, data_path: str):
        entity_paths = [
            os.path.join(data_path, "projects"),
            os.path.join(data_path, "goals"),
            os.path.join(data_path, "portfolios")
        ]
        total_entities = sum(self._count_items(path) for path in entity_paths)

        queues_path = os.path.join(data_path, "queues")

        total_queues, total_issues = 0, 0
        if os.path.exists(queues_path):
            for queue_dir in os.listdir(queues_path):
                queue_dir_path = os.path.join(queues_path, queue_dir)
                if os.path.isdir(queue_dir_path):
                    total_queues += 1
                    total_issues += self._count_items(queue_dir_path)

        if total_entities > 0:
            self.entity_pbar = tqdm(
                total=total_entities,
                ncols=100,
                desc="Importing entities",
                unit="entity",
                position=0,
                leave=False
            )

        self.queue_pbar = tqdm(
            total=total_queues,
            ncols=100,
            desc="Importing queues",
            unit="queue",
            position=1,
            leave=False
        )

        self.issue_pbar = tqdm(
            total=total_issues,
            ncols=100,
            desc="Importing issues",
            unit="issue",
            position=2,
            leave=False
        )

    def _update_entity_progress(self) -> None:
        total_success = self.statistics.projects_imported + self.statistics.goals_imported + self.statistics.portfolios_imported
        total_failed = self.statistics.projects_failed + self.statistics.goals_failed + self.statistics.portfolios_failed
        if self.entity_pbar is not None:
            self.entity_pbar.update(1)

            self.entity_pbar.set_postfix({
                '✅': total_success,
                '❌': total_failed
            })

    def report_project(self, success: bool) -> None:
        self.statistics.projects_imported += success
        self.statistics.projects_failed += not success
        self._update_entity_progress()

    def report_goal(self, success: bool) -> None:
        self.statistics.goals_imported += success
        self.statistics.goals_failed += not success
        self._update_entity_progress()

    def report_portfolio(self, success: bool) -> None:
        self.statistics.portfolios_imported += success
        self.statistics.portfolios_failed += not success
        self._update_entity_progress()

    def report_queue(self, success: bool) -> None:
        self.queue_pbar.update(1)

        self.statistics.queues_imported += success
        self.statistics.queues_failed += not success

        self.queue_pbar.set_postfix({
            '✅': self.statistics.queues_imported,
            '❌': self.statistics.queues_failed
        })

    def report_issue(self, success: bool) -> None:
        self.issue_pbar.update(1)

        self.statistics.issues_imported += success
        self.statistics.issues_failed += not success

        self.issue_pbar.set_postfix({
            '✅': self.statistics.issues_imported,
            '❌': self.statistics.issues_failed
        })

    def close_all(self) -> None:
        if self.entity_pbar is not None:
            self.entity_pbar.close()

        self.queue_pbar.close()
        self.issue_pbar.close()


def print_summary(
    counts: Dict[str, Dict[str, int]],
    matched_by_name: Dict[str, Dict[str, str]],
    errors: int,
    succeeded: bool,
    log_path: str,
    report_written: bool = True,
    boards_permissions: Optional[str] = None,
) -> None:
    """Печатает счётчики объектов, сопоставления по названию, сведения о журнале и доступе к доскам, исход
    запуска и ссылку на форму обратной связи."""
    rows = [(KINDS.get(kind, kind), values) for kind, values in counts.items() if any(values.values())]
    width = max([len("Объекты")] + [len(title) for title, _ in rows])
    column = max(len(title) for title in SUMMARY_COLUMNS)
    lines = [f"{'Объекты':<{width}}" + "".join(f"  {title:>{column}}" for title in SUMMARY_COLUMNS)]
    lines += [
        f"{title:<{width}}" + "".join(f"  {values[outcome]:>{column}}" for outcome in OUTCOMES)
        for title, values in rows
    ]
    rule = "=" * len(lines[0])

    print("\n" + rule)
    print("ИТОГИ ИМПОРТА".center(len(rule)).rstrip())
    print(rule)
    print("\n".join(lines))
    matched = [
        f"   {MATCHED_TITLES.get(kind, kind)} {key} → {target}"
        for kind, keys in matched_by_name.items()
        for key, target in sorted(keys.items())
    ]
    if matched:
        print("\nНе созданы, взяты существующие с тем же названием (ключ выгрузки → ключ в Трекере):")
        print("\n".join(matched))
    print(f"\nОшибок импорта: {errors}")
    print(f"Журнал: {log_path}")
    if boards_permissions:
        print(f"Ссылки на доски для настройки доступа — в файле {boards_permissions}")
    if not report_written:
        print("⚠️  Комментарий с итогом не записан в служебный проект, подробности — в журнале")
    print(rule)
    if succeeded:
        print("✅ Импорт завершён без ошибок")
    else:
        print("⚠️  Перенесено не всё, подробности — в журнале")
    print(rule)
    print(f"Расскажите, как прошёл перенос: {FEEDBACK_FORM_URL}\n")
