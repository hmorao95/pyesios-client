"""
Module entry point enabling ``python -m pyesios``.

Running the package as a module delegates to :func:`pyesios.cli.main`, which
launches the Fire-generated command-line interface, the same as the ``pyesios``
console script.
"""

from __future__ import annotations

from pyesios.cli import main

if __name__ == "__main__":
    main()
