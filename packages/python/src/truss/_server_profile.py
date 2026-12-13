# SPDX-License-Identifier: MIT OR Apache-2.0
"""Admission of PostgreSQL server and embedded runtime versions (ADR-012).

The qualified floor is PostgreSQL 18.6 (``180006``) and ``pgserver-pg18>=18.6.1,<19``.
PostgreSQL minor releases of one major version are binary and catalog compatible, so any
server of the floor's major at or above the floor is admitted. A minor is *tested*
only where CI ran it; admission is not a claim that every minor was exercised. A
different major, or an older minor than the floor, is refused.
"""
import re
from ._runtime_profile import RUNTIME_VERSION, SERVER_VERSION_NUM

_RELEASE_RE = re.compile(r'((?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*)(?:\.post(0|[1-9][0-9]*))?')


def _parse_release(version):
    if type(version) is not str:
        return None
    match = _RELEASE_RE.fullmatch(version)
    if match is None:
        return None
    parts = tuple(int(part) for part in match.group(1).split('.'))
    post = int(match.group(2)) if match.group(2) is not None else -1
    return parts, post


def server_version_admitted(server_version_num, baseline=SERVER_VERSION_NUM):
    """True for an exact ``server_version_num`` int/str of the baseline's major at or above it."""
    if isinstance(server_version_num, str):
        if not (server_version_num.isascii() and server_version_num.isdigit()):
            return False
        server_version_num = int(server_version_num)
    if type(server_version_num) is not int:
        return False
    if isinstance(baseline, str):
        baseline = int(baseline)
    return server_version_num // 10000 == baseline // 10000 and server_version_num >= baseline


def runtime_version_admitted(version, floor=RUNTIME_VERSION):
    """True for a ``pgserver-pg18`` release version of the floor's major at or above ``floor``."""
    parsed = _parse_release(version)
    minimum = _parse_release(floor)
    if parsed is None or minimum is None:
        return False
    actual_parts, actual_post = parsed
    floor_parts, floor_post = minimum
    if actual_parts[0] != floor_parts[0]:
        return False
    width = max(len(actual_parts), len(floor_parts))
    actual_key = (actual_parts + (0,) * (width - len(actual_parts)), actual_post)
    floor_key = (floor_parts + (0,) * (width - len(floor_parts)), floor_post)
    return actual_key >= floor_key
