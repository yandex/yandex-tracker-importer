"""Служебный проект переноса: в организации один проект на систему-источник, каждый запуск импорта
оставляет в нём комментарий с итогом и настройками. Сбой отчёта не прерывает импорт."""
import hashlib
import logging
import os
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional

import yaml
from yandex_tracker_client import TrackerClient
from yandex_tracker_client.exceptions import NotFound
from yandex_tracker_client.objects import Resource

from .api_log import not_found_expected
from .config import get_generic_keys_mapping
from .constants import ALL_PARTICIPANTS_GROUP_ID, IMPORTER_VERSION
from .counter import COUNTER, CREATED, EXISTING, FAILED, KINDS
from .state import ImportState
from .utils import get_optional, load_yaml_file


logger = logging.getLogger(__name__)

MIGRATION_FILE = "migration.yaml"
MIGRATION_SCHEMA = 1
PROJECT_TAG = "tracker-import"
# выгрузка без migration.yaml или с неразборчивой системой
OTHER_SYSTEM_TAG = "other"
SYSTEM_TAG_PATTERN = re.compile(r"[a-z0-9-]{1,64}")
# номер выгрузки
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
# ключ настройки экспорта
KEY_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")
# название системы и экспортёра, редакция: без точек, адрес хоста или почта не проходят
NAME_PATTERN = re.compile(r"[^\W_][\w +()-]{0,63}")
# версия: начинается с цифры
VERSION_PATTERN = re.compile(r"\d[\w.+-]{0,31}")
DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}(T[\d:.]+(Z|[+-]\d{2}:?\d{2})?)?")
MAX_TEXT = 100
STATE_FILE = "migration.cfg"
# сопоставления без персональных данных: users.cfg и groups.cfg в комментарий не попадают
MAPPING_FILES = ("statuses", "resolutions", "issue_types", "priorities", "queues", "fields")
# роли, через которые проект доступен не только учётной записи импорта
OPEN_ROLES = ["FOLLOWER", "CLIENT", "MEMBER"]

RESULT_TITLES = {
    "running": "⏳ выполняется",
    "success": "✅ успешно",
    "errors": "⚠️ с ошибками",
    "failed": "❌ остановлен ошибкой",
    "interrupted": "⛔ прерван",
}

PROJECT_DESCRIPTION = (
    "Служебный проект импорта данных{source} в Трекер. Создан импортёром автоматически.\n\n"
    "Проект фиксирует ход переноса данных в организацию: какими выгрузками и с каким результатом "
    "выполнялись запуски импорта.\n\n"
    "Каждый запуск импорта добавляет комментарий. В нём технические сведения о запуске — источник данных, "
    "версии экспортёра и импортёра, время, количество перенесённых и не перенесённых объектов — и настройки "
    "экспорта и импорта. Учётные данные, адреса систем и сопоставления пользователей и групп в комментарии "
    "не включаются.\n\n"
    "По комментариям можно восстановить последовательность переноса. Поддержка может запросить их при "
    "разборе обращений.\n\n"
    "Проект не удаляйте: повторные запуски импорта находят его по тегам `{tag}` и `{system_tag}`."
)


class ErrorCounter(logging.Handler):
    """Ошибки импорта в журнале. Ошибки клиента API не считаются: он пишет в журнал и ответы, которые
    импорт обрабатывает, например 409 при создании версии, которая уже есть."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        # ошибки записи самого отчёта к импорту не относятся
        if not record.name.startswith("yandex_tracker_client") and record.name != __name__:
            self.count += 1


def is_migration_project(project_data: Any) -> bool:
    """Служебный проект переноса — с тегом `tracker-import` и тегом системы."""
    tags = project_data.get("tags") if isinstance(project_data, dict) else None
    if not isinstance(tags, list) or PROJECT_TAG not in tags:
        return False
    return any(
        isinstance(tag, str) and tag.startswith(f"{PROJECT_TAG}-")
        and SYSTEM_TAG_PATTERN.fullmatch(tag[len(PROJECT_TAG) + 1:]) is not None
        for tag in tags
    )


def load_migration(data_path: str) -> Dict[str, Any]:
    """Сведения о выгрузке из `migration.yaml` — только поля формата: в комментарий запуска не попадает
    ничего, что экспортёр мог положить в файл сверх него. Без файла или с неразборчивым файлом выгрузка
    считается выгрузкой системы `other`."""
    loaded = {}
    path = os.path.join(data_path, MIGRATION_FILE)
    if os.path.exists(path):
        try:
            loaded = _plain(load_yaml_file(path))
        except Exception:
            # в том числе YAML со ссылкой на самого себя
            logger.exception(f"Error reading {MIGRATION_FILE}, the dump is reported as {OTHER_SYSTEM_TAG}")
            loaded = {}
        if not isinstance(loaded, dict):
            if loaded is not None:
                logger.error(f"{MIGRATION_FILE} is not a mapping, the dump is reported as {OTHER_SYSTEM_TAG}")
            loaded = {}

    source = _mapping(loaded.get("source"))
    exporter = _mapping(loaded.get("exporter"))
    migration = {
        "schema": loaded.get("schema") if type(loaded.get("schema")) is int else None,
        "export_id": _token(loaded.get("export_id")),
        "source": {
            "system": _match(NAME_PATTERN, source.get("system")),
            "edition": _match(NAME_PATTERN, source.get("edition")),
            "version": _match(VERSION_PATTERN, source.get("version")),
        },
        "exporter": {
            "name": _match(NAME_PATTERN, exporter.get("name")),
            "version": _match(VERSION_PATTERN, exporter.get("version")),
            "settings": {
                key: value for key, value in _mapping(exporter.get("settings")).items()
                if isinstance(key, str) and KEY_PATTERN.fullmatch(key) and isinstance(value, (bool, int, float))
            },
        },
        "exported_at": _match(DATE_PATTERN, loaded.get("exported_at")),
    }
    system_tag = str(source.get("system_tag") or "")
    if not SYSTEM_TAG_PATTERN.fullmatch(system_tag):
        if system_tag:
            logger.error(f"source.system_tag {system_tag!r} in {MIGRATION_FILE} is not valid, the dump is reported as {OTHER_SYSTEM_TAG}")
        system_tag = OTHER_SYSTEM_TAG
    migration["source"]["system_tag"] = system_tag
    if migration["export_id"] is None:
        # выгрузка прежнего формата: один каталог — один перенос
        migration["export_id"] = "dump-" + hashlib.sha1(os.path.abspath(data_path).encode()).hexdigest()[:8]
    return _drop_empty(migration)


def _mapping(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> Optional[str]:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return str(value)[:MAX_TEXT]
    return None


def _token(value: Any) -> Optional[str]:
    text = _text(value)
    return text if text is not None and TOKEN_PATTERN.fullmatch(text) else None


def _match(pattern: "re.Pattern", value: Any) -> Optional[str]:
    text = _text(value)
    return text if text is not None and pattern.fullmatch(text) else None


def _drop_empty(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned = {key: _drop_empty(item) for key, item in value.items()}
        return {key: item for key, item in cleaned.items() if item not in (None, {}, [])}
    return value


class MigrationReport:
    def __init__(
        self,
        client: TrackerClient,
        data_path: str,
        project_path: str,
        settings: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._client = client
        self._project_path = project_path
        self._settings = settings or {}
        self._migration = load_migration(data_path)
        try:
            self._state = ImportState(project_path, STATE_FILE)
        except Exception:
            logger.exception(f"Error reading state/{STATE_FILE}, the migration project is searched by tags")
            self._state = None
        self._error_counter = ErrorCounter()
        self._project = None
        self._comment = None
        self._written = False
        self._run_number = None
        self._started = None

    @property
    def migration(self) -> Dict[str, Any]:
        return self._migration

    @property
    def _system_tag(self) -> str:
        return f"{PROJECT_TAG}-{self._migration['source']['system_tag']}"

    @property
    def _system_name(self) -> Optional[str]:
        if self._migration["source"]["system_tag"] == OTHER_SYSTEM_TAG:
            return None
        return self._migration["source"].get("system") or self._migration["source"]["system_tag"]

    def start(self) -> None:
        COUNTER.reset()
        self._started = datetime.now(timezone.utc)
        logging.getLogger().addHandler(self._error_counter)
        try:
            self._project = self._saved_project() or self._find_project() or self._create_project()
            # без закрытого доступа сведения о запуске не публикуются
            if not self._restrict(self._project):
                return
            self._run_number = self._count_runs() + 1
            self._comment = self._project.comments.create(text=self._render("running"))
        except Exception:
            logger.exception("Error writing the import run to the migration project")

    @property
    def errors(self) -> int:
        return self._error_counter.count

    @property
    def written(self) -> bool:
        """Итог запуска записан в служебный проект."""
        return self._written

    def finish(self, result: str) -> str:
        """`result` — `interrupted` (Ctrl+C) или `failed` (импорт остановлен ошибкой); иначе итог
        определяется по ошибкам. Возвращает итог запуска."""
        logging.getLogger().removeHandler(self._error_counter)
        if result not in ("interrupted", "failed"):
            failed = any(counts[FAILED] for counts in COUNTER.snapshot().values())
            result = "errors" if failed or self._error_counter.count else "success"
        if self._comment is None:
            return result
        try:
            self._comment.update(text=self._render(result, finished=datetime.now(timezone.utc)))
            self._written = True
        except Exception:
            logger.exception("Error writing the import result to the migration project")
        return result

    def _saved_project(self) -> Optional[Resource]:
        """Проект, созданный прежним запуском из этого рабочего каталога: поиск находит новый проект не
        сразу."""
        project_id = self._state.get(self._system_tag) if self._state is not None else None
        if project_id is None:
            return None
        try:
            with not_found_expected():
                return self._client.project[project_id]
        except Exception as error:
            if not isinstance(error, NotFound):
                logger.warning(f"Migration project {project_id} is not available ({error}), it is searched by tags")
            return None

    def _find_project(self) -> Optional[Resource]:
        # поиск по тегам находит проект с любым из них
        found = self._client.project.find(
            filter={"tags": [self._system_tag]}, order_by="createdAt", order_asc=True, fields="summary,tags",
        )
        for project in found.get("values", []) if isinstance(found, dict) else found:
            # поиск отдаёт поля сущности в fields
            tags = get_optional(get_optional(project, "fields"), "tags") or []
            if PROJECT_TAG in tags and self._system_tag in tags:
                return self._client.project[get_optional(project, "id")]
        return None

    def _create_project(self) -> Resource:
        system = self._system_name
        project = self._client.project.create(fields={
            "summary": f"Перенос данных из {system}" if system else "Перенос данных в Трекер",
            "tags": [PROJECT_TAG, self._system_tag],
            "description": PROJECT_DESCRIPTION.format(
                source=f" из {system}" if system else "", tag=PROJECT_TAG, system_tag=self._system_tag
            ),
        })
        if self._state is not None:
            try:
                self._state.save(self._system_tag, str(project.id))
            except Exception:
                logger.exception(f"Error writing state/{STATE_FILE}")
        logger.info(f"Migration project {project.id} is created")
        return self._client.project[project.id]

    def _restrict(self, project: Resource) -> bool:
        """Доступ к проекту — только у учётной записи импорта: проверяется на каждом запуске."""
        try:
            acl = get_optional(project.extended_permissions, "acl") or {}
            revoke = {}
            for permission in ("READ", "WRITE", "GRANT"):
                subjects = acl.get(permission) or {}
                # группа приходит объектом или номером
                groups = {
                    str(group if isinstance(group, (str, int)) else get_optional(group, "id"))
                    for group in subjects.get("groups") or []
                }
                # снимается только выданное
                found = {}
                if str(ALL_PARTICIPANTS_GROUP_ID) in groups:
                    found["groups"] = [ALL_PARTICIPANTS_GROUP_ID]
                roles = [role for role in OPEN_ROLES if role in (subjects.get("roles") or [])]
                if roles:
                    found["roles"] = roles
                if found:
                    revoke[permission] = found
            if revoke:
                project.update_extended_permissions({"acl": {"revoke": revoke}})
            return True
        except Exception:
            logger.exception(
                f"Error restricting access to migration project {project.id}, the run is not written to it: "
                "restrict access to the project manually"
            )
            return False

    def _count_runs(self) -> int:
        marker = f"выгрузка `{self._migration['export_id']}`"
        return sum(marker in (get_optional(comment, "text") or "") for comment in self._project.comments.get_all())

    def _render(self, result: str, finished: Optional[datetime] = None) -> str:
        counts = COUNTER.snapshot()
        system = self._system_name
        exporter = self._migration.get("exporter") if isinstance(self._migration.get("exporter"), dict) else {}
        title = (
            f"**Импорт{f' из {system}' if system else ''}** · выгрузка `{self._migration['export_id']}` · "
            f"запуск {self._run_number} · {RESULT_TITLES[result]}"
        )
        versions = f"импортёр {IMPORTER_VERSION}"
        if exporter.get("name"):
            versions += f" · {exporter['name']} {exporter.get('version') or ''}".rstrip()
        period = self._started.strftime("%d.%m.%Y %H:%M")
        if finished is not None:
            same_day = finished.date() == self._started.date()
            period += finished.strftime("–%H:%M" if same_day else " – %d.%m.%Y %H:%M")
        lines = [title, f"{period} UTC · {versions}", ""]
        rows = [
            f"| {KINDS.get(kind, kind)} | {values[CREATED]} | {values[EXISTING]} | {values[FAILED]} |"
            for kind, values in counts.items() if any(values.values())
        ]
        if rows:
            lines += ["| Объекты | Создано | Уже было | Не перенесено |", "|---|---|---|---|", *rows, ""]
        lines += [f"Ошибок в журнале: {self._error_counter.count}", ""]
        details = {
            "schema": MIGRATION_SCHEMA,
            "run": {
                "number": self._run_number,
                "started": _iso(self._started),
                "finished": _iso(finished) if finished else None,
                "result": result,
                "importer_version": IMPORTER_VERSION,
                "errors": self._error_counter.count,
                "settings": self._settings,
                "counts": counts,
            },
            "migration": self._migration,
            "mapping": self._mapping(),
        }
        lines += [
            "<{Технические сведения",
            "```yaml",
            yaml.safe_dump(details, allow_unicode=True, sort_keys=False).rstrip(),
            "```",
            "}>",
        ]
        return "\n".join(lines)

    def _mapping(self) -> Dict[str, Dict[str, str]]:
        mapping = {}
        for name in MAPPING_FILES:
            try:
                values = get_generic_keys_mapping(self._project_path, name, validate_file_exist=False)
            except Exception:
                logger.exception(f"Error reading mapping/{name}.cfg for the migration project")
                continue
            if values:
                mapping[f"{name}.cfg"] = dict(values)
        return mapping


def _plain(value: Any) -> Any:
    """Даты из YAML — строками в формате `2026-01-01T10:00:00Z`: так их пишет экспортёр."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, datetime):
        return _iso(value.astimezone(timezone.utc) if value.tzinfo else value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
