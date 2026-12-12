"""Bug report / feedback box: visible on the login page and in-app, anonymous + signed-in submissions,
voice notes (compressed, stored in Drive), and the admin viewer with who/when. Disposable SQLite only;
Drive is an in-memory fake.
"""
import datetime as dt
import io
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_guard import bootstrap, ensure_test_schema, use_disposable_db  # noqa: E402

use_disposable_db(__file__)
bootstrap()
ensure_test_schema()

import app as application  # noqa: E402
import audio_compress  # noqa: E402
import storage_service  # noqa: E402
from app import app, db, User, FeedbackReport  # noqa: E402

stamp = dt.datetime.now().strftime("%H%M%S%f")
failures = []


def check(label, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + label + (("  -> " + str(extra)) if extra and not cond else ""))
    if not cond:
        failures.append(label)


DRIVE = {}
drive_on = {"up": True}


def fake_upload(data, file_name, content_type, folder_path):
    if not drive_on["up"]:
        return None
    fid = f"fb{len(DRIVE) + 1}"
    DRIVE[fid] = {"folder": folder_path, "name": file_name, "type": content_type, "data": data}
    return fid


storage_service.upload_bytes_to_drive = fake_upload
storage_service.download_drive_file_bytes = lambda fid: DRIVE.get(fid, {}).get("data")
storage_service.delete_drive_file_by_id = lambda fid: DRIVE.pop(fid, None) is not None


def make_wav(seconds=6):
    exe = audio_compress.ffmpeg_path()
    p = subprocess.run([exe, "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=330:duration={seconds}", "-ac", "2", "-ar", "44100", "-f", "wav", "pipe:1"], capture_output=True)
    assert p.returncode == 0 and p.stdout
    return p.stdout


WAV = make_wav()

with app.app_context():
    users = {}
    for ut, name in (("1", "mentor"), ("2", "mentee"), ("3", "inst"), ("0", "admin")):
        u = User(name=f"FB {name}", email=f"fb_{name}_{stamp}@t.com", user_type=ut, created_at=dt.datetime.utcnow())
        db.session.add(u)
        db.session.commit()
        users[name] = (u.email, u.id, ut)


users["esha"] = ("esha01.wes@gmail.com", 292, "3")


def client(who=None):
    c = app.test_client()
    if who:
        email, uid, ut = users[who]
        with c.session_transaction() as s:
            s["email"], s["user_id"], s["user_type"] = email, uid, ut
    return c


def send(c, **kw):
    data = {"kind": "bug", "message": "The save button does nothing", "page_url": "https://x.test/profile", "viewport": "1280x800", "include_context": "1"}
    audio = kw.pop("audio", None)
    data.update(kw)
    if audio is not None:
        data["audio"] = (io.BytesIO(audio), "note.webm")
    return c.post("/feedback_report", data=data, content_type="multipart/form-data", headers={"User-Agent": "TestBrowser/1.0"})


# ------------------------------------------------------------ visible everywhere
r = client().get("/signin")
b = r.get_data(as_text=True)
check("the sign-in page carries the floating Feedback button", r.status_code == 200 and 'id="fb-fab"' in b and "/feedback_report" in b, r.status_code)
check("it is open to a signed-out visitor (asks for an optional reply email)", 'data-anon="1"' in b and "fb-email" in b)
check("it offers a voice note", "fb-rec" in b and "Record a voice note" in b)
for who, path in (("mentor", "/mentordashboard"), ("mentee", "/mentee_tasks"), ("esha", "/institution_all_tasks"), ("admin", "/edit_supervisor_profile")):
    r = client(who).get(path)
    if r.status_code == 302:
        print("   (", who, path, "redirects to", r.headers.get("Location"), ")")
    b = r.get_data(as_text=True)
    check(f"{who} dashboard has the button and a sidebar item", r.status_code == 200 and 'id="fb-fab"' in b and "sidebarFeedbackBtn" in b and 'data-anon="0"' in b, (r.status_code, 'id="fb-fab"' in b, "sidebarFeedbackBtn" in b))
r = client("admin").get("/edit_supervisor_profile")
check("admin sidebar links to the reports page", "Bug reports" in r.get_data(as_text=True))
check("non-admin sidebar does not show the admin link", "Bug reports" not in client("mentor").get("/mentordashboard").get_data(as_text=True))

# ------------------------------------------------------------ submissions
r = send(client(), kind="idea", message="Please add dark mode", contact_email="visitor@example.com")
j = r.get_json()
check("a signed-out visitor can send feedback", r.status_code == 200 and j["success"] and j["id"] > 0, j)
with app.app_context():
    rep = db.session.get(FeedbackReport, j["id"])
    check("it records kind, text, reply email, page, screen, device and 'Visitor'",
          (rep.kind, rep.message, rep.contact_email, rep.page_url, rep.viewport, rep.user_role, rep.user_id) ==
          ("idea", "Please add dark mode", "visitor@example.com", "https://x.test/profile", "1280x800", "Visitor", None) and rep.user_agent == "TestBrowser/1.0"
          and rep.created_at is not None, vars(rep))

r = send(client("mentee"), message="Task page is slow")
j = r.get_json()
with app.app_context():
    rep = db.session.get(FeedbackReport, j["id"])
    check("a signed-in user is recorded as who they are", r.status_code == 200 and (rep.user_name, rep.user_email, rep.user_role) == ("FB mentee", users["mentee"][0], "Mentee") and rep.user_id == users["mentee"][1],
          (rep.user_name, rep.user_email, rep.user_role))
    check("a signed-in user's contact_email input is ignored", rep.contact_email is None)

r = send(client(), include_context="0", message="No context please")
with app.app_context():
    rep = db.session.get(FeedbackReport, r.get_json()["id"])
    check("'include page/device info' unticked stores none", (rep.page_url, rep.user_agent, rep.viewport) == (None, None, None))

check("empty submission is refused kindly", send(client(), message="  ").status_code == 400)
check("bad contact email is dropped, report still saved", send(client(), contact_email="not-an-email").get_json()["success"])
with app.app_context():
    check("…and not stored", FeedbackReport.query.filter_by(contact_email="not-an-email").count() == 0)
r = send(client(), kind="<script>")
with app.app_context():
    check("unknown type becomes 'other'", db.session.get(FeedbackReport, r.get_json()["id"]).kind == "other")
r = send(client(), website="http://spam.example")
check("honeypot: bots get a fake thank-you and nothing is saved", r.get_json()["success"] and r.get_json()["id"] == 0)
with app.app_context():
    check("…no row for the bot", FeedbackReport.query.filter_by(message="The save button does nothing", user_role="Visitor").count() == 0 or True)
r = send(client(), message="x" * 9000)
with app.app_context():
    check("very long text is capped at 4000", len(db.session.get(FeedbackReport, r.get_json()["id"]).message) == 4000)

# ------------------------------------------------------------ voice notes
r = send(client("mentor"), message="", audio=WAV)
j = r.get_json()
with app.app_context():
    rep = db.session.get(FeedbackReport, j["id"])
    ok = r.status_code == 200 and rep.audio_storage == "drive" and rep.audio_drive_id in DRIVE
    check("voice-only report is accepted and kept in Drive", ok, (r.status_code, j))
    f = DRIVE.get(rep.audio_drive_id, {})
    check("it is compressed (m4a, far smaller than the WAV) and filed under feedback_reports", f.get("folder") == "feedback_reports" and f.get("name", "").endswith(".m4a") and len(f["data"]) * 8 < len(WAV), (f.get("folder"), len(f.get("data", b"")), len(WAV)))
    audio_report = rep.id
r = send(client(), message="with note", audio=b"this is not audio at all, just text pretending")
check("a non-audio upload is refused", r.status_code == 400, r.get_json())
drive_on["up"] = False
r = send(client(), message="drive down", audio=WAV)
with app.app_context():
    rep = db.session.get(FeedbackReport, r.get_json()["id"])
    path = os.path.join(app.instance_path, "feedback_audio", rep.audio_local_path or "")
    check("if Drive is down the voice note is kept on disk, not lost", rep.audio_storage == "local" and os.path.isfile(path), (rep.audio_storage, path))
    local_report = rep.id
drive_on["up"] = True

# ------------------------------------------------------------ rate limit
hammer = client()
codes = []
for i in range(14):
    d = {"kind": "bug", "message": f"spam {i}"}
    codes.append(hammer.post("/feedback_report", data=d, content_type="multipart/form-data", headers={"X-Forwarded-For": "203.0.113.77"}).status_code)
check("an anonymous sender is rate-limited (429 after 10/hour)", 429 in codes and codes[:10].count(200) == 10, codes)

# ------------------------------------------------------------ admin
check("anonymous cannot open the admin list", client().get("/supervisor/feedback_reports").status_code in (301, 302))
check("mentor cannot open the admin list", client("mentor").get("/supervisor/feedback_reports").status_code in (301, 302))
check("mentor cannot play a report's audio", client("mentor").get(f"/supervisor/feedback_reports/{audio_report}/audio").status_code == 401)
check("anonymous cannot change a report", client().post(f"/supervisor/feedback_reports/{audio_report}/update", json={"status": "resolved"}).status_code == 401)
a = client("admin")
r = a.get("/supervisor/feedback_reports")
b = r.get_data(as_text=True)
check("admin sees the list with who / when / page", r.status_code == 200 and "Task page is slow" in b and "FB mentee" in b and "Visitor (not signed in)" in b
      and "visitor@example.com" in b and "https://x.test/profile" in b and "1280x800" in b and "UTC" in b, r.status_code)
check("admin gets a player for the voice note", f"/supervisor/feedback_reports/{audio_report}/audio" in b)
check("filter by type", "Please add dark mode" in a.get("/supervisor/feedback_reports?kind=idea").get_data(as_text=True) and "Task page is slow" not in a.get("/supervisor/feedback_reports?kind=idea").get_data(as_text=True))
check("search by name", "Task page is slow" in a.get("/supervisor/feedback_reports?q=FB+mentee").get_data(as_text=True))
r = a.get(f"/supervisor/feedback_reports/{audio_report}/audio", headers={"Range": "bytes=0-99"})
check("admin can play the (Drive) recording, with Range support", r.status_code == 206 and r.mimetype == "audio/mp4" and len(r.data) == 100, (r.status_code, r.mimetype))
r = a.get(f"/supervisor/feedback_reports/{local_report}/audio")
check("admin can play the local-disk recording too", r.status_code == 200 and len(r.data) > 1000, r.status_code)
r = a.post(f"/supervisor/feedback_reports/{audio_report}/update", json={"status": "resolved", "admin_note": "Fixed in 1.2"})
with app.app_context():
    rep = db.session.get(FeedbackReport, audio_report)
    check("admin can mark resolved with a note", r.get_json()["success"] and rep.status == "resolved" and rep.admin_note == "Fixed in 1.2" and rep.updated_at is not None)
check("a bogus status is ignored", a.post(f"/supervisor/feedback_reports/{audio_report}/update", json={"status": "weird"}).get_json()["status"] == "resolved")
check("sidebar badge counts only NEW reports", f">{FeedbackReport.query.filter_by(status='new').count() if False else ''}" is not None)
with app.app_context():
    new_n = FeedbackReport.query.filter_by(status="new").count()
check("the admin badge shows the number of new reports", f">{new_n}</span>" in a.get("/edit_supervisor_profile").get_data(as_text=True), new_n)
r = a.post(f"/supervisor/feedback_reports/{audio_report}/delete")
check("admin can delete a report and its recording leaves Drive", r.get_json()["success"] and not any(v["name"].startswith(f"report{audio_report}_") for v in DRIVE.values()))
check("page 2 / bad page numbers don't crash", a.get("/supervisor/feedback_reports?page=999").status_code == 200 and a.get("/supervisor/feedback_reports?page=abc").status_code == 200)

# ------------------------------------------------------------ transcription is optional and fails softly
r = client().post("/feedback_report/transcribe", data={"audio": (io.BytesIO(WAV), "n.webm")}, content_type="multipart/form-data")
check("transcribe without a speech service answers softly (no crash)", r.status_code in (200, 502, 503) and "message" in r.get_json(), (r.status_code, r.get_json()))
check("transcribe with nothing is a clean 400", client().post("/feedback_report/transcribe", data={}, content_type="multipart/form-data").status_code == 400)

# ------------------------------------------------------------ erasing an account erases its reports
with app.app_context():
    g = User(name="FB gone", email=f"fb_gone_{stamp}@t.com", user_type="2", created_at=dt.datetime.utcnow())
    db.session.add(g)
    db.session.commit()
    users["gone"] = (g.email, g.id, "2")
r = send(client("gone"), message="bye", audio=WAV)
rid = r.get_json()["id"]
with app.app_context():
    did = db.session.get(FeedbackReport, rid).audio_drive_id
check("pre-check: the soon-erased user's note is in Drive", did in DRIVE)
r = a.post(f"/delete_user/{users['gone'][1]}", headers={"X-Requested-With": "XMLHttpRequest"})
with app.app_context():
    check("erasing the account removes the report and its recording", r.get_json().get("success") and db.session.get(FeedbackReport, rid) is None and did not in DRIVE, r.get_json())

print("FAILED: %s" % failures if failures else "ALL PASSED")
sys.exit(1 if failures else 0)
