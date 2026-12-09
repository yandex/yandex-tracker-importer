import logging
import os
import re
from datetime import datetime
from typing import Any, Dict, Iterable, Optional
from urllib.parse import unquote

import yaml

from .transliterate import translit

logger = logging.getLogger(__name__)

TRACKER_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%f%z"


def str_representer(dumper, data):
    """Multiline strings are YAML literal blocks."""
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


yaml.add_representer(str, str_representer)


def dump_to_yaml(prepared_data: Any, file_path: str) -> None:
    """Writes a YAML file through a temporary file: an interrupted run leaves the previous file or no file."""
    part_path = file_path + ".part"
    try:
        with open(part_path, "w", encoding="utf-8") as f:
            yaml.dump(prepared_data, f, allow_unicode=True)
        os.replace(part_path, file_path)
    finally:
        if os.path.exists(part_path):
            os.remove(part_path)


# bytes of a name in a directory or a file name: a file name is at most 255 bytes with the id and the extension
NAME_PART_LIMIT = 150
EXTENSION_LIMIT = 20


def truncate_bytes(text: str, limit: int) -> str:
    """The longest prefix of `text` within `limit` bytes of UTF-8."""
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore")


# Tracker keys of statuses, issue types and fields are at most 30 characters long, names are at most 50
KEY_MAX_LENGTH = 30
NAME_MAX_LENGTH = 50


def title_to_key(title: Optional[str]) -> Optional[str]:
    if title is None:
        return None

    # punctuation separates words
    letters_and_digits = "".join(c if c.isalnum() else " " for c in title)
    words = translit(letters_and_digits).split()
    if not words:
        return None

    camel_case_key = words[0].lower() + "".join(w.capitalize() for w in words[1:])
    # translit only covers Cyrillic; other non-ASCII letters are dropped: a Tracker key is ASCII
    ascii_key = camel_case_key.encode("ascii", "ignore").decode("ascii")
    if not ascii_key:
        return None
    # a Tracker key starts with a letter
    if ascii_key[0].isdigit():
        ascii_key = "k" + ascii_key
    return ascii_key[:KEY_MAX_LENGTH]


def normalize_name(name: str) -> str:
    """Name form for clash checks: case and extra spaces are ignored."""
    return " ".join(name.split()).lower()


class KeyAllocator:
    """Unique Tracker keys, compared ignoring case: a clash of keys gets a numeric suffix."""

    def __init__(self, reserved: Iterable[str] = ()):
        self._taken = {key.lower() for key in reserved}

    def new_raw_key(self, base: str) -> str:
        """`base` as is or with a numeric suffix."""
        key, suffix = base, 2
        while key.lower() in self._taken:
            key = f"{base[:KEY_MAX_LENGTH - len(str(suffix))]}{suffix}"
            suffix += 1
        self._taken.add(key.lower())
        return key

    def new_key(self, name: str, fallback: str, prefix: str = "") -> str:
        """`prefix` goes before the key as is: ``jira_`` keeps the underscore."""
        return self.new_raw_key((prefix + (title_to_key(name) or fallback))[:KEY_MAX_LENGTH])

    def take(self, key: str) -> None:
        self._taken.add(key.lower())


class NameAllocator:
    """Unique Tracker names within the length limit: a taken name gets a « (N)» suffix."""

    def __init__(self, max_length: int = NAME_MAX_LENGTH, reserved: Iterable[str] = ()):
        self._max_length = max_length
        self._taken = {normalize_name(name) for name in reserved}

    def new_name(self, source: str) -> str:
        name, number = source[:self._max_length].rstrip(), 2
        while normalize_name(name) in self._taken:
            suffix = f" ({number})"
            name = source[:self._max_length - len(suffix)].rstrip() + suffix
            number += 1
        self._taken.add(normalize_name(name))
        return name

    def take(self, name: str) -> str:
        """Takes `name` within the length limit even if it is reserved."""
        name = name[:self._max_length].rstrip()
        self._taken.add(normalize_name(name))
        return name


def jira_datetime(value: Any) -> Optional[str]:
    """Moment of the Jira API (``2026-01-10T10:00:00.000+0300``) in the importer format; None for a value of another
    form."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.strptime(value, TRACKER_DATETIME_FORMAT)
    except ValueError:
        try:
            # dates of the Agile API end with «Z»
            moment = datetime.strptime(value.replace("Z", "+0000"), TRACKER_DATETIME_FORMAT)
        except ValueError:
            logger.warning(f"Unrecognized date {value!r} is skipped")
            return None
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}" + moment.strftime("%z")


def jira_date(value: Any) -> Optional[str]:
    """Date of the Jira API ``YYYY-MM-DD``; None for a value of another form."""
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value
    if value:
        logger.warning(f"Unrecognized date {value!r} is skipped")
    return None


def moment(value: str) -> datetime:
    return datetime.strptime(value, TRACKER_DATETIME_FORMAT)


def latest_tracker_datetime(values: Iterable[Optional[str]]) -> Optional[str]:
    """The latest of dates in the importer format; empty values are skipped."""
    dates = [value for value in values if value]
    return max(dates, key=moment) if dates else None


def earliest_tracker_datetime(values: Iterable[Optional[str]]) -> Optional[str]:
    """The earliest of dates in the importer format; empty values are skipped."""
    dates = [value for value in values if value]
    return min(dates, key=moment) if dates else None


def prepare_attachment_filename(original_name: str, attachment_id: str) -> str:
    """File name in the `attachments` directory: path separators and square brackets of the name are replaced,
    the file id is appended."""
    if re.search(r"%[0-9A-Fa-f]{2}", original_name):
        original_name = unquote(original_name)
    # a link of the importer `[name]()` ends at the first closing bracket
    original_name = re.sub(r"[\\/\[\]]", "_", original_name).lstrip(".") or "file"
    if "." not in original_name:
        return f"{truncate_bytes(original_name, NAME_PART_LIMIT)}_{attachment_id}"

    name, ext = original_name.rsplit(".", 1)
    return f"{truncate_bytes(name, NAME_PART_LIMIT)}_{attachment_id}.{truncate_bytes(ext, EXTENSION_LIMIT)}"


def clean_empty(data: Any) -> Any:
    if isinstance(data, dict):
        result: Dict[str, Any] = {}
        for key, value in data.items():
            cleaned_value = clean_empty(value)
            if cleaned_value not in (None, "", [], {}):
                result[key] = cleaned_value
        return result
    if isinstance(data, list):
        items = []
        for item in data:
            cleaned_item = clean_empty(item)
            if cleaned_item not in (None, "", [], {}):
                items.append(cleaned_item)
        return items
    return data
