"""Fields of Tracker that a global field of the export must not repeat: a global field with a taken key or name is not
created (the name of a field is unique in the organization in both languages)."""

# keys of the system fields of Tracker and of the issue in the format of the importer
SYSTEM_FIELD_KEYS = frozenset({
    "access", "affectedVersions", "aliases", "assignee", "attachments", "boards",
    "checklistDone", "checklistItems", "checklistTotal", "commentWithExternalMessageCount", "commentWithoutExternalMessageCount", "comments",
    "components", "createdAt", "createdBy", "deadline", "description", "descriptionHtml",
    "emailCc", "emailCreatedBy", "emailFrom", "emailTo", "end", "epic",
    "estimation", "favoritedBy", "fixVersions", "followers", "followingGroups", "followingMaillists",
    "hoursPerDay", "key", "lastCommentUpdatedAt", "lastQueue", "linkedGoals", "links",
    "linksCount", "metricItems", "numberOfSubIssues", "originalEstimation", "paletteColor", "parent",
    "parentIssueLinkChain", "remotelinks", "participantPercents", "participantPercentsTotal", "pendingReplyFrom", "possibleSpam", "previousQueue",
    "previousStatus", "previousStatusLastAssignee", "priority", "project", "queue", "receivedReplyFor",
    "resolution", "resolvedAt", "resolvedBy", "sfDecoration", "sla", "spent",
    "sprint", "start", "status", "statusStartTime", "statusType", "storyPoints",
    "summary", "tags", "type", "unique", "updatedAt", "updatedBy",
    "votedBy", "votes", "worklogs",
})

# names of the system fields of Tracker in both languages
SYSTEM_FIELD_NAMES = frozenset({
    "Access", "Affected Version", "Aliases", "Assignee", "Author",
    "Boards", "Checklist", "Checklist Done", "Checklist Total", "Color",
    "Components", "Created", "Created By email to", "Deadline", "Decoration",
    "Description", "Email Cc", "Email From", "Email To", "End Date",
    "Epic", "Estimate", "Favorited By", "Fix Version", "Followers",
    "Followers (Groups)", "Hours per day", "Key", "Last Comment", "Last status change",
    "Linked goals", "Maillists", "Metrics", "Modifier", "Number of comments with message",
    "Number of comments without message", "Old Queue", "Original Estimate", "Parent issue", "Parent issue link chain",
    "Participant percents", "Participant percents total", "Pending reply from", "Possible spam", "Previous Assignee",
    "Previous Status", "Previous queue", "Priority", "Project", "Queue",
    "Received reply for", "Resolution", "Resolved", "Resolver", "SLA",
    "Sprint", "Start Date", "Status", "Status type", "Story Points",
    "Summary", "Tags", "Time Spent", "Type", "UUID",
    "Undefined message", "Updated", "Voted By", "Votes", "Автор",
    "Возможно спам", "Всего пунктов в чеклисте", "Выполненные пункты чеклиста", "Дата завершения", "Дата начала",
    "Дедлайн", "Доски", "Доступ", "Задача", "Затрачено времени",
    "Изменил", "Исполнитель", "Исполнитель в предыдущем статусе", "Исправить в версиях", "Ключ",
    "Комментариев без сообщения", "Комментариев с сообщением", "Компоненты", "Кому", "Копия",
    "Метрики", "Наблюдатели", "Наблюдатели (группы)", "Найдено в версиях", "Нужен ответ пользователя",
    "Обновлено", "Описание", "От", "Оформление", "Оценка",
    "Очередь", "Первоначальная оценка", "Пользователь получил ответ", "Последний комментарий", "Предыдущая очередь",
    "Предыдущий статус", "Приоритет", "Проголосовали", "Проголосовало", "Проект",
    "Процент участия", "Разрешен", "Рассылки", "Резолюция", "Решивший",
    "Родительский тикет", "Связанные цели", "Синонимы", "Создано", "Создано по письму на адрес",
    "Спринт", "Старая очередь", "Статус", "Статус изменен", "Суммарный процент участия",
    "Теги", "Тип", "Тип статуса", "Цвет", "Цепочка родительских тикетов",
    "Часов в день", "Чеклист",
})
