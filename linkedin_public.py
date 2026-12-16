"""Profile details from LinkedIn page content that the USER hands over or that LinkedIn publishes openly.

Four ways in, all returning the neutral profile dict used by linkedin_provider.map_to_fields():

    fetch_public(url)       the profile's public page (what a logged-out visitor sees): name, headline,
                            current job, past employers, schools + years. Works only when the member's
                            profile is public and LinkedIn does not block this server (it often
                            answers data-centre addresses with status 999 / a sign-in wall).
    parse_html(html)        a page the user saved from their own browser (Ctrl+S) - public or logged-in view.
    parse_page_text(text)   text the user copied from their own profile page (or sent by the bookmarklet).

Nothing here logs in to LinkedIn or sends credentials. Everything is "best effort": the form is
only filled with what is clearly present, and the user reviews it before saving.
"""
import html as _html
import json
import logging
import re
from datetime import datetime
from html.parser import HTMLParser

import requests

from linkedin_provider import LinkedInError, _EMPTY, normalize_url

logger = logging.getLogger(__name__)

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/126.0 Safari/537.36")
_MONTHS = ("january|february|march|april|may|june|july|august|september|october|november|december|"
           "jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec")
_DATES = re.compile(
    rf"^(?:(?:{_MONTHS})\.?\s+)?(?P<s>(?:19|20)\d{{2}})\s*[-–—]\s*(?:(?:{_MONTHS})\.?\s+)?(?P<e>(?:19|20)\d{{2}}|present)\b",
    re.I)
_EDU_YEARS = re.compile(
    rf"^(?:(?:{_MONTHS})\.?\s+)?(?P<s>(?:19|20)\d{{2}})?\s*[-–—]\s*(?:(?:{_MONTHS})\.?\s+)?(?P<e>(?:19|20)\d{{2}}|present)?(?:\s*[·•].*)?$",
    re.I,
)
_EMPLOYMENT = re.compile(r"\b(full[- ]time|part[- ]time|contract|internship|freelance|self[- ]employed|apprenticeship|"
                         r"seasonal|temporary|volunteer)\b", re.I)
_HEADINGS = {"about", "experience", "education", "skills", "licenses & certifications", "certifications",
             "licenses and certifications", "projects", "publications", "languages", "volunteer experience",
             "honors & awards", "courses", "recommendations", "interests", "activity", "featured",
             "top skills", "contact", "summary"}


# ------------------------------------------------------------------ public page
def _blocked(resp):
    text = resp.text[:3000].lower()
    return (resp.status_code in (401, 403, 429, 999)
            or "authwall" in resp.url or "/login" in resp.url or "/uas/" in resp.url
            or ("sign in" in text and "linkedin.com/in/" not in text and "ld+json" not in resp.text[:200000]))


def fetch_public(url):
    """GET the member's public page and read what it publishes. Raises LinkedInError with a plain message."""
    url = normalize_url(url)
    try:
        resp = requests.get(url, headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9",
                                          "Accept": "text/html,application/xhtml+xml"},
                            timeout=20, allow_redirects=True)
    except requests.RequestException as err:
        logger.warning("Public LinkedIn fetch failed: %s", err)
        raise LinkedInError("Could not reach LinkedIn right now. Please try again, or use the "
                            "'from my own browser' options below.")
    if _blocked(resp) or resp.status_code != 200:
        raise LinkedInError("LinkedIn did not show this profile to our server (it is private, or LinkedIn "
                            "blocks automated visits). Use 'from my own browser' below - it reads the page "
                            "you already have open.", 404)
    profile = parse_html(resp.text)
    if not _has_content(profile):
        raise LinkedInError("That profile shows no public details. Use 'from my own browser' below.", 404)
    return profile


def _has_content(p):
    return bool(p.get("current_title") or p.get("current_company") or p.get("education") or p.get("skills")
                or p.get("headline"))


def _years(x):
    m = re.search(r"(19|20)\d{2}", str(x or ""))
    return int(m.group(0)) if m else None


def _org_list(v):
    if isinstance(v, dict):
        return [v]
    return [x for x in (v or []) if isinstance(x, dict)] if isinstance(v, list) else []


def _from_jsonld(h):
    """The Person block LinkedIn embeds in a public profile page."""
    for block in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', h, re.S | re.I):
        try:
            d = json.loads(block)
        except ValueError:
            continue
        for x in (d.get("@graph", [d]) if isinstance(d, dict) else d):
            if isinstance(x, dict) and x.get("@type") == "Person":
                return x
    return None


def _public_from_person(person, h):
    out = dict(_EMPTY, skills=[], certifications=[], education=[])
    titles = person.get("jobTitle") or []
    titles = [titles] if isinstance(titles, str) else titles
    works = _org_list(person.get("worksFor"))
    out["current_title"] = (titles[0] if titles else "") or ""
    employers = [w for w in works if w.get("@type") != "EducationalOrganization"]
    if employers:
        out["current_company"] = employers[0].get("name", "")
    past = [o for o in _org_list(person.get("alumniOf")) if o.get("@type") != "EducationalOrganization"]
    if len(titles) > 1:
        out["previous_title"] = titles[1]
    starts = [_years((o.get("member") or {}).get("startDate")) for o in employers + past]
    starts = [s for s in starts if s]
    if starts:
        out["years_experience"] = max(0, datetime.utcnow().year - min(starts))
    for o in _org_list(person.get("alumniOf")) + [w for w in works if w.get("@type") == "EducationalOrganization"]:
        if o.get("@type") == "EducationalOrganization" and o.get("name"):
            out["education"].append({"school": o["name"], "degree": "", "field": "",
                                     "end_year": str(_years((o.get("member") or {}).get("endDate")) or "")})
    out["education"].sort(key=lambda e: e["end_year"] or "0", reverse=True)
    desc = person.get("disambiguatingDescription") or ""
    m = re.search(r'<meta property="og:description" content="([^"]*)"', h)
    head = _html.unescape(m.group(1)).split("�")[0].split(" · ")[0].strip() if m else ""
    out["headline"] = (head or desc)[:200]
    out["summary"] = (person.get("description") or "")[:1000]
    out["linkedin_url"] = person.get("url") or person.get("sameAs") or ""
    return out


# ------------------------------------------------------------------ saved page / pasted text
class _Text(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "head", "template"}
    _BREAK = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "tr", "section", "span", "dd", "dt", "a", "button"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        if tag in self._BREAK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        if tag in self._BREAK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(h):
    p = _Text()
    p.feed(h)
    return "".join(p.out)


def _clean_lines(text):
    lines, last = [], None
    for raw in text.splitlines():
        line = re.sub(r"\s+", " ", raw.replace("\u00c2\u00b7", "\u00b7").replace("\u2022", "\u00b7")).strip()   # tolerate mis-decoded / bullet separators
        if not line or line == last:      # LinkedIn repeats visually-hidden copies of each line
            continue
        lines.append(line)
        last = line
    return lines


def _is_heading(l):
    return l.lower().rstrip(":") in _HEADINGS


def _section(lines, *names):
    best = []
    for i, l in enumerate(lines):
        if l.lower().rstrip(":") in names:
            j = i + 1
            while j < len(lines) and not _is_heading(lines[j]):
                j += 1
            candidate = lines[i + 1:j]
            if len(candidate) > len(best):
                best = candidate
    return best


def parse_page_text(text):
    """Text of a LinkedIn profile page the user is looking at (copied, or sent by the bookmarklet)."""
    lines = _clean_lines(text)[:3000]
    out = dict(_EMPTY, skills=[], certifications=[], education=[])
    for l in lines:
        m = re.search(r"linkedin\.com/in/[A-Za-z0-9\-_%]+", l, re.I)
        if m:
            out["linkedin_url"] = "https://www." + m.group(0).lower().replace("www.", "")
            break

    exp = _section(lines, "experience")
    entries, starts = [], []
    for i, l in enumerate(exp):
        dm = _DATES.match(l)
        if not dm or i == 0:
            continue
        l1 = exp[i - 1]
        l2 = exp[i - 2] if i >= 2 and not _DATES.match(exp[i - 2]) else ""
        if " · " in l1 and _EMPLOYMENT.search(l1.split(" · ", 1)[1]):
            company, title = l1.split(" · ")[0], l2          # "Company · Full-time" under the title
        elif " · " in l2 and _EMPLOYMENT.search(l2.split(" · ", 1)[1]):
            company, title = l2.split(" · ")[0], l1
        else:
            title, company = l1, l2
        if entries and not company:
            company = entries[-1]["company"]
        if title.lower().startswith(("full-time", "part-time")):
            continue
        entries.append({"title": title, "company": company})
        starts.append(int(dm.group("s")))
    if entries:
        out["current_title"], out["current_company"] = entries[0]["title"], entries[0]["company"]
        if len(entries) > 1:
            out["previous_title"] = entries[1]["title"]
        out["years_experience"] = max(0, datetime.utcnow().year - min(starts))

    edu = _section(lines, "education")
    for i, l in enumerate(edu):
        m = _EDU_YEARS.match(l)
        if not m or not (m.group("s") or m.group("e")) or i == 0:
            continue
        school = edu[i - 2] if i >= 2 and not _EDU_YEARS.match(edu[i - 2]) else edu[i - 1]
        what = edu[i - 1] if i >= 2 and edu[i - 1] != school else ""
        degree, _, field = what.partition(", ")
        out["education"].append({"school": school, "degree": degree.strip(), "field": field.strip(),
                                 "end_year": m.group("e") or ""})
    out["education"].sort(key=lambda e: e["end_year"] or "0", reverse=True)

    skills = [s for s in _section(lines, "skills", "top skills")
              if len(s) <= 60 and not re.search(r"endorse|show all|\d+ (skills|connections)", s, re.I)]
    out["skills"] = skills[:15]
    out["certifications"] = [c for c in _section(lines, "licenses & certifications", "certifications",
                                                 "licenses and certifications") if len(c) <= 120][:10]
    about = _section(lines, "about", "summary")
    out["summary"] = " ".join(about)[:1000]
    for i, l in enumerate(lines[:80]):      # headline = the line after the name near the top
        if _is_heading(l):
            break
        if (" at " in l or "|" in l) and len(l) < 200 and i > 0:
            out["headline"] = l
            break
    return out


def parse_html(h):
    """A profile page saved as HTML (public or logged-in view)."""
    person = _from_jsonld(h)
    if person:
        prof = _public_from_person(person, h)
        if _has_content(prof) and (prof["current_title"] or prof["education"]):
            return prof
    return parse_page_text(html_to_text(h))
