import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from yandex_tracker_client import TrackerClient
from yandex_tracker_client.objects import Resource
from yandex_tracker_client.exceptions import BadRequest, Forbidden, UnprocessableEntity

from .base import GetOrCreateImporter
from .boards import BoardImporter
from .entities import GoalImporter, ProjectImporter
from .fields import GlobalFieldImporter, LocalFieldImporter
from .queue_objects import ComponentImporter, VersionImporter
from ..constants import DEFAULT_TRACKER_UI_URL, NON_IMPORTABLE_ISSUE_FIELDS
from ..counter import CREATED, EXISTING, FAILED, record_object
from ..link_collectors import IssueLinksCollector
from ..exceptions import IssueNotAccessibleError, LocalFieldNotExistsError
from ..mapper import EntityMapper
from ..text_normalizer import TextNormalizer
from ..tracker_collections import create_checklist_item
from ..utils import (
    datetime_to_str,
    duration_to_ms,
    str_to_datetime,
    prepare_checklist_item_data,
    map_custom_user_field_value,
    clean_empty,
    is_version_field,
    version_name,
)


logger = logging.getLogger(__name__)


class IssueImporter(GetOrCreateImporter):
    def __init__(
        self,
        client: TrackerClient,
        mapper: EntityMapper,
        local_field_importer: LocalFieldImporter,
        global_field_importer: GlobalFieldImporter,
        component_importer: ComponentImporter,
        version_importer: VersionImporter,
        project_importer: ProjectImporter,
        goal_importer: GoalImporter,
        issue_links_collector: IssueLinksCollector,
        ui_url: str = DEFAULT_TRACKER_UI_URL,
        board_importer: Optional[BoardImporter] = None,
        retry_forbidden: Callable[[Callable[[], Any]], Any] = lambda request: request(),
    ):
        super().__init__(client, mapper)
        self._ui_url = ui_url
        # повтор отказа в доступе у очереди со снятым запретом
        self._retry_forbidden = retry_forbidden
        self._board_importer = board_importer
        self._local_field_importer = local_field_importer
        self._global_field_importer = global_field_importer
        self._component_importer = component_importer
        self._version_importer = version_importer
        self._project_importer = project_importer
        self._goal_importer = goal_importer
        self._issue_links_collector = issue_links_collector
        self._myself = None

    @property
    def object_name(self) -> str:
        return "Issue"

    def get_or_create(self, input_data: Dict[str, Any], attachments_path: str) -> Tuple[Optional[Resource], bool]:
        """Задача, которая существует и закрыта для учётной записи импорта, например правами
        компонента, — IssueNotAccessibleError."""
        try:
            issue_obj = self._try_getting_object(input_data)
        except IssueNotAccessibleError:
            record_object("issues", EXISTING)
            raise
        if issue_obj is not None:
            record_object("issues", EXISTING)
            # у существующей задачи собираются связи с задачами, с которыми она ещё не связана
            if not input_data.get("links"):
                return issue_obj
            try:
                linked_keys = linked_issue_keys(issue_obj)
            except Exception:
                logger.exception(f"Error loading links of issue {issue_obj.key}, its links are skipped")
                return issue_obj
            missing_links = []
            for link in self._readable_links(issue_obj, input_data.get("links") or []):
                linked_key = self._linked_key(link)
                if linked_key in linked_keys:
                    # пара задач засчитывается один раз: связь есть в выгрузке обеих задач
                    record_object("issue_links", EXISTING, frozenset((issue_obj.key, linked_key)))
                else:
                    missing_links.append(link)
            self._issue_links_collector.add_issue_links(issue_obj, missing_links)
            return issue_obj

        attachments_data = input_data.pop("attachments", None) or []
        checklist_data = input_data.pop("checklistItems", None) or []
        worklogs_data = input_data.pop("worklogs", None) or []
        comments_data = input_data.pop("comments", None) or []
        links = input_data.pop("links", None) or []
        self._add_worklogs_spent(input_data, worklogs_data)

        issue_obj = self._try_creating_object(input_data)
        record_object("issues", CREATED if issue_obj is not None else FAILED)
        if issue_obj is None:
            return None
        # вложенные объекты, до которых не дошло заполнение задачи, засчитываются не перенесёнными
        pending = {
            "issue_attachments": len(attachments_data),
            "issue_checklist_items": len(checklist_data),
            "worklogs": len(worklogs_data),
            "issue_comments": len(comments_data),
        }
        links_collected = False
        try:
            created_attachments = self._create_attachments(attachments_data, issue_obj, attachments_path)
            pending["issue_attachments"] = 0
            text_normalizer = TextNormalizer(
                self._mapper,
                created_attachments,
                lambda attachment_id: f"{self._ui_url}/{issue_obj.key}/attachments/{attachment_id}"
            )
            issue_obj = self._create_local_fields(input_data, issue_obj)
            issue_obj = self._update_description(issue_obj, text_normalizer)
            self._create_checklist(checklist_data, issue_obj)
            pending["issue_checklist_items"] = 0
            self._create_worklogs(worklogs_data, issue_obj)
            pending["worklogs"] = 0
            self._create_comments(comments_data, issue_obj, text_normalizer)
            pending["issue_comments"] = 0
            links = self._readable_links(issue_obj, links)
            self._issue_links_collector.add_issue_links(issue_obj, links)
            links_collected = True
        except Exception:
            # задача создана: повторный импорт её найдёт и добавит только недостающие связи
            logger.exception(f"Error completing issue {issue_obj.key}, it is created partially")
            for kind, count in pending.items():
                for _ in range(count):
                    record_object(kind, FAILED)
            if not links_collected:
                for link in links:
                    linked_key = self._linked_key(link)
                    record_object("issue_links", FAILED, frozenset((issue_obj.key, linked_key)) if linked_key else None)

        return issue_obj

    def _linked_key(self, link: Any) -> Optional[str]:
        """Ключ задачи на другом конце связи; None — ключ не разобрать."""
        try:
            return self._mapper.get_issue_key(link.get("issue"))
        except Exception:
            return None

    def _readable_links(self, issue_obj: Resource, links: List[Any]) -> List[Any]:
        """Связи с разборчивым ключом задачи на другом конце. Остальные не переносятся: сборщик связей
        не принимает их вместе с соседними."""
        readable = []
        for link in links:
            if self._linked_key(link) is None:
                logger.error(f"Issue link of {issue_obj.key} has an unreadable issue key, it is not imported: {link}")
                record_object("issue_links", FAILED)
            else:
                readable.append(link)
        return readable

    def _add_worklogs_spent(self, input_data: Dict[str, Any], worklogs_data: List[Dict[str, Any]]) -> None:
        """Задаёт `spent` задачи суммой `duration` создаваемых ворклогов, если `spent` нет в выгрузке: импорт ворклога
        затраченное время не меняет."""
        if input_data.get("spent") is not None:
            return
        spent = sum(
            duration_to_ms(worklog["duration"]) for worklog in worklogs_data if self._is_importable_worklog(worklog)
        )
        if spent:
            input_data["spent"] = spent

    def _prepare_data(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        issue_key = self._mapper.get_issue_key(input_data["key"])
        queue_key = issue_key.split("-")[0]

        prepared_data = {
            "key": issue_key,
            "queue": queue_key,
            "summary": input_data["summary"],
            "createdAt": input_data["createdAt"],
            "createdBy": self._mapper.get_user(input_data.get("createdBy")),
            "updatedAt": self._get_updated_at(input_data),
            "resolvedAt": input_data.get("resolvedAt"),
            "deadline": input_data.get("deadline"),
            "start": input_data.get("start"),
            "end": input_data.get("end"),
            "updatedBy": self._mapper.get_user(input_data.get("updatedBy")),
            "resolvedBy": self._mapper.get_user(input_data.get("resolvedBy")),
            "assignee": self._mapper.get_user(input_data.get("assignee")),
            "followers": [self._mapper.get_user(u) for u in input_data.get("followers") or []],
            "access": [self._mapper.get_user(u) for u in input_data.get("access") or []],
            "votedBy": [self._mapper.get_user(u) for u in input_data.get("votedBy") or []],
            "favoritedBy": [self._mapper.get_user(u) for u in input_data.get("favoritedBy") or []],
            "status": self._mapper.get_status(input_data.get("status")),
            "resolution": self._mapper.get_resolution(input_data.get("resolution")),
            "type": self._mapper.get_issue_type(input_data.get("type")),
            "priority": self._mapper.get_priority(input_data.get("priority")),
            "description": input_data.get("description"),
            "affectedVersions": [
                self._version_importer.get_version_by_name(version_name).id
                for version_name in input_data.get("affectedVersions") or []
            ],
            "fixVersions": [
                self._version_importer.get_version_by_name(version_name).id
                for version_name in input_data.get("fixVersions") or []
            ],
            "components": [
                self._component_importer.get_component_by_name(component_name).id
                for component_name in input_data.get("components") or []
            ],
            "project": {
                "primary": (
                    self._project_importer.get_project_by_id(input_data["project"]["primary"]).shortId
                    if input_data.get("project") and input_data["project"].get("primary")
                    else None
                ),
                "secondary": (
                    [
                        self._project_importer.get_project_by_id(project_id).shortId
                        for project_id in input_data["project"]["secondary"]
                    ]
                    if input_data.get("project") and input_data["project"].get("secondary")
                    else []
                ),
            },
            "linkedGoals": {
                "primary": (
                    self._goal_importer.get_goal_by_reference(input_data["linkedGoals"]["primary"]).shortId
                    if input_data.get("linkedGoals") and input_data["linkedGoals"].get("primary")
                    else None
                ),
                "secondary": (
                    [
                        self._goal_importer.get_goal_by_reference(goal_reference).shortId
                        for goal_reference in input_data["linkedGoals"]["secondary"]
                    ]
                    if input_data.get("linkedGoals") and input_data["linkedGoals"].get("secondary")
                    else []
                ),
            },
            "boards": self._map_board_refs(input_data.get("boards"), "get_board_id", issue_key),
            "sprint": self._map_board_refs(input_data.get("sprint"), "get_sprint_id", issue_key),
            "tags": input_data.get("tags", []),
            "followingMaillists": input_data.get("followingMaillists", []),
            "originalEstimation": input_data.get("originalEstimation"),
            "estimation": input_data.get("estimation"),
            "spent": input_data.get("spent"),
            "storyPoints": input_data.get("storyPoints"),
            "unique": input_data.get("unique"),
        }

        for key, value in input_data.items():
            if key in NON_IMPORTABLE_ISSUE_FIELDS:
                logger.info(f"Field {key} is not supported by import API, skipping it for issue {issue_key}")
                continue

            if (
                key not in prepared_data
                and not key.startswith("local_")
            ):
                field_obj = self._global_field_importer.get_or_create(key)
                prepared_data[field_obj.id] = self._prepare_field_value(field_obj, value)

        return clean_empty(prepared_data)

    def _map_board_refs(self, source_ids: Optional[List[Any]], method: str, issue_key: str) -> List[str]:
        """Доски и спринты задачи — номерами перенесённых. Доски, которой нет в выгрузке (например,
        старого типа) или которую нельзя создать из-за данных, задача лишается с предупреждением;
        доска, не созданная из-за временного сбоя, — ошибка: задача доедет повторным прогоном."""
        if not source_ids or self._board_importer is None:
            return []
        mapped = []
        for source_id in source_ids:
            target_id = getattr(self._board_importer, method)(source_id)
            if target_id is None:
                logger.warning(
                    f"Board or sprint {source_id} of issue {issue_key} is not in the dump or cannot be created, it is skipped"
                )
            else:
                mapped.append(target_id)
        return mapped

    def _get_object(self, data: Dict[str, Any]) -> Optional[Resource]:
        key = self._mapper.get_issue_key(data['key'])
        try:
            return self._retry_forbidden(lambda: self._client.issues.get(key))
        except Forbidden:
            # несуществующая задача — 404 и в закрытой очереди: отказ в доступе значит, что задача есть
            raise IssueNotAccessibleError(key)

    def _create_object(self, prepared_data: Dict[str, Any]) -> Resource:
        try:
            return self._retry_forbidden(lambda: self._client.issues.import_object(**prepared_data))
        except Forbidden:
            logger.error(
                f"Access to queue {prepared_data.get('queue')} is denied to the import account: check the queue "
                "permissions in the target organization, for example a deny permission set manually"
            )
            raise

    def _create_local_fields(self, data: Dict[str, Any], issue_obj: Resource) -> Optional[Resource]:
        queue_key = self._mapper.get_queue(data["key"].split("-")[0])

        local_fields_prepared_data = {}
        source_keys = {}
        for key, value in data.items():
            if key.startswith("local_"):
                try:
                    local_field_obj = self._local_field_importer.get_local_field(key)
                except LocalFieldNotExistsError:
                    logger.error(
                        f"Error creating a local field in the issue {issue_obj.key}. "
                        f"Local Field '{key}' in queue '{queue_key}' does not exist"
                    )
                    continue

                try:
                    local_fields_prepared_data[local_field_obj.id] = self._prepare_field_value(local_field_obj, value)
                    source_keys[local_field_obj.id] = key
                except Exception:
                    logger.exception(f"Error preparing local field '{key}' of issue {issue_obj.key} with value: {value}")

        if not local_fields_prepared_data:
            return issue_obj
        try:
            return self._update_local_fields(issue_obj, local_fields_prepared_data)
        except Exception:
            if len(local_fields_prepared_data) == 1:
                field_id, value = next(iter(local_fields_prepared_data.items()))
                logger.exception(f"Error setting local field '{source_keys[field_id]}' of issue {issue_obj.key} with value: {value}")
                return issue_obj
        # набор отклонён целиком: поля пишутся по одному, чтобы одно неверное значение не лишило задачу остальных
        for field_id, value in local_fields_prepared_data.items():
            try:
                issue_obj = self._client.issues[issue_obj.key].update(**{field_id: value})
            except Exception:
                logger.exception(f"Error setting local field '{source_keys[field_id]}' of issue {issue_obj.key} with value: {value}")
        return issue_obj

    def _prepare_field_value(self, field_obj: Resource, value: Any) -> Any:
        if is_version_field(field_obj):
            return self._prepare_versions(value)
        return map_custom_user_field_value(field_obj, value, self._mapper)

    def _prepare_versions(self, value: Any) -> Any:
        """Поле версий получает номер версии очереди, найденной по названию, как `fixVersions`: название из
        цифр YAML читает числом, а число API принимает за номер версии. Экспорт Трекера пишет версию
        ссылкой с названием в `display`."""
        def version_id(version: Any) -> Any:
            return self._version_importer.get_version_by_name(version_name(version)).id

        # незаполненное поле
        if value is None or value == "" or value == []:
            return None
        if isinstance(value, list):
            return [version_id(version) for version in value]
        return version_id(value)

    def _update_local_fields(self, issue_obj: Resource, prepared_data: Dict[str, Any]) -> Resource:
        """Локальные поля только что созданной очереди API принимает в задаче не сразу: первые запросы
        получают 400 «… there are no local fields in the queue» («… в очереди не существует локальных
        полей»). Другие ошибки, в том числе неверное значение поля, не повторяются."""
        delay = 2
        for attempt in range(1, 6):
            try:
                return self._client.issues[issue_obj.key].update(**prepared_data)
            except BadRequest as error:
                if not self._is_local_fields_delay(error) or attempt == 5:
                    raise
                time.sleep(delay)
                delay *= 2

    @staticmethod
    def _is_local_fields_delay(error: BadRequest) -> bool:
        text = f"{getattr(error, 'error_messages', '')} {getattr(error, 'errors', '')}".lower()
        return "no local fields" in text or "не существует локальных полей" in text

    def _create_attachments(
        self,
        attachments_data: List[Dict[str, Any]],
        issue_obj: Resource,
        attachments_path: str
    ) -> Dict[str, Resource]:
        created_attachments = {}
        issue_created_at = str_to_datetime(issue_obj.createdAt)
        for attachment in attachments_data:
            try:
                attachment_created_at = str_to_datetime(attachment.get("createdAt"))
                if attachment_created_at and issue_created_at > attachment_created_at:
                    attachment["createdAt"] = datetime_to_str(issue_created_at)
                    logger.warning(
                        f"The date of creation in the attachment for issue {issue_obj.key} has been normalized: {attachment}"
                    )

                prepared_data = {
                    "full_path": os.path.join(attachments_path, attachment["filename"]),
                    "name": attachment.get("name", attachment["filename"]),
                    "createdAt": attachment.get("createdAt"),
                    "createdBy": self._mapper.get_user(attachment.get("createdBy")),
                }
            except Exception:
                logger.exception(f"Error in preparing attachment data for issue {issue_obj.key}: {attachment}")
                record_object("issue_attachments", FAILED)
                continue

            attachment_obj = None
            try:
                attachment_obj = issue_obj.attachments.import_object(
                    prepared_data["full_path"],
                    params={
                        "filename": prepared_data["name"],
                        "createdAt": prepared_data["createdAt"],
                        "createdBy": prepared_data["createdBy"],
                    }
                )
            except Exception:
                logger.exception(
                    f"Error importing attachment for issue {issue_obj.key} with data: {prepared_data}"
                )

            if attachment_obj is None:
                try:
                    logger.info(f"Attempt to create attachment {prepared_data['full_path']}")
                    attachment_obj = issue_obj.attachments.create(
                        prepared_data["full_path"],
                        params={"filename": prepared_data["name"]}
                    )
                except Exception:
                    logger.exception(
                        f"Error creating attachment for issue {issue_obj.key} with path: {prepared_data['full_path']}"
                    )

            record_object("issue_attachments", CREATED if attachment_obj is not None else FAILED)
            if attachment_obj is not None:
                created_attachments[attachment["filename"]] = attachment_obj

        return created_attachments

    def _create_checklist(self, checklist_data: List[Dict[str, Any]], issue_obj: Resource) -> None:
        for checklist_item in checklist_data:
            try:
                prepared_data = prepare_checklist_item_data(checklist_item, self._mapper)
            except Exception:
                logger.exception(f"Error preparing checklist item for issue {issue_obj.key} with data: {checklist_item}")
                record_object("issue_checklist_items", FAILED)
                continue

            try:
                create_checklist_item(issue_obj.checklist_items, prepared_data)
                record_object("issue_checklist_items", CREATED)
            except Exception:
                logger.exception(f"Error creating checklist item for issue {issue_obj.key} with data: {prepared_data}")
                record_object("issue_checklist_items", FAILED)

    def _create_worklogs(self, worklogs_data: List[Dict[str, Any]], issue_obj: Resource) -> None:
        issue_created_at = str_to_datetime(issue_obj.createdAt)
        for worklog in worklogs_data:
            try:
                worklog_start = str_to_datetime(worklog["start"])
                if issue_created_at > worklog_start:
                    worklog["start"] = datetime_to_str(issue_created_at)
                    logger.warning(
                        f"The start date in the worklog for issue {issue_obj.key} has been normalized: {worklog}"
                    )

                prepared_data = {
                    "start": worklog["start"],
                    "duration": worklog["duration"],
                    "comment": worklog.get("comment"),
                }
            except Exception:
                logger.exception(f"Error in preparing worklog data for issue {issue_obj.key}: {worklog}")
                record_object("worklogs", FAILED)
                continue

            if duration_to_ms(worklog["duration"]) is None:
                logger.warning(f"Worklog for issue {issue_obj.key} has an invalid duration, it is skipped: {worklog}")
                record_object("worklogs", FAILED)
                continue
            imported = self._import_worklog(issue_obj, worklog, prepared_data)
            record_object("worklogs", CREATED if imported else FAILED)

    def _is_importable_worklog(self, worklog: Dict[str, Any]) -> bool:
        """Ворклоги создаются импортом: импорт сохраняет автора и дату создания и не меняет затраченное время задачи.
        Ворклог без разборчивых `start` и `duration` не создаётся."""
        if not worklog.get("start") or duration_to_ms(worklog.get("duration")) is None:
            return False
        try:
            str_to_datetime(worklog["start"])
        except (TypeError, ValueError):
            return False
        return True

    def _import_worklog(self, issue_obj: Resource, worklog: Dict[str, Any], prepared_data: Dict[str, Any]) -> bool:
        """Импорт в две попытки: от имени `createdBy`, после отказа 400 или 422 — от имени пользователя, выполняющего
        импорт. Ворклог без `createdBy` импортируется от имени пользователя, выполняющего импорт, одной попыткой."""
        created_at = worklog.get("createdAt")
        try:
            valid_created_at = bool(created_at) and str_to_datetime(created_at) is not None
        except (TypeError, ValueError):
            valid_created_at = False
        if not valid_created_at:
            if created_at:
                logger.warning(f"Worklog for issue {issue_obj.key} has an invalid creation date: {worklog}")
            created_at = datetime_to_str(datetime.now(timezone.utc))

        try:
            import_account = str(self._get_myself().uid)
        except Exception:
            logger.exception(f"Error getting the import account, worklog for issue {issue_obj.key} is skipped: {worklog}")
            return False
        try:
            created_by = self._mapper.get_user(worklog.get("createdBy")) or import_account
        except Exception:
            logger.exception(f"Error mapping the author of worklog for issue {issue_obj.key}, it is skipped: {worklog}")
            return False
        try:
            issue_obj.worklog.import_object(createdBy=created_by, createdAt=created_at, **prepared_data)
            return True
        except (BadRequest, UnprocessableEntity):
            if created_by == import_account:
                logger.exception(f"Error importing worklog for issue {issue_obj.key} with data: {prepared_data}")
                return False
            # отказ без сохранения ворклога, например автора нет в организации
            logger.warning(
                f"Worklog for issue {issue_obj.key} is not imported as {created_by}, "
                f"importing it as the import account: {prepared_data}"
            )
        except Exception:
            # ворклог может быть уже сохранён: повтор не выполняется
            logger.exception(f"Error importing worklog for issue {issue_obj.key} with data: {prepared_data}")
            return False

        try:
            issue_obj.worklog.import_object(createdBy=import_account, createdAt=created_at, **prepared_data)
            return True
        except Exception:
            logger.exception(f"Error importing worklog for issue {issue_obj.key} with data: {prepared_data}")
            return False

    def _get_myself(self) -> Resource:
        if self._myself is None:
            self._myself = self._client.myself
        return self._myself

    def _create_comments(self, comments_data: List[Dict[str, Any]], issue_obj: Resource, text_normalizer: TextNormalizer) -> None:
        issue_created_at = str_to_datetime(issue_obj.createdAt)
        for comment in comments_data:
            try:
                comment_created_at = str_to_datetime(comment["createdAt"])
                comment_updated_at = str_to_datetime(comment.get("updatedAt"))
                if issue_created_at > comment_created_at:
                    comment["createdAt"] = datetime_to_str(issue_created_at)
                    comment_created_at = issue_created_at
                    logger.warning(
                        f"The date of creation in the comment for issue {issue_obj.key} has been normalized: {comment}"
                    )

                if (
                    comment_updated_at is not None
                    and comment_created_at > comment_updated_at
                ):
                    comment["updatedAt"] = datetime_to_str(comment_created_at)
                    logger.warning(
                        f"The date of the update in the comment for issue {issue_obj.key} has been normalized: {comment}"
                    )

                prepared_data = {
                    "text": text_normalizer.normalize_text(comment["text"]),
                    "createdAt": comment["createdAt"],
                    "createdBy": self._mapper.get_user(comment["createdBy"]),
                    "updatedAt": comment.get("updatedAt"),
                    "updatedBy": self._mapper.get_user(comment.get("updatedBy")),
                }
            except Exception:
                logger.exception(f"Error in preparing comment data for issue {issue_obj.key}: {comment}")
                record_object("issue_comments", FAILED)
                continue

            try:
                issue_obj.comments.import_object(**prepared_data)
                record_object("issue_comments", CREATED)
            except Exception:
                logger.exception(f"Error creating comment for issue {issue_obj.key} with data: {prepared_data}")
                record_object("issue_comments", FAILED)

    def _update_description(self, issue_obj: Resource, text_normalizer: TextNormalizer) -> Resource:
        old_description = issue_obj.description
        new_description = text_normalizer.normalize_text(old_description)
        if new_description != old_description:
            try:
                issue_obj = self._client.issues[issue_obj.key].update(description=new_description)
            except Exception:
                logger.exception(
                    "Error normalizing attachments in the description "
                    f"for issue {issue_obj.key} with current description: {old_description}"
                )

        return issue_obj

    def _get_updated_at(self, input_data: Dict[str, Any]) -> Optional[str]:
        # get most recent timestamp from input data
        options = {input_data[field_key] for field_key in ("updatedAt", "resolvedAt") if input_data.get(field_key)}
        return max(options) if options else None


def linked_issue_keys(issue_obj: Resource) -> set:
    """Ключи задач, с которыми задача связана. У пары задач одна связь: связь другого типа,
    созданная через `links.create`, заменяет существующую."""
    return {link.object.key for link in issue_obj.links}
