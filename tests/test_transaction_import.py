"""Synthetic-only input and in-memory reconciliation tests."""

import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest

from scripts.transaction_integrity.import_dry_run import Reference, main, run
from scripts.transaction_integrity.import_records import HDB, REALIS, URA, stage


def hdb(**fields):
    return dict(dict(month="2026-01", block="87B", street_name="SYNTHETIC ROAD",
                     resale_price="400000", storey_range="01 TO 03", flat_type="4 ROOM",
                     floor_area_sqm="92.0", lease_commence_date="1997"), **fields)


def realis(**fields):
    return dict(dict(address="12A SYNTHETIC ROAD #04-09", project_name="TEST COURT",
                     sale_date_iso="2026-01-28", transacted_price="1,000,000.50",
                     property_type="Apartment", type_of_sale="Sub Sale",
                     type_of_area="Strata", area_sqm="95", number_of_units="1"), **fields)


def ura(**fields):
    return dict(dict(project="TEST COURT", contractDate="0126", price="1000000.50",
                     floorRange="01-05", typeOfSale="2", noOfUnits="1"), **fields)


def compare(source, rows, prior=(), live=()):
    reference = Reference(source, live)
    reference.compare(list(stage(source, prior)))
    records = list(stage(source, rows))
    reference.compare(records)
    return records


class ImportRecords(unittest.TestCase):
    def test_hdb_month_semantics_and_raw_values(self):
        rows = [hdb(month=m) for m in ("2012-02", "2012-03")]
        before = copy.deepcopy(rows)
        a, b = stage(HDB, rows)
        self.assertEqual(rows, before)
        self.assertEqual(a.raw_fields, before[0])
        self.assertEqual(a.normalised["period"], "2012-02")
        self.assertEqual(a.normalised["date_basis"], "approval")
        self.assertEqual(b.normalised["date_basis"], "registration")
        self.assertEqual(b.normalised["floor_range"], "01 TO 03")
        self.assertIsNone(b.normalised["unit_identity"])

    def test_hdb_multiplicity_and_live_collision(self):
        rows = [hdb(_id=11), hdb(_id=12), hdb(storey_range="04 TO 06"), hdb(flat_model="NEW")]
        records = compare(HDB, rows)
        self.assertEqual([r.occurrence for r in records], [1, 2, 1, 1])
        self.assertEqual(len({r.fingerprint for r in records}), 3)
        for r in records:
            self.assertIn("live_key_collision", r.conflict_codes)
            self.assertEqual(r.result, "ambiguous")
        replay = compare(HDB, rows, prior=rows)
        self.assertEqual([r.result for r in replay], ["exact"] * 4)

    def test_live_hdb_match_cannot_cover_multiple_occurrences(self):
        live = [dict(source=HDB, address="87B SYNTHETIC ROAD", transaction_date="2026-01-01",
                     transaction_price=400000, floor_level="01 TO 03", floor_area_sqm=92,
                     unit_type="4 ROOM", completion_year=1997)]
        records = compare(HDB, [hdb(), hdb(), hdb(floor_area_sqm=98)], live=live)
        self.assertEqual([r.result for r in records], ["exact", "ambiguous", "ambiguous"])
        for r in records:
            self.assertIn("live_key_collision", r.conflict_codes)
        # The snapshot does not retain flat_model. Never choose between variants.
        for r in compare(HDB, [hdb(flat_model="A"), hdb(flat_model="B")], live=live):
            self.assertEqual(r.result, "ambiguous")
        both, = compare(HDB, [hdb()], prior=[hdb()], live=live)
        self.assertFalse(both.conflict_codes)
        self.assertTrue(both.matched_prior and both.matched_live)
        mismatch, = compare(HDB, [hdb()], prior=[hdb()], live=[dict(live[0], transaction_price=450000)])
        self.assertTrue(mismatch.matched_prior)
        self.assertFalse(mismatch.matched_live)
        self.assertIn("live_disagreement", mismatch.conflict_codes)

    def test_private_sale_identity_includes_block_unit_and_day(self):
        first, block, unit, date = compare(REALIS, [
            realis(), realis(address="12B SYNTHETIC ROAD #04-09"),
            realis(address="12A SYNTHETIC ROAD #04-10"), realis(sale_date_iso="2026-01-29")
        ], prior=[realis()])
        self.assertEqual([r.result for r in (first, block, unit, date)], ["exact", "new", "new", "new"])
        self.assertEqual(first.normalised["unit_identity"], "12A SYNTHETIC RD #04-09")
        self.assertEqual(first.normalised["period"], "2026-01-28")
        self.assertEqual(first.normalised["price"], "1000000.5")
        self.assertEqual(first.normalised["property_type"], "Apartment")
        self.assertEqual(first.normalised["sale_category"], "Sub Sale")
        self.assertEqual(first.normalised["area_basis"], "STRATA")

    def test_correction_candidates_and_ambiguity(self):
        for change in (dict(transacted_price="875000"), dict(type_of_area="Land"),
                       dict(property_type="Condominium"), dict(type_of_sale="Resale")):
            record, = compare(REALIS, [realis(**change)], prior=[realis()])
            self.assertEqual(record.result, "potential_correction")
        changed = realis(transacted_price=900000)
        uncertain, = compare(REALIS, [changed], prior=[realis(), realis(area_sqm=99)])
        self.assertEqual(uncertain.result, "ambiguous")
        identical, = compare(REALIS, [changed], prior=[realis(), realis()])
        self.assertEqual(identical.result, "ambiguous")
        self.assertTrue(all(r.result == "ambiguous" for r in compare(REALIS, [changed, realis()])))

    def test_bulk_markers_and_multiple_units_do_not_create_units(self):
        bulk, multi, basement, unknown = compare(REALIS, [
            realis(address="11 TEST WAY #01-02 ETC"), realis(number_of_units=4),
            realis(address="11 TEST WAY #B1-02"), realis(address="TEST WAY #04-09"),
        ])
        for record in (bulk, multi, basement, unknown):
            self.assertIsNone(record.normalised["unit_identity"])
            self.assertEqual(record.result, "ambiguous")
        self.assertIn("bulk", bulk.conflict_codes)
        self.assertNotIn("multi_unit", bulk.conflict_codes)
        self.assertIn("multi_unit", multi.conflict_codes)
        self.assertNotIn("bulk", multi.conflict_codes)

    def test_ura_is_month_and_range_only_even_when_live_has_a_unit(self):
        live = [dict(source=REALIS, address="12A SYNTHETIC ROAD #04-09", transaction_date="2026-01-28",
                     transaction_price="1000000.5", project_name="TEST COURT")]
        record, = compare(URA, [ura()], live=live)
        self.assertEqual(record.result, "ambiguous")
        self.assertIn("possible_cross_source_overlap", record.conflict_codes)
        self.assertIn("live_key_unknown", record.conflict_codes)
        data = record.normalised
        self.assertEqual(data["period"], "2026-01")
        self.assertEqual(data["floor_range"], "01-05")
        self.assertEqual(data["sale_category"], "Sub Sale")
        self.assertIsNone(data["unit_identity"])
        self.assertIsNone(data["area_basis"])

    def test_invalid_rows_retained_without_fabricated_information(self):
        for source, rows in [
            (HDB, [hdb(month="2026-13"), hdb(storey_range="06 TO 01"), hdb(resale_price="NaN"),
                   hdb(floor_area_sqm=-3), hdb(block=None), None]),
            (REALIS, [realis(sale_date_iso="2026-01"), realis(sale_date_iso="2026-02-29"),
                      realis(number_of_units="1.4"), realis(transacted_price="1,2")]),
            (URA, [ura(contractDate="1326"), ura(price=0), ura(noOfUnits=True)]),
        ]:
            actual = list(stage(source, rows))
            self.assertEqual([r.raw_fields for r in actual], rows)
            for record in actual:
                self.assertEqual(record.result, "invalid")
                self.assertIsNone(record.normalised)
                self.assertTrue(record.validation_codes)
        unknown, = stage(REALIS, [realis(number_of_units=None, property_type="Unlisted", extra="keep")])
        self.assertIsNone(unknown.normalised["number_of_units"])
        self.assertEqual(unknown.normalised["property_type"], "UNLISTED")
        self.assertEqual(unknown.raw_fields["extra"], "keep")


class OfflineCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def fixture(self, name, rows):
        path = self.root / name
        path.write_text(rows if isinstance(rows, str) else json.dumps(rows), encoding="utf-8")
        return path

    def test_replays_overlaps_gaps_and_partial_validation(self):
        prior = self.fixture("history.json", [hdb()])
        next_file = self.fixture("batch.json", [hdb(), hdb(), hdb(month="2026-03"), hdb(resale_price="")])
        renamed = self.fixture("another.json", next_file.read_text())
        later = self.fixture("later.json", [hdb(), hdb(), hdb()])
        report = run(HDB, [prior, next_file, renamed, later], prior=[prior],
                     start="2025-12", end="2026-04")
        a, b, c, d = report["batches"]
        self.assertEqual(a["outcome"], "repeated_file")
        self.assertEqual(c["outcome"], "repeated_file")
        self.assertEqual(report["coverage"]["missing_months"], ["2025-12", "2026-02", "2026-04"])
        self.assertEqual(b["coverage"]["missing_months"], ["2026-02"])
        self.assertEqual(b["exact_matches"], 1)
        self.assertEqual(b["matched_prior"], 1)
        self.assertIsNone(b["matched_live"])
        self.assertEqual(b["duplicate_occurrences"], 1)
        self.assertEqual(b["proposed_additions"], 1)
        self.assertEqual(b["invalid"], 1)
        self.assertEqual(b["ambiguous"], 1)
        self.assertEqual(d["exact_matches"], 2)
        self.assertEqual(d["ambiguous"], 1)

    def test_ura_nested_response_preserves_multiplicity(self):
        path = self.fixture("api.json", {"Status": "Success", "Result": [
            {"street": "TEST WAY", "marketSegment": "RCR", "transaction": [ura(), ura()]}]})
        batch, = run(URA, [path])["batches"]
        self.assertEqual(batch["rows"], 2)
        self.assertEqual(batch["duplicate_occurrences"], 1)
        self.assertEqual(batch["conflicts"]["live_key_unknown"], 2)

    def test_csv_and_live_snapshot_aggregate_only(self):
        path = self.fixture("private.csv",
            'Address,Sale Date,Transacted Price ($),Property Type,Project Name,Area (SQM),Type of Sale\n'
            '12A SYNTHETIC ROAD #04-09,28 Jan 2026,"1,000,000.50",Apartment,TEST COURT,95,Sub Sale\n')
        live = self.fixture("snapshot.json", [dict(source=REALIS, address="12A SYNTHETIC ROAD #04-09",
            transaction_date="2026-01-28", transaction_price="1000000.5", project_name="TEST COURT",
            floor_area_sqm=95, unit_type="Apartment", property_subtype="Sub Sale")])
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--source", REALIS, "--live", str(live), str(path)])
        self.assertEqual(json.loads(out.getvalue())["batches"][0]["exact_matches"], 1)
        for secret in ("#04-09", "SYNTHETIC", "TEST COURT", "private.csv", "1000000"):
            self.assertNotIn(secret, out.getvalue())
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})

    def test_file_failure_does_not_publish_partial_results_or_source_data(self):
        good = self.fixture("good.json", [realis()])
        for bad in ('[{"price":1,"price":2}]', '[{"address":"#04-09"', '[NaN]'):
            path = self.fixture("bad.json", bad)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                main(["--source", REALIS, str(good), str(path)])
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("#04-09", err.getvalue())

    def test_prior_is_not_proof_of_live_import(self):
        prior = self.fixture("prior.json", [realis()])
        live = self.fixture("live.json", [])
        batch = self.fixture("overlap.json", [realis(), realis(address="3 TEST WAY #01-01")])
        for current in (prior, batch):
            report = run(REALIS, [current, current], prior=[prior], live=live)
            first, replay = report["batches"]
            self.assertTrue(report["review_required"])
            self.assertEqual(first["outcome"], "review_required")
            self.assertEqual(first["matched_live"], 0)
            self.assertEqual(first["conflicts"]["prior_unconfirmed_in_snapshot"], 1)
            self.assertEqual(first["proposed_additions"], int(current == batch))
            self.assertEqual(replay["outcome"], "repeated_file")

    def test_live_recheck_accepts_compact_sale_type(self):
        source = self.fixture("prior.json", [realis(type_of_sale="New Sale")])
        live = self.fixture("live.json", [dict(source=REALIS, address=realis()["address"],
            transaction_date="2026-01-28", transaction_price="1000000.50", project_name="TEST COURT",
            floor_area_sqm=95, unit_type="Apartment", property_subtype="NewSale")])
        report = run(REALIS, [source], prior=[source], live=live)
        self.assertFalse(report["review_required"])
        self.assertEqual(report["batches"][0]["matched_live"], 1)
        self.assertEqual(report["batches"][0]["proposed_additions"], 0)

    def test_nett_and_category_aliases(self):
        before = realis(**{"Nett Price($)": "950,000"})
        changed, = compare(REALIS, [realis(**{"Nett Price($)": "960,000"})], prior=[before])
        self.assertEqual(changed.normalised["nett_price"], "960000")
        self.assertEqual(changed.result, "potential_correction")
        same, = compare(REALIS, [realis(type_of_sale="SubSale", **{"Nett Price($)": "-"})],
                        prior=[realis()])
        self.assertEqual(same.result, "exact")
        self.assertIsNone(same.normalised["nett_price"])

    def test_daily_coverage_combines_files_without_inventing_monthly_dates(self):
        a = self.fixture("aug.json", [realis(sale_date_iso="2026-08-25")])
        b = self.fixture("sep.json", [realis(sale_date_iso="2026-09-01")])
        report = run(REALIS, [b, a])
        self.assertTrue(report["review_required"])
        self.assertEqual(report["coverage"]["sale_dates"]["unobserved_intervals"],
                         [dict(start="2026-08-26", end="2026-08-31", days=6)])
        self.assertNotIn("sale_dates", run(HDB, [self.fixture("flat.json", [hdb()])])["coverage"])


class ReconciliationRegressions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.live = dict(source=REALIS, address=realis()["address"], transaction_date="2026-01-28",
                         transaction_price="1000000.50", project_name="TEST COURT",
                         floor_area_sqm=95, unit_type="Apartment", property_subtype="SubSale")

    def fixture(self, name, rows):
        path = self.root / name
        path.write_text(json.dumps(rows))
        return path

    def test_exact_does_not_hide_other_live_unit_day_candidates(self):
        for changes in [dict(transaction_price="900000"),
                        dict(address="12A SYNTHETIC RD #04-09")]:
            for prior in [[], [realis()]]:
                row, = compare(REALIS, [realis()], prior=prior, live=[self.live, dict(self.live, **changes)])
                self.assertFalse(row.matched_live)
                self.assertIn("multiple_live_candidates", row.conflict_codes)
                self.assertEqual(row.result, "exact" if prior else "ambiguous")

    def test_legacy_unit_day_conflicts_are_not_clean_additions(self):
        legacy = dict(self.live, source=URA, address="12A SYNTHETIC RD #04-09",
                      project_name="TEST-COURT", transaction_price="900000")
        row, = compare(REALIS, [realis()], live=[legacy])
        self.assertEqual(row.result, "ambiguous")
        self.assertIn("possible_cross_source_overlap", row.conflict_codes)
        for change in [dict(address="12B SYNTHETIC RD #04-09"), dict(transaction_date="2026-01-29")]:
            other, = compare(REALIS, [realis()], live=[dict(legacy, **change)])
            self.assertEqual(other.result, "new")
        both, = compare(REALIS, [realis()], live=[legacy, self.live])
        self.assertFalse(both.matched_live)
        self.assertEqual(both.result, "ambiguous")

    def test_strata_without_known_unit_requires_review(self):
        for kind in ("Condominium", "Apartment", "Executive Condominium", "EC"):
            for suffix in ("", " #00-00", " #04-00", " #B1-04", " 04-08"):
                row, = compare(REALIS, [realis(property_type=kind, address="12A SYNTHETIC ROAD"+suffix)])
                self.assertIsNone(row.normalised["unit_identity"])
                self.assertIn("unresolved_unit", row.conflict_codes)
                self.assertEqual(row.result, "ambiguous")
        landed, = compare(REALIS, [realis(property_type="Terrace House", type_of_area="Land",
                                            address="12A SYNTHETIC ROAD")])
        self.assertEqual(landed.result, "new")
        self.assertFalse(landed.conflict_codes)

    def test_api_unit_text_never_becomes_normalized_evidence(self):
        row, = stage(URA, [ura(address="12 TEST ROAD #04-09")])
        self.assertEqual(row.result, "invalid")
        self.assertIsNone(row.normalised)
        self.assertIn("unexpected_api_unit", row.validation_codes)

    def test_critical_alias_conflicts_and_equivalent_values(self):
        for fields in [{"Transacted Price ($)": "999"}, {"Sale Date": "29 Jan 2026"},
                       {"Address": "12A SYNTHETIC ROAD #04-10"}, {"Number of Units": 2},
                       {"Area (SQM)": 96}, {"Project Name": "OTHER"}]:
            row, = stage(REALIS, [realis(**fields)])
            self.assertEqual(row.result, "invalid")
            self.assertIn("conflicting_aliases", row.validation_codes)
        row, = stage(REALIS, [realis(price="1000000.5", **{"Sale Date": "28 Jan 2026",
                                                        "Address": "12a synthetic road #04-09"})])
        self.assertEqual(row.result, "new")

    def test_complete_only_detects_losses_and_reduced_counts(self):
        a, b = realis(), realis(address="12A SYNTHETIC ROAD #04-10")
        old = self.fixture("old", [a, a, b])
        now = self.fixture("now", [a])
        args = dict(prior=[old], start="2026-01", end="2026-01")
        partial = run(REALIS, [now], **args)
        self.assertNotIn("snapshot_comparison", partial)
        report = run(REALIS, [now], complete_snapshots=True, **args)
        self.assertTrue(report["review_required"])
        comparison = report["snapshot_comparison"]
        self.assertEqual(comparison["missing_fingerprints"], 1)
        self.assertEqual(comparison["reduced_fingerprints"], 1)
        self.assertEqual(comparison["missing_occurrences"], 2)
        self.assertNotIn("SYNTHETIC", json.dumps(report))

    def test_snapshot_window_required_and_incomplete_data_does_not_imply_withdrawals(self):
        prior = self.fixture("old", [realis()])
        for args in [{}, dict(prior=[prior]), dict(start="2026-01", end="2026-01")]:
            with self.assertRaises(ValueError):
                run(REALIS, [prior], complete_snapshots=True, **args)
        for bad in [[realis(transacted_price="")], [realis(sale_date_iso="2026-02-01")], []]:
            new = self.fixture("new", bad)
            report = run(REALIS, [new], prior=[prior], start="2026-01", end="2026-01",
                         complete_snapshots=True)
            self.assertTrue(report["review_required"])
            self.assertEqual(report["snapshot_comparison"]["status"], "unverified")

    def test_replayed_prior_counts_coverage_only_once(self):
        old = self.fixture("old", [realis()])
        report = run(REALIS, [old, old], prior=[old], start="2026-01", end="2026-01")
        self.assertEqual(report["coverage"]["valid_by_month"], {"2026-01": 1})
        self.assertFalse(report["review_required"])
        self.assertEqual(report["batches"][0]["outcome"], "repeated_file")
        full = run(REALIS, [old], prior=[old], start="2026-01", end="2026-01", complete_snapshots=True)
        self.assertEqual(full["snapshot_comparison"]["missing_occurrences"], 0)
        self.assertFalse(full["review_required"])

    def test_extra_month_flagged(self):
        path = self.fixture("extra", [hdb(), hdb(month="2026-02")])
        report = run(HDB, [path], start="2026-01", end="2026-01")
        self.assertTrue(report["review_required"])
        self.assertEqual(report["batches"][0]["conflicts"]["outside_window"], 1)
        self.assertEqual(report["batches"][0]["proposed_additions"], 1)

    def test_single_disappearance_changes_an_otherwise_clean_report(self):
        a, b = realis(), realis(address="12A SYNTHETIC ROAD #04-10")
        prior, current = self.fixture("earlier", [a, b]), self.fixture("later", [a])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--source", REALIS, "--prior", str(prior), "--start", "2026-01",
                  "--end", "2026-01", "--complete-snapshots", str(current)])
        report = json.loads(out.getvalue())
        self.assertTrue(report["review_required"])
        self.assertEqual(report["snapshot_comparison"]["missing_occurrences"], 1)
        self.assertEqual(report["batches"][0]["outcome"], "review_required")
