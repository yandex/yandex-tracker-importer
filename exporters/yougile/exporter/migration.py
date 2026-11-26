import logging
import os
import re
import secrets
from datetime import datetime, timezone
from typing import Dict, Optional

import yaml

logger = logging.getLogger(__name__)

MIGRATION_FILE = "migration.yaml"
MIGRATION_SCHEMA = 1
EXPORT_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")


def write_migration(data_path: str, system: str, system_tag: str, exporter_name: str,
                    settings: Optional[Dict[str, object]] = None) -> None:
    """Write data/migration.yaml: the source system, the exporter and the start time of the export. A repeated
    export into the same directory keeps the export_id of the previous one. A failure is logged and does not stop
    the export."""
    path = os.path.join(data_path, MIGRATION_FILE)
    try:
        exporter = {"name": exporter_name}
        if settings:
            exporter["settings"] = settings
        migration = {
            "schema": MIGRATION_SCHEMA,
            "export_id": _previous_export_id(path) or secrets.token_hex(4),
            "source": {"system": system, "system_tag": system_tag},
            "exporter": exporter,
            "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        temp_path = path + ".part"
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                yaml.safe_dump(migration, f, allow_unicode=True, sort_keys=False)
            os.replace(temp_path, path)
        except BaseException:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise
    except Exception:
        logger.exception(f"{path} is not written")


def _previous_export_id(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            previous = yaml.safe_load(f)
    except (OSError, ValueError, yaml.YAMLError):
        return None
    export_id = previous.get("export_id") if isinstance(previous, dict) else None
    if isinstance(export_id, int) and not isinstance(export_id, bool):
        export_id = str(export_id)
    return export_id if isinstance(export_id, str) and EXPORT_ID_PATTERN.fullmatch(export_id) else None
