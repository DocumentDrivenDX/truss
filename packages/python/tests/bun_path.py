# SPDX-License-Identifier: MIT OR Apache-2.0
import os
import shutil

BUN = os.environ.get('TRUSS_BUN_EXECUTABLE') or shutil.which('bun') or 'bun'
