import logging
import os
import threading
from abc import ABC, abstractmethod
from collections import defaultdict
from typing import Any, Dict, Optional, Tuple

from yandex_tracker_client import TrackerClient
from yandex_tracker_client.objects import Resource
from yandex_tracker_client.exceptions import NotFound

from ..api_log import not_found_expected
from ..counter import CREATED, EXISTING, FAILED, OBJECT_KINDS, record_object
from ..exceptions import ObjectNotAccessibleError, ObjectNotCreatedError
from ..mapper import EntityMapper
from ..utils import load_yaml_file


logger = logging.getLogger(__name__)


class GetOrCreateImporter(ABC):
    def __init__(self, client: TrackerClient, mapper: EntityMapper):
        self._client = client
        self._mapper = mapper

    def get_or_create(self, input_data: Any) -> Resource:
        obj = self._try_getting_object(input_data)
        if obj is not None:
            self._count(EXISTING, input_data)
            return obj

        obj = self._try_creating_object(input_data)
        self._count(CREATED if obj is not None else FAILED, input_data)
        return obj

    def _count(self, outcome: str, input_data: Any) -> None:
        record_object(OBJECT_KINDS.get(self.object_name), outcome, self._counter_key(input_data))

    def _counter_key(self, input_data: Any) -> Any:
        """Ключ объекта для счётчика: объект с ключом засчитывается за прогон один раз."""
        return None

    def _try_getting_object(self, input_data: Any) -> Optional[Resource]:
        obj, _ = self._search_object(input_data)
        return obj

    def _search_object(self, input_data: Any) -> Tuple[Optional[Resource], bool]:
        """Найденный объект и признак ответа «не найден»."""
        try:
            with not_found_expected():
                obj = self._get_object(input_data)
            if obj is not None:
                logger.info(f"The object {self.object_name} with data {input_data} exists")
            return obj, False
        except NotFound:
            logger.info(f"The {self.object_name} with data {input_data} was not found, trying to create")
            return None, True
        except ObjectNotAccessibleError:
            raise
        except Exception:
            logger.exception(f"Error searching {self.object_name} with data: {input_data}")
            return None, False

    def _try_creating_object(self, input_data: Any) -> Optional[Resource]:
        try:
            prepared_data = self._prepare_data(input_data)
        except Exception:
            logger.exception(f"Error preparing data for {self.object_name} with data: {input_data}")
            return None

        try:
            return self._create_object(prepared_data)
        except Exception:
            logger.exception(f"Error creating {self.object_name} with data: {prepared_data}")
            return None

    @abstractmethod
    def _prepare_data(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        pass

    @abstractmethod
    def _create_object(self, prepared_data: Dict[str, Any]) -> Resource:
        pass

    @abstractmethod
    def _get_object(self, input_data: Any) -> Optional[Resource]:
        pass

    @property
    @abstractmethod
    def object_name(self) -> str:
        pass


class CacheMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cache = {}

    def get_from_cache(self, key: str) -> Any:
        return self._cache.get(key)

    def _put_to_cache(self, key: str, value: Any) -> None:
        self._cache[key] = value


class CachedImporter(CacheMixin, GetOrCreateImporter, ABC):
    def __init__(self, client: TrackerClient, mapper: EntityMapper):
        super().__init__(client, mapper)

    def get_or_create(self, input_data: Any) -> Optional[Resource]:
        obj = super().get_or_create(input_data)

        if obj is not None:
            self._put_to_cache(self._get_key(input_data), obj)
            return obj

        return None

    def _get_object(self, input_data: Any) -> Optional[Resource]:
        return self.get_from_cache(self._get_key(input_data))

    def _counter_key(self, input_data: Any) -> Any:
        # объект, созданный этим прогоном, при следующем обращении находится в кэше
        try:
            key = self._get_key(input_data)
        except Exception:
            return None
        return None if key is None else (id(self), key)

    @abstractmethod
    def _get_key(self, input_data: Any) -> Optional[str]:
        pass


class GlobalObjectImporter(CachedImporter, ABC):
    error_class = ObjectNotCreatedError

    def __init__(self, client: TrackerClient, mapper: EntityMapper, data_path: str):
        super().__init__(client, mapper)
        # get_or_create вызывается из потоков импорта задач
        self._key_locks = defaultdict(threading.Lock)
        self._key_locks_guard = threading.Lock()
        global_object_path = os.path.join(data_path, self._filename)
        self._objects_data = (
            self._load_objects_data(global_object_path)
            if os.path.exists(global_object_path)
            else {}
        )

    def _load_objects_data(self, global_object_path: str) -> Dict[str, Dict[str, Any]]:
        return {
            obj_data["key"]: obj_data
            for obj_data in load_yaml_file(global_object_path) or []
            if obj_data.get("key")
        }

    def get_or_create(self, key: str) -> Optional[Resource]:
        obj = self.get_from_cache(self._get_key(key))
        if obj is not None:
            self._count_existing(key)
            return obj

        # один ключ организации обрабатывается одним потоком за раз
        with self._key_locks_guard:
            key_lock = self._key_locks[self._get_key(key)]
        with key_lock:
            obj, not_found = self._search_object(key)
            if obj is not None:
                # исход учитывается до записи в кэш: поток с быстрой веткой учтёт объект как существующий
                self._count_existing(key)
                self._put_to_cache(self._get_key(key), obj)
                return obj

            if key not in self._objects_data:
                logger.error(f"{self.object_name} with key {key} not found in {self._filename}")
                self._count(FAILED, key)
                raise self.error_class(key)

            # ключа нет в организации: название может быть занято другим объектом
            obj = self._find_by_name(self._objects_data[key]) if not_found else None
            outcome = EXISTING
            if obj is None:
                obj = self._try_creating_object(self._objects_data[key])
                outcome = CREATED
            if obj is None:
                self._count(FAILED, key)
                raise self.error_class(key)

            self._count(outcome, key)
            self._put_to_cache(self._get_key(key), obj)
            return obj

    def _count_existing(self, key: str) -> None:
        # объект организации без описания в выгрузке, например системное поле, не переносится
        if key in self._objects_data:
            self._count(EXISTING, key)

    def _find_by_name(self, input_data: Dict[str, Any]) -> Optional[Resource]:
        """Существующий объект, с которым сопоставляется ключ выгрузки; None — объект создаётся."""
        return None

    @property
    @abstractmethod
    def _filename(self) -> str:
        pass
