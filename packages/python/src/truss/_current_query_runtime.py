# SPDX-License-Identifier: MIT OR Apache-2.0
"""Current-policy query and disclosure routes: unavailable until UMF ships a native security evaluator.

These routes evaluated UMF security policy with UMF's JavaScript bundle. Truss
does not run JavaScript and does not reimplement UMF semantics (ADR-003), so
both routes report `QueryUnavailable('compiler')` without touching the database.
"""
from .execution import Ok
from .query import QueryUnavailable


def run_current_query(host,transaction,executor,*,sql,document_ids,parameters,maximum_rows,maximum_scan_rows,maximum_bytes):
    return Ok(QueryUnavailable('compiler'))


def run_current_disclosure(host,transaction,executor,*,sql,document_ids,parameters,maximum_rows,maximum_scan_rows,maximum_bytes):
    return Ok(QueryUnavailable('compiler'))
