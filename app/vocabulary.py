"""Single source of truth for every controlled value in the contacts table.

The data generator, the filter DSL, and the prompts all import from here.
If a value is not in this file, the agent is not allowed to filter on it.
That constraint is most of what makes text-to-SQL reliable.
"""

from __future__ import annotations

# -----------------------------------------------------------------------------
# Derived / computed dimensions
# -----------------------------------------------------------------------------

SENIORITY_LEVELS = [
    "C-Suite",
    "VP",
    "Director",
    "Manager",
    "Individual Contributor",
]

COMPANY_SIZE_BANDS = [
    "1-10",
    "11-50",
    "51-200",
    "201-500",
    "501-1000",
    "1001-5000",
    "5001-10000",
    "10001+",
]

# Upper/lower headcount bounds per band, used by the generator and by tests
# to confirm the DB's derive_size_band() agrees with Python.
SIZE_BAND_RANGES = {
    "1-10": (1, 10),
    "11-50": (11, 50),
    "51-200": (51, 200),
    "201-500": (201, 500),
    "501-1000": (501, 1000),
    "1001-5000": (1001, 5000),
    "5001-10000": (5001, 10000),
    "10001+": (10001, 250000),
}

# -----------------------------------------------------------------------------
# Base dimensions
# -----------------------------------------------------------------------------

JOB_FUNCTIONS = [
    "IT Infrastructure",
    "Software Engineering",
    "Data & Analytics",
    "Information Security",
    "DevOps & SRE",
    "Cloud Architecture",
    "Product Management",
    "IT Procurement",
    "Quality Assurance",
    "Executive Leadership",
]

INDUSTRIES = [
    "Software & Technology",
    "Financial Services",
    "Healthcare & Life Sciences",
    "Manufacturing",
    "Retail & E-commerce",
    "Telecommunications",
    "Government & Public Sector",
    "Education",
    "Energy & Utilities",
    "Transportation & Logistics",
    "Insurance",
    "Media & Entertainment",
]

COUNTRIES = [
    "United States",
    "Canada",
    "United Kingdom",
    "Germany",
    "France",
    "Netherlands",
    "Australia",
    "India",
    "Singapore",
    "Ireland",
]

# US states used by the generator; the agent may filter on any of these.
US_STATES = [
    "CA", "NY", "TX", "MA", "WA", "IL", "GA", "CO", "NC", "VA",
    "FL", "PA", "OH", "MI", "AZ", "NJ", "MN", "OR", "UT", "TN",
]

# -----------------------------------------------------------------------------
# Title templates per (job_function, seniority_level).
# The generator uses these; derive_seniority() in SQL must classify each of
# them back to the seniority it was generated under. tests/ asserts exactly that,
# which is how we know the Python rules and the SQL rules have not drifted.
# -----------------------------------------------------------------------------

TITLE_TEMPLATES: dict[str, dict[str, list[str]]] = {
    "IT Infrastructure": {
        "C-Suite": ["Chief Information Officer", "CIO", "Chief Technology Officer"],
        "VP": ["VP of IT", "Vice President of Infrastructure", "SVP, Information Technology", "Head of IT"],
        "Director": ["Director of IT", "IT Director", "Director, Network Operations"],
        "Manager": ["IT Manager", "Infrastructure Manager", "Network Operations Lead", "Systems Manager"],
        "Individual Contributor": ["Systems Administrator", "Network Engineer", "IT Specialist", "Desktop Support Analyst"],
    },
    "Software Engineering": {
        "C-Suite": ["Chief Technology Officer", "CTO", "Co-Founder"],
        "VP": ["VP of Engineering", "Vice President, Software Development", "Head of Engineering"],
        "Director": ["Director of Engineering", "Engineering Director", "Director, Platform Engineering"],
        "Manager": ["Engineering Manager", "Software Development Manager", "Principal Engineer", "Staff Engineer", "Tech Lead"],
        "Individual Contributor": ["Software Engineer", "Senior Software Engineer", "Backend Developer", "Full Stack Developer"],
    },
    "Data & Analytics": {
        "C-Suite": ["Chief Data Officer", "Chief Analytics Officer"],
        "VP": ["VP of Data", "Vice President, Analytics", "Head of Data Science"],
        "Director": ["Director of Analytics", "Director, Data Engineering"],
        "Manager": ["Data Engineering Manager", "Analytics Manager", "Principal Data Scientist", "Data Team Lead"],
        "Individual Contributor": ["Data Engineer", "Data Analyst", "Data Scientist", "BI Developer"],
    },
    "Information Security": {
        "C-Suite": ["Chief Information Security Officer", "CISO"],
        "VP": ["VP of Security", "Vice President, Information Security", "Head of Security"],
        "Director": ["Director of Information Security", "Security Director"],
        "Manager": ["Security Manager", "SOC Manager", "Principal Security Engineer", "Security Team Lead"],
        "Individual Contributor": ["Security Engineer", "Security Analyst", "Penetration Tester", "GRC Analyst"],
    },
    "DevOps & SRE": {
        "C-Suite": ["Chief Technology Officer"],
        "VP": ["VP of Platform Engineering", "Head of Site Reliability"],
        "Director": ["Director of DevOps", "Director, Site Reliability Engineering"],
        "Manager": ["DevOps Manager", "SRE Manager", "Principal SRE", "Platform Lead"],
        "Individual Contributor": ["DevOps Engineer", "Site Reliability Engineer", "Build Engineer", "Release Engineer"],
    },
    "Cloud Architecture": {
        "C-Suite": ["Chief Architect", "Chief Technology Officer"],
        "VP": ["VP of Cloud Strategy", "Head of Cloud"],
        "Director": ["Director of Cloud Architecture", "Director, Cloud Platform"],
        "Manager": ["Cloud Architecture Manager", "Principal Cloud Architect", "Cloud Team Lead"],
        "Individual Contributor": ["Cloud Architect", "Solutions Architect", "Cloud Engineer", "AWS Engineer"],
    },
    "Product Management": {
        "C-Suite": ["Chief Product Officer"],
        "VP": ["VP of Product", "Vice President, Product Management", "Head of Product"],
        "Director": ["Director of Product", "Group Product Director"],
        "Manager": ["Product Manager", "Senior Product Manager", "Principal Product Manager"],
        "Individual Contributor": ["Associate Product Owner", "Product Analyst", "Product Owner"],
    },
    "IT Procurement": {
        "C-Suite": ["Chief Procurement Officer"],
        "VP": ["VP of Procurement", "Head of Vendor Management"],
        "Director": ["Director of IT Procurement", "Director, Strategic Sourcing"],
        "Manager": ["IT Procurement Manager", "Vendor Management Lead", "Sourcing Manager"],
        "Individual Contributor": ["Procurement Analyst", "IT Buyer", "Contract Specialist"],
    },
    "Quality Assurance": {
        "C-Suite": ["Chief Quality Officer"],
        "VP": ["VP of Quality Engineering", "Head of QA"],
        "Director": ["Director of Quality Assurance", "Director, Test Engineering"],
        "Manager": ["QA Manager", "Test Engineering Manager", "QA Lead"],
        "Individual Contributor": ["QA Engineer", "Test Automation Engineer", "SDET"],
    },
    "Executive Leadership": {
        "C-Suite": ["Chief Executive Officer", "CEO", "President", "Founder", "Chief Operating Officer"],
        "VP": ["Executive Vice President", "SVP, Corporate Strategy"],
        "Director": ["Director of Business Operations"],
        "Manager": ["Business Operations Lead", "Corporate Strategy Lead"],
        "Individual Contributor": ["Business Operations Analyst", "Executive Assistant"],
    },
}


def python_derive_seniority(title: str) -> str:
    """Mirror of the SQL derive_seniority() function.

    Only used by tests and by the offline SQLite harness. Production reads the
    generated column, so the DB is always authoritative.
    """
    import re

    t = title.lower()
    # VP is tested first so "Executive Vice President" does not fall into the
    # C-Suite branch via the word "president". Mirrors the SQL branch order.
    if re.search(r"\bvp\b|\bsvp\b|\bevp\b|vice\s+president|\bhead\s+of\b", t):
        return "VP"
    # "owner" is deliberately NOT a C-Suite keyword: "Product Owner" and
    # "Service Owner" are individual-contributor titles and they outnumber
    # "Business Owner" by a wide margin in real IT contact data.
    if re.search(
        r"\bchief\b|\bfounder\b|\bco-founder\b|\bpresident\b"
        r"|\b(ceo|cto|cio|ciso|cdo|cfo|coo|cmo|cpo|cro|cao)\b",
        t,
    ):
        return "C-Suite"
    if re.search(r"\bdirector\b|\bdir\b", t):
        return "Director"
    if re.search(r"\bmanager\b|\bmgr\b|\blead\b|\bsupervisor\b|\bprincipal\b|\bstaff\b", t):
        return "Manager"
    return "Individual Contributor"


def python_derive_size_band(n: int | None) -> str:
    """Mirror of the SQL derive_size_band() function."""
    if n is None:
        return "Unknown"
    for band, (lo, hi) in SIZE_BAND_RANGES.items():
        if lo <= n <= hi:
            return band
    return "10001+"
