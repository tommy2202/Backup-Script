# Recommended Improvements

A prioritized list of improvements for the Backup System, organized by severity and impact.

---

## Critical: Security

### 1. Secure credential storage

**Files:** `backup_script.py:73-76`, `backup_script.py:105-106`

`token.pickle` stores Google OAuth refresh tokens in an unencrypted pickle file with default filesystem permissions. On multi-user systems this token could be read by other users, granting them Google Drive access.

**Recommendations:**
- Set restrictive file permissions on `token.pickle` (`chmod 600` equivalent)
- Consider using the system keyring (`keyring` library) instead of pickle for token storage
- Add `token.pickle` and `credentials.json` to `.gitignore` to prevent accidental commits

### 2. Avoid `pickle` for credential serialization

**File:** `backup_script.py:75`

`pickle.load()` on an untrusted file can execute arbitrary code. If an attacker replaces `token.pickle`, they get code execution.

**Recommendation:** Use `json` serialization with the Google Auth library's built-in `to_json()`/`from_authorized_user_info()` methods instead of pickle.

### 3. Validate and sanitize file paths

**Files:** `backup_script.py:333`, `backup_script.py:351`

User-selected paths from `filedialog.askdirectory()` are used directly without validation. While the file dialog provides some protection, paths should still be checked for existence, readability, and symlink attacks.

**Recommendation:** Add explicit checks:
```python
source = os.path.realpath(source_folder)  # resolve symlinks
if not os.path.isdir(source):
    # reject
```

### 4. Thread-unsafe global credential state

**File:** `backup_script.py:53`, `backup_script.py:64`

`G_DRIVE_CREDS` is a mutable global accessed from both the main thread and background threads without synchronization. This can cause race conditions if multiple backups are triggered.

**Recommendation:** Protect with `threading.Lock()`, or pass credentials explicitly instead of using a global.

---

## High: Reliability

### 5. Add backup verification

**Files:** `backup_script.py:197-213`, `backup_script.py:235-241`

After creating a ZIP, the code never verifies it. Corrupted backups go undetected.

**Recommendation:** After creation, call `zipfile.ZipFile.testzip()` on unencrypted backups. For encrypted backups, at minimum verify the file exists and has a non-zero size.

### 6. Catch specific exceptions instead of bare `except Exception`

**Files:** Throughout both scripts (e.g., `backup_script.py:82,99,126,135,204,268,314`; `Installer.py:52,97,153,185`)

Bare `except Exception` catches everything including `KeyboardInterrupt` (via nested calls), `MemoryError`, etc. This hides real problems.

**Recommendation:** Catch the specific exceptions each block can raise:
- `google.auth.exceptions.RefreshError` for token refresh
- `OSError` / `PermissionError` for file operations
- `zipfile.BadZipFile` for ZIP operations
- `HttpError` for Google Drive API calls

### 7. Prevent data loss from daemon threads

**File:** `backup_script.py:413`

Backup threads are set as `daemon=True`, meaning the process can exit (e.g., user closes window) while a backup is actively writing. This truncates the ZIP and produces a corrupt file.

**Recommendation:** Either:
- Use `daemon=False` and handle cleanup on window close
- Add an `atexit` handler or `WM_DELETE_WINDOW` protocol handler that waits for the backup thread to finish

### 8. Add retry logic for Google Drive uploads

**File:** `backup_script.py:256-270`

Network operations can transiently fail. A single failure loses the upload entirely after the (potentially lengthy) ZIP creation already succeeded.

**Recommendation:** Use `googleapiclient.http.MediaFileUpload` with `resumable=True` and implement exponential backoff retries (the Google API client has built-in support via `HttpRequest.execute(num_retries=...)`).

### 9. Clean up temporary files on failure

**Files:** `backup_script.py:290-317`

If backup creation fails partway through, the partial ZIP file is left on disk consuming space.

**Recommendation:** Wrap ZIP creation in a try/except that deletes the partial file on failure:
```python
try:
    zip_path = create_zip_backup(...)
except Exception:
    if os.path.exists(zip_path):
        os.remove(zip_path)
    raise
```

---

## High: Correctness

### 10. Fix broken Unix drive detection

**File:** `backup_script.py:173`

```python
os.path.abspath(source).split(os.sep)[1] != os.path.abspath(destination).split(os.sep)[1]
```

This compares the first path component (e.g., `home` vs `mnt`), which does not reliably detect different mount points. Two paths under `/home` could be on different mounts, and paths like `/mnt/drive1` and `/mnt/drive2` would compare `mnt == mnt` and report same drive.

**Recommendation:** Use `os.stat().st_dev` to compare device IDs:
```python
os.stat(source).st_dev != os.stat(destination).st_dev
```

### 11. Fix typo in Installer UI label

**File:** `Installer.py:574`

```python
text="Click the button below to set up the required packages.\nBackup script will need a new python)."
```

There's an unmatched closing parenthesis in the user-facing text.

### 12. Make scheduled backup time configurable

**File:** `backup_script.py:480`

The backup time is hardcoded to `"02:00"` with no way for the user to change it.

**Recommendation:** Add a time picker or text input to the scheduling dialog so users can choose their preferred backup time.

### 13. Empty password accepted for encryption

**File:** `backup_script.py:377-378`

`simpledialog.askstring` returns an empty string if the user clicks OK without typing anything. The `if not password` check catches `None` (cancel) but an empty string `""` is falsy in Python, so this is actually handled — however, a single-space password would pass. Consider adding minimum length validation.

---

## Medium: Operability

### 14. Add log rotation

**File:** `backup_script.py:29-33`

The log file grows indefinitely. On a system running scheduled daily backups, `backup.log` will grow without bound.

**Recommendation:** Replace `basicConfig` with a `RotatingFileHandler`:
```python
from logging.handlers import RotatingFileHandler
handler = RotatingFileHandler('backup.log', maxBytes=5*1024*1024, backupCount=3)
```

### 15. Change default log level from DEBUG to INFO

**File:** `backup_script.py:31`

DEBUG-level logging in production writes every file added to the ZIP (`backup_script.py:203`), which is very verbose for large backups.

**Recommendation:** Default to `INFO` and let users opt into `DEBUG` via a command-line flag or config file.

### 16. Add a `requirements.txt`

The project has no `requirements.txt`. Users who don't use the installer have no way to know what packages are needed.

**Recommendation:** Add a `requirements.txt`:
```
pyminizip
google-api-python-client
google-auth-httplib2
google-auth-oauthlib
cryptography
schedule
```

### 17. Add a `.gitignore`

The project has no `.gitignore`. Sensitive files (`token.pickle`, `credentials.json`), virtual environments (`env/`), and build artifacts (`vs_buildtools.exe`, `backup.log`) can easily be committed by accident.

**Recommendation:**
```
env/
token.pickle
credentials.json
backup.log
*.exe
backup_storage/
__pycache__/
```

### 18. Add a command-line interface

**Files:** `backup_script.py:580-581`

The script is GUI-only. This makes it unusable on headless servers or in automated pipelines.

**Recommendation:** Add `argparse`-based CLI support that can coexist with the GUI. When CLI arguments are provided, run without a GUI; otherwise, launch the GUI as today.

---

## Medium: Maintainability

### 19. Extract configuration into a config file

**Files:** `backup_script.py:30,35,234,366,480`

Hardcoded values are scattered throughout the code: log filename, OAuth scopes, compression level, default backup folder name, schedule time.

**Recommendation:** Create a `config.json` or `config.ini` file and load settings from it at startup. Provide sensible defaults for any missing keys.

### 20. Reduce code duplication between backup and schedule flows

**Files:** `backup_script.py:324-414` vs `backup_script.py:416-489`

`on_backup_button` and `on_schedule_backup_button` share ~70% of the same logic (folder selection, confirmation, destination selection, space check, password prompt, credential check). This duplication means bug fixes must be applied in two places.

**Recommendation:** Extract the shared logic into a helper function that returns a configuration dict, then have each button handler call it.

### 21. Replace magic numbers with named constants

**Files:** `backup_script.py:150,157,234`

- `1024**3` appears twice for byte-to-GB conversion
- `5` is the compression level with no explanation

**Recommendation:**
```python
BYTES_PER_GB = 1024 ** 3
DEFAULT_COMPRESSION_LEVEL = 5  # 1=fastest, 9=smallest
```

### 22. Add progress feedback for encrypted backups

**Files:** `backup_script.py:232-233`, `backup_script.py:293-296`

Encrypted backups show no progress, leaving users staring at an unresponsive UI for large folders.

**Recommendation:** Since `pyminizip` doesn't support progress callbacks, show an indeterminate progress bar (`mode='indeterminate'`) during encrypted backup creation.

---

## Low: Enhancements

### 23. Support file/folder exclusion patterns

Currently the entire selected folder is backed up. Users often want to exclude directories like `node_modules`, `.git`, `__pycache__`, or `*.tmp` files.

**Recommendation:** Add an exclusion patterns text box or config option, and filter files during `os.walk()`.

### 24. Add incremental backup support

Every backup is a full copy. For large folders backed up daily, this wastes significant disk space and time.

**Recommendation:** Track file modification times and only include changed files, or use a manifest to detect changes since the last backup.

### 25. Add backup retention/rotation policy

Old backups accumulate indefinitely. Users must manually delete them.

**Recommendation:** Add configurable retention (e.g., keep last N backups, or delete backups older than N days).

### 26. Add OS-native scheduling integration

**File:** `backup_script.py:483-489`

The current approach requires the Python script to remain running. If the script or machine restarts, the schedule is lost.

**Recommendation:** On Windows, register a Windows Task Scheduler entry. On Linux/macOS, generate a cron job or systemd timer. This makes scheduled backups survive restarts.

### 27. Generate launcher scripts for macOS/Linux

**File:** `Installer.py:468-483`

The installer only generates a `.bat` launcher for Windows. macOS/Linux users get no convenience script.

**Recommendation:** Generate a `run_backup.sh` shell script on non-Windows platforms.

---

## Summary

| Priority | Count | Key Theme |
|----------|-------|-----------|
| Critical | 4 | Security (credentials, thread safety, path validation) |
| High | 5 | Reliability (verification, error handling, data integrity) |
| High | 4 | Correctness (drive detection bug, config, typo) |
| Medium | 5 | Operability (logging, requirements, gitignore, CLI) |
| Medium | 4 | Maintainability (config, duplication, constants, UX) |
| Low | 5 | Enhancements (exclusions, incremental, retention, scheduling) |
