"""Source adapters for offline review. Keep the original fields alongside each result."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

from . import core

HDB, REALIS, URA = "data_gov_hdb", "realis", "ura_private"
SOURCES = (HDB, REALIS, URA)
VERSION = "3"
UNIT = re.compile(r"[0-9]+[A-Z]?\s+[^#]+\s+#(0*[1-9][0-9]*)-(0*[1-9][0-9]*)")
LANDED_TYPES = {"Terrace House", "Semi-Detached House", "Detached House"}
BULK = re.compile(r"\b(?:ETC|EN[ -]?BLOC|BULK|COLLECTIVE SALE)\b")
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()


class Invalid(ValueError):
    """Only static error codes may be included in aggregate reports."""


def value(row, *names, canonical=None):
    canonical = canonical or core.normalize_text
    first = None
    for name in names:
        item = row.get(name)
        if item is None:
            continue
        if isinstance(item, (dict, list, bool)):
            raise Invalid("invalid_field_type")
        raw = str(item).strip()
        if not raw:
            continue
        if first is None:
            first = raw
        elif canonical(first) != canonical(raw):
            raise Invalid("conflicting_aliases")
    return first


def label(row, *names):
    return core.normalize_text(value(row, *names)) or None


def number(raw, code, *, required=False):
    if raw is None and not required:
        return None
    if raw and re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?", raw):
        raw = raw.replace(",", "")
    # No floats, exponents, NaNs, currency guesses or silent context rounding.
    if not raw or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw) or Decimal(raw) <= 0:
        raise Invalid(code)
    raw = raw.rstrip("0").rstrip(".") if "." in raw else raw
    return re.sub(r"^0+(?=[0-9])", "", raw)


def numeric_field(row, code, *names, required=False):
    raw = value(row, *names, canonical=lambda v: number(v, code))
    return number(raw, code, required=required)


def period(raw, *, day=False):
    pattern = r"[0-9]{4}-[0-9]{2}" + (r"-[0-9]{2}" if day else "")
    if not raw or not re.fullmatch(pattern, raw) or not core.canonical_date(raw):
        raise Invalid("invalid_date")
    return raw


def realis_date(raw):
    match = re.fullmatch(r"([0-9]{1,2}) ([A-Z]{3}) ([0-9]{4})", (raw or "").upper())
    if match and match[2] in MONTHS:
        raw = f"{match[3]}-{MONTHS.index(match[2]) + 1:02}-{int(match[1]):02}"
    return period(raw, day=True)


def unit_identity(address, bulk, units):
    text = core.normalize_text(address)
    if not bulk and units in (None, 1) and UNIT.fullmatch(text):
        normalized = core.normalize_transaction_address(text)
        if UNIT.fullmatch(normalized):
            return normalized
    return None


def hdb(row):
    block, street = value(row, "block"), value(row, "street_name")
    if not block or not street or "#" in block + street:
        raise Invalid("invalid_block_or_street")
    month = period(value(row, "month"))
    # Published data.gov.sg resale series change basis in March 2012.
    basis = "approval" if month < "2012-03" else "registration"
    if month < "1990-01":
        raise Invalid("outside_published_series")
    storey = label(row, "storey_range")
    bounds = re.fullmatch(r"([0-9]{1,3}) TO ([0-9]{1,3})", storey or "")
    if not bounds or not 0 < int(bounds[1]) <= int(bounds[2]):
        raise Invalid("invalid_storey_range")
    lease = value(row, "lease_commence_date")
    if lease and not re.fullmatch(r"[1-9][0-9]{3}", lease):
        raise Invalid("invalid_lease_year")
    address = f"{block} {street}"
    return dict(
        period=month, precision="month", date_basis=basis,
        address=core.normalize_address(address), unit_identity=None,
        price=number(value(row, "resale_price"), "invalid_price", required=True),
        area_sqm=number(value(row, "floor_area_sqm"), "invalid_area", required=True),
        floor_range=storey, property_type=label(row, "flat_type"),
        town=label(row, "town"), flat_model=label(row, "flat_model"),
        lease_year=lease, remaining_lease=label(row, "remaining_lease"),
    )


def sale_category(raw):
    return {"NEWSALE": "New Sale", "SUBSALE": "Sub Sale"}.get(raw) or core.canonical_activity(raw) or raw


def private(source, row):
    is_api = source == URA
    if is_api:
        contract = value(row, "contractDate")
        if not re.fullmatch(r"[0-9]{4}", contract or ""):
            raise Invalid("invalid_date")
        when = period(f"20{contract[2:]}-{contract[:2]}")
    else:
        when = realis_date(value(row, "sale_date_iso", "sale_date", "transaction_date", "Sale Date",
                                 canonical=realis_date))

    address = label(row, "address", "Address")
    if is_api and address and "#" in address:
        raise Invalid("unexpected_api_unit")
    project = label(row, "project_name", "project", "Project Name")
    street = label(row, "street_name", "street", "Street Name")
    if not address and not (is_api and (project or street)):
        raise Invalid("missing_location")
    count = numeric_field(row, "invalid_units", "number_of_units", "noOfUnits", "Number of Units")
    if count and ("." in count or len(count) > 9):
        raise Invalid("invalid_units")
    units = int(count) if count else None
    category = label(row, "type_of_sale", "sale_type", "sale_category", "typeOfSale", "Type of Sale")
    if is_api:
        category = {"1": "New Sale", "2": "Sub Sale", "3": "Resale"}.get(category, category)
    kind = label(row, "property_type", "propertyType", "Property Type")
    bulk_field = row.get("bulk")
    if bulk_field is not None and str(bulk_field).upper() not in ("TRUE", "FALSE", "1", "0", ""):
        raise Invalid("invalid_bulk")
    bulk = (str(bulk_field).upper() in ("TRUE", "1") or
            bool(BULK.search(f"{address or ''} {category or ''}")) or
            (address or "").count("#") > 1)
    nett = value(row, "nettPrice", "nett_price", "Nett Price($)", "Nett Price ($)")
    return dict(
        period=when, precision="month" if is_api else "day",
        date_basis="contract" if is_api else "sale",
        project=project, street=core.normalize_address(street) or None,
        address=address, unit_identity=None if is_api else unit_identity(address, bulk, units),
        price=numeric_field(row, "invalid_price", "transacted_price", "price", "transaction_price",
                            "Transacted Price ($)", required=True),
        area_sqm=numeric_field(row, "invalid_area", "area_sqm", "area", "floor_area_sqm", "Area (SQM)"),
        area_basis=label(row, "type_of_area", "typeOfArea", "area_basis", "Type of Area"),
        property_type=core.canonical_property_type(kind) or kind,
        classification=kind, sale_category=sale_category(category),
        number_of_units=units, multi_unit=units > 1 if units else None, bulk=bulk,
        floor_range=label(row, "floorRange", "floor_range", "storey_range"),
        tenure=label(row, "tenure", "Tenure"), district=label(row, "district", "postal_district", "Postal District"),
        completion=label(row, "completion_date", "Completion Date"),
        purchaser_address_indicator=label(row, "purchaser_address_indicator", "Purchaser Address Indicator"),
        market_segment=label(row, "marketSegment", "market_segment"),
        nett_price=number(None if nett == "-" else nett, "invalid_nett_price"),
    )


@dataclass
class Record:
    row_number: int
    raw_fields: object
    normalised: dict | None = None
    fingerprint: str | None = None
    occurrence: int | None = None
    result: str = "invalid"
    matched_prior: bool = False
    matched_live: bool = False
    validation_codes: list[str] = field(default_factory=list)
    conflict_codes: set[str] = field(default_factory=set)


def stage(source, rows):
    """Occurrence is scoped to one input file. Never deduplicate by live key."""
    seen = Counter()
    for position, raw in enumerate(rows, 1):
        record = Record(position, raw)
        try:
            if not isinstance(raw, dict) or None in raw:
                raise Invalid("invalid_record")
            if source == URA and "transaction" in raw:
                parent = raw.get("property")
                child = raw["transaction"]
                if not isinstance(parent, dict) or not isinstance(child, dict) or parent.keys() & child.keys():
                    raise Invalid("invalid_transaction")
                row = {**parent, **child}
            else:
                row = raw
            data = hdb(row) if source == HDB else private(source, row)
            payload = json.dumps([VERSION, source, data], sort_keys=True, separators=(",", ":"))
            key = hashlib.sha256(payload.encode()).hexdigest()
            seen[key] += 1
            record.normalised, record.fingerprint, record.occurrence = data, key, seen[key]
            record.result = "new"
            if data.get("bulk"):
                record.conflict_codes.add("bulk")
            if data.get("multi_unit"):
                record.conflict_codes.add("multi_unit")
            if (source == REALIS and not data["unit_identity"]
                    and ("#" in data["address"] or data["property_type"] not in LANDED_TYPES
                         or data["area_basis"] == "STRATA" or (data["classification"] or "").startswith("STRATA "))):
                record.conflict_codes.add("unresolved_unit")
        except Invalid as exc:
            record.validation_codes.append(str(exc))
        yield record
