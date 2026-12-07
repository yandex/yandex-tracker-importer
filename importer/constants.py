# ID группы "Все сотрудники"
ALL_PARTICIPANTS_GROUP_ID = 1

# версия импортёра — дата верхней записи RELEASE_NOTES.md
IMPORTER_VERSION = "2026-12-08"

# форма обратной связи о переносе — после итога импорта и в AGENTS.md
FEEDBACK_FORM_URL = "https://forms.yandex.ru/surveys/13923042.f75cda726ddd93d8738d97439e99643246a6454b/"

# приоритеты только для проектов, портфелей и целей: задачи их не принимают
NON_ISSUE_PRIORITIES = frozenset({"important", "minimal"})

# Адрес веб-интерфейса Трекера по умолчанию, используется в ссылках на вложения внутри текстов
DEFAULT_TRACKER_UI_URL = "https://tracker.yandex.ru"

# Поля задачи, которые API импорта не принимает: они вычисляются Трекером самостоятельно.
# Если передать их в запрос, задача не будет создана: ответ 400 Incorrect data format.
# remotelinks полем не является вовсе — внешние ссылки живут в отдельном ресурсе задачи.
NON_IMPORTABLE_ISSUE_FIELDS = frozenset({
    "sla",
    "emailFrom",
    "emailTo",
    "emailCc",
    "emailCreatedBy",
    "descriptionHtml",
    "commentWithExternalMessageCount",
    "commentWithoutExternalMessageCount",
    "lastCommentUpdatedAt",
    "previousQueue",
    "previousStatus",
    "previousStatusLastAssignee",
    "parent",
    "epic",
    "remotelinks",
})
