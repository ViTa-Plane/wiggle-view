import os
import shutil
import tempfile
import zipfile
from collections import OrderedDict

from PySide6.QtCore import Qt, QRect, QSize, QTimer
from PySide6.QtGui import QColor, QFont, QImageReader, QPainter, QPen, QPixmap

from .helpers import DEFAULT_SETTINGS_FILE, load_settings, normalize_path, path_key

try:
    import rarfile as _rarfile
except ImportError:
    _rarfile = None

_FOLDER_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
_ARCHIVE_EXTS = (".cbz", ".cbr")
_MAX_PREVIEW_THUMBS = 4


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

    def clear_cache(self):
        self._preview_cache.clear()
        self._archive_member_cache.clear()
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
        """Extracts a single image member from a .cbz or .cbr into a read-only temp path."""
        norm_p = normalize_path(archive_path)
        if not norm_p or not member_name or not os.path.isfile(norm_p):
            return ""

        session_dir = self._archive_session_dir(norm_p)
        rel_clean = member_name.replace("\\", "/").lstrip("/")
        safe_parts = [part for part in rel_clean.split("/") if part not in ("", ".", "..")]
        if not safe_parts:
            return ""

        out_path = os.path.join(session_dir, *safe_parts)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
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
        for idx, member in enumerate(members):
            extracted_path = self.extract_archive_member(norm_p, member)
            if not extracted_path or not os.path.isfile(extracted_path):
                continue
            try:
                st = os.stat(extracted_path)
                size_val = st.st_size
                mtime_val = st.st_mtime
            except OSError:
                size_val = 0
                mtime_val = 0.0

            base_name = os.path.basename(member.replace("\\", "/")) or os.path.basename(extracted_path)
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
        return extracted_items

    def _rehydrate_missing_archive_items(self, archive_path: str, existing_items: list) -> list:
        """Re-extracts missing or vanished archive member files in-place without dropping grid items."""
        norm_p = normalize_path(archive_path)
        if not norm_p or not os.path.isfile(norm_p):
            return list(existing_items or [])

        members = self.list_archive_image_members(norm_p)
        member_by_key = {m.replace("\\", "/").lower(): m for m in members}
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
                base_low = os.path.basename(fp).lower()
                member = member_by_key.get(base_low)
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

    def get_preview_pixmap(self, image_path: str, box_size: int) -> QPixmap:
        """Returns a cached or freshly decoded small preview QPixmap for a folder/archive collage slot."""
        if not image_path or box_size <= 0:
            return QPixmap()
        key = (path_key(image_path), int(box_size))
        cached = self._preview_cache.get(key)
        if cached is not None:
            try:
                if not cached.isNull():
                    self._preview_cache.move_to_end(key)
                    return cached
            except RuntimeError:
                self._preview_cache.pop(key, None)

        px = _load_small_preview_pixmap(image_path, int(box_size))
        if not px.isNull():
            self._preview_cache[key] = px
            while len(self._preview_cache) > self.max_preview_cache:
                self._preview_cache.popitem(last=False)
        return px

    def scan_direct_subfolders(self, parent_folder: str, sort_criteria="name", sort_reverse=False) -> list:
        """Scans direct subfolders and .cbz/.cbr archives inside parent_folder as read-only folder items."""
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

                            preview_images = self._collect_folder_preview_images(sub_path, limit=_MAX_PREVIEW_THUMBS)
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

                            preview_images = self._collect_archive_preview_images(arc_path, limit=_MAX_PREVIEW_THUMBS)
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

    def _collect_archive_preview_images(self, archive_path: str, limit: int = _MAX_PREVIEW_THUMBS) -> list:
        """Extracts up to `limit` preview images from a .cbz/.cbr archive for its collage card."""
        if not archive_path or limit <= 0 or not os.path.isfile(archive_path):
            return []
        members = self.list_archive_image_members(archive_path)[:limit]
        paths = []
        for member in members:
            extracted = self.extract_archive_member(archive_path, member)
            if extracted and os.path.isfile(extracted):
                paths.append(normalize_path(extracted))
        return paths

    def build_combined_grid_items(self, current_folder: str, image_items: list, settings=None) -> list:
        """Places current-folder subfolder and .cbz/.cbr archive cards before image cards when enabled."""
        images = [it for it in (image_items or []) if not is_folder_item(it)]
        if not is_show_folders_enabled(settings=settings, settings_file=self.settings_file):
            return images
        if not current_folder or not os.path.isdir(current_folder):
            return images

        crit = getattr(self.win, "current_sort_criteria", "name")
        rev = bool(getattr(self.win, "sort_reverse", False))
        folder_cards = self.scan_direct_subfolders(current_folder, sort_criteria=crit, sort_reverse=rev)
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
        if not preview_paths:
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
            for idx, slot_rect in enumerate(slot_rects):
                painter.fillRect(slot_rect, tile_bg)
                painter.setPen(tile_border)
                painter.drawRect(slot_rect)

                if idx < len(preview_paths):
                    img_p = preview_paths[idx]
                    px = self.get_preview_pixmap(img_p, min(slot_rect.width(), slot_rect.height()))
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