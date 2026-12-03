import os
import json
import tempfile
from pathlib import Path
from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS
import shutil
import time

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_FILE = str(BASE_DIR / "settings.json")


def resolve_settings_file(settings_file=None):
    """Resolves the settings file path, defaulting to the project-root settings.json."""
    if settings_file:
        return os.path.abspath(str(settings_file))
    return DEFAULT_SETTINGS_FILE


# Define your default schema here. Add any future settings keys to this dictionary.
DEFAULT_SETTINGS = {
    "last_folder": "",
    "clip_folder": "",
    "dbase_folder": "",
    "clip_overwrite_existing": False,
    "keep_detached_viewers_alive": False,
    "favorites": [],
    "max_favorites": 15,
    "sort_criteria": "name",
    "sort_reverse": False,
    "theme_style": "Cool Blue-Slate (Default)",
    "language": "English (US)",
    "prefetch_images": True,
    "smooth_scaling": True,
    "purge_thumb_cache_on_exit": False,
    "encrypt_thumbnail_cache": True,
    "max_thumbnail_cache": "Auto (System RAM)",
    "thumbnail_jpeg_quality": 88,
    "disk_cache_limit_mb": "1 GB",
    "thread_pool_concurrency": "Auto (Max Cores)",
    "confirm_on_delete": True,
    "use_recycle_bin": True,
    "loop_gallery_navigation": True,
    "include_subfolders": False,
    "subfolder_depth": 1,
    "scroll_speed": 15,
    "show_folders": False,
    "default_zoom_mode": "Fit to Window (Default)",
    "invert_mouse_wheel_zoom": False,
    "mouse_zoom": True,
    "viewer_always_on_top": True,
    "debug_mode": False,
}


def load_settings(settings_file=None):
    """Loads settings from JSON, merging with defaults so new keys are always present."""
    resolved_path = resolve_settings_file(settings_file)
    settings = DEFAULT_SETTINGS.copy()
    if os.path.exists(resolved_path):
        try:
            with open(resolved_path, "r", encoding="utf-8") as f:
                user_data = json.load(f)
            if isinstance(user_data, dict):
                settings.update(user_data)
        except Exception as e:
            print(f"Error loading settings: {e}")
    return settings


def save_settings(settings_file=None, new_values=None):
    """Safely updates and persists settings to JSON atomically without losing other keys."""
    resolved_path = resolve_settings_file(settings_file)
    current_settings = load_settings(resolved_path)

    if new_values and isinstance(new_values, dict):
        current_settings.update(new_values)

    try:
        serialized = json.dumps(current_settings, indent=4)
        write_text_atomic(resolved_path, serialized, encoding="utf-8", newline="\n")
    except Exception as e:
        print(f"Error saving settings: {e}")


_INVALID_FILENAME_CHARS = '<>:"/\\|?*'


def sanitize_filename_component(name: str, fallback: str = "untitled") -> str:
    """Sanitizes a filename stem to prevent path traversal and invalid Windows/POSIX characters."""
    if not isinstance(name, str) or not name:
        return fallback
    safe = os.path.basename(name)
    safe = safe.replace("..", "_")
    safe = "".join("_" if (ch in _INVALID_FILENAME_CHARS or ord(ch) < 32) else ch for ch in safe)
    safe = safe.strip(" .")
    return safe if safe else fallback


def replace_with_retry(src_path, dst_path, is_closing=None, max_attempts=10, base_delay=0.05):
    """Replaces dst_path with src_path, retrying briefly on transient Windows WinError 5/32 locks."""
    last_err = None
    for attempt in range(max_attempts):
        if callable(is_closing) and is_closing():
            raise RuntimeError("Operation cancelled because application is closing.")
        try:
            os.replace(src_path, dst_path)
            return
        except PermissionError as e:
            last_err = e
            winerror = getattr(e, "winerror", None)
            if winerror not in (5, 32, None) and attempt == max_attempts - 1:
                raise
            time.sleep(min(0.5, base_delay * (1.5 ** attempt)))
    if last_err is not None:
        raise last_err


def write_bytes_atomic(target_path, data_bytes, is_closing=None):
    """Writes bytes to a temp file in the same directory and atomically replaces target_path."""
    target_abs = os.path.abspath(target_path)
    parent_dir = os.path.dirname(target_abs)
    os.makedirs(parent_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".part", dir=parent_dir)
    try:
        try:
            tmp_file = os.fdopen(fd, "wb")
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

        with tmp_file:
            tmp_file.write(data_bytes)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())

        try:
            shutil.copystat(target_abs, tmp_path)
        except OSError:
            pass

        replace_with_retry(tmp_path, target_abs, is_closing=is_closing)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def write_text_atomic(target_path, text_content, encoding="utf-8", newline="", is_closing=None):
    """Writes text atomically via a same-directory temp file and replace_with_retry."""
    normalized_text = text_content
    if newline is not None:
        normalized_text = text_content.replace("\r\n", "\n").replace("\n", newline)
    data_bytes = normalized_text.encode(encoding)
    write_bytes_atomic(target_path, data_bytes, is_closing=is_closing)


def format_file_size(b_size):
    """Converts raw byte size into a clean human-readable KB or MB string."""
    if b_size >= 1024 * 1024:
        return f"{b_size / (1024 * 1024):.2f} MB"
    else:
        return f"{b_size / 1024:.1f} KB"


def extract_exif_metadata(file_path):
    """Extracts and formats comprehensive EXIF metadata and image info headers without forcing full pixel decode."""
    exif_text = "<b>EXIF Camera Data:</b><br><br>"
    found_exif = False
    try:
        with Image.open(file_path) as img:
            exif_dict = {}
            raw_exif = None

            # On PNGs, img.getexif() can trigger full pixel loading via PngImagePlugin.getexif().
            # Prefer raw EXIF bytes from img.info.get("exif") when available.
            info_map = getattr(img, "info", None) or {}
            raw_exif_bytes = info_map.get("exif")
            if raw_exif_bytes:
                try:
                    parsed_exif = Image.Exif()
                    parsed_exif.load(raw_exif_bytes)
                    raw_exif = parsed_exif
                except Exception:
                    raw_exif = None

            if raw_exif is None and img.format != "PNG":
                try:
                    raw_exif = img.getexif()
                except Exception:
                    raw_exif = None

            if not raw_exif and img.format != "PNG" and hasattr(img, "_getexif"):
                try:
                    raw_exif = img._getexif()
                except Exception:
                    raw_exif = None

            if raw_exif:
                for tag_id, val in raw_exif.items():
                    tag_name = TAGS.get(tag_id, tag_id)
                    if isinstance(val, bytes):
                        try:
                            val = val.decode("utf-8", errors="ignore").strip()
                        except Exception:
                            val = str(val)
                    elif isinstance(val, tuple):
                        val = ", ".join(str(v) for v in val)
                    exif_dict[str(tag_name)] = val

            if info_map:
                for k, v in info_map.items():
                    if k not in ("exif", "icc_profile", "workflow", "prompt") and isinstance(v, (str, int, float)):
                        exif_dict[str(k)] = v

            if exif_dict:
                exif_lines = []
                priority_keys = [
                    "Make", "Model", "LensModel", "DateTimeOriginal",
                    "ExposureTime", "FNumber", "ISOSpeedRatings",
                    "FocalLength", "ExposureBiasValue", "Flash"
                ]

                for k in priority_keys:
                    if k in exif_dict:
                        exif_lines.append(f"<b>{k}:</b> {exif_dict[k]}")
                        del exif_dict[k]

                for k, v in sorted(exif_dict.items()):
                    if len(str(v)) < 150:
                        exif_lines.append(f"<b>{k}:</b> {v}")

                if exif_lines:
                    exif_text += "<br>".join(exif_lines)
                    found_exif = True
    except Exception as e:
        exif_text += f"<i>Error reading EXIF: {str(e)}</i>"

    if not found_exif:
        exif_text = "<i>No EXIF metadata found for this image (common in web PNGs or screenshots).</i>"

    return exif_text


def extract_image_metadata(path):
    """
    Extracts raw binary EXIF bytes and a complete human-readable metadata dictionary
    from WebP, JPEG, and PNG files, handling raw byte stream reloads for WebP.
    Returns: (exif_data_bytes, exif_dict)
    """
    exif_data_bytes = None
    exif_dict = {}

    EXIF_IFD_TAG = 34665
    GPS_IFD_TAG = 34853
    INTEROP_IFD_TAG = 40965

    try:
        with Image.open(path) as src:
            exif_data_bytes = src.info.get("exif")

            loaded_exif = None
            if exif_data_bytes:
                try:
                    loaded_exif = Image.Exif()
                    loaded_exif.load(exif_data_bytes)
                except Exception:
                    pass

            if not loaded_exif:
                try:
                    loaded_exif = src.getexif()
                except Exception:
                    pass

            if loaded_exif:
                if not exif_data_bytes:
                    try:
                        exif_data_bytes = loaded_exif.tobytes()
                    except Exception:
                        pass

                for tag_id, val in loaded_exif.items():
                    tag_name = TAGS.get(tag_id, tag_id)
                    exif_dict[str(tag_name)] = _clean_metadata_value(val)

                for ifd_tag, tag_lookup in [(EXIF_IFD_TAG, TAGS), (GPS_IFD_TAG, GPSTAGS), (INTEROP_IFD_TAG, TAGS)]:
                    try:
                        sub_ifd = loaded_exif.get_ifd(ifd_tag)
                        for sub_id, sub_val in sub_ifd.items():
                            sub_name = tag_lookup.get(sub_id, sub_id)
                            exif_dict[str(sub_name)] = _clean_metadata_value(sub_val)
                    except Exception:
                        pass

            if hasattr(src, "_getexif"):
                try:
                    raw_exif = src._getexif()
                    if raw_exif:
                        for k, v in raw_exif.items():
                            tag_name = TAGS.get(k, k)
                            exif_dict[str(tag_name)] = _clean_metadata_value(v)
                except Exception:
                    pass

            if hasattr(src, "info") and src.info:
                for k, v in src.info.items():
                    if k not in ["exif", "icc_profile", "jfif"] and isinstance(v, (str, int, float, bytes)):
                        exif_dict[str(k)] = _clean_metadata_value(v)

    except Exception as e:
        print(f"Error extracting metadata from {path}: {e}")

    filtered_exif_dict = {
        k: v for k, v in exif_dict.items()
        if k and not k.lower().startswith("jfif") and not k.isdigit() and str(v).strip()
    }

    return exif_data_bytes, filtered_exif_dict


def _clean_metadata_value(val):
    if isinstance(val, bytes):
        try:
            return val.decode("utf-8", errors="ignore").strip()
        except Exception:
            return str(val)
    elif isinstance(val, tuple):
        return ", ".join(str(item) for item in val)
    return str(val)


def add_folder_to_favorites(folder_path, settings_file=None):
    """Adds a folder to favorites, moving it to the front if it exists, and caps by max_favorites."""
    resolved_path = resolve_settings_file(settings_file)
    settings = load_settings(resolved_path)
    favorites = settings.get("favorites", [])
    try:
        max_favs = int(settings.get("max_favorites", 15))
    except (TypeError, ValueError):
        max_favs = 15
    max_favs = max(1, max_favs)

    norm_path = os.path.normpath(folder_path)
    favorites = [p for p in favorites if os.path.normpath(p) != norm_path]
    favorites.insert(0, folder_path)
    favorites = favorites[:max_favs]

    save_settings(resolved_path, {"favorites": favorites})
    return favorites


def extract_comfyui_workflow(path):
    """Extracts raw ComfyUI workflow or prompt metadata from PNG info chunks if present."""
    try:
        with Image.open(path) as img:
            if img.format == "PNG" and hasattr(img, "text") and img.text:
                for key in ["workflow", "prompt"]:
                    if key in img.text:
                        try:
                            parsed = json.loads(img.text[key])
                            return json.dumps(parsed, indent=4)
                        except Exception:
                            return img.text[key]
    except Exception as e:
        print(f"Error reading ComfyUI metadata: {e}")
    return None


def get_optimal_thumbnail_cache_limit():
    """Calculates optimal RAM cache item count based on total system memory."""
    try:
        import psutil
        total_ram_gb = psutil.virtual_memory().total / (1024 ** 3)
    except ImportError:
        total_ram_gb = 16.0

    if total_ram_gb <= 8.0:
        return 2000  # ~225 MB for 8GB RAM systems
    elif total_ram_gb <= 16.0:
        return 5000  # ~560 MB for 16GB RAM systems
    elif total_ram_gb <= 32.0:
        return 10000  # ~1.1 GB for 32GB RAM systems
    else:
        return 20000  # ~2.2 GB for high-end workstations (64GB+)

def normalize_path(path) -> str:
    """Returns a canonical OS-normalized path string for storage, display, and Qt widgets."""
    if not path:
        return ""
    try:
        return os.path.abspath(os.path.normpath(str(path)))
    except Exception:
        return str(path).strip()


def path_key(path) -> str:
    """Returns a case-folded canonical path key for dict/set lookups and equality checks."""
    norm = normalize_path(path)
    if not norm:
        return ""
    try:
        return os.path.normcase(norm).lower()
    except Exception:
        return norm.lower()

def apply_main_window_icon(dialog, owner_widget=None):
    """Applies MainWindow._resolve_dialog_icon(owner_widget) to a Save / Save As dialogs."""
    if dialog is None:
        return

    win = owner_widget
    while win is not None and not hasattr(win, "_resolve_dialog_icon"):
        win = win.parentWidget() if hasattr(win, "parentWidget") else None

    if win is None and hasattr(owner_widget, "parent_window"):
        pw = owner_widget.parent_window
        while pw is not None and not hasattr(pw, "_resolve_dialog_icon"):
            pw = pw.parentWidget() if hasattr(pw, "parentWidget") else None
        win = pw

    if win is not None:
        icon = win._resolve_dialog_icon(owner_widget)
        if not icon.isNull():
            dialog.setWindowIcon(icon)