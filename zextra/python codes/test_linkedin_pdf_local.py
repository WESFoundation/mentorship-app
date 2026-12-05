"""LinkedIn PDF autofill WITHOUT any API key: the server reads LinkedIn's own PDF layout.

Builds a small PDF laid out like LinkedIn's "Save to PDF" export and checks the parser,
the route (no ANTHROPIC_API_KEY), and that an unreadable file gets a clear message.
Disposable SQLite only.
"""
import datetime as dt
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_guard import bootstrap, ensure_test_schema, use_disposable_db  # noqa: E402

use_disposable_db(__file__)
bootstrap()
ensure_test_schema()
os.environ.pop("ANTHROPIC_API_KEY", None)

import app as application  # noqa: E402,F401
import linkedin_pdf_local  # noqa: E402
from app import app, db, User  # noqa: E402

failures = []


def check(label, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + label + (("  -> " + str(extra)) if extra else ""))
    if not cond:
        failures.append(label)


def make_pdf(lines):
    """A one-page PDF with one text line per row (Helvetica 10pt)."""
    def esc(t):
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    body = ["BT", "/F1 10 Tf", "12 TL", "40 800 Td"]
    for ln in lines:
        body.append(f"({esc(ln)}) Tj T*")
    body.append("ET")
    stream = "\n".join(body).encode("latin-1", "replace")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for o in offs:
        out += b"%010d 00000 n \n" % o
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)
    return bytes(out)


LINES = [
    "Contact", "www.linkedin.com/in/jane-doe-123 (LinkedIn)",
    "Top Skills", "Python", "SQL", "Airflow",
    "Languages", "English (Native or Bilingual)",
    "Certifications", "AWS Solutions Architect", "Scrum Master",
    "Jane Doe", "Senior Data Engineer at Acme Analytics", "Luxembourg",
    "Summary", "I build data platforms.",
    "Experience",
    "Acme Analytics", "Senior Data Engineer", "January 2020 - Present (5 years)", "Luxembourg",
    "DataCo", "Data Engineer", "June 2016 - December 2019 (3 years 7 months)", "Berlin",
    "Education",
    "State College", "Bachelor of Science - BS, Mathematics · (2009 - 2013)",
    "University of Luxembourg", "Master of Science - MS, Computer Science · (2013 - 2015)",
]
pdf = make_pdf(LINES)

# ------------------------------------------------------------------ parser
p = linkedin_pdf_local.read_pdf(pdf)
check("skills read", p["skills"] == ["Python", "SQL", "Airflow"], p["skills"])
check("certifications read", p["certifications"] == ["AWS Solutions Architect", "Scrum Master"], p["certifications"])
check("current job = newest entry", (p["current_title"], p["current_company"]) == ("Senior Data Engineer", "Acme Analytics"),
      (p["current_title"], p["current_company"]))
check("previous job title read", p["previous_title"] == "Data Engineer", p["previous_title"])
check("years of experience from the earliest start", p["years_experience"] == dt.datetime.utcnow().year - 2016, p["years_experience"])
check("newest education first", p["education"] and p["education"][0]["school"] == "University of Luxembourg"
      and p["education"][0]["degree"] == "Master of Science - MS" and p["education"][0]["field"] == "Computer Science"
      and p["education"][0]["end_year"] == "2015", p["education"][:1])
check("headline read", p["headline"] == "Senior Data Engineer at Acme Analytics", p["headline"])
check("profile link read", p["linkedin_url"] == "https://www.linkedin.com/in/jane-doe-123", p["linkedin_url"])

# two roles at the same company (no second company line)
same = make_pdf(["Experience", "Acme", "Lead Engineer", "March 2022 - Present (3 years)", "Engineer", "May 2018 - March 2022 (3 years 11 months)",
                 "Education", "MIT", "PhD, Physics · (2010 - 2016)"])
q = linkedin_pdf_local.read_pdf(same)
check("second role at the same company keeps the company", (q["current_title"], q["current_company"], q["previous_title"]) == ("Lead Engineer", "Acme", "Engineer"),
      (q["current_title"], q["current_company"], q["previous_title"]))

# ------------------------------------------------------------------ route, no keys at all
stamp = dt.datetime.now().strftime("%H%M%S%f")
with app.app_context():
    users = {}
    for ut, name in (("1", "mentor"), ("2", "mentee")):
        u = User(name=f"LP {name}", email=f"lp_{name}_{stamp}@t.com", user_type=ut, created_at=dt.datetime.utcnow())
        db.session.add(u)
        db.session.commit()
        users[name] = (u.email, u.id, ut)


def client(who):
    email, uid, ut = users[who]
    c = app.test_client()
    with c.session_transaction() as s:
        s["email"], s["user_id"], s["user_type"] = email, uid, ut
    return c


r = client("mentor").post("/ai/profile_from_linkedin", data={"file": (io.BytesIO(pdf), "Profile.pdf")}, content_type="multipart/form-data")
j = r.get_json()
f = (j or {}).get("fields", {})
check("mentor: PDF fills the form with no API key", r.status_code == 200 and j["success"], (r.status_code, j))
check("mentor fields", f.get("role") == "Senior Data Engineer" and f.get("organisation") == "Acme Analytics"
      and f.get("university_name") == "University of Luxembourg" and f.get("graduation_year") == "2015"
      and "Python" in f.get("skills", "") and "AWS Solutions Architect" in f.get("certifications", "")
      and f.get("linkedin_link") == "https://www.linkedin.com/in/jane-doe-123", f)
r = client("mentee").post("/ai/profile_from_linkedin", data={"file": (io.BytesIO(pdf), "Profile.pdf")}, content_type="multipart/form-data")
f = (r.get_json() or {}).get("fields", {})
check("mentee fields", f.get("current_role") == "Senior Data Engineer" and f.get("last_role") == "Data Engineer"
      and f.get("school_name") == "University of Luxembourg" and "password" not in f, f)

blank = make_pdf(["Hello there", "Nothing useful here"])
r = client("mentor").post("/ai/profile_from_linkedin", data={"file": (io.BytesIO(blank), "x.pdf")}, content_type="multipart/form-data")
check("a PDF with no profile details says so clearly", r.status_code == 422 and "No profile details" in r.get_json()["message"], r.get_json())
r = client("mentor").post("/ai/profile_from_linkedin", data={"file": (io.BytesIO(b"%PDF-1.4 garbage"), "x.pdf")}, content_type="multipart/form-data")
check("a broken PDF gives a clear message, not a crash", r.status_code in (422, 502) and r.get_json()["success"] is False and "Traceback" not in str(r.get_json()), (r.status_code, r.get_json()))
print("FAILED: %s" % failures if failures else "ALL PASSED")
sys.exit(1 if failures else 0)
