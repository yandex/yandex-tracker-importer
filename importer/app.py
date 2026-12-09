import argparse
import logging
import os
import sys
from datetime import datetime

import yandex_tracker_client as tracker_client

from .config import load_config
from .constants import NON_ISSUE_PRIORITIES
from .counter import COUNTER
from .exceptions import ConfigValidationError
from .mapper import EntityMapper
from .migration import MigrationReport
from .tracker_importer import TrackerImporter
from .ui import print_summary
from .utils import get_optional


def init_logging(dump_path: str, log_level: str = "INFO") -> str:
    """Возвращает путь к журналу запуска."""
    logs_path = os.path.join(dump_path, "logs")
    os.makedirs(logs_path, exist_ok=True)

    logger = logging.getLogger()
    # ошибки попадают в журнал и в итог при любом уровне
    logger.setLevel(min(getattr(logging, log_level.upper()), logging.ERROR))
    formatter = logging.Formatter('%(asctime)s - %(process)d - %(name)s - %(levelname)s - %(message)s')

    log_path = os.path.join(logs_path, f'import-{datetime.now().strftime("%Y-%m-%d_%H-%M-%S")}.log')
    file_handler = logging.FileHandler(log_path)
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    return log_path


def get_tracker_client(api_url: str, token: str, org_id: str = None, cloud_org_id: str = None):
    return tracker_client.TrackerClient(
        # по заголовку в журналах Трекера видно, какой инструмент создаёт нагрузку
        headers={"User-Agent": "trackin"},
        token=token,
        org_id=org_id,
        base_url=api_url,
        cloud_org_id=cloud_org_id,
        api_version="v3",
    )


def check_priority_mapping(client, mapper: EntityMapper) -> None:
    """Проверяет приоритеты справа в `mapping/priorities.cfg` до первой записи: задачу с приоритетом, которого
    в организации нет или который задачи не принимают, API отклоняет. Пустое значение справа не проверяется,
    номер приоритета сверяется с номерами приоритетов организации."""
    targets = {target for target in mapper.priority_targets() if target}
    if not targets:
        return
    priorities = sorted(client.priorities.get_all(), key=lambda priority: get_optional(priority, "order") or 0)
    accepted = [priority for priority in priorities if priority.key not in NON_ISSUE_PRIORITIES]
    known = {priority.key for priority in accepted} | {str(get_optional(priority, "id")) for priority in accepted}
    rejected = sorted(targets - known)
    if rejected:
        raise ConfigValidationError(
            f"mapping/priorities.cfg: not in the organization or not accepted for issues: {', '.join(rejected)}; "
            f"accepted: {', '.join(priority.key for priority in accepted)}"
        )


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import data to Yandex Tracker",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Maximum number of parallel workers (default: number of CPU cores)"
    )

    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="INFO",
        help="Set logging level (default: INFO)"
    )

    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="Data directory (default: 'data')"
    )

    return parser.parse_args()


def main() -> None:
    args = parse_arguments()

    project_path = os.getcwd()

    log_path = init_logging(project_path, args.log_level)

    cfg = load_config(project_path)
    dest_client = get_tracker_client(
        cfg.dest_tracker_api,
        cfg.dest_tracker_token,
        cfg.dest_org_id,
        cfg.dest_cloud_org_id,
    )

    entity_mapper = EntityMapper(project_path)
    check_priority_mapping(dest_client, entity_mapper)
    data_path = os.path.join(project_path, args.data_dir or "data")
    if not os.path.isdir(data_path):
        raise FileNotFoundError(f"data directory not found at {data_path}")

    # отчёт — до импортёров: ошибки при их создании тоже попадают в итог запуска
    report = MigrationReport(dest_client, data_path, project_path, settings={"max_workers": args.max_workers})
    try:
        report.start()
        importer = TrackerImporter(
            client=dest_client,
            mapper=entity_mapper,
            data_path=data_path,
            state_path=project_path,
            max_workers=args.max_workers,
            ui_url=cfg.dest_tracker_ui
        )
        progress_tracker = importer.do_import()
    except KeyboardInterrupt:
        report.finish("interrupted")
        raise
    except BaseException:
        report.finish("failed")
        raise
    result = report.finish("done")

    progress_tracker.close_all()
    print_summary(
        COUNTER.snapshot(),
        entity_mapper.matched_by_name,
        report.errors,
        succeeded=result == "success",
        log_path=os.path.relpath(log_path, project_path),
        report_written=report.written,
        boards_permissions=(
            os.path.relpath(importer.boards_permissions_file, project_path) if importer.boards_permissions_file else None
        ),
    )
    if result != "success":
        sys.exit(1)


if __name__ == "__main__":
    main()
