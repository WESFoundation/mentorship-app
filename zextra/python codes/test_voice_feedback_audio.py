"""Tests: voice feedback is compressed and kept in the speaker's own Drive folder, and every
persona allowed to see the task can play it.

Drive is replaced by an in-memory fake (no network); audio is real, generated with ffmpeg.
Runs ONLY against a disposable SQLite copy (see test_guard).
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
from app import app, db, User, PersonalTask, ReflectionAttachment, MenteeFeedback, MasterTask, MenteeTask  # noqa: E402

stamp = dt.datetime.now().strftime("%H%M%S%f")
failures = []


def check(label, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + label + (("  -> " + str(extra)) if extra and not cond else ""))
    if not cond:
        failures.append(label)


# ---------------------------------------------------------------- fake Drive
DRIVE = {}          # file_id -> {"folder", "name", "type", "data"}
drive_on = {"up": True}


def fake_upload(data, file_name, content_type, folder_path):
    if not drive_on["up"]:
        return None
    fid = f"fake{len(DRIVE) + 1}"
    DRIVE[fid] = {"folder": folder_path, "name": file_name, "type": content_type, "data": data}
    return fid


storage_service.upload_bytes_to_drive = fake_upload
storage_service.download_drive_file_bytes = lambda fid: DRIVE.get(fid, {}).get("data")
storage_service.delete_drive_file_by_id = lambda fid: DRIVE.pop(fid, None) is not None


# ---------------------------------------------------------------- real audio
def make_audio(fmt, seconds=8):
    exe = audio_compress.ffmpeg_path()
    assert exe, "ffmpeg is not available for the test"
    codec = {"webm": ["-c:a", "libopus", "-b:a", "96k"], "wav": [], "ogg": ["-c:a", "libvorbis"]}[fmt]
    p = subprocess.run([exe, "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                        "-ac", "2", "-ar", "48000", *codec, "-f", {"webm": "webm", "wav": "wav", "ogg": "ogg"}[fmt], "pipe:1"],
                       capture_output=True)
    assert p.returncode == 0 and p.stdout, p.stderr[:200]
    return p.stdout


WAV, WEBM = make_audio("wav"), make_audio("webm")

# ---------------------------------------------------------------- unit: compression
out, mime, ext, compressed = audio_compress.compress_voice(WAV)
check("WAV is compressed to AAC/m4a", compressed and ext == "m4a" and mime == "audio/mp4" and out[4:8] == b"ftyp", (ext, mime))
check("compressed file is far smaller than the WAV (>10x)", len(out) * 10 < len(WAV), (len(WAV), len(out)))
out2, mime2, ext2, comp2 = audio_compress.compress_voice(WEBM)
check("browser WebM/Opus is re-encoded to m4a", comp2 and ext2 == "m4a" and len(out2) > 1000, (len(WEBM), len(out2)))
check("sniffing recognises webm / wav / ogg / m4a / mp3",
      audio_compress.sniff_audio(WEBM)[0] == "webm" and audio_compress.sniff_audio(WAV)[0] == "wav"
      and audio_compress.sniff_audio(make_audio("ogg", 2))[0] == "ogg" and audio_compress.sniff_audio(out)[0] == "m4a"
      and audio_compress.sniff_audio(b"ID3\x04" + b"\0" * 12)[0] == "mp3")
check("non-audio bytes are not accepted", audio_compress.sniff_audio(b"%PDF-1.4 hello") is None
      and audio_compress.sniff_audio(b"MZ\x90\x00 exe") is None and audio_compress.sniff_audio(b"<html>") is None)
real_ffmpeg = audio_compress.ffmpeg_path
audio_compress.ffmpeg_path = lambda: None
kept, mime3, ext3, comp3 = audio_compress.compress_voice(WEBM)
check("without ffmpeg the original is kept, flagged uncompressed", kept == WEBM and not comp3 and ext3 == "webm")
audio_compress.ffmpeg_path = real_ffmpeg
check("garbage that sniffs as audio but cannot decode is kept, not lost",
      audio_compress.compress_voice(b"\x1a\x45\xdf\xa3" + b"\x00" * 600)[3] is False)

# ---------------------------------------------------------------- users + task
with app.app_context():
    mk = lambda n, t, ut, **kw: User(name=f"{n} {stamp}", email=f"va_{t}_{stamp}@t.com", user_type=ut, created_at=dt.datetime.utcnow(), **kw)
    esha = User.query.filter_by(email="esha01.wes@gmail.com").first()
    mentor, other_mentor, sup, other_mentee = mk("VA Mentor", "m", "1"), mk("VA Other Mentor", "om", "1"), mk("VA Sup", "s", "0"), mk("VA Other Mentee", "oe", "2")
    mentee = mk("VA Mentee", "e", "2", institution_id=esha.id)
    db.session.add_all([mentor, other_mentor, sup, mentee, other_mentee])
    db.session.commit()
    task = PersonalTask(mentee_id=mentee.id, mentor_id=mentor.id, title="Voice test task")
    db.session.add(task)
    db.session.commit()
    I = dict(mentor=(mentor.email, mentor.id), omentor=(other_mentor.email, other_mentor.id), sup=(sup.email, sup.id),
             mentee=(mentee.email, mentee.id), omentee=(other_mentee.email, other_mentee.id), esha=(esha.email, esha.id))
    TID = task.id


def client(who, ut):
    c = app.test_client()
    with c.session_transaction() as s:
        s["email"], s["user_id"], s["user_type"] = I[who][0], I[who][1], ut
    return c


mentee_c, mentor_c, esha_c, sup_c = client("mentee", "2"), client("mentor", "1"), client("esha", "3"), client("sup", "0")
omentor_c, omentee_c = client("omentor", "1"), client("omentee", "2")
U = "/reflection_attachments/audio"


def post(c, audio=WEBM, form="mentee_reflection", task=TID, ttype="personal"):
    data = {"task_type": ttype, "task_id": str(task), "form_type": form}
    if audio is not None:
        data["audio"] = (io.BytesIO(audio), "recording.webm")
    return c.post(U, data=data, content_type="multipart/form-data")


# ---------------------------------------------------------------- upload per persona
r = post(mentee_c)
j = r.get_json()
check("mentee voice feedback is accepted", r.status_code == 200 and j["success"], j)
check("it was compressed", j["compressed"] and j["stored_size"] < j["original_size"] * 1.25 and j["attachment"]["is_audio"], j)
check("stored in Drive", j["stored_in"] == "drive", j["stored_in"])
f = next(iter(DRIVE.values()))
check("saved in the MENTEE's own folder profiles/mentee/<id>/feedback_audio",
      f["folder"] == f"profiles/mentee/{I['mentee'][1]}/feedback_audio", f["folder"])
check("stored as m4a with an audio content type", f["name"].endswith(".m4a") and f["type"] == "audio/mp4", (f["name"], f["type"]))
check("the file in Drive really is the compressed audio", f["data"][4:8] == b"ftyp")
mentee_att = j["attachment"]["id"]

r = post(mentor_c, form="mentor_reflection")
check("mentor voice feedback lands in profiles/mentor/<id>/feedback_audio",
      r.status_code == 200 and any(v["folder"] == f"profiles/mentor/{I['mentor'][1]}/feedback_audio" for v in DRIVE.values()), r.get_json())
r = post(mentor_c, form="mentor_rating")
check("mentor rating voice feedback accepted", r.status_code == 200 and "rating" in r.get_json()["attachment"]["file_name"], r.get_json())
r = post(esha_c, form="institution_reflection")
check("institution voice feedback lands in profiles/institution/<id>/feedback_audio",
      r.status_code == 200 and any(v["folder"] == f"profiles/institution/{I['esha'][1]}/feedback_audio" for v in DRIVE.values()), r.get_json())

with app.app_context():
    check("voice feedback alone does NOT count as the written reflection",
          MenteeFeedback.query.filter_by(mentee_id=I["mentee"][1], task_type="personal", task_id=TID).count() == 0)
    rows = ReflectionAttachment.query.filter_by(task_type="personal", task_id=TID).all()
    check("4 recordings recorded against the task, each with the right owner role",
          sorted(a.role for a in rows) == ["institution", "mentee", "mentor", "mentor"], [a.role for a in rows])

# ---------------------------------------------------------------- who can hear it
for who, c in (("mentee", mentee_c), ("mentor", mentor_c), ("institution (Esha)", esha_c), ("supervisor", sup_c)):
    r = c.get(f"/reflection_attachments/personal/{TID}")
    atts = (r.get_json() or {}).get("attachments", [])
    check(f"{who} sees all 4 recordings in the task panel", r.status_code == 200 and len([a for a in atts if a["is_audio"]]) == 4, (r.status_code, len(atts)))
    r = c.get(f"/reflection_attachment/{mentee_att}/file")
    check(f"{who} can play the mentee's recording", r.status_code == 200 and r.mimetype == "audio/mp4" and r.data[4:8] == b"ftyp", (r.status_code, r.mimetype))
r = esha_c.get(f"/reflection_attachment/{mentee_att}/file", headers={"Range": "bytes=0-99"})
check("playback supports seeking (HTTP Range -> 206)", r.status_code == 206 and len(r.data) == 100 and "bytes 0-99/" in r.headers.get("Content-Range", ""), (r.status_code, r.headers.get("Content-Range")))
check("served with nosniff + private caching", r.headers.get("X-Content-Type-Options") == "nosniff" and "private" in r.headers.get("Cache-Control", ""))
check("an unrelated mentor cannot list or play it", omentor_c.get(f"/reflection_attachments/personal/{TID}").status_code == 403
      and omentor_c.get(f"/reflection_attachment/{mentee_att}/file").status_code == 403)
check("an unrelated mentee cannot list or play it", omentee_c.get(f"/reflection_attachments/personal/{TID}").status_code == 403
      and omentee_c.get(f"/reflection_attachment/{mentee_att}/file").status_code == 403)
check("signed-out cannot play it", app.test_client().get(f"/reflection_attachment/{mentee_att}/file").status_code == 401)

# ---------------------------------------------------------------- refusals
check("signed-out cannot upload", post(app.test_client()).status_code == 401)
check("a non-participant cannot attach audio to the task", post(omentor_c, form="mentor_reflection").status_code == 403)
check("a non-participant mentee is refused too", post(omentee_c).status_code == 403)
check("unknown task is refused", post(mentee_c, task=99999999).status_code == 403)
check("bad task type is refused", post(mentee_c, ttype="weird").status_code == 400)
check("empty upload is refused", post(mentee_c, audio=None).status_code == 400)
r = post(mentee_c, audio=b"%PDF-1.4 not audio at all " * 50)
check("a non-audio file is refused", r.status_code == 400 and "audio" in r.get_json()["message"].lower(), r.get_json())
big = audio_compress.MAX_AUDIO_BYTES
audio_compress.MAX_AUDIO_BYTES = 1000
check("an oversized recording is refused", post(mentee_c).status_code == 400)
audio_compress.MAX_AUDIO_BYTES = big

# ---------------------------------------------------------------- Drive down -> local fallback
drive_on["up"] = False
r = post(mentee_c)
j = r.get_json()
check("when Drive is unavailable it is kept on the instance disk, not lost", r.status_code == 200 and j["stored_in"] == "local", j)
local_id = j["attachment"]["id"]
r = mentor_c.get(f"/reflection_attachment/{local_id}/file")
check("the locally kept recording still plays for the mentor", r.status_code == 200 and r.data[4:8] == b"ftyp", r.status_code)
drive_on["up"] = True

# ---------------------------------------------------------------- delete
before = len(DRIVE)
check("only the speaker can delete their recording", mentor_c.post(f"/reflection_attachments/{mentee_att}/delete").status_code == 404)
r = mentee_c.post(f"/reflection_attachments/{mentee_att}/delete")
check("the speaker can delete it, and it is removed from Drive too", r.status_code == 200 and len(DRIVE) == before - 1, (r.status_code, before, len(DRIVE)))
with app.app_context():
    local_file = os.path.join(app.instance_path, "reflection_uploads", db.session.get(ReflectionAttachment, local_id).local_path)
check("the local fallback file exists before delete", os.path.isfile(local_file), local_file)
mentee_c.post(f"/reflection_attachments/{local_id}/delete")
check("a local fallback file is removed from disk on delete", not os.path.exists(local_file), local_file)

# ---------------------------------------------------------------- the same everywhere: the 30-meeting (master) tasks
with app.app_context():
    mt = MasterTask(meeting_number=9000 + int(stamp[-4:]), month="M", journey_phase="p", purpose_of_call="x",
                    mentor_focus="x", mentee_focus="x", program_incharge_actions="x", meeting_plan_overview="x")
    db.session.add(mt)
    db.session.commit()
    mtask = MenteeTask(mentee_id=I["mentee"][1], mentor_id=I["mentor"][1], task_id=mt.id, meeting_number=mt.meeting_number, month="M")
    db.session.add(mtask)
    db.session.commit()
    MID = mtask.id
for who, c, form in (("mentee", mentee_c, "mentee_reflection"), ("mentor", mentor_c, "mentor_reflection"), ("institution", esha_c, "institution_reflection")):
    r = post(c, form=form, task=MID, ttype="master")
    check(f"{who} can leave voice feedback on a master task", r.status_code == 200 and r.get_json()["stored_in"] == "drive", r.get_json())
for who, c in (("mentee", mentee_c), ("mentor", mentor_c), ("institution", esha_c), ("supervisor", sup_c)):
    r = c.get(f"/reflection_attachments/master/{MID}")
    n = len([a for a in (r.get_json() or {}).get("attachments", []) if a["is_audio"]])
    check(f"{who} sees the 3 recordings on the master task", r.status_code == 200 and n == 3, (r.status_code, n))
check("an unrelated mentor is refused on the master task", post(omentor_c, form="mentor_reflection", task=MID, ttype="master").status_code == 403)
check("an unrelated mentor cannot list the master task", omentor_c.get(f"/reflection_attachments/master/{MID}").status_code == 403)

# ---------------------------------------------------------------- erasing a user erases their recordings
with app.app_context():
    gone = mk("VA Erase Me", "x", "2")
    db.session.add(gone)
    db.session.commit()
    gtask = PersonalTask(mentee_id=gone.id, mentor_id=I["mentor"][1], title="Erase test task")
    db.session.add(gtask)
    db.session.commit()
    I["gone"] = (gone.email, gone.id)
    GT = gtask.id
gone_c = client("gone", "2")
r = post(gone_c, task=GT)
gone_att = r.get_json()["attachment"]["id"]
with app.app_context():
    gdrive_id = db.session.get(ReflectionAttachment, gone_att).drive_id
check("the soon-to-be-erased user's recording is in Drive", r.status_code == 200 and gdrive_id in DRIVE, r.get_json())
r = sup_c.post(f"/delete_user/{I['gone'][1]}", headers={"X-Requested-With": "XMLHttpRequest"})
check("the supervisor erases the account", r.status_code == 200 and r.get_json().get("success"), r.get_data(as_text=True)[:200])
check("their recording was removed from Drive with the account", gdrive_id not in DRIVE, list(DRIVE))
with app.app_context():
    check("and the attachment row is gone", db.session.get(ReflectionAttachment, gone_att) is None)
    check("other people's recordings are untouched", ReflectionAttachment.query.filter_by(uploader_id=I["mentee"][1]).count() >= 1)

# ---------------------------------------------------------------- pages ship the player + upload hook
for who, c, path in (("mentee", mentee_c, "/mentee_tasks"), ("mentor", mentor_c, "/mentor_tasks")):
    r = c.get(path)
    body = r.get_data(as_text=True)
    check(f"{who} task page renders with the voice upload hook", r.status_code == 200 and "RA.uploadVoice" in body and "is_audio" in body, r.status_code)
r = sup_c.get("/supervisor_tasks")
body = r.get_data(as_text=True)
check("supervisor task page has the panel that plays voice feedback", r.status_code == 200 and 'id="ra-panel"' in body and "is_audio" in body, r.status_code)
r = esha_c.get("/institution_all_tasks")
body = r.get_data(as_text=True)
check("institution task page has the voice upload hook and audio player", r.status_code == 200 and "RA.uploadVoice('vf-institution'" in body and "is_audio" in body, r.status_code)

print()
if failures:
    print(f"{len(failures)} FAILED:", *failures, sep="\n  - ")
    sys.exit(1)
print("ALL PASSED")
