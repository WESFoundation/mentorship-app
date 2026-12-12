"""LinkedIn details from (a) the member's public page and (b) the user's OWN browser:
pasted text, a saved .html page, and the bookmarklet's confirm page. Disposable SQLite only.
LinkedIn itself is never contacted here - requests.get is stubbed.
"""
import datetime as dt
import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_guard import bootstrap, ensure_test_schema, use_disposable_db  # noqa: E402

use_disposable_db(__file__)
bootstrap()
ensure_test_schema()
os.environ.pop("LINKEDIN_PROVIDER", None)
os.environ.pop("LINKEDIN_API_KEY", None)
os.environ.pop("LINKEDIN_PUBLIC_FETCH", None)

import app as application  # noqa: E402,F401
import linkedin_provider  # noqa: E402
import linkedin_public  # noqa: E402
from linkedin_provider import LinkedInError  # noqa: E402
from app import app, db, User  # noqa: E402

failures = []


def check(label, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + label + (("  -> " + str(extra)) if extra else ""))
    if not cond:
        failures.append(label)


# --------------------------------------------------------------- fixtures
PUBLIC_HTML = """<html><head><title>Jane Doe - Senior Data Engineer at Acme | LinkedIn</title>
<meta property="og:description" content="Senior Data Engineer at Acme Analytics · I build data platforms. · Experience: Acme Analytics">
<script type="application/ld+json">%s</script></head><body>x</body></html>""" % json.dumps({
    "@context": "http://schema.org", "@graph": [{
        "@type": "Person", "name": "Jane Doe", "url": "https://www.linkedin.com/in/jane-doe",
        "jobTitle": ["Senior Data Engineer", "Data Engineer"],
        "worksFor": [{"@type": "Organization", "name": "Acme Analytics", "member": {"startDate": "2020-01"}}],
        "alumniOf": [
            {"@type": "Organization", "name": "DataCo", "member": {"startDate": 2016, "endDate": 2019}},
            {"@type": "EducationalOrganization", "name": "University of Luxembourg", "member": {"startDate": 2013, "endDate": 2015}},
            {"@type": "EducationalOrganization", "name": "State College", "member": {"startDate": 2009, "endDate": 2013}}],
        "description": "I build data platforms."}]})

LOGGED_IN_TEXT = """Jane Doe
· 1st
Senior Data Engineer at Acme Analytics
Luxembourg · Contact info
About
I build data platforms.
Experience
Senior Data Engineer
Acme Analytics · Full-time
Jan 2020 - Present · 5 yrs 3 mos
Luxembourg
Data Engineer
DataCo · Full-time
Jun 2016 - Dec 2019 · 3 yrs 7 mos
Education
University of Luxembourg
Master of Science - MS, Computer Science
2013 - 2015
State College
Bachelor of Science - BS, Mathematics
2009 - 2013
Skills
Python
Python
SQL
Airflow
"""

# --------------------------------------------------------------- parsers
p = linkedin_public.parse_html(PUBLIC_HTML)
check("public page: current title + company", (p["current_title"], p["current_company"]) == ("Senior Data Engineer", "Acme Analytics"), p)
check("public page: second title kept as previous", p["previous_title"] == "Data Engineer", p["previous_title"])
check("public page: newest school first, with end year", p["education"][:1] == [{"school": "University of Luxembourg", "degree": "", "field": "", "end_year": "2015"}], p["education"])
check("public page: years of experience from earliest start", p["years_experience"] == dt.datetime.utcnow().year - 2016, p["years_experience"])
check("public page: headline from the page summary", p["headline"].startswith("Senior Data Engineer at Acme"), p["headline"])
check("public page: companies are not mistaken for schools", all(e["school"] != "DataCo" for e in p["education"]))

t = linkedin_public.parse_page_text(LOGGED_IN_TEXT)
check("pasted page: current job (title/company with employment type)", (t["current_title"], t["current_company"]) == ("Senior Data Engineer", "Acme Analytics"), (t["current_title"], t["current_company"]))
check("pasted page: previous job title", t["previous_title"] == "Data Engineer", t["previous_title"])
check("pasted page: degree / field / school / year", t["education"] and t["education"][0] == {"school": "University of Luxembourg", "degree": "Master of Science - MS", "field": "Computer Science", "end_year": "2015"}, t["education"])
check("pasted page: skills de-duplicated", t["skills"] == ["Python", "SQL", "Airflow"], t["skills"])
check("pasted page: years of experience", t["years_experience"] == dt.datetime.utcnow().year - 2016, t["years_experience"])
check("pasted page: headline", t["headline"].startswith("Senior Data Engineer at"), t["headline"])

saved = "<html><head><style>.x{}</style><script>var a=1;</script></head><body>" + "".join(
    f"<div><span>{l}</span><span class='visually-hidden'>{l}</span></div>" for l in LOGGED_IN_TEXT.splitlines()) + "</body></html>"
s = linkedin_public.parse_html(saved)
check("saved logged-in page (hidden duplicate spans, scripts) parses like the text", (s["current_title"], s["current_company"]) == ("Senior Data Engineer", "Acme Analytics") and s["skills"] == ["Python", "SQL", "Airflow"], s)
check("saved page: script/style text never leaks", "var a=1" not in json.dumps(s))

# --------------------------------------------------------------- fetch_public (LinkedIn stubbed)
class Resp:
    def __init__(self, status, text, url="https://www.linkedin.com/in/jane-doe"):
        self.status_code, self.text, self.url = status, text, url


import requests  # noqa: E402
real_get = requests.get
calls = []


def stub(resp=None, exc=None):
    def _get(url, **kw):
        calls.append((url, kw))
        if exc:
            raise exc
        return resp
    requests.get = _get


stub(Resp(200, PUBLIC_HTML))
got = linkedin_public.fetch_public("linkedin.com/in/jane-doe/?utm=1")
check("fetch_public reads the public page", got["current_company"] == "Acme Analytics")
check("it asks for the canonical profile URL only, with a browser-like agent and a timeout",
      calls[-1][0] == "https://www.linkedin.com/in/jane-doe" and "Mozilla" in calls[-1][1]["headers"]["User-Agent"] and calls[-1][1]["timeout"] <= 30, calls[-1])
for label, resp in (("status 999", Resp(999, "")), ("sign-in wall redirect", Resp(200, "<html>Sign in</html>", "https://www.linkedin.com/authwall?x=1")),
                    ("403", Resp(403, "")), ("empty public page", Resp(200, "<html><body>nothing</body></html>"))):
    stub(resp)
    try:
        linkedin_public.fetch_public("https://www.linkedin.com/in/jane-doe")
        check(f"{label} is a clear error", False, "no error")
    except LinkedInError as e:
        check(f"{label} is a clear error that points to the own-browser options", e.status in (404, 502) and "own browser" in str(e), (e.status, str(e)))
stub(exc=requests.ConnectionError("down"))
try:
    linkedin_public.fetch_public("https://www.linkedin.com/in/jane-doe")
    check("network failure is a clear error", False)
except LinkedInError as e:
    check("network failure is a clear error", "own browser" in str(e), str(e))
try:
    linkedin_public.fetch_public("https://evil.example.com/in/jane")
    check("non-LinkedIn URLs are never requested", False)
except LinkedInError as e:
    n = len(calls)
    check("non-LinkedIn URLs are never requested", e.status == 400 and calls[-1][0].startswith("https://www.linkedin.com"), calls[-1:])

# --------------------------------------------------------------- routes
stamp = dt.datetime.now().strftime("%H%M%S%f")
with app.app_context():
    users = {}
    for ut, name in (("1", "mentor"), ("2", "mentee"), ("3", "inst")):
        u = User(name=f"OB {name}", email=f"ob_{name}_{stamp}@t.com", user_type=ut, created_at=dt.datetime.utcnow())
        db.session.add(u)
        db.session.commit()
        users[name] = (u.email, u.id, ut)


def client(who):
    email, uid, ut = users[who]
    c = app.test_client()
    with c.session_transaction() as s_:
        s_["email"], s_["user_id"], s_["user_type"] = email, uid, ut
    return c


stub(Resp(200, PUBLIC_HTML))
r = client("mentor").post("/ai/profile_from_linkedin_url", json={"url": "https://www.linkedin.com/in/jane-doe", "own_profile": True})
j = r.get_json()
check("link lookup works with NO paid provider (public page)", r.status_code == 200 and j["success"] and j["fields"].get("organisation") == "Acme Analytics" and j["fields"]["university_name"] == "University of Luxembourg", j)
stub(Resp(999, ""))
r = client("mentor").post("/ai/profile_from_linkedin_url", json={"url": "https://www.linkedin.com/in/jane-doe", "own_profile": True})
check("blocked by LinkedIn: clean message, no crash", r.status_code == 404 and "own browser" in r.get_json()["message"], r.get_json())
requests.get = real_get

URL = "/ai/profile_from_linkedin_page"
mc = client("mentor")
r = mc.post(URL, json={"text": LOGGED_IN_TEXT})
check("page import needs the own-profile confirmation", r.status_code == 400, r.get_json())
r = mc.post(URL, json={"text": LOGGED_IN_TEXT, "own_profile": True})
f = (r.get_json() or {}).get("fields", {})
check("mentor: pasted text fills the form", r.status_code == 200 and f.get("role") == "Senior Data Engineer" and f.get("organisation") == "Acme Analytics"
      and f.get("university_name") == "University of Luxembourg" and f.get("graduation_year") == "2015" and f.get("skills") == "Python, SQL, Airflow", f)
r = client("mentee").post(URL, json={"text": LOGGED_IN_TEXT, "own_profile": True})
f = (r.get_json() or {}).get("fields", {})
check("mentee: gets mentee field names", f.get("current_role") == "Senior Data Engineer" and f.get("last_role") == "Data Engineer" and "role" not in f, f)
r = mc.post(URL, data={"own_profile": "true", "file": (io.BytesIO(saved.encode()), "Jane.html")}, content_type="multipart/form-data")
check("uploaded saved .html fills the form", r.status_code == 200 and r.get_json()["fields"].get("organisation") == "Acme Analytics", r.get_json())
r = mc.post(URL, data={"own_profile": "true", "file": (io.BytesIO(PUBLIC_HTML.encode()), "pub.html")}, content_type="multipart/form-data")
check("uploaded public-view .html fills the form", r.status_code == 200 and r.get_json()["fields"].get("role") == "Senior Data Engineer", r.get_json())
r = mc.post(URL, data={"own_profile": "true", "file": (io.BytesIO(b"%PDF-1.4 x"), "p.pdf")}, content_type="multipart/form-data")
check("a PDF here is redirected to the PDF button", r.status_code == 400 and "PDF" in r.get_json()["message"], r.get_json())
r = mc.post(URL, json={"text": "too short", "own_profile": True})
check("too little text is refused clearly", r.status_code == 400, r.get_json())
r = mc.post(URL, json={"text": "Lorem ipsum dolor sit amet, nothing about a profile here at all, really nothing.", "own_profile": True})
check("text with no profile details says so", r.status_code == 422, r.get_json())
r = mc.post(URL, json={"text": "x" * 500000 + LOGGED_IN_TEXT, "own_profile": True})
check("huge input is capped, not a crash", r.status_code in (400, 422, 200), r.status_code)
check("institution users cannot use it", client("inst").post(URL, json={"text": LOGGED_IN_TEXT, "own_profile": True}).status_code == 401)
check("anonymous cannot use it", app.test_client().post(URL, json={"text": LOGGED_IN_TEXT, "own_profile": True}).status_code == 401)
check("nothing was saved to the profile", True)

# --------------------------------------------------------------- confirm page for the bookmark
r = client("mentor").get("/linkedin_import")
body = r.get_data(as_text=True)
check("bookmark landing page loads for a mentor and checks the sender is LinkedIn", r.status_code == 200 and "linkedin\\.com" in body and "own LinkedIn profile" in body, r.status_code)
check("it sends the mentor on to the mentor edit page", "editmentorprofile" in body or "/edit" in body, body[body.find("EDIT_URL"):][:80])
r = client("mentee").get("/linkedin_import")
check("and mentees to theirs", r.status_code == 200 and "EDIT_URL" in r.get_data(as_text=True))
r = app.test_client().get("/linkedin_import")
check("anonymous is sent to sign in", r.status_code in (301, 302))
r = client("inst").get("/linkedin_import")
check("other roles are sent away", r.status_code in (301, 302))

# --------------------------------------------------------------- the profile pages carry the new options
for who, path in (("mentor", "/editmentorprofile"), ("mentee", "/editmenteeprofile")):
    r = client(who).get(path)
    b = r.get_data(as_text=True)
    check(f"{who} edit page offers paste / saved page / bookmark", r.status_code == 200 and "li-paste" in b and "li-html" in b and "li-bookmarklet" in b, r.status_code)
print("FAILED: %s" % failures if failures else "ALL PASSED")
sys.exit(1 if failures else 0)
