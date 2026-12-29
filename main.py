#!/usr/bin/env python3
"""Entrypoint script for running OCI Catcher Pro directly (`python main.py`)."""

import sys
from oci_catcher.cli import main

if __name__ == "__main__":
    sys.exit(main())
