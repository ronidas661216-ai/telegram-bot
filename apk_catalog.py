from pathlib import Path

MAX_SIZE = 50 * 1024 * 1024
UPLOAD_DIR = Path("apk_catalog")
UPLOAD_DIR.mkdir(exist_ok=True)

def validate_apk(filename, size):
    if not filename or not filename.lower().endswith(".apk"):
        return False, "Only .apk files allowed"

    if size <= 0 or size > MAX_SIZE:
        return False, "APK must be under 50 MB"

    return True, "APK accepted"
