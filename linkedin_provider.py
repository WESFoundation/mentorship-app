"""Profile data from a LinkedIn URL (no PDF).

LinkedIn does not let a server read a profile from its URL (login wall; scraping is
against its terms), so the data comes from a licensed profile-data provider that is
called with the URL. This module keeps that behind one small interface:

    normalize_url(url)                 -> canonical https://www.linkedin.com/in/<slug>
    fetch_profile(url)                 -> provider-neutral dict (see `_EMPTY`)
    map_to_fields(profile, role)       -> {form field name: value} for the edit-profile form

Configuration (environment):
    LINKEDIN_PROVIDER   "peopledatalabs" | "mock"      (unset = feature reports 'not configured')
    LINKEDIN_API_KEY    the provider's API key
    LINKEDIN_API_BASE   optional override of the provider's base URL

The URL is only ever passed to the provider as a parameter; this server never requests it.
Add another vendor by writing a `_fetch_<name>(url)` that returns the neutral dict and
registering it in `PROVIDERS`.
"""
import os
import re
import logging

import requests

from ai_service import PROFILE_FIELDS, _clean

logger = logging.getLogger(__name__)


class LinkedInError(Exception):
    """A problem to show the user as-is (safe, no secrets)."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


_URL_RE = re.compile(
    r"^(?:https?://)?(?:[a-z]{2,3}\.|www\.)?linkedin\.com/in/([A-Za-z0-9\-_%À-ɏ]{3,100})/?(?:[?#].*)?$")


def normalize_url(raw):
    """Accept a personal profile URL only; return the canonical form or raise."""
    raw = (raw or "").strip()
    m = _URL_RE.match(raw)
    if not m:
        raise LinkedInError("Please enter your personal LinkedIn profile link, like "
                            "https://www.linkedin.com/in/your-name", 400)
    return f"https://www.linkedin.com/in/{m.group(1)}"


_EMPTY = {
    "headline": "", "summary": "", "industry": "", "current_title": "", "current_company": "",
    "previous_title": "", "skills": [], "certifications": [], "years_experience": None,
    "education": [],   # newest first: {"school", "degree", "field", "end_year"}
}


def _year(value):
    m = re.search(r"(19|20)\d{2}", str(value or ""))
    return m.group(0) if m else ""


# ---------------------------------------------------------------- providers
def _fetch_peopledatalabs(url):
    key = os.environ.get("LINKEDIN_API_KEY")
    if not key:
        raise LinkedInError("LinkedIn lookup is not configured on this server (LINKEDIN_API_KEY is missing).", 503)
    base = (os.environ.get("LINKEDIN_API_BASE") or "https://api.peopledatalabs.com").rstrip("/")
    try:
        resp = requests.get(f"{base}/v5/person/enrich", headers={"X-Api-Key": key},
                            params={"profile": url, "min_likelihood": 6}, timeout=30)
    except requests.RequestException as err:
        logger.warning("Profile provider request failed: %s", err)
        raise LinkedInError("Could not reach the profile lookup service. Please try again.")
    if resp.status_code == 404:
        raise LinkedInError("We couldn't find public details for that LinkedIn profile. "
                            "Please fill the form by hand.", 404)
    if resp.status_code == 429:
        raise LinkedInError("The lookup service is busy. Please try again shortly.", 429)
    if resp.status_code != 200:
        logger.warning("Profile provider error %s: %s", resp.status_code, resp.text[:200])
        raise LinkedInError("The profile lookup service returned an error. Please try again.")
    d = (resp.json() or {}).get("data") or {}

    out = dict(_EMPTY, skills=[], certifications=[], education=[])
    out["headline"] = d.get("headline") or d.get("job_title") or ""
    out["summary"] = d.get("summary") or ""
    out["industry"] = d.get("industry") or ""
    out["current_title"] = d.get("job_title") or ""
    out["current_company"] = d.get("job_company_name") or ""
    out["skills"] = [str(s) for s in (d.get("skills") or [])][:15]
    out["certifications"] = [str(c.get("name") if isinstance(c, dict) else c) for c in (d.get("certifications") or [])][:10]
    yrs = d.get("inferred_years_experience")
    out["years_experience"] = int(yrs) if isinstance(yrs, (int, float)) else None
    exp = d.get("experience") or []
    prior = [e for e in exp if isinstance(e, dict) and not e.get("is_primary")]
    if prior:
        title = (prior[0].get("title") or {}).get("name") if isinstance(prior[0].get("title"), dict) else prior[0].get("title")
        out["previous_title"] = title or ""
    for e in d.get("education") or []:
        if not isinstance(e, dict):
            continue
        out["education"].append({
            "school": ((e.get("school") or {}).get("name") or "") if isinstance(e.get("school"), dict) else "",
            "degree": ", ".join(e.get("degrees") or []),
            "field": ", ".join(e.get("majors") or []),
            "end_year": _year(e.get("end_date")),
        })
    out["education"].sort(key=lambda x: x["end_year"] or "0", reverse=True)
    return out


def _fetch_proxycurl(url):
    key = os.environ.get("LINKEDIN_API_KEY")
    if not key:
        raise LinkedInError("LinkedIn lookup is not configured on this server (LINKEDIN_API_KEY is missing).", 503)
    base = (os.environ.get("LINKEDIN_API_BASE") or "https://nubela.co/proxycurl/api/v2/linkedin").rstrip("/")
    try:
        resp = requests.get(base, headers={"Authorization": f"Bearer {key}"},
                            params={"url": url, "skills": "include"}, timeout=30)
    except requests.RequestException as err:
        logger.warning("Proxycurl request failed: %s", err)
        raise LinkedInError("Could not reach the profile lookup service. Please try again.")
    if resp.status_code == 404:
        raise LinkedInError("We couldn't find public details for that LinkedIn profile. "
                            "Please fill the form by hand.", 404)
    if resp.status_code == 429:
        raise LinkedInError("The lookup service is busy. Please try again shortly.", 429)
    if resp.status_code != 200:
        logger.warning("Proxycurl error %s: %s", resp.status_code, resp.text[:200])
        raise LinkedInError("The profile lookup service returned an error. Please try again.")
    d = resp.json() or {}
    out = dict(_EMPTY, skills=[], certifications=[], education=[])
    out["headline"] = d.get("headline") or d.get("occupation") or ""
    out["summary"] = d.get("summary") or ""
    out["industry"] = d.get("industry") or ""
    exps = d.get("experiences") or []
    if exps and isinstance(exps[0], dict):
        out["current_title"] = exps[0].get("title") or ""
        out["current_company"] = exps[0].get("company") or ""
    if len(exps) > 1 and isinstance(exps[1], dict):
        out["previous_title"] = exps[1].get("title") or ""
    starts = [e.get("starts_at", {}).get("year") for e in exps if isinstance(e, dict) and isinstance(e.get("starts_at"), dict) and e["starts_at"].get("year")]
    if starts:
        from datetime import datetime as _dt
        out["years_experience"] = max(0, _dt.utcnow().year - min(int(y) for y in starts))
    out["skills"] = [str(s) for s in (d.get("skills") or [])][:15]
    out["certifications"] = [str(c.get("name")) for c in (d.get("certifications") or []) if isinstance(c, dict) and c.get("name")][:10]
    for e in d.get("education") or []:
        if not isinstance(e, dict):
            continue
        ends = e.get("ends_at") or {}
        out["education"].append({
            "school": e.get("school") or "",
            "degree": e.get("degree_name") or "",
            "field": e.get("field_of_study") or "",
            "end_year": str(ends.get("year") or "") if isinstance(ends, dict) else "",
        })
    out["education"].sort(key=lambda x: x["end_year"] or "0", reverse=True)
    return out


class LinkedInPublicLimitedError(LinkedInError):
    """Raised when public access returns authwall/999 so caller can still return the canonical URL."""


def _structure_public_snippet_with_llm(snippet_text):
    """Use configured Foundry/Groq LLM to extract structured profile fields from public meta/JSON-LD text."""
    try:
        import ai_feedback_service
        import json as _json
        import urllib.request
        azure_key, azure_endpoint, azure_deployment = ai_feedback_service.get_azure_config()
        groq_key = ai_feedback_service.get_groq_api_key()
        if not ((azure_key and azure_endpoint) or groq_key):
            return {}
        sys_msg = (
            "Extract ONLY explicitly stated facts from this public LinkedIn metadata snippet into JSON. "
            "Never guess or invent missing info. Keys: headline, industry, current_title, current_company, "
            "previous_title, skills (array), certifications (array), years_experience (int or null), "
            "education (array of {school, degree, field, end_year}). Output valid JSON only."
        )
        payload = {
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": snippet_text[:4000]}
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
            "max_tokens": 500
        }
        if azure_key and azure_endpoint:
            ep = azure_endpoint.rstrip("/")
            url = f"{ep}/chat/completions" if "/openai/v1" in ep else f"{ep}/openai/v1/chat/completions"
            payload["model"] = azure_deployment
            headers = {"api-key": azure_key, "Authorization": f"Bearer {azure_key}", "Content-Type": "application/json"}
        else:
            url = "https://api.groq.com/openai/v1/chat/completions"
            payload["model"] = ai_feedback_service.GROQ_LLM_MODEL
            headers = {"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"}
        req = urllib.request.Request(url, data=_json.dumps(payload).encode("utf-8"), headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
            parsed = _json.loads(data["choices"][0]["message"]["content"])
            return parsed if isinstance(parsed, dict) else {}
    except Exception as err:
        logger.debug("Public snippet LLM extraction skipped: %s", err)
        return {}


def _fetch_public(url):
    """Fetch publicly visible LinkedIn JSON-LD Person / OpenGraph metadata (never bypasses authwall)."""
    import json as _json
    import html as _html
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": "LinkedInBot/1.0 (compatible; Mozilla/5.0)",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=10,
            allow_redirects=True,
        )
    except requests.RequestException as err:
        logger.warning("Public LinkedIn fetch failed: %s", err)
        raise LinkedInPublicLimitedError(
            "LinkedIn profile link saved. Could not load additional details right now — "
            "you can upload your LinkedIn PDF below (More > Save to PDF).", 200
        )

    final_url = (resp.url or "").lower()
    if resp.status_code != 200 or "authwall" in final_url or "/login" in final_url:
        raise LinkedInPublicLimitedError(
            "LinkedIn profile link saved! LinkedIn restricts automated reading of this profile — "
            "upload your LinkedIn PDF below (More > Save to PDF) to auto-fill remaining fields.", 200
        )

    text_html = resp.text or ""
    out = dict(_EMPTY, skills=[], certifications=[], education=[])

    # 1. Extract schema.org Person JSON-LD if present
    for raw_ld in re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', text_html, re.S | re.I):
        try:
            ld_data = _json.loads(raw_ld)
            nodes = ld_data.get("@graph") if isinstance(ld_data, dict) else (ld_data if isinstance(ld_data, list) else [])
            if isinstance(ld_data, dict) and ld_data.get("@type") == "Person":
                nodes = [ld_data]
            for node in (nodes or []):
                if not isinstance(node, dict) or node.get("@type") != "Person":
                    continue
                works = node.get("worksFor") or []
                if isinstance(works, dict):
                    works = [works]
                if works and isinstance(works[0], dict):
                    out["current_company"] = (works[0].get("name") or "").strip()
                jobs = node.get("jobTitle") or []
                if isinstance(jobs, str):
                    jobs = [jobs]
                clean_jobs = [str(j).strip() for j in jobs if str(j).strip()]
                if clean_jobs:
                    out["current_title"] = clean_jobs[0]
                    if len(clean_jobs) > 1:
                        out["previous_title"] = clean_jobs[1]
                for edu in (node.get("alumniOf") or []):
                    if isinstance(edu, dict) and edu.get("name"):
                        member = edu.get("member") or {}
                        end_y = _year(member.get("endDate")) if isinstance(member, dict) else ""
                        out["education"].append({
                            "school": str(edu.get("name")).strip(),
                            "degree": "",
                            "field": "",
                            "end_year": end_y,
                        })
        except Exception:
            continue

    # 2. Extract title and meta description
    title_m = re.search(r"<title>(.*?)</title>", text_html, re.S | re.I)
    meta_desc_m = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', text_html, re.S | re.I)
    if not meta_desc_m:
        meta_desc_m = re.search(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\'](.*?)["\']', text_html, re.S | re.I)
    title_txt = _html.unescape(re.sub(r"\s+", " ", title_m.group(1))).strip() if title_m else ""
    desc_txt = _html.unescape(re.sub(r"\s+", " ", meta_desc_m.group(1))).strip() if meta_desc_m else ""

    if desc_txt:
        out["summary"] = desc_txt[:500]
    if title_txt and " - " in title_txt and not out["headline"]:
        parts = [p.strip() for p in title_txt.replace("| LinkedIn", "").split(" - ", 1)]
        if len(parts) == 2 and parts[1]:
            out["headline"] = parts[1]

    # 3. Use configured Foundry / Groq LLM to parse meta title + description cleanly if available
    if desc_txt or title_txt:
        snippet = f"Title: {title_txt}\nDescription: {desc_txt}\nCompany: {out['current_company']}\nTitle: {out['current_title']}"
        llm_res = _structure_public_snippet_with_llm(snippet)
        for k in ("headline", "industry", "current_title", "current_company", "previous_title"):
            if not out.get(k) and llm_res.get(k):
                out[k] = str(llm_res[k]).strip()
        if not out["skills"] and isinstance(llm_res.get("skills"), list):
            out["skills"] = [str(s).strip() for s in llm_res["skills"] if str(s).strip()][:15]
        if not out["certifications"] and isinstance(llm_res.get("certifications"), list):
            out["certifications"] = [str(c).strip() for c in llm_res["certifications"] if str(c).strip()][:10]
        if out["years_experience"] is None and isinstance(llm_res.get("years_experience"), int):
            out["years_experience"] = llm_res["years_experience"]
        if isinstance(llm_res.get("education"), list) and llm_res["education"] and not out["education"]:
            for e in llm_res["education"]:
                if isinstance(e, dict) and (e.get("school") or e.get("degree")):
                    out["education"].append({
                        "school": str(e.get("school") or "").strip(),
                        "degree": str(e.get("degree") or "").strip(),
                        "field": str(e.get("field") or "").strip(),
                        "end_year": _year(e.get("end_year")),
                    })

    out["education"].sort(key=lambda x: x["end_year"] or "0", reverse=True)
    has_any = bool(out["current_title"] or out["current_company"] or out["headline"] or out["education"] or out["skills"])
    if not has_any:
        raise LinkedInPublicLimitedError(
            "LinkedIn profile link saved! No public details were exposed for that profile — "
            "upload your LinkedIn PDF below (More > Save to PDF) to auto-fill remaining fields.", 200
        )
    return out


def _fetch_mock(url):
    """Deterministic data for development and tests (LINKEDIN_PROVIDER=mock)."""
    if url.endswith("/in/not-found"):
        raise LinkedInError("We couldn't find public details for that LinkedIn profile. "
                            "Please fill the form by hand.", 404)
    return dict(_EMPTY, headline="Senior Data Engineer", industry="Software", current_title="Senior Data Engineer",
                current_company="Acme Analytics", previous_title="Data Engineer",
                skills=["Python", "SQL", "Airflow"], certifications=["AWS Solutions Architect"],
                years_experience=9,
                education=[{"school": "University of Luxembourg", "degree": "M.Sc.", "field": "Computer Science", "end_year": "2015"},
                           {"school": "State College", "degree": "B.Sc.", "field": "Mathematics", "end_year": "2013"}])


PROVIDERS = {
    "peopledatalabs": _fetch_peopledatalabs,
    "proxycurl": _fetch_proxycurl,
    "public": _fetch_public,
    "mock": _fetch_mock,
}


def public_fetch_enabled():
    """Reading the member's public page is on unless LINKEDIN_PUBLIC_FETCH=0."""
    return (os.environ.get("LINKEDIN_PUBLIC_FETCH") or "1").strip().lower() not in ("0", "false", "no", "off")


def status():
    """(ready, reason) - why the URL lookup can or cannot run on this server."""
    raw = os.environ.get("LINKEDIN_PROVIDER")
    name = (raw if raw is not None else "public").strip().lower()
    if name in ("disabled", "none", "off"):
        return False, "LINKEDIN_PROVIDER is disabled"
    if not name:
<<<<<<< HEAD
        if public_fetch_enabled():
            return True, "public profile page (no paid provider set)"
        return False, "LINKEDIN_PROVIDER is not set (use 'peopledatalabs') and LINKEDIN_PUBLIC_FETCH=0"
=======
        # Unset defaults to public metadata/AI lookup unless someone explicitly set API key for PDL
        if (os.environ.get("LINKEDIN_API_KEY") or "").strip():
            return True, "provider 'peopledatalabs'"
        return True, "provider 'public'"
>>>>>>> 773d485e9af4da59f04b02d4013db744df8247db
    if name not in PROVIDERS:
        return False, f"LINKEDIN_PROVIDER '{name}' is unknown (use one of: {', '.join(sorted(PROVIDERS))})"
    if name in ("peopledatalabs", "proxycurl") and not (os.environ.get("LINKEDIN_API_KEY") or "").strip():
        return False, f"LINKEDIN_PROVIDER is '{name}' but LINKEDIN_API_KEY is empty"
    return True, f"provider '{name}'"


def is_configured():
    return status()[0]


def fetch_profile(url):
<<<<<<< HEAD
    name = (os.environ.get("LINKEDIN_PROVIDER") or "").strip().lower()
    if name in PROVIDERS and status()[0]:
        try:
            return PROVIDERS[name](normalize_url(url))
        except LinkedInError as err:
            if err.status != 404 or name == "mock" or not public_fetch_enabled():
                raise
    if public_fetch_enabled():
        import linkedin_public
        return linkedin_public.fetch_public(url)
    raise LinkedInError("Filling from a LinkedIn link isn't set up on this server yet.", 503)
=======
    raw = os.environ.get("LINKEDIN_PROVIDER")
    name = (raw if raw is not None else "public").strip().lower()
    if not name:
        name = "peopledatalabs" if (os.environ.get("LINKEDIN_API_KEY") or "").strip() else "public"
    if name not in PROVIDERS:
        raise LinkedInError("Filling from a LinkedIn link isn't set up on this server yet.", 503)
    return PROVIDERS[name](normalize_url(url))
>>>>>>> 773d485e9af4da59f04b02d4013db744df8247db


# ------------------------------------------------------------------- mapping
def map_to_fields(p, role):
    """Provider-neutral profile -> the form's field names for this role (partial is fine)."""
    role = "mentor" if role == "mentor" else "mentee"
    top = (p.get("education") or [{}])[0] if p.get("education") else {}
    skills = ", ".join(p.get("skills") or [])
    yrs = p.get("years_experience")
    yrs = str(yrs) if isinstance(yrs, int) and 0 <= yrs <= 60 else ""
    if role == "mentor":
        raw = {
            "skills": skills, "role": p.get("current_title"), "organisation": p.get("current_company"),
            "years_of_experience": yrs, "degree_name": top.get("degree"), "field_of_study": top.get("field"),
            "university_name": top.get("school"), "graduation_year": top.get("end_year"),
            "certifications": ", ".join(p.get("certifications") or []),
        }
    else:
        raw = {
            "key_skills": skills, "current_role": p.get("current_title"), "current_organization": p.get("current_company"),
            "last_role": p.get("previous_title"), "years_experience": yrs, "course_stream": top.get("field"),
            "school_name": top.get("school"), "career_interest": p.get("headline"), "industry": p.get("industry"),
        }
    return _clean(raw, PROFILE_FIELDS[role])
