# SPDX-License-Identifier: MIT OR Apache-2.0
"""Admission of PostgreSQL server versions for the host and catalog runtime paths.

The qualified baseline is the embedded runtime's server version (18.6). PostgreSQL
minor releases of one major version are binary and catalog compatible, so a server of
the same major whose minor is at least the baseline is admitted. A minor is *tested*
only where CI ran it; admission is not a claim that every minor was exercised. A
different major, or an older minor than the baseline, is refused.
"""
from ._runtime_profile import SERVER_VERSION_NUM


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
