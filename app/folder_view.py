import hashlib
import os
import re
import shutil
import tempfile
import zipfile
from collections import OrderedDict
from PIL import Image, ImageOps

from PySide6.QtCore import Qt, QRect, QSize, QTimer
from PySide6.QtGui import QColor, QFont, QImageReader, QPainter, QPen, QPixmap

from .helpers import DEFAULT_SETTINGS_FILE, load_settings, normalize_path, path_key
from .sqlite_thumb_cache import ThumbnailSQLiteCache

try:
    import rarfile as _rarfile
except ImportError:
    _rarfile = None

_FOLDER_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
_ARCHIVE_EXTS = (".cbz", ".cbr")
_MAX_PREVIEW_THUMBS = 4
_INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_path_segment(segment: str) -> str:
    """Sanitizes a single path segment (folder or filename) for safe extraction on Windows."""
    cleaned = _INVALID_WIN_CHARS_RE.sub("_", (segment or "").strip())
    # Windows disallows trailing spaces or periods in folder/file names
    cleaned = cleaned.rstrip(" .")
    return cleaned or "_"


def is_archive_path(path: str) -> bool:
    """Returns True when a path points to a supported comic archive (.cbz or .cbr)."""
    if not path or not isinstance(path, str):
        return False
    return path.lower().endswith(_ARCHIVE_EXTS)


def is_folder_item(item) -> bool:
    """Returns True when a gallery card dict represents a navigable subfolder or read-only archive."""
    if not isinstance(item, dict):
        return False
    if bool(item.get("is_folder", False)):
        return True
    fp = item.get("file_path")
    if not fp:
        return False
    return os.path.isdir(fp) or (os.path.isfile(fp) and is_archive_path(fp))


def is_show_folders_enabled(settings=None, settings_file=DEFAULT_SETTINGS_FILE) -> bool:
    """Reads the 'show_folders' setting safely from a dict or settings.json."""
    if isinstance(settings, dict) and "show_folders" in settings:
        return bool(settings.get("show_folders", False))
    loaded = load_settings(settings_file)
    return bool(loaded.get("show_folders", False)) if isinstance(loaded, dict) else False


def _is_image_member_name(member_name: str) -> bool:
    """Ignores macOS metadata/hidden entries and checks image extensions."""
    if not member_name:
        return False
    norm = member_name.replace("\\", "/")
    base = os.path.basename(norm)
    if not base or base.startswith(".") or "__MACOSX/" in norm:
        return False
    return base.lower().endswith(_FOLDER_IMAGE_EXTS)


def _decode_square_preview_pil(image_path: str, box_size: int):
    """Decodes an image file into a center-cropped square PIL Image for folder collage tiles."""
    if not image_path or box_size <= 0 or not os.path.isfile(image_path):
        return None
    size_px = max(16, int(box_size))
    with ThumbnailSQLiteCache._pil_decode_lock:
        with Image.open(image_path) as raw_img:
            raw_img.load()
            transposed = ImageOps.exif_transpose(raw_img)
            if transposed is not raw_img:
                raw_img.close()
                img = transposed
            else:
                img = raw_img

            try:
                has_palette_transparency = (
                    img.mode == "P" and "transparency" in getattr(img, "info", {})
                )
                if has_palette_transparency or img.mode in ("RGBA", "LA", "PA"):
                    work_img = img.convert("RGBA")
                elif img.mode not in ("RGB", "L"):
                    work_img = img.convert("RGB")
                else:
                    work_img = img.copy()

                try:
                    fitted = ImageOps.fit(
                        work_img,
                        (size_px, size_px),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.5),
                    )
                    return fitted
                finally:
                    work_img.close()
            finally:
                img.close()


def _load_small_preview_pixmap(image_path: str, box_size: int) -> QPixmap:
    """Loads a small cropped/scaled preview QPixmap for a folder collage tile."""
    if not image_path or box_size <= 0 or not os.path.isfile(image_path):
        return QPixmap()

    reader = QImageReader(image_path)
    reader.setAutoTransform(True)
    orig_size = reader.size()
    if orig_size.isValid() and orig_size.width() > 0 and orig_size.height() > 0:
        scale = max(box_size / float(orig_size.width()), box_size / float(orig_size.height()))
        target_w = max(box_size, int(round(orig_size.width() * scale)))
        target_h = max(box_size, int(round(orig_size.height() * scale)))
        if target_w < orig_size.width() or target_h < orig_size.height():
            reader.setScaledSize(QSize(target_w, target_h))

    qimg = reader.read()
    if qimg.isNull():
        return QPixmap()

    px = QPixmap.fromImage(qimg)
    if px.isNull():
        return QPixmap()

    if px.width() != box_size or px.height() != box_size:
        scaled = px.scaled(
            box_size,
            box_size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        x_off = max(0, (scaled.width() - box_size) // 2)
        y_off = max(0, (scaled.height() - box_size) // 2)
        px = scaled.copy(x_off, y_off, box_size, box_size)
    return px


def _calculate_folder_size_bytes(folder_path: str) -> int:
    total = 0
    if not folder_path or not os.path.isdir(folder_path):
        return 0
    for root, _dirs, files in os.walk(folder_path, followlinks=False, onerror=lambda _e: None):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                continue
    return total


class FolderGridController:
    """Manages direct subfolder cards, read-only .cbz/.cbr archive cards, previews, and navigation."""

    def __init__(self, win, settings_file=DEFAULT_SETTINGS_FILE, max_preview_cache=256):
        self.win = win
        self.settings_file = settings_file
        self.max_preview_cache = max(32, int(max_preview_cache))
        self._preview_cache = OrderedDict()
        self._archive_extract_root = os.path.join(tempfile.gettempdir(), "wiggleview_readonly_archives")
        os.makedirs(self._archive_extract_root, exist_ok=True)
        self._archive_member_cache = {}
        self._folder_preview_cache = {}
        self._rar_available = self._detect_rar_support()

    @staticmethod
    def _detect_rar_support() -> bool:
        if _rarfile is None:
            return False
        if shutil.which("unrar") or shutil.which("UnRAR") or shutil.which("bsdtar"):
            return True
        for candidate in (
            r"C:\Program Files\WinRAR\UnRAR.exe",
            r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
        ):
            if os.path.isfile(candidate):
                try:
                    _rarfile.UNRAR_TOOL = candidate
                except Exception:
                    pass
                return True
        return False

    def _get_db_cache(self):
        """Returns the shared ThumbnailSQLiteCache instance when disk caching is enabled."""
        db_cache = getattr(self.win, "thumb_db_cache", None) if self.win is not None else None
        if db_cache is not None and not getattr(db_cache, "_closed", False):
            return db_cache

        settings = getattr(self.win, "_cached_settings", None) if self.win is not None else None
        if not isinstance(settings, dict):
            settings = load_settings(self.settings_file)

        limit_str = str(settings.get("disk_cache_limit_mb", "1 GB") or "")
        if limit_str.strip().lower() == "disabled":
            return None

        cache_dir = getattr(self.win, "thumb_cache_dir", None) if self.win is not None else None
        if not cache_dir:
            cache_dir = os.path.join(tempfile.gettempdir(), "pyqt_slate_thumbnail_cache")

        encrypt_enabled = bool(settings.get("encrypt_thumbnail_cache", True))
        try:
            return ThumbnailSQLiteCache.get_shared(cache_dir, encrypt_enabled=encrypt_enabled)
        except Exception:
            return None

    def _get_cache_jpeg_quality(self) -> int:
        if self.win is not None and hasattr(self.win, "_cached_jpeg_quality"):
            try:
                return max(1, min(100, int(self.win._cached_jpeg_quality)))
            except (TypeError, ValueError):
                pass
        settings = getattr(self.win, "_cached_settings", None) if self.win is not None else None
        if not isinstance(settings, dict):
            settings = load_settings(self.settings_file)
        try:
            return max(1, min(100, int(settings.get("thumbnail_jpeg_quality", 90))))
        except (TypeError, ValueError):
            return 90

    @staticmethod
    def _make_folder_tile_cache_key(
        image_path: str,
        box_size: int,
        jpeg_quality: int,
        archive_source: str = "",
        archive_member: str = "",
    ) -> str:
        """Builds a deterministic SHA-256 key for folder/archive collage tiles in thumbnails_cache.db."""
        size_px = max(16, int(box_size))
        qual = max(1, min(100, int(jpeg_quality)))
        if archive_source and archive_member:
            abs_arc = os.path.abspath(archive_source)
            norm_member = archive_member.replace("\\", "/")
            try:
                st = os.stat(abs_arc)
                sig = f"folder_tile_arc|{abs_arc}|{st.st_size}|{st.st_mtime_ns}|{norm_member}|{size_px}|{qual}"
            except OSError:
                sig = f"folder_tile_arc|{abs_arc}|{norm_member}|{size_px}|{qual}"
        else:
            abs_p = os.path.abspath(image_path)
            try:
                st = os.stat(abs_p)
                sig = f"folder_tile_file|{abs_p}|{st.st_size}|{st.st_mtime_ns}|{size_px}|{qual}"
            except OSError:
                sig = f"folder_tile_file|{abs_p}|{size_px}|{qual}"
        return hashlib.sha256(sig.encode("utf-8", errors="replace")).hexdigest()

    def clear_cache(self):
        self._preview_cache.clear()
        self._archive_member_cache.clear()
        self._folder_preview_cache.clear()
        if os.path.isdir(self._archive_extract_root):
            for entry in os.listdir(self._archive_extract_root):
                target = os.path.join(self._archive_extract_root, entry)
                try:
                    if os.path.isdir(target):
                        shutil.rmtree(target, ignore_errors=True)
                    elif os.path.isfile(target):
                        os.remove(target)
                except OSError:
                    pass
        os.makedirs(self._archive_extract_root, exist_ok=True)

    def _archive_session_dir(self, archive_path: str) -> str:
        key_str = path_key(archive_path)
        safe_token = "".join(ch if ch.isalnum() else "_" for ch in key_str)[-48:]
        session_dir = os.path.join(self._archive_extract_root, f"arc_{safe_token}")
        os.makedirs(session_dir, exist_ok=True)
        return session_dir

    def list_archive_image_members(self, archive_path: str) -> list:
        """Returns sorted image entry names inside a .cbz or .cbr archive."""
        norm_p = normalize_path(archive_path)
        if not norm_p or not os.path.isfile(norm_p):
            return []

        try:
            mtime = os.path.getmtime(norm_p)
        except OSError:
            mtime = 0.0

        cached = self._archive_member_cache.get(path_key(norm_p))
        if cached and cached[0] == mtime:
            return list(cached[1])

        members = []
        ext = os.path.splitext(norm_p)[1].lower()
        try:
            if ext == ".cbz":
                with zipfile.ZipFile(norm_p, "r") as zf:
                    for info in zf.infolist():
                        if not info.is_dir() and _is_image_member_name(info.filename):
                            members.append(info.filename)
            elif ext == ".cbr" and self._rar_available and _rarfile is not None:
                with _rarfile.RarFile(norm_p, "r") as rf:
                    for info in rf.infolist():
                        if not info.isdir() and _is_image_member_name(info.filename):
                            members.append(info.filename)
        except Exception:
            members = []

        members.sort(key=lambda m: m.replace("\\", "/").lower())
        self._archive_member_cache[path_key(norm_p)] = (mtime, list(members))
        return members

    def extract_archive_member(self, archive_path: str, member_name: str) -> str:
        """Extracts a single image member (including nested subfolder members) into a read-only temp path."""
        norm_p = normalize_path(archive_path)
        if not norm_p or not member_name or not os.path.isfile(norm_p):
            return ""

        session_dir = self._archive_session_dir(norm_p)
        rel_clean = member_name.replace("\\", "/").lstrip("/")
        raw_parts = [part for part in rel_clean.split("/") if part not in ("", ".", "..")]
        if not raw_parts:
            return ""

        safe_parts = [_sanitize_path_segment(part) for part in raw_parts]
        out_path = os.path.join(session_dir, *safe_parts)
        parent_dir = os.path.dirname(out_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return out_path

        ext = os.path.splitext(norm_p)[1].lower()
        try:
            if ext == ".cbz":
                with zipfile.ZipFile(norm_p, "r") as zf:
                    data = zf.read(member_name)
                    with open(out_path, "wb") as f:
                        f.write(data)
            elif ext == ".cbr" and self._rar_available and _rarfile is not None:
                with _rarfile.RarFile(norm_p, "r") as rf:
                    data = rf.read(member_name)
                    with open(out_path, "wb") as f:
                        f.write(data)
            else:
                return ""
        except Exception:
            return ""

        return out_path if os.path.isfile(out_path) else ""

    def extract_all_archive_items(self, archive_path: str) -> list:
        """Extracts all image pages from a .cbz/.cbr into read-only gallery item dicts."""
        norm_p = normalize_path(archive_path)
        members = self.list_archive_image_members(norm_p)
        if not members:
            return []

        extracted_items = []
        failed_count = 0
        for idx, member in enumerate(members):
            extracted_path = self.extract_archive_member(norm_p, member)
            if not extracted_path or not os.path.isfile(extracted_path):
                failed_count += 1
                continue
            try:
                st = os.stat(extracted_path)
                size_val = st.st_size
                mtime_val = st.st_mtime
            except OSError:
                size_val = 0
                mtime_val = 0.0

            norm_member = member.replace("\\", "/").lstrip("/")
            base_name = os.path.basename(norm_member) or os.path.basename(extracted_path)
            display = (base_name[:16] + "..") if len(base_name) > 18 else base_name
            ext = os.path.splitext(base_name)[1].lower()
            extracted_items.append(
                {
                    "file_path": normalize_path(extracted_path),
                    "filename": base_name.lower(),
                    "display_name": display,
                    "is_folder": False,
                    "read_only": True,
                    "archive_source": norm_p,
                    "archive_member": member,
                    "page_index": idx,
                    "size": size_val,
                    "mtime": mtime_val,
                    "ext": ext,
                    "thumb_path": None,
                    "has_comfy": False,
                    "is_animated_gif": ext == ".gif",
                }
            )

        if failed_count and hasattr(self.win, "set_status"):
            self.win.set_status(
                f"Skipped {failed_count} unreadable archive entry(s) in {os.path.basename(norm_p)}.",
                log=True,
            )
        return extracted_items

    def _rehydrate_missing_archive_items(self, archive_path: str, existing_items: list) -> list:
        """Re-extracts missing or vanished archive member files in-place without dropping grid items."""
        norm_p = normalize_path(archive_path)
        if not norm_p or not os.path.isfile(norm_p):
            return list(existing_items or [])

        members = self.list_archive_image_members(norm_p)
        member_by_norm = {m.replace("\\", "/").lstrip("/").lower(): m for m in members}
        member_by_base = {os.path.basename(m.replace("\\", "/")).lower(): m for m in members}
        restored = []
        for it in (existing_items or []):
            if not isinstance(it, dict):
                continue
            if is_folder_item(it):
                restored.append(it)
                continue
            item_copy = dict(it)
            fp = item_copy.get("file_path")
            member = item_copy.get("archive_member")
            if not member and fp:
                norm_fp = fp.replace("\\", "/").lower()
                for m_key, m_val in member_by_norm.items():
                    if norm_fp.endswith("/" + m_key):
                        member = m_val
                        break
                if not member:
                    base_low = os.path.basename(fp).lower()
                    member = member_by_base.get(base_low)
            if not fp or not os.path.isfile(fp) or os.path.getsize(fp) == 0:
                if member:
                    re_path = self.extract_archive_member(norm_p, member)
                    if re_path and os.path.isfile(re_path):
                        item_copy["file_path"] = normalize_path(re_path)
                        item_copy["read_only"] = True
                        item_copy["archive_source"] = norm_p
                        item_copy["archive_member"] = member
                        try:
                            st = os.stat(re_path)
                            item_copy["size"] = st.st_size
                            item_copy["mtime"] = st.st_mtime
                        except OSError:
                            pass
                restored.append(item_copy)
                continue
            restored.append(item_copy)

        if not restored and members:
            return self.extract_all_archive_items(norm_p)
        return restored

    def _put_memory_preview(self, mem_key, px: QPixmap):
        if px is None or px.isNull():
            return
        self._preview_cache[mem_key] = px
        self._preview_cache.move_to_end(mem_key)
        while len(self._preview_cache) > self.max_preview_cache:
            self._preview_cache.popitem(last=False)

    def get_preview_pixmap(
        self,
        image_path: str,
        box_size: int,
        archive_source: str = "",
        archive_member: str = "",
    ) -> QPixmap:
        """Returns a cached (RAM -> SQLite DB) or freshly decoded square preview QPixmap for a folder/archive collage slot."""
        if box_size <= 0 or (not image_path and not (archive_source and archive_member)):
            return QPixmap()

        size_px = int(box_size)
        if archive_source and archive_member:
            mem_key = ("arc", path_key(archive_source), archive_member.replace("\\", "/"), size_px)
        else:
            mem_key = ("file", path_key(image_path), size_px)

        cached = self._preview_cache.get(mem_key)
        if cached is not None:
            try:
                if not cached.isNull():
                    self._preview_cache.move_to_end(mem_key)
                    return cached
            except RuntimeError:
                self._preview_cache.pop(mem_key, None)

        db_cache = self._get_db_cache()
        jpeg_quality = self._get_cache_jpeg_quality()
        db_key = None

        if db_cache is not None:
            db_key = self._make_folder_tile_cache_key(
                image_path,
                size_px,
                jpeg_quality,
                archive_source=archive_source,
                archive_member=archive_member,
            )
            qimg = db_cache.get_qimage(db_key)
            if qimg is not None and not qimg.isNull():
                px = QPixmap.fromImage(qimg)
                if not px.isNull():
                    self._put_memory_preview(mem_key, px)
                    return px

        # Cache miss: extract archive member lazily if needed
        resolved_path = image_path
        if (not resolved_path or not os.path.isfile(resolved_path)) and archive_source and archive_member:
            resolved_path = self.extract_archive_member(archive_source, archive_member)

        if not resolved_path or not os.path.isfile(resolved_path):
            return QPixmap()

        if db_cache is not None and db_key is not None:
            try:
                pil_tile = _decode_square_preview_pil(resolved_path, size_px)
                if pil_tile is not None:
                    try:
                        virtual_src = (
                            f"{os.path.abspath(archive_source)}::{archive_member}"
                            if (archive_source and archive_member)
                            else os.path.abspath(resolved_path)
                        )
                        db_cache.put_pil_image(db_key, virtual_src, pil_tile, jpeg_quality=jpeg_quality)
                        qimg = db_cache.get_qimage(db_key)
                        if qimg is not None and not qimg.isNull():
                            px = QPixmap.fromImage(qimg)
                            if not px.isNull():
                                self._put_memory_preview(mem_key, px)
                                return px
                    finally:
                        pil_tile.close()
            except Exception:
                pass

        px = _load_small_preview_pixmap(resolved_path, size_px)
        if not px.isNull():
            self._put_memory_preview(mem_key, px)
        return px

    def scan_direct_subfolders(
        self,
        parent_folder: str,
        sort_criteria="name",
        sort_reverse=False,
        defer_previews: bool = False,
    ) -> list:
        """Scans direct subfolders and .cbz/.cbr archives inside parent_folder as folder/archive items."""
        if not parent_folder or not os.path.isdir(parent_folder):
            return []

        abs_parent = normalize_path(parent_folder)
        folder_entries = []

        try:
            with os.scandir(abs_parent) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            sub_path = normalize_path(entry.path)
                            try:
                                st = entry.stat(follow_symlinks=False)
                                mtime = st.st_mtime
                            except OSError:
                                mtime = 0.0

                            preview_images = (
                                []
                                if defer_previews
                                else self._collect_folder_preview_images(sub_path, limit=_MAX_PREVIEW_THUMBS)
                            )
                            name = entry.name
                            display = (name[:16] + "..") if len(name) > 18 else name
                            folder_entries.append(
                                {
                                    "file_path": sub_path,
                                    "filename": name.lower(),
                                    "display_name": display,
                                    "is_folder": True,
                                    "is_archive": False,
                                    "read_only": False,
                                    "preview_images": preview_images,
                                    "preview_members": [],
                                    "previews_resolved": not defer_previews,
                                    "size": 0,
                                    "mtime": mtime,
                                    "ext": "",
                                    "thumb_path": None,
                                    "has_comfy": False,
                                    "is_animated_gif": False,
                                }
                            )
                        elif entry.is_file(follow_symlinks=False) and is_archive_path(entry.name):
                            arc_path = normalize_path(entry.path)
                            try:
                                st = entry.stat(follow_symlinks=False)
                                mtime = st.st_mtime
                                fsize = st.st_size
                            except OSError:
                                mtime = 0.0
                                fsize = 0

                            if defer_previews:
                                preview_members = []
                                preview_images = []
                                resolved_flag = False
                            else:
                                preview_members = self.list_archive_image_members(arc_path)[:_MAX_PREVIEW_THUMBS]
                                preview_images = self._collect_archive_preview_images(
                                    arc_path,
                                    limit=_MAX_PREVIEW_THUMBS,
                                    members=preview_members,
                                )
                                resolved_flag = True

                            name = entry.name
                            display = (name[:16] + "..") if len(name) > 18 else name
                            ext = os.path.splitext(name)[1].lower()
                            folder_entries.append(
                                {
                                    "file_path": arc_path,
                                    "filename": name.lower(),
                                    "display_name": display,
                                    "is_folder": True,
                                    "is_archive": True,
                                    "read_only": True,
                                    "preview_images": preview_images,
                                    "preview_members": preview_members,
                                    "previews_resolved": resolved_flag,
                                    "size": fsize,
                                    "mtime": mtime,
                                    "ext": ext,
                                    "thumb_path": None,
                                    "has_comfy": False,
                                    "is_animated_gif": False,
                                }
                            )
                    except OSError:
                        continue
        except OSError:
            return []

        rev = bool(sort_reverse)
        crit = (sort_criteria or "name").strip().lower()
        if crit == "date":
            folder_entries.sort(key=lambda d: d.get("mtime", 0.0), reverse=not rev)
        else:
            folder_entries.sort(
                key=lambda d: self.win._natural_name_key(d.get("filename", "")) if hasattr(self.win, "_natural_name_key") else d.get("filename", ""),
                reverse=rev,
            )
        return folder_entries

    def resolve_item_previews(self, item: dict) -> bool:
        """Populates preview_images / preview_members for a folder or archive item if not yet resolved."""
        if not isinstance(item, dict) or not is_folder_item(item):
            return False
        if item.get("previews_resolved"):
            return False

        fp = item.get("file_path") or ""
        is_ro = bool(item.get("read_only", False)) or is_archive_path(fp)
        if is_ro and fp and os.path.isfile(fp):
            members = self.list_archive_image_members(fp)[:_MAX_PREVIEW_THUMBS]
            paths = self._collect_archive_preview_images(fp, limit=_MAX_PREVIEW_THUMBS, members=members)
            item["preview_members"] = members
            item["preview_images"] = paths
            item["previews_resolved"] = True
            return True
        if fp and os.path.isdir(fp):
            paths = self._collect_folder_preview_images(fp, limit=_MAX_PREVIEW_THUMBS)
            item["preview_images"] = paths
            item["preview_members"] = []
            item["previews_resolved"] = True
            return True

        item["previews_resolved"] = True
        return False

    @staticmethod
    def _collect_folder_preview_images(folder_path: str, limit: int = _MAX_PREVIEW_THUMBS) -> list:
        """Returns up to `limit` sorted image file paths directly inside `folder_path`."""
        if not folder_path or not os.path.isdir(folder_path) or limit <= 0:
            return []
        found = []
        try:
            with os.scandir(folder_path) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            low = entry.name.lower()
                            if low.endswith(_FOLDER_IMAGE_EXTS):
                                found.append(normalize_path(entry.path))
                    except OSError:
                        continue
        except OSError:
            return []

        found.sort(key=lambda p: os.path.basename(p).lower())
        return found[:limit]

    def _collect_archive_preview_images(
        self,
        archive_path: str,
        limit: int = _MAX_PREVIEW_THUMBS,
        members: list = None,
    ) -> list:
        """Resolves up to `limit` preview paths for a .cbz/.cbr archive, skipping temp extraction if already cached in SQLite."""
        if not archive_path or limit <= 0 or not os.path.isfile(archive_path):
            return []
        target_members = list(members) if members is not None else self.list_archive_image_members(archive_path)[:limit]
        if not target_members:
            return []

        grid = getattr(self.win, "workspace_grid", None) if self.win is not None else None
        img_size = int(getattr(grid, "image_size", 170) or 170)
        tile_box = max(16, (img_size - 12 - 6) // 2)

        db_cache = self._get_db_cache()
        jpeg_quality = self._get_cache_jpeg_quality()

        paths = []
        for member in target_members[:limit]:
            mem_key = ("arc", path_key(archive_path), member.replace("\\", "/"), tile_box)
            if mem_key in self._preview_cache:
                paths.append("")
                continue

            if db_cache is not None:
                db_key = self._make_folder_tile_cache_key(
                    "",
                    tile_box,
                    jpeg_quality,
                    archive_source=archive_path,
                    archive_member=member,
                )
                # Check pending puts or SQLite DB without extracting archive to disk
                with db_cache._lock:
                    in_pending = db_key in db_cache._pending_puts
                if in_pending:
                    paths.append("")
                    continue
                try:
                    row = db_cache._get_conn().execute(
                        "SELECT 1 FROM thumbnails WHERE cache_key = ? LIMIT 1",
                        (db_key,),
                    ).fetchone()
                    if row:
                        paths.append("")
                        continue
                except Exception:
                    pass

            extracted = self.extract_archive_member(archive_path, member)
            paths.append(normalize_path(extracted) if (extracted and os.path.isfile(extracted)) else "")
        return paths

    def build_combined_grid_items(
        self,
        current_folder: str,
        image_items: list,
        settings=None,
        defer_previews: bool = False,
    ) -> list:
        """Places current-folder subfolder and .cbz/.cbr archive cards before image cards when enabled."""
        images = [it for it in (image_items or []) if not is_folder_item(it)]
        if not is_show_folders_enabled(settings=settings, settings_file=self.settings_file):
            return images
        if not current_folder or not os.path.isdir(current_folder):
            return images

        crit = getattr(self.win, "current_sort_criteria", "name")
        rev = bool(getattr(self.win, "sort_reverse", False))
        folder_cards = self.scan_direct_subfolders(
            current_folder,
            sort_criteria=crit,
            sort_reverse=rev,
            defer_previews=defer_previews,
        )
        return folder_cards + images

    def open_archive_as_readonly_folder(self, archive_path: str) -> bool:
        """Loads a .cbz or .cbr archive's pages into the gallery grid as a read-only virtual folder."""
        norm_p = normalize_path(archive_path)
        if not norm_p or not os.path.isfile(norm_p) or not is_archive_path(norm_p):
            return False

        ext = os.path.splitext(norm_p)[1].lower()
        if ext == ".cbr" and not self._rar_available:
            if hasattr(self.win, "set_status"):
                self.win.set_status(
                    f"Cannot read {os.path.basename(norm_p)} (read-only): install 'rarfile' and UnRAR/7z.",
                    log=True,
                )
            return True

        items = self.extract_all_archive_items(norm_p)
        if hasattr(self.win, "scan_id"):
            self.win.scan_id += 1
        current_scan_id = getattr(self.win, "scan_id", 0)

        self.win.current_watched_dir = norm_p
        self.win._persistent_child_scan_status = None
        if getattr(self.win, "path_label", None) is not None:
            self.win.path_label.setText(f"{norm_p} [Read-Only]")

        self.win.loaded_items = list(items)
        if hasattr(self.win, "sort_loaded_items_quietly"):
            self.win.sort_loaded_items_quietly()
        if hasattr(self.win, "rebuild_path_index"):
            self.win.rebuild_path_index()

        grid = getattr(self.win, "workspace_grid", None)
        if grid is not None:
            if hasattr(grid, "clear_in_flight_thumbnails"):
                grid.clear_in_flight_thumbnails()
            grid.set_cards(self.win.loaded_items)
            grid.updateGeometry()
            grid.update()

        self.win.total_thumbs_to_generate = 0
        self.win.thumbs_ready_count = 0
        for it in self.win.loaded_items:
            if is_folder_item(it):
                continue
            fp = it.get("file_path")
            if fp and hasattr(self.win, "start_thumbnail_task"):
                already_pending = (
                    grid.is_thumbnail_pending(fp)
                    if (grid is not None and hasattr(grid, "is_thumbnail_pending"))
                    else (grid.has_cached_pixmap(fp) if grid is not None else False)
                )
                if not already_pending:
                    self.win.total_thumbs_to_generate += 1
                    self.win.start_thumbnail_task(fp, current_scan_id)

        if hasattr(self.win, "set_status"):
            self.win.set_status(
                f"Opened read-only archive: {os.path.basename(norm_p)} ({len(self.win.loaded_items)} pages)"
            )
        return True

    def handle_item_double_clicked(self, path: str) -> bool:
        """Navigates into `path` inside the app if it is a folder or .cbz/.cbr archive."""
        if not path:
            return False
        norm_p = normalize_path(path)
        item = self.win.items_by_path.get(norm_p) or self.win.items_by_path.get(path)
        if is_folder_item(item) or os.path.isdir(norm_p):
            if os.path.isfile(norm_p) and is_archive_path(norm_p):
                return self.open_archive_as_readonly_folder(norm_p)
            if hasattr(self.win, "load_images_from_folder"):
                self.win.load_images_from_folder(norm_p)
            return True
        return False

    def refresh_current_folder(self):
        """Rebuilds and refreshes the grid for the active folder without opening Explorer."""
        folder = getattr(self.win, "current_watched_dir", None)
        if not folder:
            return
        norm_f = normalize_path(folder)
        if os.path.isfile(norm_f) and is_archive_path(norm_f):
            existing_items = list(getattr(self.win, "loaded_items", []) or [])
            v_bar = self.win.scroll_area.verticalScrollBar() if getattr(self.win, "scroll_area", None) else None
            prev_scroll = v_bar.value() if v_bar is not None else None
            prev_selected = set(getattr(self.win.workspace_grid, "selected_file_paths", set())) if getattr(self.win, "workspace_grid", None) else set()

            restored_items = self._rehydrate_missing_archive_items(norm_f, existing_items)
            if restored_items:
                self.win.loaded_items = restored_items
                if hasattr(self.win, "sort_loaded_items_quietly"):
                    self.win.sort_loaded_items_quietly()
                if hasattr(self.win, "rebuild_path_index"):
                    self.win.rebuild_path_index()
                grid = getattr(self.win, "workspace_grid", None)
                if grid is not None:
                    if prev_selected and hasattr(grid, "selected_file_paths"):
                        valid_keys = {path_key(it.get("file_path", "")) for it in self.win.loaded_items if it.get("file_path")}
                        grid.selected_file_paths = {p for p in prev_selected if path_key(p) in valid_keys}
                    grid.set_cards(self.win.loaded_items)
                    if hasattr(grid, "updateGeometry"):
                        grid.updateGeometry()
                    grid.update()
                scroll_area = getattr(self.win, "scroll_area", None)
                if scroll_area is not None and scroll_area.viewport() is not None:
                    scroll_area.viewport().update()
                if prev_scroll is not None and v_bar is not None:
                    QTimer.singleShot(0, lambda pos=prev_scroll: v_bar.setValue(pos))
                if hasattr(self.win, "_sync_viewer_items_order"):
                    self.win._sync_viewer_items_order()
                current_scan_id = getattr(self.win, "scan_id", 0)
                for it in self.win.loaded_items:
                    if is_folder_item(it):
                        continue
                    fp = it.get("file_path")
                    if fp and grid is not None and not grid.has_cached_pixmap(fp) and hasattr(self.win, "start_thumbnail_task"):
                        self.win.start_thumbnail_task(fp, current_scan_id)
                return
            self.open_archive_as_readonly_folder(norm_f)
            return
        if not os.path.isdir(norm_f):
            return
        cached_images = list(self.win.folder_scan_cache.get(norm_f) or [
            it for it in getattr(self.win, "loaded_items", []) if not is_folder_item(it)
        ])
        combined = self.build_combined_grid_items(norm_f, cached_images, getattr(self.win, "_cached_settings", None))
        self.win.loaded_items = combined
        self.win.rebuild_path_index()
        grid = getattr(self.win, "workspace_grid", None)
        if grid is not None:
            grid.set_cards(self.win.loaded_items)
            grid.update()

    def paint_folder_card_body(
        self,
        painter: QPainter,
        item: dict,
        img_rect: QRect,
        is_selected: bool,
        placeholder_bg: QColor,
    ):
        """Paints a folder or read-only .cbz/.cbr card thumbnail box with up to 4 small image previews."""
        is_ro = bool(item.get("read_only", False)) or is_archive_path(item.get("file_path", ""))
        frame_color = QColor("#38bdf8" if is_selected else ("#f59e0b" if is_ro else "#283548"))
        painter.fillRect(img_rect, placeholder_bg)
        painter.setPen(QPen(frame_color, 1))
        painter.drawRoundedRect(img_rect, 6, 6)

        preview_paths = list(item.get("preview_images") or [])[:_MAX_PREVIEW_THUMBS]
        preview_members = list(item.get("preview_members") or [])[:_MAX_PREVIEW_THUMBS]
        slot_count = max(len(preview_paths), len(preview_members))

        if slot_count == 0:
            painter.setPen(QPen(QColor("#fbbf24" if is_ro else "#60a5fa"), 2))
            painter.setBrush(QColor(120, 53, 15, 110) if is_ro else QColor(30, 58, 138, 120))
            tab_w = img_rect.width() // 3
            tab_h = 12
            painter.drawRoundedRect(img_rect.x() + 24, img_rect.y() + 36, tab_w, tab_h, 3, 3)
            painter.drawRoundedRect(
                img_rect.x() + 24,
                img_rect.y() + 44,
                img_rect.width() - 48,
                img_rect.height() - 78,
                5,
                5,
            )
            painter.setPen(QColor("#94a3b8"))
            painter.setFont(QFont("sans-serif", 9))
            empty_label = "Archive" if is_ro else ""
            painter.drawText(
                QRect(img_rect.x(), img_rect.y() + img_rect.height() - 24, img_rect.width(), 18),
                Qt.AlignmentFlag.AlignCenter,
                empty_label,
            )
        else:
            gap = 6
            pad = 6
            tile_w = max(16, (img_rect.width() - pad * 2 - gap) // 2)
            tile_h = max(16, (img_rect.height() - pad * 2 - gap) // 2)
            slot_rects = [
                QRect(img_rect.x() + pad, img_rect.y() + pad, tile_w, tile_h),
                QRect(img_rect.x() + pad + tile_w + gap, img_rect.y() + pad, tile_w, tile_h),
                QRect(img_rect.x() + pad, img_rect.y() + pad + tile_h + gap, tile_w, tile_h),
                QRect(img_rect.x() + pad + tile_w + gap, img_rect.y() + pad + tile_h + gap, tile_w, tile_h),
            ]

            tile_bg = QColor("#0b0f19")
            tile_border = QPen(QColor("#1e293b"), 1)
            arc_source = item.get("file_path", "") if is_ro else ""
            for idx, slot_rect in enumerate(slot_rects):
                painter.fillRect(slot_rect, tile_bg)
                painter.setPen(tile_border)
                painter.drawRect(slot_rect)

                if idx < slot_count:
                    img_p = preview_paths[idx] if idx < len(preview_paths) else ""
                    arc_member = preview_members[idx] if idx < len(preview_members) else ""
                    px = self.get_preview_pixmap(
                        img_p,
                        min(slot_rect.width(), slot_rect.height()),
                        archive_source=arc_source,
                        archive_member=arc_member,
                    )
                    if px is not None and not px.isNull():
                        dx = slot_rect.x() + (slot_rect.width() - px.width()) // 2
                        dy = slot_rect.y() + (slot_rect.height() - px.height()) // 2
                        painter.drawPixmap(dx, dy, px)
                    else:
                        if hasattr(self.win, "_schedule_grid_repaint"):
                            QTimer.singleShot(0, self.win._schedule_grid_repaint)

        if is_ro:
            ext_label = os.path.splitext(item.get("file_path", ""))[1].upper().lstrip(".") or "RO"
            badge_text = f"{ext_label}"
            b_font = QFont("sans-serif", 8, QFont.Weight.Bold)
            painter.setFont(b_font)
            bw = painter.fontMetrics().horizontalAdvance(badge_text) + 10
            bh = 16
            bx = img_rect.x() + img_rect.width() - bw - 4
            by = img_rect.y() + 4
            b_rect = QRect(bx, by, bw, bh)
            painter.setBrush(QColor(15, 23, 42, 225))
            painter.setPen(QPen(QColor("#f59e0b"), 1))
            painter.drawRoundedRect(b_rect, 4, 4)
            painter.setPen(QColor("#fde68a"))
            painter.drawText(b_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
