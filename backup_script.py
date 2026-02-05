#!/usr/bin/env python3
"""
Backup System - A cross-platform GUI/CLI backup application.

Supports encrypted ZIP creation, Google Drive upload, scheduled backups,
incremental backups, file exclusion, and backup retention.
"""

import os
import sys
import shutil
import zipfile
import logging
import logging.handlers
import traceback
import json
import stat
import argparse
import threading
from datetime import datetime
from fnmatch import fnmatch

import schedule
import time
import platform
import pyminizip

# Google Drive imports
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError


##############################################################################
# CONSTANTS
##############################################################################

BYTES_PER_GB = 1024 ** 3
CONFIG_FILE = 'config.json'
TOKEN_FILE = 'token.json'
CREDENTIALS_FILE = 'credentials.json'
MANIFEST_FILE = '.backup_manifest.json'

DEFAULT_CONFIG = {
    "log_file": "backup.log",
    "log_level": "INFO",
    "max_log_size_mb": 5,
    "log_backup_count": 3,
    "compression_level": 5,
    "default_backup_folder": "backup_storage",
    "schedule_time": "02:00",
    "min_password_length": 4,
    "exclude_patterns": [],
    "max_backups_to_keep": 0,
    "google_drive_scopes": ["https://www.googleapis.com/auth/drive.file"]
}


##############################################################################
# CONFIGURATION
##############################################################################

def load_config():
    """Loads configuration from config.json, falling back to defaults."""
    config = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                user_config = json.load(f)
            config.update(user_config)
        except (json.JSONDecodeError, OSError) as e:
            logging.warning(f"Failed to load {CONFIG_FILE}, using defaults: {e}")
    return config


CONFIG = load_config()


##############################################################################
# LOGGING (with rotation)
##############################################################################

def setup_logging():
    """Configures logging with rotation and configurable level."""
    logger = logging.getLogger()
    logger.setLevel(getattr(logging, CONFIG['log_level'], logging.INFO))

    handler = logging.handlers.RotatingFileHandler(
        CONFIG['log_file'],
        maxBytes=CONFIG['max_log_size_mb'] * 1024 * 1024,
        backupCount=CONFIG['log_backup_count']
    )
    handler.setFormatter(
        logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    )
    logger.addHandler(handler)


setup_logging()

# Module-level flag set when running in CLI mode
_cli_mode = False


##############################################################################
# GUI/CLI MESSAGE HELPERS
##############################################################################

def show_error(title, message):
    """Show error via messagebox (GUI) or stderr (CLI)."""
    if _cli_mode:
        print(f"Error: {title}: {message}", file=sys.stderr)
    else:
        from tkinter import messagebox
        messagebox.showerror(title, message)


def show_warning(title, message):
    """Show warning via messagebox (GUI) or stderr (CLI)."""
    if _cli_mode:
        print(f"Warning: {title}: {message}", file=sys.stderr)
    else:
        from tkinter import messagebox
        messagebox.showwarning(title, message)


def show_info(title, message):
    """Show info via messagebox (GUI) or stdout (CLI)."""
    if _cli_mode:
        print(f"{title}: {message}")
    else:
        from tkinter import messagebox
        messagebox.showinfo(title, message)


##############################################################################
# UTILITY & ERROR LOGGING
##############################################################################

def log_exception(e):
    """Logs the exception details including the traceback."""
    logging.error(f"Exception occurred: {e}")
    logging.error(traceback.format_exc())


##############################################################################
# THREAD-SAFE CREDENTIALS
##############################################################################

_creds_lock = threading.Lock()
_g_drive_creds = None
_backup_thread = None


def _set_restricted_permissions(filepath):
    """Set file permissions to owner-only read/write (chmod 600)."""
    try:
        os.chmod(filepath, stat.S_IRUSR | stat.S_IWUSR)
    except OSError as e:
        logging.warning(f"Could not set restrictive permissions on {filepath}: {e}")


def _migrate_pickle_token():
    """One-time migration from token.pickle to token.json."""
    if os.path.exists('token.pickle') and not os.path.exists(TOKEN_FILE):
        try:
            import pickle
            with open('token.pickle', 'rb') as f:
                creds = pickle.load(f)
            with open(TOKEN_FILE, 'w') as f:
                f.write(creds.to_json())
            _set_restricted_permissions(TOKEN_FILE)
            os.rename('token.pickle', 'token.pickle.bak')
            logging.info("Migrated token.pickle to token.json")
        except Exception as e:
            logging.warning(f"Could not migrate token.pickle: {e}")


_migrate_pickle_token()


def ensure_google_drive_credentials():
    """
    Checks if we already have valid Google Drive credentials (token.json).
    If not or expired, runs the OAuth flow in the main thread.
    Returns the credentials object or None on failure.
    """
    global _g_drive_creds

    with _creds_lock:
        if _g_drive_creds and _g_drive_creds.valid:
            logging.info("Reusing in-memory Google Drive credentials.")
            return _g_drive_creds

    scopes = CONFIG['google_drive_scopes']
    creds = None

    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, 'r') as f:
                token_data = json.load(f)
            creds = Credentials.from_authorized_user_info(token_data, scopes)
        except (json.JSONDecodeError, OSError, KeyError, ValueError) as e:
            logging.warning(f"Failed to load {TOKEN_FILE}: {e}")
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                log_exception(e)
                creds = None

        if not creds:
            if not os.path.exists(CREDENTIALS_FILE):
                show_error(
                    "Credentials Missing",
                    f"Google Drive credentials not found.\n"
                    f"Please place '{CREDENTIALS_FILE}' in the script directory."
                )
                return None
            try:
                flow = InstalledAppFlow.from_client_secrets_file(
                    CREDENTIALS_FILE, scopes
                )
                creds = flow.run_local_server(port=0)
            except (OSError, ValueError) as e:
                log_exception(e)
                show_error("Authentication Error", f"Failed Google OAuth flow:\n{e}")
                return None

        # Save credentials as JSON with restricted permissions
        try:
            with open(TOKEN_FILE, 'w') as f:
                f.write(creds.to_json())
            _set_restricted_permissions(TOKEN_FILE)
        except OSError as e:
            logging.warning(f"Failed to save {TOKEN_FILE}: {e}")

    with _creds_lock:
        _g_drive_creds = creds

    logging.info("Authenticated with Google Drive successfully.")
    return creds


##############################################################################
# FILE / FOLDER UTILS
##############################################################################

def should_exclude(name, exclude_patterns):
    """Check if a file or directory name matches any exclusion pattern."""
    for pattern in exclude_patterns:
        if fnmatch(name, pattern):
            return True
    return False


def get_folder_size(folder_path, exclude_patterns=None):
    """Calculates the total size of the folder in bytes."""
    exclude_patterns = exclude_patterns or []
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(folder_path):
        dirnames[:] = [d for d in dirnames if not should_exclude(d, exclude_patterns)]
        for f in filenames:
            if should_exclude(f, exclude_patterns):
                continue
            fp = os.path.join(dirpath, f)
            try:
                total_size += os.path.getsize(fp)
            except OSError as e:
                logging.warning(f"Could not get size of {fp}: {e}")
    return total_size


def get_available_space(destination):
    """Returns the available disk space in bytes for the destination."""
    try:
        total, used, free = shutil.disk_usage(destination)
        return free
    except OSError as e:
        log_exception(e)
        return 0


def confirm_space(source_folder, backup_destination, exclude_patterns=None):
    """Confirms if there's enough space in the backup destination (GUI only)."""
    from tkinter import messagebox

    source_size = get_folder_size(source_folder, exclude_patterns)
    available_space = get_available_space(backup_destination)
    logging.info(f"Source folder size: {source_size} bytes")
    logging.info(f"Available space at destination: {available_space} bytes")

    if available_space < source_size:
        messagebox.showerror(
            "Insufficient Space",
            f"Not enough space in the backup destination.\n\n"
            f"Required: {source_size / BYTES_PER_GB:.2f} GB\n"
            f"Available: {available_space / BYTES_PER_GB:.2f} GB"
        )
        return False
    else:
        user_confirm = messagebox.askyesno(
            "Confirm Backup",
            f"The backup will require approximately {source_size / BYTES_PER_GB:.2f} GB of space.\n"
            f"Available space: {available_space / BYTES_PER_GB:.2f} GB.\n\n"
            f"Do you want to proceed?"
        )
        return user_confirm


def is_different_drive(source, destination):
    """Checks if the source and destination are on different drives/devices."""
    try:
        source_abs = os.path.abspath(source)
        dest_abs = os.path.abspath(destination)
        if platform.system() == "Windows":
            return (os.path.splitdrive(source_abs)[0].lower()
                    != os.path.splitdrive(dest_abs)[0].lower())
        else:
            # Use device IDs for reliable cross-mount detection on Unix
            return os.stat(source_abs).st_dev != os.stat(dest_abs).st_dev
    except OSError as e:
        log_exception(e)
        return False


##############################################################################
# BACKUP MANIFEST (for incremental backups)
##############################################################################

def load_manifest(backup_destination):
    """Load the backup manifest from the destination directory."""
    manifest_path = os.path.join(backup_destination, MANIFEST_FILE)
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path, 'r') as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_manifest(backup_destination, file_mtimes):
    """Save file modification times as a manifest for incremental backups."""
    manifest_path = os.path.join(backup_destination, MANIFEST_FILE)
    try:
        with open(manifest_path, 'w') as f:
            json.dump(file_mtimes, f, indent=2)
    except OSError as e:
        logging.warning(f"Failed to save manifest: {e}")


def collect_files(source_folder, exclude_patterns=None, incremental=False,
                  backup_destination=None):
    """
    Collect files to back up, applying exclusion patterns and incremental filtering.

    Returns:
        files: list of (absolute_path, relative_path) tuples to include
        current_mtimes: dict of {relative_path: mtime} for ALL non-excluded files
    """
    exclude_patterns = exclude_patterns or []
    manifest = {}
    if incremental and backup_destination:
        manifest = load_manifest(backup_destination)

    files = []
    current_mtimes = {}

    for dirpath, dirnames, filenames in os.walk(source_folder):
        dirnames[:] = [d for d in dirnames if not should_exclude(d, exclude_patterns)]
        for f in filenames:
            if should_exclude(f, exclude_patterns):
                continue
            fp = os.path.join(dirpath, f)
            rel_path = os.path.relpath(fp, source_folder)
            try:
                mtime = os.path.getmtime(fp)
            except OSError:
                continue

            current_mtimes[rel_path] = mtime

            # In incremental mode, skip files that haven't changed
            if incremental and rel_path in manifest:
                if mtime <= manifest.get(rel_path, 0):
                    continue

            files.append((fp, rel_path))

    return files, current_mtimes


##############################################################################
# BACKUP RETENTION
##############################################################################

def enforce_retention(backup_destination, max_to_keep, current_zip_name=None):
    """Delete oldest backups if count exceeds max_to_keep."""
    if max_to_keep <= 0:
        return
    try:
        backups = sorted(
            [f for f in os.listdir(backup_destination)
             if f.endswith('.zip') and f != current_zip_name],
            key=lambda f: os.path.getmtime(os.path.join(backup_destination, f))
        )
        while len(backups) >= max_to_keep:
            oldest = backups.pop(0)
            path = os.path.join(backup_destination, oldest)
            os.remove(path)
            logging.info(f"Retention: deleted old backup {oldest}")
    except OSError as e:
        logging.warning(f"Retention cleanup error: {e}")


##############################################################################
# ZIP & ENCRYPTION
##############################################################################

def create_zip_backup(source_folder, backup_destination, exclude_patterns=None,
                      incremental=False, progress_callback=None):
    """
    Creates a non-encrypted ZIP backup of the source_folder.
    Verifies archive integrity after creation.
    Cleans up partial files on failure.
    """
    exclude_patterns = exclude_patterns or []
    folder_name = os.path.basename(source_folder.rstrip(os.sep))
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = "incremental_" if incremental else ""
    zip_filename = f"{folder_name}_{prefix}backup_{timestamp}.zip"
    zip_path = os.path.join(backup_destination, zip_filename)
    logging.info(f"Creating ZIP archive: {zip_path}")

    files, current_mtimes = collect_files(
        source_folder, exclude_patterns, incremental, backup_destination
    )
    total_files = len(files)
    current_file = 0

    try:
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as backup_zip:
            for file_path, rel_path in files:
                try:
                    backup_zip.write(file_path, rel_path)
                    logging.debug(f"Added {rel_path} to ZIP.")
                except (OSError, PermissionError) as e:
                    logging.warning(f"Failed to add {file_path} to ZIP: {e}")
                finally:
                    current_file += 1
                    if progress_callback:
                        progress_callback(current_file, total_files)

        # Verify the archive integrity
        with zipfile.ZipFile(zip_path, 'r') as zf:
            bad_file = zf.testzip()
            if bad_file:
                raise zipfile.BadZipFile(f"Corrupt file in archive: {bad_file}")

        logging.info(f"Backup created and verified: {zip_path}")
        save_manifest(backup_destination, current_mtimes)
        return zip_path

    except Exception:
        if os.path.exists(zip_path):
            try:
                os.remove(zip_path)
                logging.info(f"Cleaned up partial backup: {zip_path}")
            except OSError:
                pass
        raise


def create_encrypted_zip(source_folder, backup_destination, password,
                         exclude_patterns=None, incremental=False,
                         progress_callback=None):
    """
    Creates an encrypted ZIP backup using pyminizip.
    Verifies the output file exists and is non-empty.
    Cleans up partial files on failure.
    """
    exclude_patterns = exclude_patterns or []
    folder_name = os.path.basename(source_folder.rstrip(os.sep))
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = "incremental_" if incremental else ""
    zip_filename = f"{folder_name}_{prefix}backup_{timestamp}.zip"
    zip_path = os.path.join(backup_destination, zip_filename)
    logging.info(f"Creating encrypted ZIP archive: {zip_path}")

    files, current_mtimes = collect_files(
        source_folder, exclude_patterns, incremental, backup_destination
    )
    file_paths = [fp for fp, _ in files]
    compression_level = CONFIG.get('compression_level', 5)

    try:
        pyminizip.compress_multiple(
            file_paths,
            [source_folder] * len(file_paths),
            zip_path,
            password,
            compression_level
        )

        # Verify the file exists and has content
        if not os.path.exists(zip_path) or os.path.getsize(zip_path) == 0:
            raise OSError("Encrypted ZIP file was not created or is empty")

        logging.info(f"Encrypted backup created: {zip_path}")
        save_manifest(backup_destination, current_mtimes)
        return zip_path

    except Exception:
        if os.path.exists(zip_path):
            try:
                os.remove(zip_path)
                logging.info(f"Cleaned up partial backup: {zip_path}")
            except OSError:
                pass
        raise


##############################################################################
# GOOGLE DRIVE UPLOAD (with retry and resumable upload)
##############################################################################

def upload_to_google_drive(creds, file_path, folder_id=None, max_retries=3):
    """
    Uploads a file to Google Drive with resumable upload and exponential backoff.
    Raises HttpError on persistent failure.
    """
    service = build('drive', 'v3', credentials=creds)
    file_metadata = {'name': os.path.basename(file_path)}
    if folder_id:
        file_metadata['parents'] = [folder_id]

    media = MediaFileUpload(file_path, mimetype='application/zip', resumable=True)
    request = service.files().create(
        body=file_metadata,
        media_body=media,
        fields='id'
    )

    for attempt in range(max_retries + 1):
        try:
            file = request.execute(num_retries=3)
            logging.info(
                f"Uploaded {file_path} to Google Drive (File ID: {file.get('id')})"
            )
            return
        except HttpError as e:
            if attempt < max_retries and e.resp.status in (500, 502, 503, 504):
                wait = 2 ** (attempt + 1)
                logging.warning(
                    f"Upload attempt {attempt + 1} failed, retrying in {wait}s: {e}"
                )
                time.sleep(wait)
            else:
                raise


##############################################################################
# SHARED BACKUP PARAMETER GATHERING (GUI)
##############################################################################

def gather_backup_params(root, encrypt, upload, choose_storage):
    """
    Shared logic for both immediate and scheduled backup flows.
    Handles folder selection, destination, space check, password, and auth.
    Returns a dict of parameters or None if the user cancelled.
    """
    from tkinter import filedialog, messagebox, simpledialog

    # 1. Ask user for source folder
    logging.info("Opening folder selection dialog.")
    source_folder = filedialog.askdirectory()
    if not source_folder:
        logging.warning("No folder was selected.")
        messagebox.showwarning("Selection Error", "No folder was selected.")
        return None

    # Validate and resolve symlinks
    source_folder = os.path.realpath(source_folder)
    if not os.path.isdir(source_folder):
        messagebox.showerror(
            "Invalid Path",
            f"The selected path is not a valid directory:\n{source_folder}"
        )
        return None

    # 2. Confirm selection
    confirm = messagebox.askyesno(
        "Confirm Selection",
        f"Do you want to back up the folder:\n{source_folder}?"
    )
    if not confirm:
        logging.info("User canceled the folder selection.")
        return None

    # 3. Decide how to pick backup destination
    if choose_storage:
        backup_destination = filedialog.askdirectory(
            title="Select Backup Destination"
        )
        if not backup_destination:
            logging.warning("No backup destination was selected.")
            messagebox.showwarning(
                "Selection Error", "No backup destination was selected."
            )
            return None

        backup_destination = os.path.realpath(backup_destination)
        if not is_different_drive(source_folder, backup_destination):
            messagebox.showwarning(
                "Selection Warning",
                "The backup destination is on the same drive as the source folder.\n"
                "It's recommended to choose a different drive to prevent data loss."
            )
    else:
        backup_destination = os.path.join(
            os.getcwd(), CONFIG['default_backup_folder']
        )
        os.makedirs(backup_destination, exist_ok=True)
        logging.info(f"Using default backup location: {backup_destination}")

    # 4. Confirm enough space
    exclude_patterns = CONFIG.get('exclude_patterns', [])
    if not confirm_space(source_folder, backup_destination, exclude_patterns):
        return None

    # 5. If encryption is checked, prompt for password with validation
    password = None
    if encrypt:
        min_len = CONFIG.get('min_password_length', 4)
        password = simpledialog.askstring(
            "Password", "Enter a password for the backup ZIP file:", show='*'
        )
        if password is None:
            return None  # User cancelled the dialog
        if len(password) < min_len:
            messagebox.showerror(
                "Password Too Short",
                f"Password must be at least {min_len} characters long."
            )
            return None

    # 6. If Google Drive upload is checked, ensure we have valid credentials
    creds = None
    if upload:
        creds = ensure_google_drive_credentials()
        if not creds:
            return None

    return {
        'source_folder': source_folder,
        'backup_destination': backup_destination,
        'encrypt': encrypt,
        'password': password,
        'upload': upload,
        'creds': creds,
        'exclude_patterns': exclude_patterns,
    }


##############################################################################
# BACKGROUND THREAD: PERFORM BACKUP & UPLOAD
##############################################################################

def background_backup_task(
    source_folder, backup_destination,
    encrypt, password, do_upload, creds,
    update_progress, update_status,
    exclude_patterns=None, incremental=False
):
    """
    Runs in a background thread:
      - Creates the ZIP (encrypted or not)
      - Optionally uploads to Google Drive
    """
    exclude_patterns = exclude_patterns or []

    try:
        update_status("Creating Backup...")
        if encrypt and password:
            zip_path = create_encrypted_zip(
                source_folder, backup_destination, password,
                exclude_patterns=exclude_patterns, incremental=incremental
            )
        else:
            def on_progress(current, total):
                update_progress(current, total)

            zip_path = create_zip_backup(
                source_folder, backup_destination,
                exclude_patterns=exclude_patterns, incremental=incremental,
                progress_callback=on_progress
            )

        update_status("Backup Completed")

        # Enforce retention policy
        max_keep = CONFIG.get('max_backups_to_keep', 0)
        if max_keep > 0:
            enforce_retention(
                backup_destination, max_keep, os.path.basename(zip_path)
            )

        if do_upload and creds:
            update_status("Uploading to Google Drive...")
            try:
                upload_to_google_drive(creds, zip_path)
                update_status("Upload Completed")
            except HttpError as e:
                log_exception(e)
                show_error(
                    "Upload Error",
                    f"Failed to upload to Google Drive:\n{e}"
                )
                update_status("Upload Failed")
                return

        show_info("Success", f"Backup (and upload) finished.\n\n{zip_path}")

    except (OSError, zipfile.BadZipFile) as e:
        log_exception(e)
        show_error("Error", f"Backup failed:\n{e}")
        update_status("Error")
    except Exception as e:
        log_exception(e)
        show_error("Error", f"An unexpected error occurred:\n{e}")
        update_status("Error")


##############################################################################
# MAIN THREAD: USER INTERFACE / DIALOGS
##############################################################################

def on_backup_button(root, encrypt, upload, choose_storage, incremental=False):
    """
    Called on main thread when user clicks "Select Folder to Backup".
    Gathers parameters, then starts a background thread for the backup.
    """
    global _backup_thread

    params = gather_backup_params(root, encrypt, upload, choose_storage)
    if not params:
        return

    def update_progress(current, total):
        def _set_progress():
            if total > 0:
                pct = (current / total) * 100
                root.progress['value'] = pct
        root.after(0, _set_progress)

    def update_status(text):
        def _set_status():
            root.status_label.config(text=f"Status: {text}")
        root.after(0, _set_status)

    # Use indeterminate progress for encrypted backups (pyminizip has no callback)
    if params['encrypt']:
        root.progress.config(mode='indeterminate')
        root.progress.start(10)
    else:
        root.progress.config(mode='determinate')
        root.progress['value'] = 0

    root.status_label.config(text="Status: Starting background backup...")

    def _backup_wrapper():
        try:
            background_backup_task(
                params['source_folder'], params['backup_destination'],
                params['encrypt'], params['password'],
                params['upload'], params['creds'],
                update_progress, update_status,
                exclude_patterns=params['exclude_patterns'],
                incremental=incremental
            )
        finally:
            if params['encrypt']:
                root.after(0, root.progress.stop)
            root.after(0, lambda: root.progress.config(mode='determinate'))

    # Use non-daemon thread so backup completes even if user tries to close
    _backup_thread = threading.Thread(target=_backup_wrapper)
    _backup_thread.start()


def on_schedule_backup_button(root, encrypt, upload, choose_storage,
                              schedule_time_var, incremental=False):
    """
    Gathers info on main thread, then schedules a recurring background backup.
    """
    params = gather_backup_params(root, encrypt, upload, choose_storage)
    if not params:
        return

    backup_time = schedule_time_var.get().strip()
    if not backup_time:
        backup_time = CONFIG.get('schedule_time', '02:00')

    # Validate time format
    try:
        time.strptime(backup_time, "%H:%M")
    except ValueError:
        from tkinter import messagebox
        messagebox.showerror(
            "Invalid Time", "Please enter time in HH:MM format (e.g., 02:00)."
        )
        return

    def scheduled_job():
        try:
            background_backup_task(
                params['source_folder'], params['backup_destination'],
                params['encrypt'], params['password'],
                params['upload'], params['creds'],
                lambda c, t: None,
                lambda txt: None,
                exclude_patterns=params['exclude_patterns'],
                incremental=incremental
            )
        except Exception as e:
            log_exception(e)

    schedule.every().day.at(backup_time).do(scheduled_job)
    show_info(
        "Scheduled",
        f"Backup scheduled daily at {backup_time}.\nLeave this script running."
    )

    def run_schedule_loop():
        while True:
            schedule.run_pending()
            time.sleep(60)

    threading.Thread(target=run_schedule_loop, daemon=True).start()


##############################################################################
# GUI SETUP
##############################################################################

def setup_gui():
    """Sets up the GUI for the backup application."""
    global _backup_thread

    from tkinter import (
        Tk, Button, Label, ttk, BooleanVar, Checkbutton,
        StringVar, Entry, Frame
    )

    logging.info("Setting up the GUI.")
    root = Tk()
    root.title("Backup System")
    root.geometry("600x700")
    root.resizable(False, False)

    label = Label(root, text="Backup System", font=("Helvetica", 16))
    label.pack(pady=10)

    # Checkboxes
    choose_storage_var = BooleanVar(value=True)
    Checkbutton(
        root, text="Choose Backup Storage Location",
        variable=choose_storage_var
    ).pack(pady=5)

    encrypt_var = BooleanVar()
    Checkbutton(
        root, text="Encrypt Backup with Password", variable=encrypt_var
    ).pack(pady=5)

    upload_var = BooleanVar()
    Checkbutton(
        root, text="Upload Backup to Google Drive", variable=upload_var
    ).pack(pady=5)

    incremental_var = BooleanVar()
    Checkbutton(
        root, text="Incremental Backup (only changed files)",
        variable=incremental_var
    ).pack(pady=5)

    # Schedule time input
    schedule_frame = Frame(root)
    schedule_frame.pack(pady=5)
    Label(schedule_frame, text="Schedule Time (HH:MM):").pack(side="left")
    schedule_time_var = StringVar(value=CONFIG.get('schedule_time', '02:00'))
    Entry(
        schedule_frame, textvariable=schedule_time_var, width=8
    ).pack(side="left", padx=5)

    # Display active exclusion patterns
    exclude_patterns = CONFIG.get('exclude_patterns', [])
    if exclude_patterns:
        Label(
            root, text=f"Excluding: {', '.join(exclude_patterns)}",
            font=("Helvetica", 8)
        ).pack(pady=2)

    progress = ttk.Progressbar(
        root, orient='horizontal', length=500, mode='determinate'
    )
    progress.pack(pady=10)

    status_label = Label(root, text="Status: Idle", font=("Helvetica", 10))
    status_label.pack(pady=5)

    # Backup Button
    Button(
        root,
        text="Select Folder to Backup",
        command=lambda: on_backup_button(
            root,
            encrypt_var.get(),
            upload_var.get(),
            choose_storage_var.get(),
            incremental_var.get()
        ),
        width=25,
        height=2
    ).pack(pady=10)

    # Schedule Backup Button
    Button(
        root,
        text="Schedule Daily Backup",
        command=lambda: on_schedule_backup_button(
            root,
            encrypt_var.get(),
            upload_var.get(),
            choose_storage_var.get(),
            schedule_time_var,
            incremental_var.get()
        ),
        width=25,
        height=2
    ).pack(pady=10)

    # Attach references for progress/status updates from background threads
    root.progress = progress
    root.status_label = status_label

    # Graceful close: wait for backup thread if running
    def on_close():
        if _backup_thread and _backup_thread.is_alive():
            from tkinter import messagebox
            if messagebox.askyesno(
                "Backup In Progress",
                "A backup is currently running. Exiting now may corrupt it.\n\n"
                "Wait for the backup to finish?"
            ):
                root.status_label.config(
                    text="Status: Waiting for backup to finish..."
                )

                def _wait_and_close():
                    _backup_thread.join()
                    root.after(0, root.destroy)

                threading.Thread(target=_wait_and_close, daemon=True).start()
            else:
                root.destroy()
        else:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

    # Exit Button
    Button(root, text="Exit", command=on_close, width=10).pack(pady=10)

    logging.info("GUI setup complete. Starting main loop.")
    root.mainloop()


##############################################################################
# CLI SUPPORT
##############################################################################

def run_cli(args):
    """Run backup from command-line arguments without GUI."""
    source = os.path.realpath(args.source)
    if not os.path.isdir(source):
        print(f"Error: Source directory does not exist: {source}", file=sys.stderr)
        sys.exit(1)

    destination = (
        os.path.realpath(args.destination) if args.destination
        else os.path.join(os.getcwd(), CONFIG['default_backup_folder'])
    )
    os.makedirs(destination, exist_ok=True)

    exclude_patterns = list(CONFIG.get('exclude_patterns', []))
    if args.exclude:
        exclude_patterns.extend(args.exclude)

    # Check space
    source_size = get_folder_size(source, exclude_patterns)
    available = get_available_space(destination)
    if available < source_size:
        print(
            f"Error: Not enough space. "
            f"Required: {source_size / BYTES_PER_GB:.2f} GB, "
            f"Available: {available / BYTES_PER_GB:.2f} GB",
            file=sys.stderr
        )
        sys.exit(1)

    print(f"Backing up: {source}")
    print(f"Destination: {destination}")
    print(f"Size: {source_size / BYTES_PER_GB:.2f} GB")

    try:
        if args.encrypt:
            password = args.password
            if not password:
                import getpass
                password = getpass.getpass("Enter encryption password: ")
            min_len = CONFIG.get('min_password_length', 4)
            if len(password) < min_len:
                print(
                    f"Error: Password must be at least {min_len} characters.",
                    file=sys.stderr
                )
                sys.exit(1)
            zip_path = create_encrypted_zip(
                source, destination, password,
                exclude_patterns=exclude_patterns, incremental=args.incremental
            )
        else:
            def cli_progress(current, total):
                if total > 0:
                    pct = (current / total) * 100
                    print(
                        f"\rProgress: {pct:.1f}% ({current}/{total})",
                        end='', flush=True
                    )

            zip_path = create_zip_backup(
                source, destination,
                exclude_patterns=exclude_patterns, incremental=args.incremental,
                progress_callback=cli_progress
            )
            print()  # newline after progress

        print(f"Backup created: {zip_path}")

        # Retention
        max_keep = CONFIG.get('max_backups_to_keep', 0)
        if max_keep > 0:
            enforce_retention(destination, max_keep, os.path.basename(zip_path))

        if args.upload:
            print("Uploading to Google Drive...")
            creds = ensure_google_drive_credentials()
            if creds:
                upload_to_google_drive(creds, zip_path)
                print("Upload complete.")
            else:
                print(
                    "Error: Could not authenticate with Google Drive.",
                    file=sys.stderr
                )
                sys.exit(1)

        print("Done.")

    except Exception as e:
        log_exception(e)
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Backup System - Cross-platform GUI/CLI backup tool"
    )
    parser.add_argument('--source', '-s', help='Source folder to back up')
    parser.add_argument('--destination', '-d', help='Backup destination folder')
    parser.add_argument(
        '--encrypt', '-e', action='store_true', help='Encrypt the backup'
    )
    parser.add_argument('--password', '-p', help='Encryption password')
    parser.add_argument(
        '--upload', '-u', action='store_true', help='Upload to Google Drive'
    )
    parser.add_argument(
        '--incremental', '-i', action='store_true',
        help='Incremental backup (only changed files)'
    )
    parser.add_argument(
        '--exclude', nargs='*', help='Additional exclusion patterns'
    )
    parser.add_argument(
        '--no-gui', action='store_true', help='Run without GUI (requires --source)'
    )
    parser.add_argument(
        '--schedule', help='Schedule daily backup at HH:MM (requires --source)'
    )
    return parser.parse_args()


##############################################################################
# MAIN ENTRY POINT
##############################################################################

if __name__ == "__main__":
    args = parse_args()

    if args.no_gui or args.source:
        _cli_mode = True

        if not args.source:
            print("Error: --source is required in CLI mode.", file=sys.stderr)
            sys.exit(1)

        if args.schedule:
            try:
                time.strptime(args.schedule, "%H:%M")
            except ValueError:
                print(
                    "Error: Schedule time must be in HH:MM format.",
                    file=sys.stderr
                )
                sys.exit(1)

            def scheduled_cli():
                run_cli(args)

            schedule.every().day.at(args.schedule).do(scheduled_cli)
            print(
                f"Backup scheduled daily at {args.schedule}. "
                f"Press Ctrl+C to stop."
            )
            try:
                while True:
                    schedule.run_pending()
                    time.sleep(60)
            except KeyboardInterrupt:
                print("\nSchedule stopped.")
        else:
            run_cli(args)
    else:
        setup_gui()
