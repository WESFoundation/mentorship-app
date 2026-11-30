"""
Google Drive and Cloud Storage Service for Mentorship Application.
Supports Google Drive folders using OAuth2 user credentials (refresh token)
or Service Account credentials, and falls back gracefully to local static/uploads storage
if cloud storage is not configured or unavailable.
"""

import os
import io
import logging
import uuid
from werkzeug.utils import secure_filename
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "pdf"}

_drive_service = None
_drive_initialized = False
_root_folder_id = None
_folder_cache = {}


def is_allowed_file(filename):
    """Check if file extension is allowed."""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def get_drive_service():
    """
    Initialize and return Google Drive service.
    First tries OAuth2 Refresh Token (e.g. for bucket.wes.lux.admin.portal@weslux.lu),
    then falls back to Service Account credentials.
    """
    global _drive_service, _drive_initialized

    if _drive_initialized:
        return _drive_service

    _drive_initialized = True

    # 1. Try OAuth2 Refresh Token credentials (primary for user bucket drive)
    refresh_token = os.getenv("GDRIVE_REFRESH_TOKEN")
    client_id = os.getenv("GDRIVE_CLIENT_ID")
    client_secret = os.getenv("GDRIVE_CLIENT_SECRET")

    if refresh_token and client_id and client_secret:
        try:
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build

            creds = Credentials(
                None,
                refresh_token=refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=client_id,
                client_secret=client_secret
            )
            svc = build("drive", "v3", credentials=creds)
            # Verify credentials with a lightweight call
            about = svc.about().get(fields="user(emailAddress, displayName)").execute()
            user_info = about.get("user", {})
            logger.info("Google Drive service initialized via OAuth2 Refresh Token: %s (%s)",
                        user_info.get("emailAddress"), user_info.get("displayName"))
            _drive_service = svc
            return _drive_service
        except Exception as e:
            logger.warning("Failed to initialize Google Drive with OAuth2 Refresh Token: %s", e)

    # 2. Try Service Account credentials
    private_key = (
        os.getenv("GDRIVE_PRIVATE_KEY")
        or os.getenv("GOOGLE_PRIVATE_KEY")
        or os.getenv("GCP_PRIVATE_KEY")
    )
    client_email = (
        os.getenv("GDRIVE_CLIENT_EMAIL")
        or os.getenv("GOOGLE_CLIENT_EMAIL")
        or os.getenv("GCP_CLIENT_EMAIL")
    )
    project_id = (
        os.getenv("GDRIVE_PROJECT_ID")
        or os.getenv("GOOGLE_PROJECT_ID")
        or os.getenv("GCP_PROJECT_ID")
    )

    if private_key and client_email:
        try:
            from googleapiclient.discovery import build
            from google.oauth2 import service_account

            raw_key = private_key.strip().strip('"').strip("'")
            if "\\n" in raw_key:
                formatted_key = raw_key.replace("\\n", "\n")
            elif "\n" in raw_key:
                formatted_key = raw_key
            else:
                header = "-----BEGIN PRIVATE KEY-----"
                footer = "-----END PRIVATE KEY-----"
                if header in raw_key and footer in raw_key:
                    body = raw_key.replace(header, "").replace(footer, "").strip().replace(" ", "")
                    chunks = [body[i:i+64] for i in range(0, len(body), 64)]
                    formatted_key = f"{header}\n" + "\n".join(chunks) + f"\n{footer}\n"
                else:
                    formatted_key = raw_key

            info = {
                "type": "service_account",
                "project_id": project_id or "inbound-lexicon-499018-r2",
                "private_key_id": os.getenv("GDRIVE_PRIVATE_KEY_ID") or os.getenv("GOOGLE_PRIVATE_KEY_ID", ""),
                "private_key": formatted_key,
                "client_email": client_email,
                "client_id": os.getenv("GDRIVE_CLIENT_ID") or os.getenv("GOOGLE_CLIENT_ID", ""),
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                "client_x509_cert_url": f"https://www.googleapis.com/robot/v1/metadata/x509/{client_email}",
            }
            SCOPES = [
                "https://www.googleapis.com/auth/drive",
                "https://www.googleapis.com/auth/drive.file"
            ]
            creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
            svc = build("drive", "v3", credentials=creds)
            logger.info("Google Drive service initialized via Service Account: %s", client_email)
            _drive_service = svc
            return _drive_service
        except Exception as e:
            logger.warning("Failed to initialize Google Drive with Service Account: %s", e)

    logger.info("Google Drive not configured or credentials failed. Falling back to local storage.")
    _drive_service = None
    return None


def get_drive_root_folder_id(service):
    """
    Resolve the root target folder in Google Drive.
    Verifies GDRIVE_FOLDER_ID from environment; if missing or 404,
    locates or creates the 'WES LUX Uploads' folder.
    """
    global _root_folder_id

    if _root_folder_id:
        return _root_folder_id

    if not service:
        return None

    # Check configured env variable
    env_folder_id = os.getenv("GDRIVE_FOLDER_ID")
    if env_folder_id:
        try:
            folder = service.files().get(
                fileId=env_folder_id,
                supportsAllDrives=True,
                fields="id, name, mimeType"
            ).execute()
            if folder and folder.get("mimeType") == "application/vnd.google-apps.folder":
                _root_folder_id = env_folder_id
                logger.info("Using configured GDRIVE_FOLDER_ID: %s (%s)", _root_folder_id, folder.get("name"))
                return _root_folder_id
        except Exception:
            try:
                drive_info = service.drives().get(driveId=env_folder_id).execute()
                if drive_info:
                    _root_folder_id = env_folder_id
                    logger.info("Using configured Google Shared Drive: %s (%s)", _root_folder_id, drive_info.get("name"))
                    return _root_folder_id
            except Exception as e:
                logger.warning("Configured GDRIVE_FOLDER_ID '%s' not accessible (%s). Searching for 'WES LUX Uploads'...", env_folder_id, e)

    # Search for 'WES LUX Uploads' folder
    try:
        query = "mimeType = 'application/vnd.google-apps.folder' and name = 'WES LUX Uploads' and trashed = false"
        res = service.files().list(
            q=query,
            fields="files(id, name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True
        ).execute()
        files = res.get("files", [])
        if files:
            _root_folder_id = files[0]["id"]
            logger.info("Found existing 'WES LUX Uploads' folder: %s", _root_folder_id)
            return _root_folder_id

        # Fallback: create 'WES LUX Uploads' folder
        meta = {
            "name": "WES LUX Uploads",
            "mimeType": "application/vnd.google-apps.folder"
        }
        created = service.files().create(body=meta, fields="id", supportsAllDrives=True).execute()
        _root_folder_id = created.get("id")
        logger.info("Created new 'WES LUX Uploads' folder: %s", _root_folder_id)
        return _root_folder_id
    except Exception as e:
        logger.error("Error finding or creating root uploads folder in Drive: %s", e)
        return None


def get_or_create_subfolder(service, parent_id, folder_name):
    """Find or create a subfolder with given name under parent_id in Google Drive."""
    cache_key = (parent_id, folder_name)
    if cache_key in _folder_cache:
        return _folder_cache[cache_key]

    try:
        query = (
            f"'{parent_id}' in parents and "
            f"name = '{folder_name}' and "
            f"mimeType = 'application/vnd.google-apps.folder' and "
            f"trashed = false"
        )
        res = service.files().list(
            q=query,
            fields="files(id, name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True
        ).execute()
        files = res.get("files", [])
        if files:
            subfolder_id = files[0]["id"]
            _folder_cache[cache_key] = subfolder_id
            return subfolder_id

        meta = {
            "name": folder_name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id]
        }
        folder = service.files().create(
            body=meta,
            fields="id",
            supportsAllDrives=True
        ).execute()
        subfolder_id = folder.get("id")
        _folder_cache[cache_key] = subfolder_id
        logger.info("Created subfolder '%s' (ID: %s)", folder_name, subfolder_id)
        return subfolder_id
    except Exception as e:
        logger.warning("Error getting/creating subfolder '%s': %s", folder_name, e)
        return parent_id


def get_or_create_path(service, root_folder_id, folder_path):
    """Resolve or create nested folder path in Google Drive (e.g. 'mentors/12')."""
    if not folder_path or not str(folder_path).strip():
        return root_folder_id

    current_parent = root_folder_id
    segments = [s.strip() for s in str(folder_path).replace("\\", "/").split("/") if s.strip()]

    for segment in segments:
        current_parent = get_or_create_subfolder(service, current_parent, segment)

    return current_parent


def resolve_drive_folder_prefix(folder_prefix=None, filename=None):
    """
    Ensure all uploads are neatly arranged under structured subfolders:
      profiles/mentor/{id}
      profiles/mentee/{id}
      profiles/supervisor/{id}
      profiles/institution/{id}
      profiles/mentor/{id}/certificates
      profiles/general
    """
    import re

    folder = (folder_prefix or "").strip().lower().replace("\\", "/")
    fname = (filename or "").strip().lower()

    # Try to extract ID from folder_prefix (e.g. 'mentors/123' or 'profiles/mentor/123')
    segments = [s.strip() for s in folder.split("/") if s.strip()]
    extracted_id = None
    for seg in reversed(segments):
        if seg.isdigit() or (seg != "profiles" and seg not in {
            "mentor", "mentors", "mentee", "mentees", "supervisor", "supervisors",
            "institution", "institutions", "certificates", "general", "unassigned"
        }):
            extracted_id = seg
            break

    # If no ID in folder_prefix, try to extract from filename (e.g. 'mentor_123_...', 'mentee_456_...')
    if not extracted_id and fname:
        m = re.search(r'^(?:mentor|mentee|supervisor|institution|criminal_cert)_([a-zA-Z0-9]+)_', fname)
        if m and m.group(1).lower() != "none":
            extracted_id = m.group(1)
        elif fname.startswith("201_"):
            extracted_id = "201"

    # Certificates check
    if "cert" in folder or "criminal" in folder or "cert" in fname or "criminal" in fname or fname.endswith(".pdf"):
        if extracted_id:
            return f"profiles/mentor/{extracted_id}/certificates"
        return "profiles/mentor/certificates"

    # Mentors check
    if "mentor" in folder or fname.startswith("mentor_"):
        if extracted_id:
            return f"profiles/mentor/{extracted_id}"
        return "profiles/mentor/general"

    # Mentees check
    if "mentee" in folder or fname.startswith("mentee_"):
        if extracted_id:
            return f"profiles/mentee/{extracted_id}"
        return "profiles/mentee/general"

    # Supervisors check
    if "supervisor" in folder or fname.startswith("supervisor_") or (fname.startswith("201_") and extracted_id == "201"):
        if extracted_id:
            return f"profiles/supervisor/{extracted_id}"
        return "profiles/supervisor/general"

    # Institutions check
    if "institution" in folder or fname.startswith("institution_"):
        if extracted_id:
            return f"profiles/institution/{extracted_id}"
        return "profiles/institution/general"

    # Default
    if extracted_id:
        return f"profiles/general/{extracted_id}"
    return "profiles/general"


def upload_to_drive(file_storage, folder_prefix=None, custom_filename=None):
    """
    Upload a file to Google Drive folder using authenticated service.
    Places files inside structured subfolders (e.g. profiles/mentor, profiles/mentee).
    Sets public read permissions and returns direct downloadable HTTPS URL.
    """
    service = get_drive_service()
    if not service:
        return None

    root_folder_id = get_drive_root_folder_id(service)
    if not root_folder_id:
        return None

    try:
        from googleapiclient.http import MediaIoBaseUpload

        orig_name = secure_filename(file_storage.filename)
        effective_folder = resolve_drive_folder_prefix(folder_prefix, custom_filename or orig_name)
        target_folder_id = get_or_create_path(service, root_folder_id, effective_folder)

        ext = orig_name.rsplit(".", 1)[1].lower() if "." in orig_name else "jpg"

        if custom_filename:
            file_name = custom_filename
        else:
            file_name = f"{uuid.uuid4().hex[:12]}_{orig_name}"

        content_type = getattr(file_storage, "content_type", None)
        if not content_type:
            if ext in {"png"}:
                content_type = "image/png"
            elif ext in {"jpg", "jpeg"}:
                content_type = "image/jpeg"
            elif ext in {"gif"}:
                content_type = "image/gif"
            elif ext in {"pdf"}:
                content_type = "application/pdf"
            else:
                content_type = "application/octet-stream"

        file_metadata = {
            "name": file_name,
            "parents": [target_folder_id]
        }

        file_storage.seek(0)
        file_bytes = file_storage.read()
        file_storage.seek(0)

        if not file_bytes:
            logger.warning("Empty file passed to upload_to_drive: %s", file_name)
            return None

        media = MediaIoBaseUpload(io.BytesIO(file_bytes), mimetype=content_type, resumable=True)

        drive_file = service.files().create(
            body=file_metadata,
            media_body=media,
            fields="id, webViewLink, webContentLink",
            supportsAllDrives=True
        ).execute()

        file_id = drive_file.get("id")

        # Grant public link reading permission
        try:
            service.permissions().create(
                fileId=file_id,
                body={"role": "reader", "type": "anyone"},
                supportsAllDrives=True
            ).execute()
        except Exception as perm_err:
            logger.warning("Could not set anyone reader permission on file %s: %s", file_id, perm_err)

        # Standard direct view URL for Google Drive that returns raw image/media
        direct_url = f"https://drive.google.com/uc?export=view&id={file_id}"
        logger.info("Uploaded %s to Drive folder (ID: %s). Direct URL: %s", file_name, file_id, direct_url)
        return direct_url

    except Exception as err:
        logger.error("Failed uploading to Google Drive: %s", err)
        return None


def download_file_from_drive(filename, target_local_path):
    """
    Search for a file with the given filename in Google Drive,
    and download it to target_local_path.
    Returns True if downloaded successfully, False otherwise.
    """
    service = get_drive_service()
    if not service:
        return False

    clean_name = os.path.basename(filename)
    try:
        from googleapiclient.http import MediaIoBaseDownload
        query = f"name = '{clean_name}' and trashed = false"
        res = service.files().list(
            q=query,
            fields="files(id, name, mimeType)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True
        ).execute()
        files = res.get("files", [])
        if not files:
            return False

        file_id = files[0]["id"]
        os.makedirs(os.path.dirname(target_local_path), exist_ok=True)
        req = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        with open(target_local_path, "wb") as f:
            downloader = MediaIoBaseDownload(f, req)
            done = False
            while not done:
                status, done = downloader.next_chunk()
        logger.info("Successfully fetched %s from Google Drive (ID: %s) to local cache.", clean_name, file_id)
        return True
    except Exception as e:
        logger.warning("Could not download %s from Google Drive: %s", clean_name, e)
        return False


def compress_image_stream(file_storage, max_size=(800, 800), quality=85):
    """
    Compress image to max_size (preserving aspect ratio) and quality 85.
    If the file is not an image or compression is not beneficial, returns the original file_storage.
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        return file_storage

    ext = file_storage.filename.rsplit(".", 1)[1].lower() if "." in file_storage.filename else ""
    if ext not in {"jpg", "jpeg", "png", "webp"}:
        return file_storage

    try:
        from PIL import Image, ImageOps, ImageFile
        from werkzeug.datastructures import FileStorage
        ImageFile.LOAD_TRUNCATED_IMAGES = True

        file_storage.seek(0)
        orig_bytes = file_storage.read()
        file_storage.seek(0)

        if not orig_bytes or len(orig_bytes) < 100 * 1024:
            # Under 100 KB, no need to compress
            return file_storage

        im = Image.open(io.BytesIO(orig_bytes))
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:
            pass

        im.thumbnail(max_size, Image.Resampling.LANCZOS)
        out_buf = io.BytesIO()

        if ext in {"jpg", "jpeg"}:
            if im.mode in ("RGBA", "P"):
                im = im.convert("RGB")
            im.save(out_buf, format="JPEG", quality=quality, optimize=True)
            mimetype = "image/jpeg"
        elif ext == "png":
            im.save(out_buf, format="PNG", optimize=True)
            mimetype = "image/png"
        elif ext == "webp":
            im.save(out_buf, format="WEBP", quality=quality)
            mimetype = "image/webp"
        else:
            if im.mode in ("RGBA", "P"):
                im = im.convert("RGB")
            im.save(out_buf, format="JPEG", quality=quality, optimize=True)
            mimetype = "image/jpeg"

        compressed_bytes = out_buf.getvalue()
        if len(compressed_bytes) < len(orig_bytes):
            compressed_storage = FileStorage(
                stream=io.BytesIO(compressed_bytes),
                filename=file_storage.filename,
                content_type=mimetype,
                content_length=len(compressed_bytes)
            )
            return compressed_storage
    except Exception as err:
        logger.warning("Image compression skipped due to: %s", err)

    file_storage.seek(0)
    return file_storage


def upload_file(file_storage, folder_prefix="profiles", custom_filename=None, make_public=True):
    """
    Upload a file:
    1. Saves locally to static/uploads/<stored_name> (ensuring zero-latency rendering without CORS blocks).
    2. Uploads to Google Drive under WES LUX Uploads / {folder_prefix} / <stored_name> (persistent cloud backup).
    
    Returns:
        tuple (stored_name, stored_name):
            - Clean filename for database storage, ensuring all Flask templates construct valid URLs.
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        return None, None

    file_storage = compress_image_stream(file_storage)
    orig_name = secure_filename(file_storage.filename)

    if custom_filename:
        stored_name = custom_filename
    else:
        unique_id = uuid.uuid4().hex[:12]
        stored_name = f"{unique_id}_{orig_name}"

    # 1. Save local copy first
    try:
        try:
            from flask import current_app
            upload_folder = current_app.config.get("UPLOAD_FOLDER", os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "uploads"))
        except Exception:
            upload_folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "uploads")

        os.makedirs(upload_folder, exist_ok=True)
        local_path = os.path.join(upload_folder, stored_name)
        file_storage.seek(0)
        if hasattr(file_storage, "save"):
            file_storage.save(local_path)
        else:
            with open(local_path, "wb") as f:
                f.write(file_storage.read())
        file_storage.seek(0)
        logger.info("Saved local file at %s", local_path)
    except Exception as e:
        logger.warning("Local save failed: %s", e)

    # 2. Upload to Google Drive for persistent cloud storage
    try:
        file_storage.seek(0)
        drive_url = upload_to_drive(file_storage, folder_prefix=folder_prefix, custom_filename=stored_name)
        if drive_url:
            logger.info("File %s uploaded to Google Drive: %s", stored_name, drive_url)
    except Exception as e:
        logger.warning("Google Drive upload failed: %s", e)

    return stored_name, stored_name


def delete_file(file_identifier):
    """Remove obsolete file from cloud and local disk."""
    if not file_identifier or str(file_identifier).strip() == "":
        return

    file_str = str(file_identifier).strip()
    clean_filename = os.path.basename(file_str)

    # 1. Delete from Google Drive
    service = get_drive_service()
    if service:
        try:
            if "drive.google.com" in file_str and "id=" in file_str:
                file_id = file_str.split("id=")[1].split("&")[0]
                try:
                    service.files().delete(fileId=file_id, supportsAllDrives=True).execute()
                except Exception:
                    service.files().update(fileId=file_id, body={'trashed': True}, supportsAllDrives=True).execute()
                logger.info("Deleted Google Drive file by ID: %s", file_id)
            elif clean_filename:
                query = f"name = '{clean_filename}' and trashed = false"
                res = service.files().list(
                    q=query,
                    fields="files(id)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True
                ).execute()
                for f in res.get("files", []):
                    try:
                        service.files().delete(fileId=f["id"], supportsAllDrives=True).execute()
                    except Exception:
                        service.files().update(fileId=f["id"], body={'trashed': True}, supportsAllDrives=True).execute()
                    logger.info("Deleted Google Drive file by name: %s (%s)", clean_filename, f["id"])
        except Exception as e:
            logger.warning("Failed deleting Google Drive file: %s", e)

    # 2. Local file deletion
    try:
        try:
            from flask import current_app
            upload_folder = current_app.config.get("UPLOAD_FOLDER", os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "uploads"))
        except Exception:
            upload_folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "uploads")

        target_path = os.path.join(upload_folder, clean_filename)
        if os.path.exists(target_path):
            os.remove(target_path)
            logger.info("Deleted local file: %s", target_path)
    except Exception as e:
        logger.warning("Could not delete local file: %s", e)


# ---------------------------------------------------------------------------
# Private per-persona files (voice feedback). Unlike upload_to_drive() these are
# NOT shared by public link: they are read back through the app, which checks
# who is allowed to hear them.
# ---------------------------------------------------------------------------
def upload_bytes_to_drive(data, file_name, content_type, folder_path):
    """Store ``data`` under WES LUX Uploads / ``folder_path`` in Drive and return the Drive file id.

    ``folder_path`` is used exactly as given (e.g. 'profiles/mentor/12/feedback_audio').
    Returns None when Drive is not configured or the upload fails, so the caller can fall back.
    """
    service = get_drive_service()
    if not service or not data:
        return None
    root_folder_id = get_drive_root_folder_id(service)
    if not root_folder_id:
        return None
    try:
        from googleapiclient.http import MediaIoBaseUpload
        target = get_or_create_path(service, root_folder_id, folder_path)
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=content_type, resumable=False)
        created = service.files().create(
            body={"name": file_name, "parents": [target]},
            media_body=media, fields="id", supportsAllDrives=True,
        ).execute()
        file_id = created.get("id")
        logger.info("Stored %s (%d bytes) in Drive folder %s (file id %s)", file_name, len(data), folder_path, file_id)
        return file_id
    except Exception as err:
        logger.error("Private Drive upload failed for %s: %s", file_name, err)
        return None


def download_drive_file_bytes(file_id):
    """Bytes of a Drive file by id, or None."""
    service = get_drive_service()
    if not service or not file_id:
        return None
    try:
        from googleapiclient.http import MediaIoBaseDownload
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, service.files().get_media(fileId=file_id, supportsAllDrives=True))
        done = False
        while not done:
            _status, done = downloader.next_chunk()
        return buf.getvalue()
    except Exception as err:
        logger.warning("Could not download Drive file %s: %s", file_id, err)
        return None


def delete_drive_file_by_id(file_id):
    """Delete (or, failing that, trash) a Drive file by id. True if it is gone."""
    service = get_drive_service()
    if not service or not file_id:
        return False
    try:
        try:
            service.files().delete(fileId=file_id, supportsAllDrives=True).execute()
        except Exception:
            service.files().update(fileId=file_id, body={"trashed": True}, supportsAllDrives=True).execute()
        return True
    except Exception as err:
        logger.warning("Could not delete Drive file %s: %s", file_id, err)
        return False
