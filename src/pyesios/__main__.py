"""
This module runs the command-line interface as ``python -m pyesios``.

The ``pyesios`` console script runs the same :func:`pyesios.cli.cli`.
"""

from pyesios.cli import cli  # For the Fire command line that ``python -m`` runs

if __name__ == "__main__":
    cli()
