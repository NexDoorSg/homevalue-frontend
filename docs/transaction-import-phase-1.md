# Transaction import integrity, phase 1

Offline review only. No loader, database connection, promotion, correction, backfill or scheduled job is included. Existing consumers and writers continue to use `public.property_transactions_v2` with its unchanged unique key `(address, transaction_date, transaction_price)`.

## Dry run

From the repository root with Python 3.12+, use only approved local files outside the checkout. Keep originals, snapshots and reports in restricted storage. No credentials are needed.

```sh
python3 -B -m scripts.transaction_integrity.import_dry_run \
  --source data_gov_hdb --start 2026-01 --end 2026-03 \
  --prior /secure/previous.csv --live /secure/snapshot.csv /secure/current.csv
```

Supply one or more files in comparison order. Use UTF-8 CSV with headers or JSON arrays of objects. File-level failures exit 2 without a partial report. Individually invalid input rows remain in memory with their source position, original fields and validation code. The CLI prints aggregate JSON only. Exit 0 means the analysis ran. Check every outcome, gap and flag before relying on it.

| Source | Input contract and precision |
| --- | --- |
| `data_gov_hdb` | [HDB resale series](https://data.gov.sg/datasets?query=hdb+resale+price&resultId=189) fields `month`, `block`, `street_name`, `resale_price`, `storey_range`, `floor_area_sqm`, plus flat and lease metadata. Approval through Feb 2012, registration thereafter. Only the live-key check projects YYYY-MM to day 01, following the current HDB writer. |
| `realis` | Prefer the [staging SQL](../scripts/db/realis_import_reconciliation.sql) fields `address`, `sale_date_iso`, `transacted_price`, `project_name`, `property_type`, `type_of_sale`, `area_sqm`, `type_of_area`, `number_of_units`. The first three are required. Also accepts English DD Mon YYYY dates and comma-grouped prices as in the [recovery notes](realis-historical-tower-recovery-2026-11-07.md). Confirm column mappings for each export. Only a single explicit numeric floor-stack with block and street can identify a unit. Bulk markers and counts above one are separate flags. |
| `ura_private` | [URA Open API](https://eservice.ura.gov.sg/maps/api/) flat rows or a successful JSON envelope with `Result[].transaction[]`. Preserve property context and transaction fields separately. Interpret `contractDate` MMYY in the current API's 20YY series, keep `floorRange` as published, map sale codes 1/2/3 to New Sale/Sub Sale/Resale. No invented address, unit or day. Live-key compatibility stays unknown. |

- Optional `--live` takes a local export covering **all sources** for the period. Include source, address, transaction_date, transaction_price, floor_area_sqm, project_name, street_name, floor_level, completion_year, unit_type and property_subtype. Missing evidence limits matching. Without a snapshot, additions are relative to supplied history only. The tool cannot verify export completeness.
- Repeat `--prior` for earlier files of the same source. The first current copy of a prior file counts toward coverage and is rechecked against any live snapshot. Further byte-identical current copies are skipped by SHA-256. An exact prior match alone cannot confirm database presence. Check prior_unconfirmed_in_snapshot and live_disagreement before treating a batch as complete. Across runs, supply prior files again. The future batch ledger enforces unique source/checksum pairs. A failed batch must be investigated before any future retry.
- Matching assumes overlapping snapshots. Compare normalized source fingerprints by occurrence, taking the maximum multiplicity across files. A second indistinguishable sale remains visible. A live match requires one unambiguous shared-field projection. For HDB this uses block, month, price, range, area, flat type and lease year. For REALIS it requires an explicit unit, date, price, area, project, property type and sale category. A live match cannot establish missing source-only metadata. URA ranges never prove unit identity.
- `matched_prior` and `matched_live` can overlap. An exact source replay can still have live conflicts. A unique changed same-unit/day REALIS candidate is a potential correction. Coarse overlaps, multiple candidates, unresolved units and key collisions require review. No row is selected for promotion. Counts of flags can overlap. Combined coverage counts valid observations across distinct current files, including overlapping observations. Set both expected bounds to detect missing edge months.
- Check the top-level `review_required` flag across all files. For REALIS, `coverage.sale_dates` reports the first and last observed day and internal gaps across valid current inputs. Dates with no observations require investigation and may reflect days without sales. Compare first and last dates with expected boundaries separately. HDB and URA retain monthly precision.
- Parser version 3 flags contradictory field aliases, unresolved strata units and zero placeholders. A landed house can have a building address only. Recompute prior fingerprints from the original files using the same parser version.
- When checking REALIS, historical `ura_private` records with a unit and day can flag conflicts even if the price or project name changes. Multiple candidates for the same unit and day prevent a confirmed live match. A record can still match a prior file. Open API records retain month precision and cannot confirm a live match.
- Processing is in memory. Bound files and snapshots to a consistent review window. Archive unknown metadata with the original file. Fingerprints cover the normalized adapter fields, excluding transport identifiers such as data.gov.sg `_id`. They are comparison evidence only.

## Comparing complete exports

Use `--complete-snapshots` only when both inputs are confirmed complete for the same source, filters and inclusive month window. It requires exactly one prior file, one current file, `--start` and `--end`. For example, compare two consolidated exports of the same month.

```sh
python3 -B -m scripts.transaction_integrity.import_dry_run \
  --source realis --start 2026-01 --end 2026-01 --complete-snapshots \
  --prior /secure/jan-original.csv /secure/jan-refreshed.csv
```

The report counts missing fingerprints, fingerprints with fewer occurrences and total missing occurrences. These can indicate a correction, a withdrawal or an incomplete export. Investigate each difference. The tool never removes records. Invalid prior rows stop the run. Invalid current rows, missing months or out-of-window rows make the comparison unverified. Current rows outside the requested window also trigger review in ordinary mode. Omit the flag for partial, overlapping or split files. The tool cannot verify that all records for an observed month were supplied.

## Future deployment gate and rollback

1. **Stop without a verified recoverable backup.** Record backup/PITR reference, time, owner and recovery point. Restore it to an isolated database and compare the proof below at that recovery point. Rehearse the migration, rollback and role tests there. Verify PostgreSQL 15+, Supabase roles, migration owner, private schema absence, default grants and API/publication exclusions.
2. Choose a quiet window between existing imports. Run [the read-only proof](../scripts/db/transaction_integrity_preflight.sql) with full visibility and stop-on-error. Retain all ordered results privately. The 14 Dec 2026 baseline was 895,263 rows, including 637,545 ura_private, 12,006 realis and 245,712 data_gov_hdb. Investigate drift, null or duplicate IDs, invalid indexes or a missing three-column unique index before proceeding. Account for later scheduled imports with a fresh approved baseline.
3. After independent approval, apply only [the additive migration](../supabase/migrations/20261214010000_transaction_import_foundation.sql) atomically. Verify no application role has schema usage or relation grants, both tables force RLS and the invoker view is private. Keep the schema outside exposed schemas and realtime publications. Repeat the proof on the same server version. Require identical counts, ID hashes, full-row hashes and index definitions. Concurrent writes invalidate the comparison.
4. On any pre-commit failure, roll back the transaction. After commit leave the isolated schema inert and access revoked. Preserve evidence and investigate differences before further action. Only consider separately reviewed removal if the new objects are empty and dependency-free. Never restore over live data or remove existing rows to reconcile a mismatch. Rehearse recovery on an isolated restore first.

Before activation, independently validate licensed source mappings, resolve live-key collisions and overlap policy, then separately review transactional staging, role grants, retention, promotion and monitoring. The schema currently allows administrative access only.

## Local verification

```sh
python3 -B -m unittest discover -s tests -p 'test_transaction*.py'
python3 -B -m unittest discover -s tests -p 'test_recovery_geocoding.py'
node --test tests/hdb-valuation-candidate.test.cjs tests/tower-recovery.test.cjs
pgdir=$(mktemp -d)
npm install --prefix "$pgdir" --ignore-scripts --no-audit --no-fund @electric-sql/pglite@0.4.1
TEST_PGLITE_DIR="$pgdir" node --test tests/transaction-import-postgres.test.cjs
```

The PostgreSQL test uses only a fresh in-memory instance and synthetic roles and rows. It accepts no database URL. The temporary package is outside the frontend dependency tree.
