"""
sgm_participants_checker.py
---------------------------
Fallback audit & self-healing utility for SGM (Small Group Mentoring) meetings.

Prevents and repairs participant loss caused when an SGM meeting update drops
previously assigned mentees/mentors or leaves linked PersonalTask / metadata
out of sync.

Cross-checks each SGM meeting's embedded ``<!--participants:...-->`` JSON against:
  1. Per-mentee ``PersonalTask`` rows referenced by ``task_ids``.
  2. Shared SGM ``PersonalTask`` rows linked by ``sgm_meeting_id``.
  3. Sent ``Notification`` rows mentioning the SGM meeting title.

Intentionally removed participants (recorded in ``removed_mentee_ids`` /
``removed_mentor_ids`` or via a "You were removed from the meeting ..." notification)
are respected and NOT re-added.

Usage (CLI):
  python sgm_participants_checker.py --dry-run
  python sgm_participants_checker.py --apply
  python sgm_participants_checker.py --apply --meeting-id 224
  python sgm_participants_checker.py --apply --db-url postgresql://...

Usage (in-process):
  from sgm_participants_checker import check_and_fix_sgm_participants
  report = check_and_fix_sgm_participants(meeting_id=224, auto_commit=True)
"""

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("sgm_participants_checker")


def _parse_ids(raw):
    if raw is None:
        return []
    if isinstance(raw, int):
        raw = [raw]
    out = []
    for item in raw:
        try:
            val = int(item)
        except (TypeError, ValueError):
            continue
        if val > 0 and val not in out:
            out.append(val)
    return out


def _parse_csv_ids(raw_str):
    if not raw_str:
        return []
    out = []
    for part in str(raw_str).split(","):
        part = part.strip()
        if part.isdigit():
            val = int(part)
            if val > 0 and val not in out:
                out.append(val)
    return out


def _clean_desc(desc):
    if not desc:
        return ""
    return re.sub(r"<!--participants:.*?-->", "", desc, flags=re.DOTALL).strip()


def _extract_participants(desc):
    if not desc:
        return {}
    m = re.search(r"<!--participants:(.*?)-->", desc, flags=re.DOTALL)
    if not m:
        return {}
    try:
        return json.loads(m.group(1).strip()) or {}
    except Exception:
        return {}


def _embed_participants(desc, participants):
    clean = _clean_desc(desc)
    if not participants:
        return clean
    return f"{clean}\n<!--participants:{json.dumps(participants, ensure_ascii=False)}-->"


def _refresh_roster_lines(desc_text, mentor_names, mentee_names):
    if not desc_text:
        return desc_text
    if mentor_names:
        m_line = f"Mentors ({len(mentor_names)}): " + ", ".join(mentor_names)
        desc_text = re.sub(r"^Mentors\s*\(\d+\):.*$", m_line, desc_text, flags=re.MULTILINE)
        desc_text = re.sub(r"^Mentors:.*$", "Mentors: " + ", ".join(mentor_names), desc_text, flags=re.MULTILINE)
    if mentee_names:
        e_line = f"Mentees ({len(mentee_names)}): " + ", ".join(mentee_names)
        desc_text = re.sub(r"^Mentees\s*\(\d+\):.*$", e_line, desc_text, flags=re.MULTILINE)
        desc_text = re.sub(r"^Mentees:.*$", "Mentees: " + ", ".join(mentee_names), desc_text, flags=re.MULTILINE)
    return desc_text


def check_and_fix_sgm_participants(
    meeting_id=None,
    auto_commit=True,
    create_missing_tasks=True,
    include_notifications=True,
):
    """Audit and repair SGM meeting participant lists via the active Flask SQLAlchemy app."""
    from flask import has_app_context

    app_module = sys.modules.get("app")
    if app_module and hasattr(app_module, "app"):
        app = app_module.app
        db = app_module.db
        MeetingRequest = app_module.MeetingRequest
        PersonalTask = app_module.PersonalTask
        Notification = app_module.Notification
        User = app_module.User
    else:
        from app import app, db, MeetingRequest, PersonalTask, Notification, User

    report = {
        "timestamp": datetime.utcnow().isoformat(),
        "total_sgm_checked": 0,
        "meetings_repaired": 0,
        "mentees_restored": 0,
        "mentors_restored": 0,
        "tasks_created": 0,
        "details": [],
    }

    ctx = app.app_context() if not has_app_context() else None
    try:
        if ctx:
            ctx.push()

        query = MeetingRequest.query
        if meeting_id:
            query = query.filter(MeetingRequest.id == int(meeting_id))
        else:
            query = query.filter(
                (MeetingRequest.meeting_type == "sgm")
                | MeetingRequest.meeting_description.like("%\"is_sgm\": true%")
                | MeetingRequest.meeting_description.like("%\"mentee_ids\":%")
            )

        meetings = query.order_by(MeetingRequest.id.asc()).all()
        for meeting in meetings:
            pdata = _extract_participants(meeting.meeting_description)
            is_sgm = (
                (meeting.meeting_type or "").lower() == "sgm"
                or bool(pdata.get("is_sgm"))
                or bool(pdata.get("mentee_ids"))
            )
            if not is_sgm:
                continue

            report["total_sgm_checked"] += 1
            cur_mentee_ids = _parse_ids(pdata.get("mentee_ids") or [])
            cur_mentor_ids = _parse_ids(pdata.get("mentor_ids") or [])
            removed_mentee_set = set(_parse_ids(pdata.get("removed_mentee_ids") or []))
            removed_mentor_set = set(_parse_ids(pdata.get("removed_mentor_ids") or []))

            # Respect explicit removal notifications ("You were removed from the meeting ...")
            title = meeting.meeting_title or ""
            if title:
                removal_notifs = Notification.query.filter(
                    Notification.message.like(f'%You were removed from the meeting "{title}"%')
                ).all()
                for n in removal_notifs:
                    if n.user_id:
                        removed_mentee_set.add(int(n.user_id))
                        removed_mentor_set.add(int(n.user_id))

            recovered_mentee_ids = list(cur_mentee_ids)
            recovered_mentor_ids = list(cur_mentor_ids)

            def _add_mentee(uid):
                if uid and uid not in removed_mentee_set and uid not in recovered_mentee_ids:
                    recovered_mentee_ids.append(uid)

            def _add_mentor(uid):
                if uid and uid not in removed_mentor_set and uid not in recovered_mentor_ids:
                    recovered_mentor_ids.append(uid)

            # Source 1: per-mentee Learning & Feedback tasks in task_ids
            task_ids = _parse_ids(pdata.get("task_ids") or [])
            existing_task_mentees = set()
            if task_ids:
                for pt in PersonalTask.query.filter(PersonalTask.id.in_(task_ids)).all():
                    if pt.mentee_id:
                        existing_task_mentees.add(pt.mentee_id)
                        _add_mentee(pt.mentee_id)
                    if pt.mentor_id and not cur_mentor_ids:
                        _add_mentor(pt.mentor_id)

            # Source 2: shared SGM PersonalTask row linked via sgm_meeting_id
            shared_sgm_task = PersonalTask.query.filter_by(sgm_meeting_id=meeting.id).first()
            if shared_sgm_task:
                for eid in _parse_csv_ids(shared_sgm_task.sgm_mentee_ids):
                    _add_mentee(eid)
                for mid in _parse_csv_ids(shared_sgm_task.sgm_mentor_ids):
                    _add_mentor(mid)

            # Source 3: sent session notifications matching meeting title
            if include_notifications and title:
                notifs = Notification.query.filter(
                    Notification.message.like(f'%"{title}"%'),
                    (
                        Notification.message.like("New SGM Session %")
                        | Notification.message.like('Meeting "%" rescheduled %')
                    ),
                ).all()
                notif_uids = {n.user_id for n in notifs if n.user_id}
                if notif_uids:
                    for u in User.query.filter(User.id.in_(notif_uids)).all():
                        if str(u.user_type) == "2":
                            _add_mentee(u.id)
                        elif str(u.user_type) == "1" and not cur_mentor_ids:
                            _add_mentor(u.id)

            if pdata.get("mentor_id") and not recovered_mentor_ids:
                _add_mentor(int(pdata["mentor_id"]))

            added_mentees = [i for i in recovered_mentee_ids if i not in cur_mentee_ids]
            added_mentors = [i for i in recovered_mentor_ids if i not in cur_mentor_ids]

            # Check if names or shared task string are out of sync even without missing IDs
            all_uids = set(recovered_mentee_ids) | set(recovered_mentor_ids)
            users_map = {u.id: u for u in User.query.filter(User.id.in_(all_uids)).all()} if all_uids else {}
            expected_mentee_names = [users_map[i].name for i in recovered_mentee_ids if i in users_map]
            expected_mentor_names = [users_map[i].name for i in recovered_mentor_ids if i in users_map]
            missing_tasks_for = [i for i in recovered_mentee_ids if i not in existing_task_mentees and i in users_map] if task_ids else []

            shared_out_of_sync = False
            if shared_sgm_task:
                exp_sgm_e = "," + ",".join(str(i) for i in recovered_mentee_ids) + "," if recovered_mentee_ids else shared_sgm_task.sgm_mentee_ids
                exp_sgm_m = "," + ",".join(str(i) for i in recovered_mentor_ids) + "," if recovered_mentor_ids else shared_sgm_task.sgm_mentor_ids
                if set(_parse_csv_ids(shared_sgm_task.sgm_mentee_ids)) != set(recovered_mentee_ids):
                    shared_out_of_sync = True
                if set(_parse_csv_ids(shared_sgm_task.sgm_mentor_ids)) != set(recovered_mentor_ids):
                    shared_out_of_sync = True

            names_out_of_sync = (
                (pdata.get("mentee_names") or []) != expected_mentee_names
                or (pdata.get("mentor_names") or []) != expected_mentor_names
            )

            if not (added_mentees or added_mentors or shared_out_of_sync or names_out_of_sync or (create_missing_tasks and missing_tasks_for)):
                continue

            pdata["mentee_ids"] = recovered_mentee_ids
            pdata["mentee_names"] = expected_mentee_names
            if recovered_mentor_ids:
                pdata["mentor_ids"] = recovered_mentor_ids
                pdata["mentor_names"] = expected_mentor_names
                if pdata.get("mentor_id") not in recovered_mentor_ids:
                    pdata["mentor_id"] = recovered_mentor_ids[0]
                    if pdata["mentor_id"] in users_map:
                        pdata["mentor_name"] = users_map[pdata["mentor_id"]].name
            if pdata.get("mentee_id") and recovered_mentee_ids and pdata["mentee_id"] not in recovered_mentee_ids:
                pdata["mentee_id"] = recovered_mentee_ids[0]

            created_here = 0
            if create_missing_tasks and missing_tasks_for:
                primary_mentor_id = recovered_mentor_ids[0] if recovered_mentor_ids else pdata.get("mentor_id")
                mentor_names_str = ", ".join(expected_mentor_names) or "Mentor"
                task_due = (meeting.meeting_date + timedelta(days=3)) if meeting.meeting_date else (datetime.utcnow().date() + timedelta(days=3))
                date_label = meeting.meeting_date.strftime("%B %d, %Y") if meeting.meeting_date else ""
                for eid in missing_tasks_for:
                    if eid in users_map and primary_mentor_id and primary_mentor_id in users_map:
                        pt = PersonalTask(
                            mentee_id=eid,
                            mentor_id=primary_mentor_id,
                            title=f"Learning & Feedback: {meeting.meeting_title}",
                            description=f"Reflect on discussion, summarize key learnings, and provide feedback for the SGM session held on {date_label} with mentor(s): {mentor_names_str}.",
                            due_date=datetime.combine(task_due, datetime.max.time().replace(microsecond=0)),
                            priority="medium",
                            status="pending",
                            progress=0,
                            created_date=datetime.utcnow(),
                        )
                        db.session.add(pt)
                        db.session.flush()
                        task_ids.append(pt.id)
                        created_here += 1
                pdata["task_ids"] = task_ids

            if shared_sgm_task:
                if recovered_mentee_ids:
                    shared_sgm_task.sgm_mentee_ids = "," + ",".join(str(i) for i in recovered_mentee_ids) + ","
                    if shared_sgm_task.mentee_id not in recovered_mentee_ids:
                        shared_sgm_task.mentee_id = recovered_mentee_ids[0]
                if recovered_mentor_ids:
                    shared_sgm_task.sgm_mentor_ids = "," + ",".join(str(i) for i in recovered_mentor_ids) + ","

            clean_text = _refresh_roster_lines(_clean_desc(meeting.meeting_description), expected_mentor_names, expected_mentee_names)
            meeting.meeting_description = _embed_participants(clean_text, pdata)

            report["meetings_repaired"] += 1
            report["mentees_restored"] += len(added_mentees)
            report["mentors_restored"] += len(added_mentors)
            report["tasks_created"] += created_here
            report["details"].append({
                "meeting_id": meeting.id,
                "title": meeting.meeting_title,
                "added_mentee_ids": added_mentees,
                "added_mentor_ids": added_mentors,
                "total_mentees": len(recovered_mentee_ids),
                "tasks_created": created_here,
                "shared_task_synced": shared_out_of_sync,
                "names_synced": names_out_of_sync,
            })
            logger.info(
                f"Meeting {meeting.id} ({meeting.meeting_title}): "
                f"+{len(added_mentees)} mentees {added_mentees}, "
                f"+{len(added_mentors)} mentors, tasks_created={created_here}, "
                f"total_mentees={len(recovered_mentee_ids)}"
            )

        if auto_commit:
            db.session.commit()
            if hasattr(app_module, "_invalidate_meeting_participants_cache"):
                app_module._invalidate_meeting_participants_cache()
        else:
            db.session.rollback()

    except Exception as e:
        db.session.rollback()
        logger.error(f"SGM participants check failed: {e}", exc_info=True)
        report["error"] = str(e)
    finally:
        if ctx:
            ctx.pop()

    return report


def main():
    parser = argparse.ArgumentParser(description="Audit and repair SGM meeting participants.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect without committing changes.")
    parser.add_argument("--apply", action="store_true", help="Commit repairs (default unless --dry-run is set).")
    parser.add_argument("--meeting-id", type=int, default=None, help="Check a specific meeting ID.")
    parser.add_argument("--db-url", type=str, default=None, help="Override DATABASE_URL for this run.")
    args = parser.parse_args()

    if args.db_url:
        os.environ["DATABASE_URL"] = args.db_url

    auto_commit = False if args.dry_run else True
    res = check_and_fix_sgm_participants(meeting_id=args.meeting_id, auto_commit=auto_commit)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
