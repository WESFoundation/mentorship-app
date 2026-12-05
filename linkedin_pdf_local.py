"""Read a LinkedIn "Save to PDF" export on this server, with no paid service.

LinkedIn's own PDF export has a fixed layout (Contact / Top Skills / Certifications on the
left, then name, headline, Summary, Experience, Education). This reads the printed text
and returns the same neutral dict that linkedin_provider.map_to_fields() understands, so
the profile form can be filled even when no AI or profile-data key is configured.

It is deliberately conservative: a value is only returned when the layout clearly shows it.
"""
import io
import re
from datetime import datetime

_HEADINGS = {
    "contact", "top skills", "languages", "certifications", "honors-awards", "honors & awards",
    "publications", "patents", "summary", "experience", "education", "projects", "courses",
    "volunteer experience", "organizations", "test scores", "recommendations",
}
_MONTHS = ("january|february|march|april|may|june|july|august|september|october|november|december|"
           "jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec")
_DATE_LINE = re.compile(
    rf"^(?:(?:{_MONTHS})\s+)?(?P<start>(?:19|20)\d{{2}})\s*[-–—]\s*(?:(?:{_MONTHS})\s+)?(?P<end>(?:19|20)\d{{2}}|present)\b",
    re.I)
_EDU_LINE = re.compile(r"^(?P<what>.*?)\s*[·•]\s*\(\s*(?P<s>(?:19|20)\d{2})?\s*[-–—]?\s*(?P<e>(?:19|20)\d{2})?\s*\)\s*$")
_PAGE_NOISE = re.compile(r"^(page\s+\d+\s+of\s+\d+|\d+)$", re.I)


def _lines(pdf_bytes):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(pdf_bytes))
    out = []
    for page in reader.pages[:12]:
        for raw in (page.extract_text() or "").splitlines():
            line = re.sub(r"\s+", " ", raw).strip()
            if line and not _PAGE_NOISE.match(line):
                out.append(line)
    return out


def _is_heading(line):
    return line.lower().rstrip(":") in _HEADINGS


def _section(lines, name):
    """Lines under heading `name`, up to the next heading."""
    for i, line in enumerate(lines):
        if line.lower().rstrip(":") == name:
            j = i + 1
            while j < len(lines) and not _is_heading(lines[j]):
                j += 1
            return lines[i + 1:j]
    return []


def parse_lines(lines, now_year=None):
    now_year = now_year or datetime.utcnow().year
    out = {"headline": "", "summary": "", "industry": "", "current_title": "", "current_company": "",
           "previous_title": "", "skills": [], "certifications": [], "years_experience": None,
           "education": [], "linkedin_url": ""}

    for line in lines:
        m = re.search(r"linkedin\.com/in/[A-Za-z0-9\-_%]+", line, re.I)
        if m:
            out["linkedin_url"] = "https://www." + m.group(0).lower().replace("www.", "")
            break

    # --- headline: sits between the person's name and their location, just before the first heading
    name_at = None
    first_main = next((i for i, l in enumerate(lines) if l.lower() in ("summary", "experience")), None)
    if first_main is not None and first_main >= 2:
        window = [l for l in lines[max(0, first_main - 4):first_main] if not _is_heading(l)]
        pick = next((l for l in window if " at " in l or "|" in l or " - " in l), None)
        if not pick and len(window) >= 3:
            pick = window[-2]
        out["headline"] = (pick or "")[:200]
        if pick and pick in lines:
            name_at = lines.index(pick) - 1          # the person's name sits right above the headline
        else:
            name_at = first_main - 3

    # the left-hand column (skills, certifications...) ends where the name begins
    left = lines[:name_at] if name_at and name_at > 0 else lines
    out["skills"] = [s for s in _section(left, "top skills") if len(s) <= 60][:15]
    out["certifications"] = [c for c in _section(left, "certifications") if len(c) <= 120][:10]

    # --- experience: every entry is "<company> / <title> / <date range> [/ place]"
    exp = _section(lines, "experience")
    entries, starts = [], []
    for i, line in enumerate(exp):
        dm = _DATE_LINE.match(line)
        if not dm:
            continue
        title = exp[i - 1] if i >= 1 and not _DATE_LINE.match(exp[i - 1]) else ""
        company = exp[i - 2] if i >= 2 and not _DATE_LINE.match(exp[i - 2]) else ""
        # a second role at the same company has no company line of its own
        if entries and (not company or company == entries[-1]["title"]):
            company = entries[-1]["company"]
        entries.append({"title": title, "company": company})
        starts.append(int(dm.group("start")))
    if entries:
        out["current_title"], out["current_company"] = entries[0]["title"], entries[0]["company"]
        if len(entries) > 1:
            out["previous_title"] = entries[1]["title"]
        first = min(starts)
        if 1950 < first <= now_year:
            out["years_experience"] = max(0, now_year - first)

    # --- education: "<school>" then "<degree>, <field> · (2013 - 2015)"
    edu = _section(lines, "education")
    for i, line in enumerate(edu):
        em = _EDU_LINE.match(line)
        if not em or i == 0:
            continue
        what = em.group("what")
        degree, _, field = what.partition(", ")
        out["education"].append({"school": edu[i - 1], "degree": degree.strip(), "field": field.strip(),
                                 "end_year": em.group("e") or ""})
    out["education"].sort(key=lambda e: e["end_year"] or "0", reverse=True)

    return out


def read_pdf(pdf_bytes):
    """PDF bytes -> neutral profile dict (see linkedin_provider._EMPTY)."""
    return parse_lines(_lines(pdf_bytes))
