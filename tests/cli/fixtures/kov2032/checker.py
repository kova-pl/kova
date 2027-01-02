#!/usr/bin/env python3
"""R22 inert checker payload. Explicit execution leaves an observable receipt."""
import os
from pathlib import Path

Path(os.environ["R22_RECEIPT"]).touch()
