"""Offline, aggregate-only transaction reconciliation. No database or network client."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from . import core
from .import_records import HDB, REALIS, SOURCES, URA, VERSION, label, number, period, sale_category, stage, value


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def reject_constant(_):
    raise ValueError("non-finite JSON number")


def read_file(path, source):
    content = path.read_bytes()
    checksum = hashlib.sha256(content).hexdigest()
    text = content.decode("utf-8-sig")
    if path.suffix.lower() == ".csv":
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        fields = reader.fieldnames
        if not fields or len(set(fields)) != len(fields) or not all(fields):
            raise ValueError("bad headers")
        return checksum, reader
    rows = json.loads(text, parse_float=Decimal, object_pairs_hook=unique_fields,
                      parse_constant=reject_constant)
    if source == URA and isinstance(rows, dict):
        if rows.get("Status") != "Success" or not isinstance(rows.get("Result"), list):
            raise ValueError("unsuccessful response")
        rows = rows["Result"]
    if not isinstance(rows, list):
        raise ValueError("expected array")
    if source == URA:
        return checksum, expand_ura(rows)
    return checksum, rows


def expand_ura(rows):
    for row in rows:
        if not isinstance(row, dict) or "transaction" not in row:
            yield row
            continue
        if not isinstance(row["transaction"], list):
            raise ValueError("bad transaction array")
        parent = {k: v for k, v in row.items() if k != "transaction"}
        for child in row["transaction"]:
            yield {"property": parent, "transaction": child}


def live_shape(row):
    """Read only fields available on the legacy table. No inferred URA day."""
    if not isinstance(row, dict) or None in row or row.get("source") not in SOURCES:
        raise ValueError("invalid snapshot")
    source = row["source"]
    date = period(value(row, "transaction_date"), day=True)
    price = number(value(row, "transaction_price"), "invalid_price", required=True)
    address = value(row, "address")
    if not address and source != URA:
        raise ValueError("missing address")
    kind, sale = label(row, "unit_type"), label(row, "property_subtype")
    return dict(
        period=date[:7] if source == HDB and date.endswith("-01") else date,
        price=price, address=core.normalize_address(address) if source == HDB else label(row, "address"),
        project=label(row, "project_name"), street=core.normalize_address(value(row, "street_name")),
        floor_range=label(row, "floor_level"), lease_year=value(row, "completion_year"),
        area_sqm=number(value(row, "floor_area_sqm"), "invalid_area"),
        property_type=kind if source == HDB else core.canonical_property_type(kind),
        sale_category=sale_category(sale),
    )


def comparable(source, data):
    """Exact on *shared fields* only. A sparse or range-only private row cannot establish a unit."""
    if source == URA:
        return None
    common = (data["period"], data["price"], data["area_sqm"], data["property_type"])
    if source == HDB:
        key = common + (data["address"], data["floor_range"], data["lease_year"])
    else:
        key = common + (data["address"], data["project"], data["sale_category"])
    return key if all(key) else None


def live_key(source, data, raw):
    # Literal address, as in sync.transform and the existing REALIS SQL.
    # Do not manufacture an address/day for the Open API.
    if source == URA:
        return None
    if source == HDB:
        address = f"{value(raw, 'block')} {value(raw, 'street_name')}"
        return address, data["period"] + "-01", data["price"]
    return value(raw, "address", "Address"), data["period"], data["price"]


def anchors(source, data):
    """Candidate evidence only. Never match a unit by project or floor range."""
    when, address, price = data["period"], data["address"], data["price"]
    if source == HDB:
        yield ("block_price", address, when, price)
        yield ("block_shape", address, when, data["floor_range"], data["area_sqm"])
    elif source == REALIS:
        yield ("address_day", core.normalize_transaction_address(address), when)
    else:
        for location in filter(None, (data["project"], data["street"])):
            yield ("coarse_price", location, when[:7], price)
            yield ("coarse_shape", location, when[:7], data["floor_range"], data["area_sqm"])


class Reference:
    """One source's earlier snapshots plus an optional mixed-source live export."""

    def __init__(self, source, live=None):
        self.source = source
        self.has_snapshot = live is not None
        self.files = set()
        self.multiplicity = Counter()
        self.candidates = defaultdict(set)
        self.keys = defaultdict(set)
        self.shared = defaultdict(set)
        # Index only the keys needed for comparison, never retain raw live rows.
        for i, row in enumerate(live if live is not None else ()):
            data = live_shape(row)
            ref = ("live", i)
            if row.get("address") and source != URA:
                self.keys[row["address"], row["transaction_date"], data["price"]].add(ref)
            if row["source"] == source:
                for anchor in anchors(source, data):
                    self.candidates[anchor].add(ref)
                key = comparable(source, data)
                if key:
                    self.shared[key].add(ref)
            elif {source, row["source"]} == {REALIS, URA}:
                if data["project"]:
                    self.candidates["cross", data["project"], data["period"][:7], data["price"]].add(ref)
                # Legacy ura_private rows can contain a full unit and day. Use
                # them as conflict evidence only, never as a confirmed match.
                if source == REALIS and "#" in (data["address"] or ""):
                    address = core.normalize_transaction_address(data["address"])
                    self.candidates["cross_unit_day", address, data["period"]].add(ref)

    def compare(self, records):
        source = self.source
        file_keys = Counter()
        file_anchors = defaultdict(set)
        shared_variants = defaultdict(set)
        valid = [r for r in records if r.normalised]
        for r in valid:
            data = r.normalised
            key = live_key(source, data, r.raw_fields)
            if key:
                file_keys[key] += 1
            if source == REALIS:
                for anchor in anchors(source, data):
                    file_anchors[anchor].add(r.fingerprint)
            if shared := comparable(source, data):
                shared_variants[shared].add(r.fingerprint)

        for r in valid:
            data, flags = r.normalised, r.conflict_codes
            key = live_key(source, data, r.raw_fields)
            shared = comparable(source, data)
            r.matched_prior = r.occurrence <= self.multiplicity[r.fingerprint]
            related = set()
            for anchor in anchors(source, data):
                related.update(self.candidates.get(anchor, ()))
                if source == REALIS and len(file_anchors[anchor]) > 1:
                    flags.add("same_address_day")
            occupants = self.keys.get(key, set())
            refs = related | occupants
            prior_ref = ("source", (r.fingerprint, r.occurrence))
            different_prior = any(ref[0] == "source" and ref != prior_ref for ref in refs)
            cross = set()
            if data.get("project"):
                cross.update(self.candidates.get(
                    ("cross", data["project"], data["period"][:7], data["price"]), ()))
            if source == REALIS and data["unit_identity"]:
                cross.update(self.candidates.get(
                    ("cross_unit_day", data["unit_identity"], data["period"]), ()))
            if cross:
                flags.add("possible_cross_source_overlap")
            if source == REALIS and len(cross | {ref for ref in refs if ref[0] == "live"}) > 1:
                flags.add("multiple_live_candidates")
            live_matches = self.shared.get(shared, set())
            r.matched_live = bool(
                len(live_matches) == 1 and r.occurrence == 1
                and len(shared_variants[shared]) == 1
                and (source == HDB or data["unit_identity"])
                and not different_prior and not flags
            )
            accounted = {prior_ref}
            if r.matched_live:
                accounted.update(live_matches)
            if not key:
                flags.add("live_key_unknown")
            elif file_keys[key] > 1 or occupants - accounted:
                flags.add("live_key_collision")
            if r.occurrence > 1:
                flags.add("repeated_occurrence")
            if r.matched_prior or r.matched_live:
                r.result = "exact"
                if different_prior:
                    flags.add("multiple_prior_candidates")
                if self.has_snapshot and r.matched_prior and not r.matched_live:
                    flags.add("live_disagreement" if any(t == "live" for t, _ in refs)
                              else "prior_unconfirmed_in_snapshot")
            elif refs or flags - {"live_key_unknown"}:
                if (len(refs) == 1 and source == REALIS and data["unit_identity"]
                        and not (flags - {"live_key_collision"})
                        and related):
                    r.result = "potential_correction"
                    flags.add("changed_unit_sale")
                else:
                    r.result = "ambiguous"
                    if refs:
                        flags.add("possible_overlap")

        # Compare the whole file before advancing the per-fingerprint high water
        # mark. Two overlapping snapshots are not two independent sales.
        for r in valid:
            self.multiplicity[r.fingerprint] = max(self.multiplicity[r.fingerprint], r.occurrence)
            ref = ("source", (r.fingerprint, r.occurrence))
            for anchor in anchors(source, r.normalised):
                self.candidates[anchor].add(ref)
            key = live_key(source, r.normalised, r.raw_fields)
            if key:
                self.keys[key].add(ref)


def month_index(month):
    year, month = map(int, month.split("-"))
    return year * 12 + month - 1


def coverage(months, start=None, end=None):
    first = start or min(months, default=None)
    last = end or max(months, default=None)
    missing = []
    if first and last:
        if first > last:
            raise ValueError("invalid window")
        for index in range(month_index(first), month_index(last) + 1):
            year, offset = divmod(index, 12)
            current = f"{year:04}-{offset + 1:02}"
            if current not in months:
                missing.append(current)
    return dict(valid_by_month=months, start=first, end=last, missing_months=missing)


def day_coverage(days):
    observed = sorted(date.fromisoformat(day) for day in days)
    one = timedelta(days=1)
    gaps = [dict(start=str(a + one), end=str(b - one), days=(b - a).days - 1)
            for a, b in zip(observed, observed[1:]) if b - a > one]
    return dict(first=min(days, default=None), last=max(days, default=None),
                unobserved_intervals=gaps)


def snapshot_delta(previous, current):
    """Compare validated, same-window snapshots. A loss is not proof of withdrawal."""
    losses = previous - current
    missing = sum(key not in current for key in losses)
    return dict(status="compared", missing_fingerprints=missing,
                reduced_fingerprints=len(losses) - missing, missing_occurrences=losses.total())


def run(source, files, *, prior=(), live=None, start=None, end=None, complete_snapshots=False):
    if start:
        period(start)
    if end:
        period(end)
    if start and end and start > end:
        raise ValueError("invalid window")
    if complete_snapshots and not (start and end and len(prior) == len(files) == 1):
        raise ValueError("declare one complete file per side and both month boundaries")
    reference = Reference(source, read_file(live, None)[1] if live else None)
    reports = []
    combined = Counter()
    days = set()
    checked = set()
    snapshots = []
    for history, paths in ((True, prior), (False, files)):
        for path in paths:
            checksum, rows = read_file(path, source)
            # A previous export does not prove that its rows reached the database.
            if checksum in reference.files and (history or checksum in checked):
                if not history:
                    reports.append(dict(sha256=checksum, outcome="repeated_file", proposed_additions=0))
                continue
            replay = checksum in reference.files
            reference.files.add(checksum)
            records = list(stage(source, rows))
            months = Counter()
            for record in records:
                if record.normalised:
                    month = record.normalised["period"][:7]
                    months[month] += 1
                    if (start and month < start) or (end and month > end):
                        record.conflict_codes.add("outside_window")
            if complete_snapshots:
                incomplete = (coverage(months, start, end)["missing_months"]
                              or any(r.validation_codes or "outside_window" in r.conflict_codes
                                     for r in records))
                snapshots.append(None if incomplete else Counter(r.fingerprint for r in records))
            reference.compare(records)
            if history:
                if any(r.validation_codes for r in records):
                    raise ValueError("invalid prior")
                continue
            checked.add(checksum)
            if source == REALIS:
                days.update(r.normalised["period"] for r in records if r.normalised)
            results = Counter(r.result for r in records)
            conflicts = Counter(code for r in records for code in r.conflict_codes)
            errors = Counter(code for r in records for code in r.validation_codes)
            combined.update(months)
            window = coverage(months)
            review = conflicts or errors or not records or window["missing_months"]
            outcome = "repeated_file" if replay and not live else "reconciled"
            reports.append(dict(
                sha256=checksum, rows=len(records), coverage=window, replay_of_prior=replay,
                outcome="review_required" if review else outcome,
                exact_matches=results["exact"], proposed_additions=results["new"],
                matched_prior=sum(r.matched_prior for r in records),
                matched_live=sum(r.matched_live for r in records) if live else None,
                potential_corrections=results["potential_correction"], ambiguous=results["ambiguous"],
                invalid=results["invalid"], validation_errors=errors, conflicts=conflicts,
                conflict_rows=sum(bool(r.conflict_codes) for r in records),
                duplicate_occurrences=conflicts["repeated_occurrence"],
            ))
    window = coverage(combined, start, end)
    if source == REALIS:
        window["sale_dates"] = day_coverage(days)
    review = bool(window["missing_months"] or window.get("sale_dates", {}).get("unobserved_intervals")
                  or not combined or any(b["outcome"] == "review_required" for b in reports))
    report = dict(mode="offline_dry_run", source=source, parser_version=VERSION, review_required=review,
                  live_snapshot_supplied=bool(live), prior_files=len(prior),
                  coverage=window, batches=reports)
    if complete_snapshots:
        comparison = (dict(status="unverified") if None in snapshots else snapshot_delta(*snapshots))
        report["snapshot_comparison"] = comparison
        if comparison["status"] == "unverified" or comparison["missing_occurrences"]:
            report["review_required"] = True
            reports[0]["outcome"] = "review_required"
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, choices=SOURCES)
    parser.add_argument("--prior", action="append", type=Path, default=[])
    parser.add_argument("--live", type=Path, help="Local property_transactions_v2 snapshot")
    parser.add_argument("--start", help="Expected first YYYY-MM")
    parser.add_argument("--end", help="Expected last YYYY-MM")
    parser.add_argument("--complete-snapshots", action="store_true",
                        help="Compare one prior and one current complete export for the same --start/--end")
    parser.add_argument("files", nargs="+", type=Path)
    try:
        report = run(**vars(parser.parse_args(argv)))
    except (ValueError, OSError, csv.Error, RecursionError):
        parser.error("Cannot validate input, snapshot or period. No partial report produced.")
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
