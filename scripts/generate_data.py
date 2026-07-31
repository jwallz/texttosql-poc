#!/usr/bin/env python3
"""Generate synthetic IT-professional contact records.

Why 20,000 and not the 100 you first suggested: at 100 rows almost every
realistic filter ("VPs of Security at 1000+ person financial services firms in
the US") returns zero matches, and you end up unable to tell a bad filter from
a small table. The eval set has several four-way combination cases; below
~15,000 rows those collapse to single-digit result sets and stop
discriminating between a correct filter and a nearly-correct one. 20,000 rows
is about 4 MB and loads in seconds.

The distributions here are deliberately skewed rather than uniform -- there are
far more individual contributors than CIOs, and far more US contacts than
Singaporean ones. Uniform test data hides ranking and pagination bugs.

    python scripts/generate_data.py --rows 20000 --out data/contacts.csv
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from faker import Faker  # noqa: E402

from app.vocabulary import (  # noqa: E402
    COUNTRIES,
    INDUSTRIES,
    JOB_FUNCTIONS,
    SIZE_BAND_RANGES,
    TITLE_TEMPLATES,
    US_STATES,
    python_derive_seniority,
)

# Realistic pyramid: most contacts are ICs.
SENIORITY_WEIGHTS = {
    "C-Suite": 4,
    "VP": 8,
    "Director": 15,
    "Manager": 28,
    "Individual Contributor": 45,
}

# US-heavy, as a US-focused data vendor's file would be.
COUNTRY_WEIGHTS = {
    "United States": 52,
    "United Kingdom": 10,
    "Canada": 8,
    "Germany": 7,
    "India": 6,
    "Australia": 5,
    "France": 4,
    "Netherlands": 3,
    "Ireland": 3,
    "Singapore": 2,
}

# Technology companies are over-represented in any IT contact file.
INDUSTRY_WEIGHTS = {
    "Software & Technology": 22,
    "Financial Services": 14,
    "Healthcare & Life Sciences": 11,
    "Manufacturing": 10,
    "Retail & E-commerce": 9,
    "Telecommunications": 7,
    "Insurance": 6,
    "Government & Public Sector": 5,
    "Education": 5,
    "Energy & Utilities": 4,
    "Transportation & Logistics": 4,
    "Media & Entertainment": 3,
}

SIZE_BAND_WEIGHTS = {
    "1-10": 6,
    "11-50": 13,
    "51-200": 19,
    "201-500": 16,
    "501-1000": 14,
    "1001-5000": 16,
    "5001-10000": 9,
    "10001+": 7,
}

COMPANY_SUFFIXES = ["Inc", "LLC", "Group", "Systems", "Technologies", "Solutions", "Labs", "Partners"]

LOCALE_BY_COUNTRY = {
    "United States": "en_US",
    "Canada": "en_CA",
    "United Kingdom": "en_GB",
    "Germany": "de_DE",
    "France": "fr_FR",
    "Netherlands": "nl_NL",
    "Australia": "en_AU",
    "India": "en_IN",
    "Singapore": "en_US",
    "Ireland": "en_IE",
}

FIELDNAMES = [
    "first_name", "last_name", "email", "phone", "job_title", "job_function",
    "company_name", "company_address", "city", "state", "country",
    "postal_code", "industry", "employee_count", "last_verified_at",
]


def weighted_choice(rng: random.Random, weights: dict[str, int]) -> str:
    return rng.choices(list(weights), weights=list(weights.values()), k=1)[0]


def build_company_pool(fakers: dict[str, Faker], rng: random.Random, n_companies: int) -> list[dict]:
    """Contacts cluster into companies -- several people share one employer.
    A flat one-contact-per-company file makes company-level filters useless."""
    pool = []
    for _ in range(n_companies):
        country = weighted_choice(rng, COUNTRY_WEIGHTS)
        fake = fakers[country]
        band = weighted_choice(rng, SIZE_BAND_WEIGHTS)
        lo, hi = SIZE_BAND_RANGES[band]
        # Log-ish skew inside the band so values are not evenly spread.
        employee_count = int(round(lo * (hi / lo) ** rng.random()))

        base = fake.company().replace(",", "").replace(".", "")
        name = f"{base.split()[0]} {rng.choice(COMPANY_SUFFIXES)}" if rng.random() < 0.35 else base

        pool.append(
            {
                "company_name": name,
                "industry": weighted_choice(rng, INDUSTRY_WEIGHTS),
                "employee_count": employee_count,
                "country": country,
                "city": fake.city(),
                "state": rng.choice(US_STATES) if country == "United States" else "",
                "postal_code": fake.postcode(),
                "company_address": fake.street_address(),
                "domain": "".join(ch for ch in name.lower() if ch.isalnum())[:18] or "example",
            }
        )
    return pool


def generate(rows: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    Faker.seed(seed)
    fakers = {c: Faker(LOCALE_BY_COUNTRY[c]) for c in COUNTRIES}

    # ~3.2 contacts per company on average.
    companies = build_company_pool(fakers, rng, max(1, rows // 3))

    seen_emails: set[str] = set()
    records: list[dict] = []
    today = date.today()

    while len(records) < rows:
        company = rng.choice(companies)
        fake = fakers[company["country"]]

        function = rng.choice(JOB_FUNCTIONS)
        seniority = weighted_choice(rng, SENIORITY_WEIGHTS)
        candidates = TITLE_TEMPLATES[function].get(seniority)
        if not candidates:
            continue
        title = rng.choice(candidates)

        first, last = fake.first_name(), fake.last_name()
        stem = f"{first}.{last}".lower()
        stem = "".join(ch for ch in stem if ch.isalnum() or ch == ".")
        email = f"{stem}@{company['domain']}.com"
        if email in seen_emails:
            email = f"{stem}{len(records)}@{company['domain']}.com"
        seen_emails.add(email)

        # 12% of records have no phone -- real vendor files are never complete,
        # and the has_phone filter needs something to bite on.
        phone = "" if rng.random() < 0.12 else fake.phone_number()[:32]

        records.append(
            {
                "first_name": first,
                "last_name": last,
                "email": email,
                "phone": phone,
                "job_title": title,
                "job_function": function,
                "company_name": company["company_name"],
                "company_address": company["company_address"],
                "city": company["city"],
                "state": company["state"],
                "country": company["country"],
                "postal_code": company["postal_code"],
                "industry": company["industry"],
                "employee_count": company["employee_count"],
                "last_verified_at": (today - timedelta(days=rng.randint(0, 540))).isoformat(),
            }
        )

    return records


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=20000)
    ap.add_argument("--seed", type=int, default=42, help="Fixed by default so evals are reproducible.")
    ap.add_argument("--out", default="data/contacts.csv")
    args = ap.parse_args()

    records = generate(args.rows, args.seed)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(records)

    # Sanity summary: if the seniority split looks nothing like SENIORITY_WEIGHTS,
    # a title template is being misclassified by the derivation rules.
    dist: dict[str, int] = {}
    for r in records:
        dist[python_derive_seniority(r["job_title"])] = dist.get(python_derive_seniority(r["job_title"]), 0) + 1

    print(f"Wrote {len(records):,} contacts to {out}")
    print(f"Companies: {len({r['company_name'] for r in records}):,}")
    print("Seniority distribution (derived from title):")
    for level, count in sorted(dist.items(), key=lambda kv: -kv[1]):
        print(f"  {level:<24} {count:>6,}  {count / len(records):>6.1%}")


if __name__ == "__main__":
    main()
