"""Fail fast and legibly on an unsupported Python.

This package uses PEP 604 union syntax (``list[str] | None``) in Pydantic
models. ``from __future__ import annotations`` defers those to strings, so the
imports themselves succeed on 3.9 and the failure surfaces much later as a
40-line Pydantic traceback ending in:

    TypeError: unsupported operand type(s) for |: 'types.GenericAlias' and 'NoneType'

which points at Pydantic internals rather than at the real problem. macOS ships
3.9 as the system python3, so `python3 -m venv .venv` inherits it by default --
an easy trap, and one that only bites once you import app.filters, long after
the loader and the connection diagnostic have run happily.
"""

import sys

if sys.version_info < (3, 10):
    raise RuntimeError(
        f"This project needs Python 3.10 or newer; this interpreter is "
        f"{sys.version_info.major}.{sys.version_info.minor} ({sys.executable}).\n"
        "\n"
        "macOS ships 3.9 as the default python3, so a venv created with\n"
        "`python3 -m venv .venv` inherits it. Rebuild on a newer interpreter:\n"
        "\n"
        "    brew install python@3.12\n"
        "    deactivate\n"
        "    rm -rf .venv\n"
        "    python3.12 -m venv .venv\n"
        "    source .venv/bin/activate\n"
        "    pip install -r requirements.txt\n"
        "\n"
        "3.12 also matches PYTHON_VERSION in render.yaml, so local behaviour\n"
        "matches the deployed service."
    )
