# Routine inventory

`routines.json` is the catalog count that ADR-015 D4 asks for. `scripts/inventory-routines.py` installs Truss
into a private `LocalPostgres` store and reads `pg_proc`, `pg_trigger` and `pg_class`; the `python` CI job runs it
with `--check`, so the file cannot drift from the installed SQL.

- **Routines**: `prosecdef`, `proconfig`, `search_path_set`, `proacl`, `proowner`, the source file and an `origin`
  (`release` for `_catalog_runtime`, `source_epoch` for `_security_source_epoch`, `bootstrap` for `_security_bootstrap`).
- **Counts**: 252 release-baseline definers plus 36 bootstrap definers, 288 in total. The installers the script can
  drive install 7 of the 36; the other 29 are read from their SQL source (`bootstrap_sources`, `installed: false`)
  because their installers need subject bindings. `bootstrap_installers_not_run` lists any driven installer that
  was refused.
- **Reconciliation**: 544 routines are 530 release (ADR-015's baseline), 7 source-epoch and 7 bootstrap. `reconciliation.stages`
  gives the counts after each installer: the source-epoch installer adds 7 routines and 4 trigger instances, the security-home
  installer adds 3 tables, and each driven bootstrap installer adds one routine.
- **Triggers** list each table instance with its function and static call closure; `reconciliation` gives the
  distinct trigger names and the table kinds, which differ from ADR-015's text counts (about 60 triggers, 61 tables).
- **Not here**: the D13 threat-model class, the D4 file class and the family are rulings, made by the S0-CLASS slice
  over this data.
- Role names carry a random per-installation suffix; it is replaced by `<installation>` so two installs agree.
