"""The base class of :class:`airouter.Client`.

A client holds a Router and forwards to it, so the base is empty when the program runs. Editors and type checkers
read ``_client_base.pyi`` instead, where the base is Router: they then know every method the client forwards.
"""
from __future__ import annotations


class ClientBase:
    """Empty on purpose; see the module description."""
