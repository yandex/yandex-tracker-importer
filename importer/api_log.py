"""Ожидаемый ответ 404 в журнале.

Клиент API пишет любой ответ 4xx в журнал с уровнем ERROR до того, как импорт обработает исключение.
Записи клиента внутри блока `not_found_expected` откладываются до его конца: если блок завершился ответом
404, записи ERROR пишутся с уровнем DEBUG."""
import logging
import threading
from contextlib import contextmanager
from typing import Iterator, List, Tuple

from yandex_tracker_client.exceptions import NotFound

CLIENT_LOGGER = logging.getLogger("yandex_tracker_client.connection")

_local = threading.local()

# отложенные записи открытых блоков потока: запись и признак «уровень определён вложенным блоком»
_Block = List[Tuple[logging.LogRecord, bool]]


def _blocks() -> List[_Block]:
    if not hasattr(_local, "blocks"):
        _local.blocks = []
    return _local.blocks


class _Buffer(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        blocks = _blocks()
        if not blocks:
            return True
        blocks[-1].append((record, False))
        return False


_BUFFER = _Buffer()
CLIENT_LOGGER.addFilter(_BUFFER)


def _emit(record: logging.LogRecord) -> None:
    """Выдаёт отложенную запись: фильтры логгера до буфера запись уже прошла, фильтры после него
    применяются здесь."""
    filters = CLIENT_LOGGER.filters
    for log_filter in filters[filters.index(_BUFFER) + 1:] if _BUFFER in filters else filters:
        result = log_filter.filter(record) if hasattr(log_filter, "filter") else log_filter(record)
        if not result:
            return
        if isinstance(result, logging.LogRecord):
            record = result
    CLIENT_LOGGER.callHandlers(record)


@contextmanager
def not_found_expected() -> Iterator[None]:
    """Ответ 404 в блоке ожидаем. Уровень записей вложенного блока определяет вложенный блок."""
    blocks = _blocks()
    block: _Block = []
    blocks.append(block)
    not_found = False
    try:
        yield
    except NotFound:
        not_found = True
        raise
    finally:
        blocks.pop()
        records = []
        for record, settled in block:
            if not_found and not settled and record.levelno >= logging.ERROR:
                if not CLIENT_LOGGER.isEnabledFor(logging.DEBUG):
                    continue
                record.levelno, record.levelname = logging.DEBUG, logging.getLevelName(logging.DEBUG)
            records.append(record)
        if blocks:
            blocks[-1].extend((record, True) for record in records)
        else:
            for record in records:
                _emit(record)
