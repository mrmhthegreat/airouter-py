"""Names that are only needed by type checkers, which read ``_typing.pyi`` instead of this file.

Modules used by the router take a Router as an argument but must not import :mod:`airouter.router`, because it
imports them. They import the name from here, under ``TYPE_CHECKING``.
"""
from typing import Any

Router = Any
