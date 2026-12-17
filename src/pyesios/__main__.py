"""
Run the command-line interface as ``python -m pyesios``.

The ``pyesios`` console script runs the same :func:`pyesios.cli.cli`.
"""

from pyesios.cli import cli

if __name__ == "__main__":
    cli()
