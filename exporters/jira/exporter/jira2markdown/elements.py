from typing import Iterable, Type

from pyparsing import Forward, MatchFirst, ParseExpression

from .markup.advanced import Code, Noformat, Panel
from .markup.base import AbstractMarkup
from .markup.headings import Headings
from .markup.images import Image
from .markup.links import Attachment, Link, MailTo, Mention, Url
from .markup.lists import OrderedList, UnorderedList
from .markup.tables import Table
from .markup.text_breaks import LineBreak, Mdash, Ndash, Ruler
from .markup.text_effects import (
    BlockQuote,
    Bold,
    Color,
    Emphasis,
    EscSpecialChars,
    InlineQuote,
    Monospaced,
    Quote,
    Strikethrough,
    Subscript,
    Superscript,
    Underline,
)


class MarkupElements(list):
    def __init__(self, seq: Iterable = ()):
        super().__init__(
            seq
            or [
                UnorderedList,
                OrderedList,
                Code,
                Noformat,
                Monospaced,
                Mention,
                MailTo,
                Attachment,
                Link,
                Url,
                Image,
                Table,
                Headings,
                Quote,
                BlockQuote,
                Panel,
                Bold,
                Ndash,
                Mdash,
                Ruler,
                Strikethrough,
                Underline,
                Emphasis,
                InlineQuote,
                Superscript,
                Subscript,
                Color,
                LineBreak,
                EscSpecialChars,
            ],
        )

    def insert_after(self, element: Type[AbstractMarkup], new_element: Type[AbstractMarkup]):
        index = self.index(element)
        self.insert(index + 1, new_element)

    def replace(self, old_element: Type[AbstractMarkup], new_element: Type[AbstractMarkup]):
        index = self.index(old_element)
        self[index] = new_element

    def expr(
        self,
        inline_markup: Forward,
        markup: Forward,
        usernames: dict,
        elements: Iterable[Type[AbstractMarkup]],
    ) -> ParseExpression:
        return MatchFirst(
            [element(inline_markup=inline_markup, markup=markup, usernames=usernames).expr for element in elements],
        )
