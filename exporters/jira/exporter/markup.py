import logging
import re
import threading
from typing import Callable, Dict, List, Optional, Tuple

from pyparsing import Forward

# the module of the converter sets the whitespace of the grammar on import
from .jira2markdown import parser as _parser  # noqa: F401
from .jira2markdown.elements import MarkupElements

logger = logging.getLogger(__name__)

_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg", ".webp", ".tif", ".tiff", ".avif")
# size of an image after the converter: {width=300 height=200}
_IMAGE_SIZE = re.compile(r"\{(?:width=(\d+))?\s*(?:height=(\d+))?\}")
# a text without these characters and without block prefixes has no markup: the converter returns it as is
_MARKUP = re.compile(r"[*_\-+{}\[\]!|^~#?\\]|^\s*(?:h[1-6]|bq)\.", re.MULTILINE)

# a user mention: `[~login]` or `[text|~login]`; Jira shows the display name of the user with this login
_MENTION = re.compile(r"\[(?:[^\[\]|\n]*\|)?~([^\[\]|\n]+)\]")
# blocks whose text Jira shows as is
_VERBATIM = re.compile(r"(\{(code|noformat)(?::[^}]*)?\}.*?\{\2\})", re.DOTALL)

# characters of a display name that markdown reads as markup
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]<>~|#!])")
# inline code of markdown: a backslash in it is shown as is
_INLINE_CODE = re.compile(r"`[^`\n]*`")
# code blocks and inline code of markdown
_CODE = re.compile(r"(```.*?```|`[^`\n]*`)", re.DOTALL)
# start of a display name that markdown reads as a list item or a heading underline
_MARKDOWN_LINE_START = re.compile(r"^([-+=]|\d+(?=[.)]))")

_grammar = threading.local()


def convert(text: str) -> str:
    """Jira markup -> markdown by the converter `jira2markdown`. The grammar is built once per thread: building it takes
    most of the time of a conversion, and a grammar is not shared between threads."""
    markup = getattr(_grammar, "markup", None)
    if markup is None:
        elements = MarkupElements()
        inline_markup, markup = Forward(), Forward()
        inline_markup << elements.expr(inline_markup, markup, {}, filter(lambda e: e.is_inline_element, elements))
        markup << elements.expr(inline_markup, markup, {}, elements)
        _grammar.markup = markup
    return markup.transform_string(text)


def is_image(name: str) -> bool:
    return name.lower().endswith(_IMAGE_EXTENSIONS)


def file_link(filename: str, size: str = "") -> str:
    """Link of the importer to an attachment of the issue: an image is shown in the text, `size` is ``=WxH``."""
    return f"![{filename}]({size})" if is_image(filename) else f"[{filename}]()"


def to_markdown(
    text: Optional[str], filenames: Dict[str, str], display_name: Optional[Callable[[str], Optional[str]]] = None,
) -> str:
    """Jira wiki markup -> markdown of Tracker. `filenames` are the attachment files of the issue by their names in
    Jira: an image or a link to an attachment becomes a link of the importer. `display_name` gives the display name of
    a login: a mention of a known user becomes the display name, a mention of an unknown login stays as is. A text that
    is not converted is kept as is."""
    if not text:
        return ""
    text, mentions = _hide_mentions(text, display_name)
    if not _MARKUP.search(text):
        return _show_mentions(text, mentions)
    try:
        converted = convert(text)
    except Exception:
        logger.exception("Failed to convert Jira markup, the text is kept as is")
        converted = text
    # code keeps its text: links to attachments are replaced outside it
    parts = _CODE.split(converted)
    for index in range(0, len(parts), 2):
        parts[index] = _link_attachments(parts[index], filenames)
    return _show_mentions("".join(parts), mentions)


def _link_attachments(text: str, filenames: Dict[str, str]) -> str:
    # longer names first: a name may end another one
    for name in sorted(filenames, key=len, reverse=True):
        filename = filenames[name]
        image = re.escape(f"![{name}]({name})")
        text = re.sub(image + r"(\{[^{}\n]*\})?", lambda m: file_link(filename, _size(m.group(1))), text)
        text = text.replace(f"[{name}]({name})", file_link(filename))
    return text


def _hide_mentions(
    text: str, display_name: Optional[Callable[[str], Optional[str]]],
) -> Tuple[str, Dict[str, Tuple[str, bool]]]:
    """Replaces mentions outside code blocks with placeholders of letters and digits: the converter keeps them, and the
    replacements are put after the conversion. Returns the text and the replacements by placeholders."""
    if "[" not in text or "~" not in text:
        return text, {}
    prefix = "JiraMention"
    while prefix in text:
        prefix += "X"
    mentions: Dict[str, Tuple[str, bool]] = {}

    def replace(match: "re.Match[str]") -> str:
        name = display_name(match.group(1)) if display_name else None
        placeholder = f"{prefix}{len(mentions)}{prefix}"
        # a display name is markdown text; a mention that stays is the text of the source
        mentions[placeholder] = (name, True) if name else (match.group(0), False)
        return placeholder

    parts = _VERBATIM.split(text)
    # split() returns the text, the block and the name of the block in turn
    for index in range(0, len(parts), 3):
        parts[index] = _MENTION.sub(replace, parts[index])
    return "".join(part for index, part in enumerate(parts) if index % 3 != 2), mentions


def _show_mentions(text: str, mentions: Dict[str, Tuple[str, bool]]) -> str:
    """Puts the mentions back: a display name is escaped outside inline code."""
    if not mentions:
        return text

    def in_code(match: "re.Match[str]") -> str:
        code = match.group(0)[1:-1]
        for placeholder, (value, _) in mentions.items():
            code = code.replace(placeholder, value)
        # the fence is longer than the backticks of the code
        fence = "`" * (max((len(run) for run in re.findall("`+", code)), default=0) + 1)
        padding = " " if code.startswith("`") or code.endswith("`") else ""
        return f"{fence}{padding}{code}{padding}{fence}"

    text = _INLINE_CODE.sub(in_code, text)
    for placeholder, (value, is_name) in mentions.items():
        text = text.replace(placeholder, escape_markdown(value) if is_name else value)
    return text


def escape_markdown(text: str) -> str:
    """A text that markdown shows as is, also at the start of a line."""
    escaped = _MARKDOWN_SPECIAL.sub(r"\\\1", text)
    match = _MARKDOWN_LINE_START.match(escaped)
    if not match:
        return escaped
    if match.group(1).isdigit():
        return escaped[:match.end()] + "\\" + escaped[match.end():]
    return "\\" + escaped


def _size(attrs: Optional[str]) -> str:
    match = _IMAGE_SIZE.fullmatch(attrs or "")
    if not match or not match.group(1):
        return ""
    return f"={match.group(1)}x{match.group(2) or ''}"


def links_block(links_by_relation: Dict[str, List[Dict[str, str]]]) -> str:
    """Remote links of an issue at the end of its description, grouped by the relation."""
    lines = ["**Ссылки**"]
    for relation, links in links_by_relation.items():
        if relation:
            lines.append(f"\n*{relation}*")
        lines.extend(f"- [{link.get('title') or link['url']}]({link['url']})" for link in links)
    return "\n".join(lines)


def values_table(values: List[Tuple[str, str]]) -> str:
    """Values of the fields marked ``DUMP!`` in `configs/fields.cfg` as a table at the end of the description."""
    rows = ["| Поле | Значение |", "|---|---|"]
    for name, value in values:
        rows.append(f"| {_cell(name)} | {_cell(value)} |")
    return "**Значения полей**\n\n" + "\n".join(rows)


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")
