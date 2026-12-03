"""Seed the CRM sandbox with 1,000 intentionally messy contact records.

Faults injected (all deterministic from one RNG seed):
* ~18% duplicate records: nicknames, last-name typos, personal Gmail next to
  work email, +tags, case/whitespace noise, job changes
* hard negatives: common names (e.g. two "Priya Sharma"s) at different
  companies that must NOT be merged
* ~69% of contacts with no persona, and inflated/odd titles
* ~25% orphaned contacts (no account), many on subdomains (mail.acme.com)
  or sister TLDs (acme.co.uk) of their real account
* phones in mixed formats, states as "Calif." / "california", e-mails with
  upper case and stray spaces, a few duplicate and domain-less accounts

The engine never reads `seed_truth`; only evals do.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta

import duckdb

ANCHOR = datetime(2026, 11, 30, 9, 0, 0)

FIRST = [
    "James", "Mary", "Robert", "Patricia", "John", "Jennifer", "Michael", "Linda", "William", "Elizabeth",
    "David", "Barbara", "Richard", "Susan", "Joseph", "Jessica", "Thomas", "Sarah", "Christopher", "Karen",
    "Daniel", "Nancy", "Matthew", "Lisa", "Anthony", "Margaret", "Steven", "Sandra", "Andrew", "Ashley",
    "Nicholas", "Emily", "Samuel", "Katherine", "Alexander", "Victoria", "Benjamin", "Rachel", "Edward", "Megan",
    "Priya", "Arjun", "Ananya", "Rahul", "Neha", "Vikram", "Aisha", "Rohan", "Kavya", "Siddharth",
    "Wei", "Mei", "Hiroshi", "Yuki", "Min-jun", "Ji-woo", "Carlos", "Sofia", "Mateo", "Lucia",
    "Olivia", "Liam", "Noah", "Emma", "Ava", "Ethan", "Mia", "Lucas", "Isabella", "Mason",
    "Fatima", "Omar", "Layla", "Hassan", "Zara", "Ibrahim", "Chloe", "Gabriel", "Hannah", "Leo",
]
LAST = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis", "Rodriguez", "Martinez",
    "Hernandez", "Lopez", "Gonzalez", "Wilson", "Anderson", "Thomas", "Taylor", "Moore", "Jackson", "Martin",
    "Lee", "Perez", "Thompson", "White", "Harris", "Sanchez", "Clark", "Ramirez", "Lewis", "Robinson",
    "Walker", "Young", "Allen", "King", "Wright", "Scott", "Torres", "Nguyen", "Hill", "Flores",
    "Sharma", "Patel", "Gupta", "Iyer", "Reddy", "Nair", "Kapoor", "Mehta", "Chen", "Wang",
    "Tanaka", "Suzuki", "Kim", "Park", "O'Brien", "McDonald", "Fitzgerald", "Novak", "Kowalski", "Schmidt",
    "Muller", "Rossi", "Bianchi", "Dubois", "Laurent", "Silva", "Santos", "Costa", "Haddad", "Khan",
    "Ali", "Okafor", "Mensah", "Andersen", "Larsen", "Berg", "Van der Berg", "De Luca", "Fischer", "Weber",
]
NICK = {
    "Robert": "Bob", "William": "Bill", "James": "Jim", "Michael": "Mike", "David": "Dave",
    "Christopher": "Chris", "Thomas": "Tom", "Daniel": "Dan", "Matthew": "Matt", "Joseph": "Joe",
    "Anthony": "Tony", "Steven": "Steve", "Nicholas": "Nick", "Alexander": "Alex", "Samuel": "Sam",
    "Benjamin": "Ben", "Andrew": "Andy", "Katherine": "Kate", "Elizabeth": "Liz", "Jennifer": "Jen",
    "Susan": "Sue", "Margaret": "Maggie", "Victoria": "Vicky", "Richard": "Rick", "Edward": "Ed",
    "Siddharth": "Sid", "Vikram": "Vik",
}

COMPANY_WORDS_A = [
    "Acme", "Globex", "Initech", "Umbrella", "Stark", "Wayne", "Hooli", "Pied", "Vandelay", "Wonka",
    "Cyberdyne", "Soylent", "Tyrell", "Massive", "Aperture", "Nimbus", "Vertex", "Quantum", "Lumen", "Nova",
    "Atlas", "Orbit", "Helix", "Cobalt", "Ember", "Summit", "Harbor", "Pioneer", "Beacon", "Zenith",
    "Crimson", "Indigo", "Saffron", "Juniper", "Maple", "Cedar", "Granite", "Falcon", "Otter", "Lynx",
    "Kestrel", "Mosaic", "Prism", "Vector", "Signal", "Northwind", "Bluefin", "Redwood", "Silverline", "Brightpath",
]
COMPANY_WORDS_B = ["Labs", "Systems", "Analytics", "Cloud", "Robotics", "Health", "Logistics", "Software", "AI", "Data"]
INDUSTRIES = ["SaaS", "Fintech", "Healthtech", "Logistics", "Developer Tools", "AI/ML", "E-commerce", "Cybersecurity"]
TLDS = [".com"] * 7 + [".io", ".ai", ".co"]
CC_SISTERS = [".co.uk", ".de", ".com.au", ".in", ".fr"]
SUBDOMAINS = ["mail", "email", "eu", "us", "corp", "go", "uk"]
STATES = [
    ("CA", "California", "Calif."), ("NY", "New York", "new york"), ("TX", "Texas", "Tex."),
    ("WA", "Washington", "Wash."), ("MA", "Massachusetts", "Mass."), ("IL", "Illinois", "Ill."),
    ("CO", "Colorado", "Colo."), ("FL", "Florida", "Fla."), ("GA", "Georgia", "georgia"), ("NJ", "New Jersey", "new jersey"),
]
AREA = ["415", "212", "512", "206", "617", "312", "303", "305", "404", "201", "650", "646"]

TITLES: dict[str, list[str]] = {
    "executive": ["CEO", "Founder & CEO", "Co-Founder", "President", "COO", "General Manager", "Managing Director"],
    "engineering": ["Software Engineer", "Senior Software Engineer", "VP Engineering", "CTO", "Engineering Manager",
                    "Staff Engineer", "Data Scientist", "DevOps Engineer", "Director of Platform Engineering", "ML Engineer"],
    "product": ["Product Manager", "Senior Product Manager", "Head of Product", "VP Product", "Product Designer", "UX Researcher"],
    "sales": ["Account Executive", "Enterprise Account Executive", "SDR", "BDR Manager", "VP Sales", "Chief Revenue Officer",
              "Director of Sales", "Head of Partnerships"],
    "marketing": ["Marketing Manager", "Demand Generation Manager", "VP Marketing", "CMO", "Content Marketing Lead",
                  "Product Marketing Manager", "Growth Marketing Director"],
    "revops": ["Revenue Operations Manager", "RevOps Analyst", "Sales Operations Manager", "Director of Revenue Operations",
               "GTM Engineer", "Salesforce Admin", "Marketing Operations Manager"],
    "customer_success": ["Customer Success Manager", "VP Customer Success", "Head of Support", "Implementation Manager",
                         "Director of Customer Experience"],
    "finance": ["CFO", "Controller", "FP&A Manager", "VP Finance", "Senior Accountant", "Procurement Manager"],
    "it_security": ["CISO", "IT Manager", "Director of IT", "Security Engineer", "Compliance Manager", "Systems Administrator"],
    "people": ["Head of People", "Talent Acquisition Lead", "HR Manager", "Recruiter", "VP People"],
}
PERSONA_WEIGHTS = {
    "engineering": 18, "sales": 16, "marketing": 12, "revops": 10, "executive": 10, "product": 8,
    "customer_success": 8, "finance": 6, "it_security": 6, "people": 6,
}
# Titles rules can't place; ground truth for the persona eval.
ODD_TITLES: list[tuple[str, str]] = [
    ("Revenue Wizard", "sales"), ("Chief Happiness Officer", "people"), ("Growth Hacker in Residence", "marketing"),
    ("Code Ninja", "engineering"), ("Head of Making Customers Smile", "customer_success"),
    ("Pipeline Plumber", "revops"), ("Money Person", "finance"), ("Builder", "engineering"),
    ("Deal Closer Extraordinaire", "sales"), ("Chief Storyteller", "marketing"), ("Keeper of the Funnel", "revops"),
    ("Talent Magnet", "people"), ("Bug Exterminator", "engineering"), ("Numbers Guru", "finance"),
    ("Digital Evangelist", "marketing"), ("Firewall Whisperer", "it_security"), ("The Boss", "executive"),
    ("Startup Janitor (I do everything)", "executive"), ("Hustler-in-Chief", "sales"), ("Roadmap Shepherd", "product"),
    ("Ops Wrangler, Go-to-Market Systems", "revops"), ("Customer Champion", "customer_success"),
    ("Pixel Pusher", "product"), ("Head of Vibes", "people"), ("asdf", "none"), ("-", "none"), ("n/a", "none"),
]
HARD_NEGATIVE_NAMES = [("Priya", "Sharma"), ("John", "Smith"), ("Michael", "Chen"), ("Sarah", "Kim"), ("David", "Lee")]


@dataclass
class Company:
    key: str
    name: str
    domain: str
    sister_domain: str | None
    industry: str
    employees: int
    country: str


@dataclass
class Person:
    key: str
    first: str
    last: str
    company: Company | None
    persona: str
    title: str
    phone: str
    state: tuple[str, str, str]


def _messy_phone(rng: random.Random, area: str, mid: str, end: str) -> str:
    fmts = [
        f"({area}) {mid}-{end}", f"{area}-{mid}-{end}", f"{area}.{mid}.{end}", f"+1 {area} {mid} {end}",
        f"1{area}{mid}{end}", f"{area}{mid}{end}", f"+1-{area}-{mid}-{end}", f"+1{area}{mid}{end}",
    ]
    return rng.choice(fmts)


def build(seed: int = 42, n_records: int = 1000, dup_rate: float = 0.18):
    rng = random.Random(seed)

    # --- companies ------------------------------------------------------------
    companies: list[Company] = []
    used_names: set[str] = set()
    for i, a in enumerate(COMPANY_WORDS_A):
        for _ in range(3):
            b = rng.choice(COMPANY_WORDS_B)
            name = f"{a} {b}"
            if name not in used_names:
                break
        if name in used_names:
            continue
        used_names.add(name)
        slug = (a + ("" if rng.random() < 0.6 else b)).lower()
        tld = rng.choice(TLDS)
        country = rng.choice(["US"] * 6 + ["GB", "IN", "DE", "AU"])
        sister = f"{slug}{rng.choice(CC_SISTERS)}" if rng.random() < 0.3 else None
        companies.append(Company(f"co{i:03d}", name, f"{slug}{tld}", sister, rng.choice(INDUSTRIES),
                                 rng.choice([12, 35, 80, 150, 400, 1200, 5000]), country))

    # --- unique people ----------------------------------------------------------
    n_dupes = round(n_records * dup_rate)
    n_unique = n_records - n_dupes
    people: list[Person] = []
    used_pairs: set[tuple[str, str]] = set()
    personas = list(PERSONA_WEIGHTS)
    weights = [PERSONA_WEIGHTS[p] for p in personas]
    odd_pool = list(ODD_TITLES)
    rng.shuffle(odd_pool)

    def new_person(first: str, last: str, company: Company | None) -> Person:
        if odd_pool and rng.random() < 0.05:
            title, persona = odd_pool.pop()
        else:
            persona = rng.choices(personas, weights)[0]
            title = rng.choice(TITLES[persona])
        area, mid, end = rng.choice(AREA), f"{rng.randint(200, 989)}", f"{rng.randint(0, 9999):04d}"
        return Person(f"p{len(people):04d}", first, last, company, persona, title,
                      f"{area}|{mid}|{end}", rng.choice(STATES))

    for first, last in HARD_NEGATIVE_NAMES:
        for co in rng.sample(companies, 2):
            people.append(new_person(first, last, co))
        used_pairs.add((first, last))

    while len(people) < n_unique:
        first, last = rng.choice(FIRST), rng.choice(LAST)
        if (first, last) in used_pairs:
            continue
        used_pairs.add((first, last))
        company = None if rng.random() < 0.06 else rng.choice(companies)  # freelancers on Gmail
        people.append(new_person(first, last, company))

    # --- records ----------------------------------------------------------------
    contacts: list[dict] = []
    truth: list[dict] = []
    used_emails: dict[str, str] = {}  # one mailbox belongs to one person

    def email_for(p: Person, variant: str = "work") -> str:
        f, l = p.first.lower().replace("-", ""), p.last.lower().replace(" ", "").replace("'", "")
        if p.company is None or variant == "personal":
            return rng.choice([f"{f}.{l}", f"{f}{l}", f"{f[0]}{l}{rng.randint(1, 99)}"]) + "@" + rng.choice(
                ["gmail.com", "gmail.com", "yahoo.com", "outlook.com"])
        for pattern in rng.sample([f"{f}.{l}", f"{f}", f"{f[0]}{l}", f"{f}{l[0]}"], 4) + [f"{f}.{l}.{p.key}"]:
            addr = f"{pattern}@{p.company.domain}"
            if used_emails.get(addr, p.key) == p.key:
                used_emails[addr] = p.key
                return addr
        return addr

    def base_record(p: Person) -> dict:
        area, mid, end = p.phone.split("|")
        code, full, alias = p.state
        days_ago = rng.randint(1, 400)
        return {
            "first_name": p.first,
            "last_name": p.last,
            "email": email_for(p),
            "phone": _messy_phone(rng, area, mid, end) if rng.random() > 0.12 else None,
            "title": p.title,
            "persona": None,
            "seniority": None,
            "account_id": f"acct_{p.company.key}" if p.company else None,
            "state": rng.choice([code, code, full, alias]) if p.company is None or p.company.country == "US" else None,
            "country": (p.company.country if p.company else "US"),
            "lead_status": rng.choice(["new", "new", "contacted", "contacted", "nurture"]),
            "lifecycle_stage": rng.choice(["lead", "lead", "mql", "sql"]),
            "do_not_contact": False,
            "source": rng.choice(["csv_import", "webform", "list_upload", "event_badge_scan", "zoominfo_export"]),
            "last_activity_at": ANCHOR - timedelta(days=days_ago),
            "created_at": ANCHOR - timedelta(days=days_ago + rng.randint(0, 300)),
        }

    def mess_up(rec: dict, p: Person) -> dict:
        r = rng.random
        if r() < 0.15:
            rec["email"] = rng.choice([rec["email"].upper(), f" {rec['email']} ", rec["email"].capitalize()])
        if r() < 0.10:
            rec["first_name"] = rng.choice([rec["first_name"].upper(), rec["first_name"].lower(), f" {rec['first_name']}"])
        if r() < 0.08:
            rec["last_name"] = rng.choice([rec["last_name"].upper(), rec["last_name"].lower()])
        if r() < 0.06 and rec["title"] and len(rec["title"]) > 4:
            rec["title"] = rng.choice([rec["title"].upper(), f"  {rec['title']}  "])
        if r() < 0.06:
            rec["country"] = rng.choice(["USA", "United States", "U.S.", "us"]) if rec["country"] == "US" else rec["country"]
        return rec

    def orphanize(rec: dict, p: Person) -> dict:
        """Drop the account link; often move the email to a subdomain or sister TLD."""
        if p.company is None:
            return rec
        rec["account_id"] = None
        local = rec["email"].strip().split("@")[0]
        roll = rng.random()
        if roll < 0.35:
            rec["email"] = f"{local}@{rng.choice(SUBDOMAINS)}.{p.company.domain}"
        elif roll < 0.55 and p.company.sister_domain:
            rec["email"] = f"{local}@{p.company.sister_domain}"
        return rec

    for p in people:
        rec = mess_up(base_record(p), p)
        if rng.random() < 0.31:  # some contacts already carry a persona
            rec["persona"] = p.persona if p.persona != "none" else None
        if rng.random() < 0.25:
            rec = orphanize(rec, p)
        contacts.append(rec)
        truth.append({"person_key": p.key, "true_persona": p.persona,
                      "true_account_id": f"acct_{p.company.key}" if p.company else None})

    # --- duplicates -----------------------------------------------------------
    dup_targets = rng.sample(range(len(people)), n_dupes)
    for idx in dup_targets:
        p = people[idx]
        orig = contacts[idx]
        rec = base_record(p)
        rec["phone"] = orig["phone"] if rng.random() < 0.5 else rec["phone"]
        kind = rng.choice(["nickname", "typo", "personal", "plus_tag", "case", "job_title", "nickname_personal"])
        if kind in ("nickname", "nickname_personal") and p.first in NICK:
            rec["first_name"] = NICK[p.first]
        elif kind == "typo" and len(p.last) > 4:
            j = rng.randint(1, len(p.last) - 2)
            rec["last_name"] = p.last[:j] + p.last[j + 1] + p.last[j] + p.last[j + 2 :]
            rec["email"] = orig["email"].strip().lower()
        if kind in ("personal", "nickname_personal"):
            rec["email"] = email_for(p, "personal")
            rec["account_id"] = None
            rec["phone"] = orig["phone"] or rec["phone"]
        elif kind == "plus_tag":
            local, dom = orig["email"].strip().lower().split("@")
            rec["email"] = f"{local}+{rng.choice(['webinar', 'g2', 'news', 'event'])}@{dom}"
        elif kind == "case":
            rec["email"] = orig["email"].strip().upper()
        elif kind == "job_title":
            rec["email"] = orig["email"].strip().lower()
            alt = rng.choice(TITLES.get(p.persona, ["Consultant"]))
            rec["title"] = alt
        elif kind == "nickname":
            rec["email"] = orig["email"].strip().lower()
        if rng.random() < 0.3:
            rec["account_id"] = None
        rec = mess_up(rec, p)
        contacts.append(rec)
        truth.append({"person_key": p.key, "true_persona": p.persona,
                      "true_account_id": f"acct_{p.company.key}" if p.company else None})

    # Shuffle record order, then assign stable IDs.
    order = list(range(len(contacts)))
    rng.shuffle(order)
    contacts = [contacts[i] for i in order]
    truth = [truth[i] for i in order]
    for i, (c, t) in enumerate(zip(contacts, truth)):
        c["contact_id"] = f"c_{i:05d}"
        t["contact_id"] = c["contact_id"]

    # --- accounts -------------------------------------------------------------
    accounts = []
    for co in companies:
        accounts.append({
            "account_id": f"acct_{co.key}", "name": co.name,
            "domain": rng.choice([co.domain, co.domain, f"www.{co.domain}", f"https://{co.domain}/", co.domain.upper()]),
            "industry": co.industry, "employee_count": co.employees, "country": co.country,
            "created_at": ANCHOR - timedelta(days=rng.randint(100, 900)),
        })
    # A few duplicate accounts and domain-less accounts.
    for co in rng.sample(companies, 6):
        accounts.append({
            "account_id": f"acct_{co.key}_dup", "name": rng.choice([f"{co.name}, Inc.", co.name.upper(), f"{co.name} LLC"]),
            "domain": None if rng.random() < 0.5 else co.domain, "industry": None, "employee_count": None,
            "country": co.country, "created_at": ANCHOR - timedelta(days=rng.randint(10, 90)),
        })

    # --- open tasks (some on future duplicate losers, to prove re-pointing) ---------
    tasks = []
    for i, c in enumerate(rng.sample(contacts, 40)):
        tasks.append({
            "task_id": f"t_seed_{i:03d}", "contact_id": c["contact_id"],
            "subject": rng.choice(["Follow up on demo", "Send pricing", "Check in after trial", "Book discovery call"]),
            "body": None, "due_date": (ANCHOR + timedelta(days=rng.randint(1, 30))).date(), "status": "open",
            "created_by": "seed", "created_at": ANCHOR - timedelta(days=rng.randint(1, 20)),
        })
    return accounts, contacts, truth, tasks


def seed(con: duckdb.DuckDBPyConnection, *, seed: int = 42, n_records: int = 1000) -> dict[str, int]:
    accounts, contacts, truth, tasks = build(seed=seed, n_records=n_records)
    for table in ("crm_audit_log", "agent_runs", "merge_review_queue", "reply_events",
                  "crm_tasks", "crm_contacts", "crm_accounts"):
        con.execute(f"DELETE FROM {table}")
    con.execute("CREATE OR REPLACE TABLE seed_truth (contact_id VARCHAR, person_key VARCHAR, true_persona VARCHAR, true_account_id VARCHAR)")

    def insert(table: str, recs: list[dict]) -> None:
        if not recs:
            return
        cols = list(recs[0])
        con.executemany(
            f"INSERT INTO {table} ({', '.join(cols)}, updated_at) VALUES ({', '.join('?' for _ in cols)}, ?)",
            [[r.get(c) for c in cols] + [r.get("created_at", ANCHOR)] for r in recs],
        )

    insert("crm_accounts", accounts)
    insert("crm_contacts", contacts)
    insert("crm_tasks", tasks)
    con.executemany(
        "INSERT INTO seed_truth VALUES (?, ?, ?, ?)",
        [[t["contact_id"], t["person_key"], t["true_persona"], t["true_account_id"]] for t in truth],
    )
    return {"accounts": len(accounts), "contacts": len(contacts), "tasks": len(tasks),
            "unique_people": len({t["person_key"] for t in truth})}
