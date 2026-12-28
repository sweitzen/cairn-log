"""
cairn-log :: Google Drive v3 OAuth2 & Google Sheets Uploader
============================================================

Uploads a local ``.xlsx`` telemetry workbook to Google Drive with automatic
conversion to a native Google Sheet (updating an existing sheet in place when
matched by title and optional parent folder ID). Google API libraries are
imported lazily so local workbook builds require zero cloud SDK dependencies.
"""

from __future__ import annotations

from pathlib import Path

DRIVE_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/drive.file",)
GOOGLE_SHEET_MIME = "application/vnd.google-apps.spreadsheet"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def upload_workbook_to_google_sheet(
    xlsx_path: Path,
    *,
    sheet_title: str,
    credentials_path: Path,
    token_path: Path,
    folder_id: str | None = None,
) -> tuple[str, str]:
    """Authenticate via OAuth2 and upload/update ``xlsx_path`` as a native Google Sheet.

    Returns:
        Tuple ``(file_id, web_view_link)``.
    """
    try:
        from google.auth.transport.requests import Request  # type: ignore[import-not-found]
        from google.oauth2.credentials import Credentials  # type: ignore[import-not-found]
        from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-not-found]
        from googleapiclient.discovery import build  # type: ignore[import-not-found]
        from googleapiclient.http import MediaFileUpload  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover
        raise ImportError(
            "Google Drive upload requires Google API client packages. Install them with:\n"
            "  pip install google-api-python-client google-auth-httplib2 google-auth-oauthlib"
        ) from exc

    creds = None
    if token_path.is_file():
        creds = Credentials.from_authorized_user_file(str(token_path), list(DRIVE_SCOPES))

    if not creds or not creds.valid:
        refreshed = False
        if creds and creds.expired and creds.refresh_token:
            try:
                from google.auth.exceptions import RefreshError  # type: ignore[import-not-found]
            except ImportError:
                RefreshError = RuntimeError  # type: ignore[misc,assignment]
            try:
                creds.refresh(Request())
                refreshed = bool(creds.valid)
            except RefreshError:
                creds = None

        if not refreshed:
            if not credentials_path.is_file():
                raise FileNotFoundError(
                    f"Google OAuth client secret not found at {credentials_path}. "
                    "Place Desktop OAuth credentials there or omit --upload for local Excel output."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), list(DRIVE_SCOPES))
            creds = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    service = build("drive", "v3", credentials=creds)
    escaped_title = sheet_title.replace("\\", "\\\\").replace("'", "\\'")
    q_parts = [
        f"name = '{escaped_title}'",
        f"mimeType = '{GOOGLE_SHEET_MIME}'",
        "trashed = false",
    ]
    if folder_id:
        escaped_folder = folder_id.replace("\\", "\\\\").replace("'", "\\'")
        q_parts.append(f"'{escaped_folder}' in parents")

    existing = (
        service.files()
        .list(q=" and ".join(q_parts), spaces="drive", fields="files(id, name, webViewLink)", pageSize=5)
        .execute()
        .get("files", [])
    )

    media = MediaFileUpload(str(xlsx_path), mimetype=XLSX_MIME, resumable=True)
    if existing:
        target_id = str(existing[0]["id"])
        updated = (
            service.files()
            .update(fileId=target_id, body={"name": sheet_title}, media_body=media, fields="id, webViewLink")
            .execute()
        )
        return str(updated["id"]), str(updated.get("webViewLink", ""))

    meta: dict[str, object] = {"name": sheet_title, "mimeType": GOOGLE_SHEET_MIME}
    if folder_id:
        meta["parents"] = [folder_id]
    created = (
        service.files()
        .create(body=meta, media_body=media, fields="id, webViewLink")
        .execute()
    )
    return str(created["id"]), str(created.get("webViewLink", ""))
