from typing import TYPE_CHECKING, Any

from . import fn
from .conditions import all_of, any_of
from .engine import BIDBMS, Column, Query, QueryTable, Sequence
from .functions import col
from .hints import instead_of
from .types import TYPES, ColumnType, IntegrityError

__all__ = [
    "BIDBMS",
    "TYPES",
    "Column",
    "ColumnType",
    "IntegrityError",
    "Query",
    "QueryTable",
    "Sequence",
    "all_of",
    "any_of",
    "col",
    "fn",
]

if not TYPE_CHECKING:  # or a type checker would accept any name

    def __getattr__(name: str) -> Any:
        message = instead_of("bidbms", name)
        # an import drops the message of any other kind of error
        error = ImportError if ". Write " in message else AttributeError
        raise error(message)
