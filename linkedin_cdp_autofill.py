"""
linkedin_cdp_autofill.py
------------------------
Connects to the user's currently running Chromium browser (Chrome, Edge, Brave,
etc.) over Chrome DevTools Protocol (CDP), opens a LinkedIn profile URL in a
new tab, waits for profile sections to render, extracts HTML, closes the tab,
and either parses fields locally via ``linkedin_public`` or POSTs them to
``/ai/profile_from_linkedin_page``.

Usage:
  python linkedin_cdp_autofill.py --url https://www.linkedin.com/in/your-name
  python linkedin_cdp_autofill.py --url https://www.linkedin.com/in/your-name --role mentor
  python linkedin_cdp_autofill.py --url https://www.linkedin.com/in/your-name --post-url http://127.0.0.1:5000/ai/profile_from_linkedin_page --cookie "session=..."
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_PORTS = (9222, 9229, 9333)

BROWSER_EXECUTABLES = (
    ("Microsoft Edge", "msedge.exe", [
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
    ]),
    ("Google Chrome", "chrome.exe", [
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
    ]),
    ("Brave", "brave.exe", [
        r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe",
    ]),
    ("Vivaldi", "vivaldi.exe", [
        r"%LocalAppData%\Vivaldi\Application\vivaldi.exe",
    ]),
)


def probe_cdp_port(port, timeout=1.0):
    """Return CDP /json/version metadata if a browser is listening on ``port``."""
    url = f"http://127.0.0.1:{int(port)}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None
    return None


def find_active_cdp_endpoint(preferred_port=9222):
    """Scan preferred and fallback localhost ports for an active Chromium CDP endpoint."""
    ports = [int(preferred_port)] + [p for p in DEFAULT_PORTS if p != int(preferred_port)]
    for port in ports:
        info = probe_cdp_port(port)
        if info:
            return f"http://127.0.0.1:{port}", info
    return None, None


def detect_running_browser():
    """Detect which Chromium browser process is currently running on Windows/POSIX."""
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FO", "CSV", "/NH"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
            ).lower()
            for label, exe, candidates in BROWSER_EXECUTABLES:
                if f'"{exe.lower()}"' in out:
                    for raw_path in candidates:
                        expanded = os.path.expandvars(raw_path)
                        if os.path.exists(expanded):
                            return label, expanded
                    found = shutil.which(exe)
                    return label, found or exe
        except Exception:
            pass
    else:
        for exe in ("google-chrome", "chromium", "microsoft-edge", "brave-browser"):
            found = shutil.which(exe)
            if found:
                return exe, found
    for label, exe, candidates in BROWSER_EXECUTABLES:
        for raw_path in candidates:
            expanded = os.path.expandvars(raw_path)
            if os.path.exists(expanded):
                return label, expanded
    return "Chrome/Edge", "chrome.exe"


def fetch_linkedin_html_via_cdp(linkedin_url, cdp_url, wait_seconds=3.0):
    """Attach to active browser via CDP, open URL in a new tab, return rendered HTML."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Run: pip install playwright"
        ) from exc

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        try:
            page.goto(linkedin_url, wait_until="domcontentloaded", timeout=30000)
            if any(x in (page.url or "").lower() for x in ("authwall", "/login", "/uas/")):
                raise RuntimeError(
                    "LinkedIn redirected to a sign-in/authwall page. Log in to LinkedIn in this browser first."
                )
            # Scroll slightly so lazy Experience / Education sections hydrate
            time.sleep(max(0.5, wait_seconds / 2))
            page.evaluate("window.scrollTo(0, document.body.scrollHeight * 0.45)")
            time.sleep(max(0.5, wait_seconds / 2))
            if any(x in (page.url or "").lower() for x in ("authwall", "/login", "/uas/")):
                raise RuntimeError(
                    "LinkedIn redirected to a sign-in/authwall page. Log in to LinkedIn in this browser first."
                )
            return page.content()
        finally:
            try:
                page.close()
            except Exception:
                pass


def post_html_to_app(post_url, html, cookie_header=None):
    """Send extracted HTML to Mentor Connect's /ai/profile_from_linkedin_page endpoint."""
    payload = json.dumps({"text": html, "own_profile": True}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cookie_header:
        headers["Cookie"] = cookie_header
    req = urllib.request.Request(post_url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def main():
    parser = argparse.ArgumentParser(description="Autofill Mentor Connect from active browser via CDP.")
    parser.add_argument("--url", required=True, help="LinkedIn profile URL (https://www.linkedin.com/in/...)")
    parser.add_argument("--port", type=int, default=9222, help="Preferred CDP port (default: 9222)")
    parser.add_argument("--wait", type=float, default=3.0, help="Seconds to wait for page hydration (default: 3.0)")
    parser.add_argument("--role", choices=("mentor", "mentee"), default="mentor", help="Profile role for local field mapping")
    parser.add_argument("--post-url", default="", help="Optional /ai/profile_from_linkedin_page URL to POST HTML")
    parser.add_argument("--cookie", default="", help="Optional Cookie header when using --post-url")
    args = parser.parse_args()

    cdp_url, info = find_active_cdp_endpoint(args.port)
    if not cdp_url:
        browser_name, exe_path = detect_running_browser()
        print(
            json.dumps(
                {
                    "success": False,
                    "error": f"No browser debug port listening on {args.port}.",
                    "detected_browser": browser_name,
                    "launch_command": f'"{exe_path}" --remote-debugging-port={args.port}',
                },
                indent=2,
            )
        )
        sys.exit(1)

    html = fetch_linkedin_html_via_cdp(args.url, cdp_url, wait_seconds=args.wait)

    if args.post_url:
        res = post_html_to_app(args.post_url, html, cookie_header=args.cookie or None)
        print(json.dumps(res, indent=2))
        return

    import linkedin_public
    from linkedin_provider import map_to_fields

    profile = linkedin_public.parse_html(html)
    fields = map_to_fields(profile, args.role)
    if profile.get("linkedin_url"):
        fields["linkedin_link"] = profile["linkedin_url"]

    print(
        json.dumps(
            {
                "success": bool(fields),
                "browser": info.get("Browser", "Chromium"),
                "cdp_url": cdp_url,
                "fields": fields,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
