"""Счётчик объектов прогона импорта: создано, уже было, не перенесено. Один на процесс: объекты
создаются из многих импортёров и из потоков импорта задач."""
import threading
from collections import defaultdict
from typing import Any, Dict, Hashable, Optional

CREATED = "created"
EXISTING = "existing"
FAILED = "failed"
OUTCOMES = (CREATED, EXISTING, FAILED)

# вид объекта — ключ в сведениях о запуске и название в комментарии запуска, в порядке вывода
KINDS = {
    "statuses": "Статусы",
    "issue_types": "Типы задач",
    "resolutions": "Резолюции",
    "field_categories": "Категории полей",
    "global_fields": "Глобальные поля",
    "queues": "Очереди",
    "local_fields": "Локальные поля",
    "components": "Компоненты",
    "versions": "Версии",
    "workflows": "Воркфлоу",
    "macros": "Макросы",
    "triggers": "Триггеры",
    "autoactions": "Автодействия",
    "projects": "Проекты",
    "goals": "Цели",
    "portfolios": "Портфели",
    "entity_comments": "Комментарии проектов, целей и портфелей",
    "entity_attachments": "Вложения проектов, целей и портфелей",
    "entity_checklist_items": "Пункты чек-листов проектов, целей и портфелей",
    "entity_links": "Связи проектов, целей и портфелей",
    "boards": "Доски",
    "sprints": "Спринты",
    "issues": "Задачи",
    "issue_comments": "Комментарии задач",
    "issue_attachments": "Вложения задач",
    "issue_checklist_items": "Пункты чек-листов задач",
    "worklogs": "Ворклоги",
    "issue_links": "Связи задач",
    "filters": "Фильтры",
    "issue_templates": "Шаблоны задач",
    "comment_templates": "Шаблоны комментариев",
    "dashboards": "Дашборды",
    "widgets": "Виджеты",
}

# вид объекта импортёров на базовых классах — по object_name
OBJECT_KINDS = {
    "Status": "statuses",
    "Issue Type": "issue_types",
    "Resolution": "resolutions",
    "Category": "field_categories",
    "GlobalField": "global_fields",
    "Queue": "queues",
    "Local Field": "local_fields",
    "Component": "components",
    "Version": "versions",
    "Workflow": "workflows",
    "Macros": "macros",
    "Trigger": "triggers",
    "Autoaction": "autoactions",
    "Project": "projects",
    "Goal": "goals",
    "Portfolio": "portfolios",
    "Filter": "filters",
    "Issue template": "issue_templates",
    "Comment template": "comment_templates",
}


class ImportCounter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._counts = defaultdict(lambda: dict.fromkeys(OUTCOMES, 0))
            self._outcomes = {}

    def record(self, kind: str, outcome: str, key: Optional[Hashable] = None) -> None:
        """Объект с ключом засчитывается один раз — по первому исходу: повторные обращения к нему
        за прогон (статус из каждого воркфлоу, поле из каждой задачи) счёт не меняют. Исключение —
        неудача: объект, созданный или найденный при следующем обращении, больше не считается
        не перенесённым."""
        with self._lock:
            if key is not None:
                previous = self._outcomes.get((kind, key))
                if previous is not None and (previous != FAILED or outcome == FAILED):
                    return
                self._outcomes[(kind, key)] = outcome
                if previous == FAILED:
                    self._counts[kind][FAILED] -= 1
            self._counts[kind][outcome] += 1

    def snapshot(self) -> Dict[str, Dict[str, int]]:
        """Счёт по видам объектов в порядке `KINDS`, только встретившиеся виды."""
        with self._lock:
            counts = {kind: dict(values) for kind, values in self._counts.items()}
        ordered = {kind: counts.pop(kind) for kind in KINDS if kind in counts}
        ordered.update(sorted(counts.items()))
        return ordered


COUNTER = ImportCounter()


def record_object(kind: Optional[str], outcome: str, key: Any = None) -> None:
    if kind is not None:
        COUNTER.record(kind, outcome, key)
