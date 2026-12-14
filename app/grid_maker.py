import concurrent.futures
import functools
import io
import os
import threading
from PIL import Image, ImageDraw, ImageFont, ImageOps
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QSpinBox, QCheckBox, QComboBox, QPushButton, QFileDialog,
    QColorDialog, QFrame, QGraphicsDropShadowEffect, QSizePolicy, QListView,
    QProgressBar, QWidget
)
from PySide6.QtCore import Qt, QTimer, QObject, QRunnable, QThreadPool, Signal, QPoint, QPointF, QRectF
from PySide6.QtGui import QColor, QImage, QPixmap, QPainter, QPen, QFont

from .helpers import write_bytes_atomic, apply_main_window_icon
from .widgets import WindowDragHandler, TitleBar, ResizeHandleWidget

MAX_GRID_MAKER_IMAGES = 60
PREVIEW_MAX_WORKERS = 4
PREVIEW_MAX_SIDE = 1024
SOURCE_PREVIEW_CAP = 500
MIN_PREVIEW_ZOOM = 0.1
MAX_PREVIEW_ZOOM = 8.0


@functools.lru_cache(maxsize=32)
def _load_font(size: int):
    candidates = [
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/consola.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    sz = max(10, int(size))
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=sz)
            except Exception:
                pass
    return ImageFont.load_default()


@functools.lru_cache(maxsize=128)
def _truncate_label_for_width(text: str, max_w: int, font_size: int) -> tuple[str, int, int, int]:
    """Returns (display_text, text_w, text_h, bbox_top) cached by text/width/font."""
    if not text or max_w <= 4:
        return ("", 0, 0, 0)
    font = _load_font(font_size)
    # Fast ASCII/width estimate before measuring exact glyph bounding boxes.
    est_avg_px = max(5.0, font_size * 0.56)
    max_chars = max(1, int(max_w / est_avg_px))
    candidate = text if len(text) <= max_chars + 4 else text[:max_chars]
    bbox = font.getbbox(candidate)
    tw = bbox[2] - bbox[0]
    if tw <= max_w and len(candidate) == len(text):
        return (candidate, tw, bbox[3] - bbox[1], bbox[1])

    ellipsis = "..."
    ebbox = font.getbbox(ellipsis)
    ew = ebbox[2] - ebbox[0]
    if ew >= max_w:
        return (ellipsis, ew, ebbox[3] - ebbox[1], ebbox[1])

    # Binary search truncation length for O(log N) font measurements instead of char-by-char loop.
    s = candidate
    if font.getbbox(s)[2] > max_w:
        lo, hi = 1, min(len(s), max(1, int((max_w - ew) / est_avg_px) + 2))
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.getbbox(s[:mid])[2] + ew <= max_w:
                lo = mid
            else:
                hi = mid - 1
        s = s[:lo] + ellipsis
    elif len(s) < len(text):
        lo, hi = len(s), len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            t_cand = text[:mid]
            if t_cand == text and font.getbbox(t_cand)[2] <= max_w:
                lo = mid
            elif font.getbbox(t_cand + ellipsis)[2] <= max_w:
                lo = mid
            else:
                hi = mid - 1
        if lo == len(text) and font.getbbox(text)[2] <= max_w:
            s = text
        else:
            s = text[:lo] + ellipsis

    final_bbox = font.getbbox(s)
    return (s, final_bbox[2] - final_bbox[0], final_bbox[3] - final_bbox[1], final_bbox[1])


@functools.lru_cache(maxsize=256)
def _render_label_strip(
    text: str,
    cw: int,
    bar_h: int,
    font_size: int,
    label_color: tuple[int, int, int],
    label_bg_color: tuple[int, int, int],
) -> Image.Image:
    strip = Image.new("RGB", (cw, bar_h), color=label_bg_color)
    if not text:
        return strip
    disp_text, tw, th, btop = _truncate_label_for_width(text, max(4, cw - 8), font_size)
    if not disp_text:
        return strip
    font = _load_font(font_size)
    draw = ImageDraw.Draw(strip)
    tx = max(4, (cw - tw) // 2)
    ty = max(2, (bar_h - th) // 2) - btop
    draw.text((tx, ty), disp_text, fill=label_color, font=font)
    return strip


def _format_label(file_path: str, index: int, mode: str) -> str:
    stem = os.path.splitext(os.path.basename(file_path))[0]
    if mode == "Index + Filename":
        return f"#{index + 1} - {stem}"
    if mode == "Index Only":
        return f"#{index + 1}"
    if mode == "Filename Only":
        return stem
    return ""


def _pil_to_qpixmap(pil_img: Image.Image) -> QPixmap:
    rgb = pil_img.convert("RGB")
    w, h = rgb.size
    stride = w * 3
    raw = rgb.tobytes("raw", "RGB")
    qimg = QImage(raw, w, h, stride, QImage.Format.Format_RGB888).copy()
    del raw, rgb
    return QPixmap.fromImage(qimg)


def _decode_source_image(src_path: str, max_side: int | None = None) -> Image.Image:
    with Image.open(src_path) as im:
        if max_side and max_side > 0 and im.format == "JPEG":
            try:
                im.draft("RGB", (max_side * 2, max_side * 2))
            except Exception:
                pass
        im = ImageOps.exif_transpose(im).convert("RGB")
        if max_side and max_side > 0 and (im.width > max_side or im.height > max_side):
            im.thumbnail((max_side, max_side), Image.Resampling.BILINEAR)
        return im.copy()


def _fit_source_to_cell(
    src_im: Image.Image | None,
    src_path: str,
    cw: int,
    ch: int,
    fit_mode: str,
    bg_color: tuple[int, int, int],
    fast_preview: bool,
    error_font,
) -> Image.Image:
    cell_box = Image.new("RGB", (cw, ch), color=bg_color)
    if src_im is None:
        err_draw = ImageDraw.Draw(cell_box)
        err_draw.rectangle([0, 0, cw - 1, ch - 1], outline=(239, 68, 68), width=2)
        err_draw.text((8, 8), f"Err: {os.path.basename(src_path)}", fill=(248, 113, 113), font=error_font)
        return cell_box

    resample = Image.Resampling.BILINEAR if fast_preview else Image.Resampling.LANCZOS
    if fit_mode == "Fill (Crop)":
        fitted = ImageOps.fit(src_im, (cw, ch), method=resample)
    elif fit_mode == "Stretch":
        fitted = src_im.resize((cw, ch), resample)
    else:
        fitted = ImageOps.contain(src_im, (cw, ch), method=resample)

    paste_x = (cw - fitted.width) // 2
    paste_y = (ch - fitted.height) // 2
    cell_box.paste(fitted, (paste_x, paste_y))
    return cell_box


def build_image_grid(
    image_paths: list[str],
    columns: int = 4,
    rows: int = 2,
    spacing: int = 12,
    cell_width: int = 512,
    cell_height: int = 512,
    fit_mode: str = "Fit (Aspect)",
    bg_color: tuple[int, int, int] = (11, 15, 25),
    label_mode: str = "Filename Only",
    label_color: tuple[int, int, int] = (226, 232, 240),
    label_bg_color: tuple[int, int, int] = (15, 23, 42),
    font_size: int = 16,
    outer_margin: int = 16,
    max_preview_side: int | None = None,
    source_cache: dict | None = None,
    cell_cache: dict | None = None,
    cache_lock: threading.Lock | None = None,
    max_workers: int = PREVIEW_MAX_WORKERS,
    is_cancelled=None,
    on_progress=None,
) -> Image.Image:
    """Creates a composite grid image from the provided image paths."""
    if not image_paths or len(image_paths) > MAX_GRID_MAKER_IMAGES:
        raise ValueError(f"Grid Maker requires between 1 and {MAX_GRID_MAKER_IMAGES} images.")

    cols = max(1, int(columns))
    custom_rows = int(rows) if rows and int(rows) > 0 else 0
    total_slots = cols * custom_rows if custom_rows > 0 else max(1, len(image_paths))
    effective_rows = custom_rows if custom_rows > 0 else max(1, (len(image_paths) + cols - 1) // cols)

    pad = max(0, int(spacing))
    margin = max(0, int(outer_margin))
    cw = max(32, int(cell_width))
    ch = max(32, int(cell_height))
    fsize = max(8, int(font_size))

    is_preview = bool(max_preview_side and max_preview_side > 0)
    if is_preview:
        est_w = margin * 2 + cols * cw + max(0, cols - 1) * pad
        est_h = margin * 2 + effective_rows * (ch + max(20, int(fsize * 1.55))) + max(0, effective_rows - 1) * pad
        longest = max(est_w, est_h)
        if longest > max_preview_side:
            scale = max_preview_side / float(longest)
            pad = max(0, int(round(pad * scale)))
            margin = max(0, int(round(margin * scale)))
            cw = max(24, int(round(cw * scale)))
            ch = max(24, int(round(ch * scale)))
            fsize = max(8, int(round(fsize * scale)))

    show_labels = label_mode != "None"
    err_font = _load_font(fsize if show_labels else 12)
    label_bar_h = (max(16, int(fsize * 1.55)) if show_labels else 0)

    canvas_w = margin * 2 + cols * cw + max(0, cols - 1) * pad
    canvas_h = margin * 2 + effective_rows * (ch + label_bar_h) + max(0, effective_rows - 1) * pad

    max_items = min(len(image_paths), total_slots)
    if max_items <= 0:
        if on_progress:
            on_progress(100, "Done")
        return Image.new("RGB", (canvas_w, canvas_h), color=bg_color)

    def _report(pct: int, status: str):
        if on_progress and not (is_cancelled and is_cancelled()):
            try:
                on_progress(max(0, min(100, int(pct))), status)
            except Exception:
                pass

    _report(5, "Checking cache...")

    decode_cap = SOURCE_PREVIEW_CAP if is_preview else None
    mtimes: dict[int, int] = {}
    for idx in range(max_items):
        try:
            mtimes[idx] = os.stat(image_paths[idx]).st_mtime_ns
        except OSError:
            mtimes[idx] = -1

    cached_cells: dict[int, Image.Image] = {}
    uncached_cell_indices: list[int] = []

    for idx in range(max_items):
        if is_cancelled and is_cancelled():
            return Image.new("RGB", (canvas_w, canvas_h), color=bg_color)
        src_path = image_paths[idx]
        mtime_ns = mtimes[idx]
        cell_key = (src_path, mtime_ns, cw, ch, fit_mode, bg_color, is_preview)
        hit = None
        if cell_cache is not None:
            if cache_lock is not None:
                with cache_lock:
                    hit = cell_cache.get(cell_key)
            else:
                hit = cell_cache.get(cell_key)
        if hit is not None:
            cached_cells[idx] = hit
        else:
            uncached_cell_indices.append(idx)

    decoded_sources: dict[int, Image.Image | None] = {}
    if uncached_cell_indices:
        decode_jobs: list[tuple[int, str, tuple | None]] = []
        for idx in uncached_cell_indices:
            if is_cancelled and is_cancelled():
                return Image.new("RGB", (canvas_w, canvas_h), color=bg_color)
            src_path = image_paths[idx]
            src_key = (src_path, mtimes[idx], decode_cap) if source_cache is not None else None
            cached_src = None
            if source_cache is not None and src_key is not None:
                if cache_lock is not None:
                    with cache_lock:
                        cached_src = source_cache.get(src_key)
                else:
                    cached_src = source_cache.get(src_key)
            if cached_src is not None:
                decoded_sources[idx] = cached_src
            else:
                decode_jobs.append((idx, src_path, src_key))

        if decode_jobs:
            total_dec = len(decode_jobs)
            done_dec = 0
            _report(15, f"Decoding {total_dec} source image(s)...")
            workers = max(1, min(int(max_workers or PREVIEW_MAX_WORKERS), total_dec))
            if workers == 1 or total_dec == 1:
                for idx, src_path, src_key in decode_jobs:
                    if is_cancelled and is_cancelled():
                        return Image.new("RGB", (canvas_w, canvas_h), color=bg_color)
                    try:
                        src_im = _decode_source_image(src_path, max_side=decode_cap)
                    except Exception:
                        src_im = None
                    decoded_sources[idx] = src_im
                    if source_cache is not None and src_key is not None and src_im is not None:
                        if cache_lock is not None:
                            with cache_lock:
                                source_cache[src_key] = src_im
                        else:
                            source_cache[src_key] = src_im
                    done_dec += 1
                    _report(15 + int(30 * done_dec / total_dec), f"Decoding ({done_dec}/{total_dec})...")
            else:
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    future_to_meta = {
                        pool.submit(_decode_source_image, src_path, decode_cap): (idx, src_key)
                        for idx, src_path, src_key in decode_jobs
                    }
                    for fut in concurrent.futures.as_completed(future_to_meta):
                        if is_cancelled and is_cancelled():
                            pool.shutdown(wait=False, cancel_futures=True)
                            return Image.new("RGB", (canvas_w, canvas_h), color=bg_color)
                        idx, src_key = future_to_meta[fut]
                        try:
                            src_im = fut.result()
                        except Exception:
                            src_im = None
                        decoded_sources[idx] = src_im
                        if source_cache is not None and src_key is not None and src_im is not None:
                            if cache_lock is not None:
                                with cache_lock:
                                    source_cache[src_key] = src_im
                            else:
                                source_cache[src_key] = src_im
                        done_dec += 1
                        _report(15 + int(30 * done_dec / total_dec), f"Decoding ({done_dec}/{total_dec})...")

        total_fit = len(uncached_cell_indices)
        done_fit = 0
        _report(50, f"Fitting {total_fit} cell(s)...")
        cell_workers = max(1, min(int(max_workers or PREVIEW_MAX_WORKERS), total_fit))
        if cell_workers == 1 or total_fit == 1:
            for idx in uncached_cell_indices:
                if is_cancelled and is_cancelled():
                    return Image.new("RGB", (canvas_w, canvas_h), color=bg_color)
                src_path = image_paths[idx]
                cell_box = _fit_source_to_cell(
                    src_im=decoded_sources.get(idx),
                    src_path=src_path,
                    cw=cw,
                    ch=ch,
                    fit_mode=fit_mode,
                    bg_color=bg_color,
                    fast_preview=is_preview,
                    error_font=err_font,
                )
                cached_cells[idx] = cell_box
                if cell_cache is not None:
                    cell_key = (src_path, mtimes[idx], cw, ch, fit_mode, bg_color, is_preview)
                    if cache_lock is not None:
                        with cache_lock:
                            cell_cache[cell_key] = cell_box
                    else:
                        cell_cache[cell_key] = cell_box
                done_fit += 1
                _report(50 + int(30 * done_fit / total_fit), f"Fitting cells ({done_fit}/{total_fit})...")
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=cell_workers) as pool:
                fut_map = {
                    pool.submit(
                        _fit_source_to_cell,
                        decoded_sources.get(idx),
                        image_paths[idx],
                        cw,
                        ch,
                        fit_mode,
                        bg_color,
                        is_preview,
                        err_font,
                    ): idx
                    for idx in uncached_cell_indices
                }
                for fut in concurrent.futures.as_completed(fut_map):
                    if is_cancelled and is_cancelled():
                        pool.shutdown(wait=False, cancel_futures=True)
                        return Image.new("RGB", (canvas_w, canvas_h), color=bg_color)
                    idx = fut_map[fut]
                    src_path = image_paths[idx]
                    try:
                        cell_box = fut.result()
                    except Exception:
                        cell_box = Image.new("RGB", (cw, ch), color=bg_color)
                    cached_cells[idx] = cell_box
                    if cell_cache is not None:
                        cell_key = (src_path, mtimes[idx], cw, ch, fit_mode, bg_color, is_preview)
                        if cache_lock is not None:
                            with cache_lock:
                                cell_cache[cell_key] = cell_box
                        else:
                            cell_cache[cell_key] = cell_box
                    done_fit += 1
                    _report(50 + int(30 * done_fit / total_fit), f"Fitting cells ({done_fit}/{total_fit})...")

    _report(85, "Composing grid...")
    # Build one row strip per row first, then paste each row strip onto the sheet.
    # This avoids repeated full-canvas rectangle/text draw calls and cuts full-sheet paste overhead.
    row_stride_y = ch + label_bar_h
    row_w = cols * cw + max(0, cols - 1) * pad
    row_strips: list[tuple[int, Image.Image] | None] = []

    for r in range(effective_rows):
        if is_cancelled and is_cancelled():
            return Image.new("RGB", (canvas_w, canvas_h), color=bg_color)
        row_start = r * cols
        if row_start >= max_items:
            row_strips.append(None)
            continue
        row_end = min(max_items, row_start + cols)
        row_im = Image.new("RGB", (row_w, row_stride_y), color=bg_color)
        for idx in range(row_start, row_end):
            c = idx - row_start
            x_in_row = c * (cw + pad)
            cell_box = cached_cells.get(idx)
            if cell_box is None:
                cell_box = Image.new("RGB", (cw, ch), color=bg_color)
            row_im.paste(cell_box, (x_in_row, 0))

            if show_labels:
                text = _format_label(image_paths[idx], idx, label_mode)
                strip = _render_label_strip(text, cw, label_bar_h, fsize, label_color, label_bg_color)
                row_im.paste(strip, (x_in_row, ch))
        row_strips.append((margin + r * (row_stride_y + pad), row_im))

    sheet = Image.new("RGB", (canvas_w, canvas_h), color=bg_color)
    for item in row_strips:
        if is_cancelled and is_cancelled():
            return sheet
        if item is not None:
            y0, row_im = item
            sheet.paste(row_im, (margin, y0))

    _report(100, "Done")
    return sheet


class _GridPreviewCanvas(QWidget):
    """Interactive preview widget with cursor-anchored wheel zoom and grab-to-pan."""

    zoomChanged = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._zoom: float = 1.0
        self._pan: QPointF = QPointF(0.0, 0.0)
        self._panning: bool = False
        self._last_mouse_pos: QPoint = QPoint()

        self.setMinimumSize(320, 280)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    def set_preview_pixmap(self, pixmap: QPixmap | None, preserve_view: bool = True):
        old_pixmap = self._pixmap
        self._pixmap = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        if self._pixmap is None:
            self._zoom = 1.0
            self._pan = QPointF(0.0, 0.0)
            self.zoomChanged.emit(self._zoom)
            self.update()
            return

        if not preserve_view or old_pixmap is None or old_pixmap.isNull():
            self.reset_view()
        else:
            self._clamp_pan()
            self.update()

    def clear_preview(self):
        self._pixmap = None
        self._panning = False
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.zoomChanged.emit(self._zoom)
        self.update()

    def zoom_level(self) -> float:
        return self._zoom

    def _fit_scale(self) -> float:
        if self._pixmap is None or self._pixmap.isNull():
            return 1.0
        avail_w = max(16.0, float(self.width() - 8))
        avail_h = max(16.0, float(self.height() - 8))
        pw = max(1.0, float(self._pixmap.width()))
        ph = max(1.0, float(self._pixmap.height()))
        return min(avail_w / pw, avail_h / ph)

    def reset_view(self):
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.zoomChanged.emit(self._zoom)
        self.update()

    def step_zoom(self, factor: float, anchor: QPointF | None = None):
        if self._pixmap is None or self._pixmap.isNull():
            return
        new_zoom = max(MIN_PREVIEW_ZOOM, min(MAX_PREVIEW_ZOOM, self._zoom * factor))
        if abs(new_zoom - self._zoom) < 1e-5:
            return

        if anchor is None:
            anchor = QPointF(self.width() / 2.0, self.height() / 2.0)

        center = QPointF(self.width() / 2.0, self.height() / 2.0)
        # Convert cursor screen offset relative to widget center into image-space offset
        old_scale = self._fit_scale() * self._zoom
        new_scale = self._fit_scale() * new_zoom
        if old_scale > 1e-6:
            rel = anchor - center - self._pan
            img_pt = rel / old_scale
            self._pan = anchor - center - img_pt * new_scale

        self._zoom = new_zoom
        self._clamp_pan()
        self.zoomChanged.emit(self._zoom)
        self.update()

    def _clamp_pan(self):
        if self._pixmap is None or self._pixmap.isNull():
            self._pan = QPointF(0.0, 0.0)
            return
        scale = self._fit_scale() * self._zoom
        disp_w = self._pixmap.width() * scale
        disp_h = self._pixmap.height() * scale
        view_w = float(self.width())
        view_h = float(self.height())

        max_x = max(0.0, (disp_w - view_w) / 2.0 + view_w * 0.35)
        max_y = max(0.0, (disp_h - view_h) / 2.0 + view_h * 0.35)
        if disp_w <= view_w:
            max_x = max(24.0, (view_w - disp_w) * 0.25)
        if disp_h <= view_h:
            max_y = max(24.0, (view_h - disp_h) * 0.25)

        clamped_x = max(-max_x, min(max_x, self._pan.x()))
        clamped_y = max(-max_y, min(max_y, self._pan.y()))
        self._pan = QPointF(clamped_x, clamped_y)

    def wheelEvent(self, event):
        if self._pixmap is None or self._pixmap.isNull():
            super().wheelEvent(event)
            return
        delta_y = event.angleDelta().y()
        if delta_y == 0:
            delta_y = event.pixelDelta().y()
        if delta_y != 0:
            factor = 1.15 if delta_y > 0 else (1.0 / 1.15)
            pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
            self.step_zoom(factor, anchor=pos)
            event.accept()
            return
        super().wheelEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._pixmap is not None and not self._pixmap.isNull():
            self._panning = True
            self._last_mouse_pos = event.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._panning and (event.buttons() & Qt.MouseButton.LeftButton):
            delta = event.pos() - self._last_mouse_pos
            self._last_mouse_pos = event.pos()
            self._pan += QPointF(float(delta.x()), float(delta.y()))
            self._clamp_pan()
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._panning:
            self._panning = False
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._clamp_pan()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.fillRect(self.rect(), QColor("#05070a"))

        if self._pixmap is None or self._pixmap.isNull():
            painter.setPen(QColor("#64748b"))
            painter.setFont(QFont("sans-serif", 10))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No preview")
            painter.end()
            return

        scale = self._fit_scale() * self._zoom
        disp_w = self._pixmap.width() * scale
        disp_h = self._pixmap.height() * scale
        left = (self.width() - disp_w) / 2.0 + self._pan.x()
        top = (self.height() - disp_h) / 2.0 + self._pan.y()
        target_rect = QRectF(left, top, disp_w, disp_h)
        source_rect = QRectF(0.0, 0.0, float(self._pixmap.width()), float(self._pixmap.height()))
        painter.drawPixmap(target_rect, self._pixmap, source_rect)

        # Subtle zoom badge in bottom-right corner
        zoom_pct = int(round(self._zoom * 100))
        badge_text = f"{zoom_pct}%  (Wheel: Zoom, Drag: Pan, DblClick: Fit)"
        b_font = QFont("sans-serif", 9)
        painter.setFont(b_font)
        fm = painter.fontMetrics()
        bw = fm.horizontalAdvance(badge_text) + 16
        bh = fm.height() + 10
        bx = max(6, self.width() - bw - 8)
        by = max(6, self.height() - bh - 8)
        badge_rect = QRectF(bx, by, bw, bh)
        painter.setPen(QPen(QColor("#1e293b"), 1))
        painter.setBrush(QColor(13, 19, 33, 215))
        painter.drawRoundedRect(badge_rect, 4, 4)
        painter.setPen(QColor("#cbd5e1"))
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
        painter.end()


class _PreviewSignals(QObject):
    progress = Signal(int, int, str)
    finished = Signal(int, object, int, int, int, int)


class _PreviewRenderTask(QRunnable):
    def __init__(
        self,
        req_id: int,
        params: dict,
        source_cache: dict,
        cell_cache: dict,
        cache_lock: threading.Lock,
        cancel_check,
    ):
        super().__init__()
        self.setAutoDelete(True)
        self.req_id = req_id
        self.params = params
        self.source_cache = source_cache
        self.cell_cache = cell_cache
        self.cache_lock = cache_lock
        self.cancel_check = cancel_check
        self.signals = _PreviewSignals()

    def run(self):
        if self.cancel_check():
            return

        def _emit_prog(pct: int, status: str):
            if not self.cancel_check():
                self.signals.progress.emit(self.req_id, pct, status)

        try:
            pil_img = build_image_grid(
                image_paths=self.params["image_paths"],
                columns=self.params["columns"],
                rows=self.params["rows"],
                spacing=self.params["spacing"],
                cell_width=self.params["cell_width"],
                cell_height=self.params["cell_height"],
                fit_mode=self.params["fit_mode"],
                bg_color=self.params["bg_color"],
                label_mode=self.params["label_mode"],
                label_color=self.params["label_color"],
                label_bg_color=self.params["label_bg_color"],
                font_size=self.params["font_size"],
                outer_margin=self.params["outer_margin"],
                max_preview_side=PREVIEW_MAX_SIDE,
                source_cache=self.source_cache,
                cell_cache=self.cell_cache,
                cache_lock=self._cache_lock_or_param(),
                max_workers=PREVIEW_MAX_WORKERS,
                is_cancelled=self.cancel_check,
                on_progress=_emit_prog,
            )
        except Exception:
            pil_img = None

        if self.cancel_check():
            return
        try:
            self.signals.finished.emit(
                self.req_id,
                pil_img,
                self.params["full_w"],
                self.params["full_h"],
                self.params["columns"],
                self.params["eff_rows"],
            )
        except RuntimeError:
            pass

    def _cache_lock_or_param(self):
        return self.cache_lock


def _style_combobox_popup(combo: QComboBox):
    view = QListView(combo)
    view.setStyleSheet("""
        QListView {
            background-color: #090d16;
            color: #e2e8f0;
            border: 1px solid #334155;
            selection-background-color: #2563eb;
            selection-color: #ffffff;
            outline: none;
        }
        QListView::item {
            padding: 5px 8px;
            color: #e2e8f0;
            background-color: #090d16;
        }
        QListView::item:hover, QListView::item:selected {
            background-color: #2563eb;
            color: #ffffff;
        }
    """)
    combo.setView(view)


def _compute_smart_cell_size(image_paths: list[str], base_side: int = 512, ratio_tol: float = 0.02) -> tuple[int, int]:
    """Computes smart initial (cell_width, cell_height) from selected image dimensions."""
    ratios: list[float] = []
    for path in image_paths:
        try:
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im)
                w, h = im.size
                if w > 0 and h > 0:
                    ratios.append(w / float(h))
        except Exception:
            continue

    if not ratios:
        return (base_side, base_side)

    first_r = ratios[0]
    all_same_ratio = all(abs(r - first_r) / max(first_r, 1e-6) <= ratio_tol for r in ratios[1:])
    if not all_same_ratio:
        return (base_side, base_side)

    if first_r >= 1.0:
        cw = base_side
        ch = max(64, int(round(base_side / first_r / 16.0)) * 16)
    else:
        ch = base_side
        cw = max(64, int(round(base_side * first_r / 16.0)) * 16)

    cw = max(64, min(4096, cw))
    ch = max(64, min(4096, ch))
    return (cw, ch)


class MakeGridDialog(QDialog, WindowDragHandler):
    """Borderless dark-theme dialog with live grid preview, layout controls, and Save As."""

    def __init__(self, image_paths: list[str], default_dir: str = "", parent=None):
        valid_paths = [p for p in (image_paths or []) if isinstance(p, str) and p and os.path.isfile(p)]
        if not valid_paths or len(valid_paths) > MAX_GRID_MAKER_IMAGES:
            raise ValueError(f"Grid Maker requires between 1 and {MAX_GRID_MAKER_IMAGES} images.")

        super().__init__(parent)
        WindowDragHandler.__init__(self)
        self.image_paths = valid_paths
        self.default_dir = default_dir or os.getcwd()
        self._bg_qcolor = QColor("#0b0f19")
        self._label_qcolor = QColor("#e2e8f0")
        self._label_bg_qcolor = QColor("#0f172a")
        self._raw_preview_pixmap: QPixmap | None = None
        self._source_cache: dict = {}
        self._cell_cache: dict = {}
        self._cache_lock = threading.Lock()
        self._thread_pool = QThreadPool(self)
        self._thread_pool.setMaxThreadCount(2)
        self._preview_request_id: int = 0
        self._closing: bool = False
        self._last_grid_dims: tuple[int, int, int, int] | None = None
        self.saved_path: str | None = None

        self.setMinimumSize(860, 560)
        self.resize(980, 640)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowSystemMenuHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(25)
        self._preview_timer.timeout.connect(self._start_preview_job)

        init_cw, init_ch = _compute_smart_cell_size(self.image_paths)
        self._setup_ui()
        self.spin_cell_w.blockSignals(True)
        self.spin_cell_h.blockSignals(True)
        self.spin_cell_w.setValue(init_cw)
        self.spin_cell_h.setValue(init_ch)
        self.spin_cell_w.blockSignals(False)
        self.spin_cell_h.blockSignals(False)
        self._recalculate_auto_rows()
        self._set_rendering_state(True, 5, "Rendering preview...")
        self._schedule_preview_update()

    def done(self, result):
        self._closing = True
        self._preview_request_id += 1
        if hasattr(self, "_preview_timer") and self._preview_timer is not None:
            self._preview_timer.stop()
            try:
                self._preview_timer.timeout.disconnect(self._start_preview_job)
            except Exception:
                pass
        if hasattr(self, "container") and self.container is not None:
            self.container.setGraphicsEffect(None)
        if hasattr(self, "_thread_pool") and self._thread_pool is not None:
            self._thread_pool.clear()
            self._thread_pool.waitForDone(3000)
        self._raw_preview_pixmap = None
        if hasattr(self, "preview_canvas") and self.preview_canvas is not None:
            try:
                self.preview_canvas.clear_preview()
            except Exception:
                pass
        with self._cache_lock:
            self._source_cache.clear()
            self._cell_cache.clear()
        super().done(result)

    def _setup_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)

        self.container = QFrame(self)
        self.container.setObjectName("GridMakerContainer")
        self.container.setStyleSheet("""
            QFrame#GridMakerContainer {
                background-color: #0d1321;
                border: 1px solid #1e293b;
                border-radius: 12px;
            }
            QLabel {
                color: #e2e8f0;
                font-size: 12px;
            }
            QSpinBox, QComboBox {
                background-color: #05070a;
                color: #e2e8f0;
                border: 1px solid #1e293b;
                border-radius: 6px;
                padding: 5px 8px;
                min-height: 22px;
            }
            QSpinBox:disabled {
                color: #64748b;
                background-color: #090d16;
            }
            QSpinBox:focus, QComboBox:focus {
                border: 1px solid #3b82f6;
            }
            QComboBox QAbstractItemView {
                background-color: #090d16;
                color: #e2e8f0;
                border: 1px solid #334155;
                selection-background-color: #2563eb;
                selection-color: #ffffff;
            }
            QComboBox::drop-down {
                border: none;
                width: 20px;
            }
            QCheckBox {
                color: #cbd5e1;
                font-size: 12px;
                spacing: 6px;
            }
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border-radius: 4px;
                border: 1px solid #334155;
                background-color: #05070a;
            }
            QCheckBox::indicator:hover {
                border-color: #3b82f6;
                background-color: #0f172a;
            }
            QCheckBox::indicator:checked {
                border-color: #3b82f6;
                background-color: #3b82f6;
            }
            QCheckBox::indicator:disabled {
                border-color: #1e293b;
                background-color: #090d16;
            }
            QPushButton {
                background-color: #131c31;
                color: #e2e8f0;
                border: 1px solid #1e293b;
                border-radius: 6px;
                padding: 6px 10px;
                font-size: 12px;
            }
            QPushButton:hover {
                background-color: #1e293b;
                border-color: #334155;
            }
            QPushButton#SavePrimaryBtn {
                background-color: #3b82f6;
                color: #ffffff;
                border: none;
                font-weight: bold;
                padding: 7px 18px;
            }
            QPushButton#SavePrimaryBtn:hover {
                background-color: #2563eb;
            }
            QProgressBar#RenderProgressBar {
                background-color: #0f172a;
                color: #e2e8f0;
                border: 1px solid #1e293b;
                border-radius: 6px;
                text-align: center;
                font-size: 11px;
                min-height: 18px;
                max-height: 18px;
            }
            QProgressBar#RenderProgressBar::chunk {
                background-color: #3b82f6;
                border-radius: 5px;
            }
        """)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(20)
        shadow.setColor(QColor(0, 0, 0, 160))
        shadow.setOffset(0, 4)
        self.container.setGraphicsEffect(shadow)

        root_layout = QVBoxLayout(self.container)
        root_layout.setContentsMargins(14, 12, 14, 12)
        root_layout.setSpacing(10)

        root_layout.addWidget(TitleBar("Make Grid", self, show_min_max=False))

        body_layout = QHBoxLayout()
        body_layout.setSpacing(12)

        controls_panel = QFrame()
        controls_panel.setFixedWidth(315)
        controls_panel.setStyleSheet("""
            QFrame {
                background-color: #05070a;
                border: 1px solid #1e293b;
                border-radius: 8px;
            }
        """)
        c_layout = QVBoxLayout(controls_panel)
        c_layout.setContentsMargins(12, 12, 12, 12)
        c_layout.setSpacing(8)

        count_label = QLabel(f"Selected images: {len(self.image_paths)}")
        count_label.setStyleSheet("font-weight: bold; color: #93c5fd; border: none; background: transparent;")
        c_layout.addWidget(count_label)

        form = QGridLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(7)

        self.spin_cols = QSpinBox()
        self.spin_cols.setRange(1, 32)
        self.spin_cols.setValue(4)
        self.spin_cols.valueChanged.connect(self._on_cols_changed)
        form.addWidget(QLabel("Columns:"), 0, 0)
        form.addWidget(self.spin_cols, 0, 1)

        row_box = QHBoxLayout()
        row_box.setSpacing(6)
        self.spin_rows = QSpinBox()
        self.spin_rows.setRange(1, 64)
        self.spin_rows.setValue(2)
        self.spin_rows.setEnabled(False)
        self.spin_rows.valueChanged.connect(self._schedule_preview_update)
        self.chk_auto_rows = QCheckBox("Auto")
        self.chk_auto_rows.setChecked(True)
        self.chk_auto_rows.toggled.connect(self._on_auto_rows_toggled)
        row_box.addWidget(self.spin_rows)
        row_box.addWidget(self.chk_auto_rows)
        form.addWidget(QLabel("Rows:"), 1, 0)
        form.addLayout(row_box, 1, 1)

        self.spin_spacing = QSpinBox()
        self.spin_spacing.setRange(0, 256)
        self.spin_spacing.setValue(12)
        self.spin_spacing.setSuffix(" px")
        self.spin_spacing.valueChanged.connect(self._schedule_preview_update)
        form.addWidget(QLabel("Spacing:"), 2, 0)
        form.addWidget(self.spin_spacing, 2, 1)

        self.spin_margin = QSpinBox()
        self.spin_margin.setRange(0, 256)
        self.spin_margin.setValue(16)
        self.spin_margin.setSuffix(" px")
        self.spin_margin.valueChanged.connect(self._schedule_preview_update)
        form.addWidget(QLabel("Margin:"), 3, 0)
        form.addWidget(self.spin_margin, 3, 1)

        self.spin_cell_w = QSpinBox()
        self.spin_cell_w.setRange(64, 4096)
        self.spin_cell_w.setSingleStep(32)
        self.spin_cell_w.setValue(512)
        self.spin_cell_w.setSuffix(" px")
        self.spin_cell_w.valueChanged.connect(self._schedule_preview_update)
        form.addWidget(QLabel("Cell Width:"), 4, 0)
        form.addWidget(self.spin_cell_w, 4, 1)

        self.spin_cell_h = QSpinBox()
        self.spin_cell_h.setRange(64, 4096)
        self.spin_cell_h.setSingleStep(32)
        self.spin_cell_h.setValue(512)
        self.spin_cell_h.setSuffix(" px")
        self.spin_cell_h.valueChanged.connect(self._schedule_preview_update)
        form.addWidget(QLabel("Cell Height:"), 5, 0)
        form.addWidget(self.spin_cell_h, 5, 1)

        self.cmb_fit = QComboBox()
        self.cmb_fit.addItems(["Fit (Aspect)", "Fill (Crop)", "Stretch"])
        _style_combobox_popup(self.cmb_fit)
        self.cmb_fit.currentTextChanged.connect(self._schedule_preview_update)
        form.addWidget(QLabel("Image Fit:"), 6, 0)
        form.addWidget(self.cmb_fit, 6, 1)

        self.cmb_labels = QComboBox()
        self.cmb_labels.addItems(["Filename Only", "Index + Filename", "Index Only", "None"])
        _style_combobox_popup(self.cmb_labels)
        self.cmb_labels.currentTextChanged.connect(self._schedule_preview_update)
        form.addWidget(QLabel("Labels:"), 7, 0)
        form.addWidget(self.cmb_labels, 7, 1)

        self.spin_font_size = QSpinBox()
        self.spin_font_size.setRange(8, 96)
        self.spin_font_size.setValue(16)
        self.spin_font_size.setSuffix(" px")
        self.spin_font_size.valueChanged.connect(self._schedule_preview_update)
        form.addWidget(QLabel("Font Size:"), 8, 0)
        form.addWidget(self.spin_font_size, 8, 1)

        c_layout.addLayout(form)

        color_row = QHBoxLayout()
        color_row.setSpacing(6)
        self.btn_bg_color = QPushButton("Grid BG")
        self.btn_bg_color.clicked.connect(self._pick_bg_color)
        self.btn_label_color = QPushButton("Label FG")
        self.btn_label_color.clicked.connect(self._pick_label_color)
        self.btn_label_bg_color = QPushButton("Label BG")
        self.btn_label_bg_color.clicked.connect(self._pick_label_bg_color)
        color_row.addWidget(self.btn_bg_color)
        color_row.addWidget(self.btn_label_color)
        color_row.addWidget(self.btn_label_bg_color)
        c_layout.addLayout(color_row)
        self._sync_color_buttons()

        c_layout.addStretch()
        body_layout.addWidget(controls_panel)

        preview_panel = QFrame()
        preview_panel.setStyleSheet("""
            QFrame {
                background-color: #05070a;
                border: 1px solid #1e293b;
                border-radius: 8px;
            }
        """)
        p_layout = QVBoxLayout(preview_panel)
        p_layout.setContentsMargins(10, 10, 10, 10)
        p_layout.setSpacing(6)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(6)
        self.lbl_preview_meta = QLabel("Preview")
        self.lbl_preview_meta.setStyleSheet("color: #94a3b8; font-size: 11px; border: none; background: transparent;")
        meta_row.addWidget(self.lbl_preview_meta, stretch=1)

        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("RenderProgressBar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(180)
        self.progress_bar.setFormat("Rendering... %p%")
        self.progress_bar.setVisible(False)
        meta_row.addWidget(self.progress_bar)

        zoom_btn_style = """
                    QPushButton {
                        background-color: #131c31;
                        color: #e2e8f0;
                        border: 1px solid #1e293b;
                        border-radius: 5px;
                        padding: 2px 6px;
                        font-size: 11px;
                    }
                    QPushButton:hover {
                        background-color: #1e293b;
                        border-color: #334155;
                    }
                """

        self.btn_zoom_out = QPushButton("-")
        self.btn_zoom_out.setStyleSheet(zoom_btn_style)
        self.btn_zoom_out.setFixedSize(26, 24)
        self.btn_zoom_out.setToolTip("Zoom Out")
        self.btn_zoom_out.clicked.connect(lambda: self.preview_canvas.step_zoom(1.0 / 1.2))
        meta_row.addWidget(self.btn_zoom_out)

        self.btn_zoom_reset = QPushButton("100%")
        self.btn_zoom_reset.setStyleSheet(zoom_btn_style)
        self.btn_zoom_reset.setMinimumWidth(46)
        self.btn_zoom_reset.setFixedHeight(24)
        self.btn_zoom_reset.setToolTip("Fit to Preview (Double-click canvas)")
        self.btn_zoom_reset.clicked.connect(self._on_reset_preview_zoom)
        meta_row.addWidget(self.btn_zoom_reset)

        self.btn_zoom_in = QPushButton("+")
        self.btn_zoom_in.setStyleSheet(zoom_btn_style)
        self.btn_zoom_in.setFixedSize(26, 24)
        self.btn_zoom_in.setToolTip("Zoom In")
        self.btn_zoom_in.clicked.connect(lambda: self.preview_canvas.step_zoom(1.2))
        meta_row.addWidget(self.btn_zoom_in)

        p_layout.addLayout(meta_row)

        self.preview_canvas = _GridPreviewCanvas(self)
        self.preview_canvas.zoomChanged.connect(self._on_preview_zoom_changed)
        p_layout.addWidget(self.preview_canvas, stretch=1)

        body_layout.addWidget(preview_panel, stretch=1)
        root_layout.addLayout(body_layout, stretch=1)

        footer = QHBoxLayout()
        footer.addStretch()
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton("Save As...")
        self.btn_save.setObjectName("SavePrimaryBtn")
        self.btn_save.setDefault(True)
        self.btn_save.clicked.connect(self._on_save_as)
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_save)

        self.resize_handle = ResizeHandleWidget(self)
        footer.addWidget(self.resize_handle, alignment=Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight)

        root_layout.addLayout(footer)
        outer.addWidget(self.container)

    def _on_preview_zoom_changed(self, zoom_val: float):
        if hasattr(self, "btn_zoom_reset") and self.btn_zoom_reset is not None:
            self.btn_zoom_reset.setText(f"{int(round(zoom_val * 100))}%")

    def _on_reset_preview_zoom(self):
        if hasattr(self, "preview_canvas") and self.preview_canvas is not None:
            self.preview_canvas.reset_view()

    def _set_rendering_state(self, active: bool, pct: int = 0, status_text: str = ""):
        if not hasattr(self, "progress_bar") or self.progress_bar is None:
            return
        if active:
            self.progress_bar.setVisible(True)
            self.progress_bar.setValue(max(0, min(100, int(pct))))
            label = status_text or "Rendering"
            self.progress_bar.setFormat(f"{label} (%p%)")
        else:
            self.progress_bar.setValue(100)
            self.progress_bar.setVisible(False)

    def _is_inside_dropdown_or_canvas(self, event) -> bool:
        """Returns True when an event comes from or occurs over a combo popup or preview canvas."""
        for combo in (getattr(self, "cmb_fit", None), getattr(self, "cmb_labels", None)):
            if combo is None:
                continue
            view = combo.view()
            if view is not None and (view.isVisible() or view.underMouse()):
                return True
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        child = self.childAt(pos)
        while child is not None:
            if child is getattr(self, "preview_canvas", None) or isinstance(child, (QComboBox, QListView)):
                return True
            child = child.parentWidget()
        return False

    def _sync_color_buttons(self):
        self.btn_bg_color.setStyleSheet(
            f"border-left: 8px solid {self._bg_qcolor.name()};"
        )
        self.btn_label_color.setStyleSheet(
            f"border-left: 8px solid {self._label_qcolor.name()};"
        )
        self.btn_label_bg_color.setStyleSheet(
            f"border-left: 8px solid {self._label_bg_qcolor.name()};"
        )

    def _on_cols_changed(self):
        self._recalculate_auto_rows()
        self._schedule_preview_update()

    def _on_auto_rows_toggled(self, checked: bool):
        self.spin_rows.setEnabled(not checked)
        if checked:
            self._recalculate_auto_rows()
        self._schedule_preview_update()

    def _recalculate_auto_rows(self):
        if self.chk_auto_rows.isChecked():
            cols = max(1, self.spin_cols.value())
            needed = max(1, (len(self.image_paths) + cols - 1) // cols)
            self.spin_rows.setValue(needed)

    def _pick_bg_color(self):
        chosen = QColorDialog.getColor(self._bg_qcolor, self, "Select Grid Background Color")
        if chosen.isValid():
            self._bg_qcolor = chosen
            self._sync_color_buttons()
            self._schedule_preview_update()

    def _pick_label_color(self):
        chosen = QColorDialog.getColor(self._label_qcolor, self, "Select Label Text Color")
        if chosen.isValid():
            self._label_qcolor = chosen
            self._sync_color_buttons()
            self._schedule_preview_update()

    def _pick_label_bg_color(self):
        chosen = QColorDialog.getColor(self._label_bg_qcolor, self, "Select Label Background Color")
        if chosen.isValid():
            self._label_bg_qcolor = chosen
            self._sync_color_buttons()
            self._schedule_preview_update()

    def _schedule_preview_update(self):
        if self._closing or not self.image_paths:
            return
        self._preview_request_id += 1
        self._set_rendering_state(True, 2, "Rendering preview")
        self._preview_timer.start()

    def _start_preview_job(self):
        if self._closing or not self.image_paths or len(self.image_paths) > MAX_GRID_MAKER_IMAGES:
            return

        req_id = self._preview_request_id
        self._set_rendering_state(True, 5, "Rendering preview")
        cols = self.spin_cols.value()
        rows_arg = 0 if self.chk_auto_rows.isChecked() else self.spin_rows.value()
        eff_rows = max(1, (len(self.image_paths) + cols - 1) // cols) if rows_arg == 0 else rows_arg
        cw = self.spin_cell_w.value()
        ch = self.spin_cell_h.value()
        pad = self.spin_spacing.value()
        margin = self.spin_margin.value()
        fsize = self.spin_font_size.value()
        bar_h = max(20, int(fsize * 1.55)) if self.cmb_labels.currentText() != "None" else 0
        full_w = margin * 2 + cols * cw + max(0, cols - 1) * pad
        full_h = margin * 2 + eff_rows * (ch + bar_h) + max(0, eff_rows - 1) * pad

        params = {
            "image_paths": list(self.image_paths),
            "columns": cols,
            "rows": rows_arg,
            "eff_rows": eff_rows,
            "spacing": pad,
            "cell_width": cw,
            "cell_height": ch,
            "fit_mode": self.cmb_fit.currentText(),
            "bg_color": (self._bg_qcolor.red(), self._bg_qcolor.green(), self._bg_qcolor.blue()),
            "label_mode": self.cmb_labels.currentText(),
            "label_color": (self._label_qcolor.red(), self._label_qcolor.green(), self._label_qcolor.blue()),
            "label_bg_color": (self._label_bg_qcolor.red(), self._label_bg_qcolor.green(), self._label_bg_qcolor.blue()),
            "font_size": fsize,
            "outer_margin": margin,
            "full_w": full_w,
            "full_h": full_h,
        }

        task = _PreviewRenderTask(
            req_id=req_id,
            params=params,
            source_cache=self._source_cache,
            cell_cache=self._cell_cache,
            cache_lock=self._cache_lock,
            cancel_check=lambda rid=req_id: self._closing or rid != self._preview_request_id,
        )
        task.signals.progress.connect(self._on_preview_progress)
        task.signals.finished.connect(self._on_preview_finished)
        self._thread_pool.start(task)

    def _on_preview_progress(self, req_id: int, pct: int, status: str):
        if self._closing or req_id != self._preview_request_id:
            return
        self._set_rendering_state(True, pct, status)

    def _on_preview_finished(self, req_id: int, pil_preview, full_w: int, full_h: int, cols: int, eff_rows: int):
        if self._closing or req_id != self._preview_request_id:
            return
        self._set_rendering_state(False)
        if pil_preview is None:
            return
        dims = (full_w, full_h, cols, eff_rows)
        keep_view = self._last_grid_dims == dims
        self._last_grid_dims = dims
        self._raw_preview_pixmap = _pil_to_qpixmap(pil_preview)
        self.lbl_preview_meta.setText(f"Output: {full_w} × {full_h} px | {cols}×{eff_rows} grid")
        self.preview_canvas.set_preview_pixmap(self._raw_preview_pixmap, preserve_view=keep_view)

    def mousePressEvent(self, event):
        if self._is_inside_dropdown_or_canvas(event):
            super().mousePressEvent(event)
            return
        self.handle_mouse_press(self, event)

    def mouseMoveEvent(self, event):
        if self._is_inside_dropdown_or_canvas(event):
            super().mouseMoveEvent(event)
            return
        self.handle_mouse_move(self, event)

    def _on_save_as(self):
        if not self.image_paths or len(self.image_paths) > MAX_GRID_MAKER_IMAGES:
            self.reject()
            return

        default_out = os.path.join(self.default_dir, "grid_output.png")
        save_dlg = QFileDialog(
            None,
            "Save Grid Image As",
            default_out,
            "PNG Image (*.png);;JPEG Image (*.jpg *.jpeg);;WebP Image (*.webp)",
        )
        save_dlg.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        save_dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        save_dlg.setWindowModality(Qt.WindowModality.ApplicationModal)
        save_dlg.setStyleSheet("""
            QScrollBar:vertical,
            QScrollBar:horizontal,
            QScrollBar::handle:vertical,
            QScrollBar::handle:horizontal,
            QScrollBar::add-line:vertical,
            QScrollBar::sub-line:vertical,
            QScrollBar::add-line:horizontal,
            QScrollBar::sub-line:horizontal,
            QScrollBar::add-page:vertical,
            QScrollBar::sub-page:vertical,
            QScrollBar::add-page:horizontal,
            QScrollBar::sub-page:horizontal,
            QScrollBar::up-arrow:vertical,
            QScrollBar::down-arrow:vertical,
            QScrollBar::left-arrow:horizontal,
            QScrollBar::right-arrow:horizontal {
                background: palette(base);
                color: palette(text);
                border: none;
            }
        """)
        out_path = ""
        try:
            apply_main_window_icon(save_dlg, self)
            if save_dlg.exec() == QFileDialog.DialogCode.Accepted:
                selected = save_dlg.selectedFiles()
                if selected:
                    out_path = selected[0]
        finally:
            save_dlg.deleteLater()
        if not out_path:
            return

        ext = os.path.splitext(out_path)[1].lower()
        if not ext:
            out_path = out_path + ".png"
            ext = ".png"

        self._set_rendering_state(True, 5, "Rendering full grid")
        rows_arg = 0 if self.chk_auto_rows.isChecked() else self.spin_rows.value()
        try:
            grid_img = build_image_grid(
                image_paths=self.image_paths,
                columns=self.spin_cols.value(),
                rows=rows_arg,
                spacing=self.spin_spacing.value(),
                cell_width=self.spin_cell_w.value(),
                cell_height=self.spin_cell_h.value(),
                fit_mode=self.cmb_fit.currentText(),
                bg_color=(self._bg_qcolor.red(), self._bg_qcolor.green(), self._bg_qcolor.blue()),
                label_mode=self.cmb_labels.currentText(),
                label_color=(self._label_qcolor.red(), self._label_qcolor.green(), self._label_qcolor.blue()),
                label_bg_color=(self._label_bg_qcolor.red(), self._label_bg_qcolor.green(), self._label_bg_qcolor.blue()),
                font_size=self.spin_font_size.value(),
                outer_margin=self.spin_margin.value(),
                max_workers=PREVIEW_MAX_WORKERS,
                on_progress=lambda pct, status: self._set_rendering_state(True, pct, status),
            )
        finally:
            self._set_rendering_state(False)

        buf = io.BytesIO()
        if ext in (".jpg", ".jpeg"):
            grid_img.save(buf, format="JPEG", quality=95, subsampling=0)
        elif ext == ".webp":
            grid_img.save(buf, format="WEBP", quality=95)
        else:
            grid_img.save(buf, format="PNG")

        write_bytes_atomic(out_path, buf.getvalue())
        self.saved_path = os.path.abspath(out_path)
        self.accept()


def _sort_selected_paths_for_window(selected_paths: list[str], main_window) -> list[str]:
    """Orders selected file paths according to the main window's active sort criteria and direction."""
    if not selected_paths or main_window is None:
        return list(selected_paths or [])

    items_by_path = getattr(main_window, "items_by_path", None) or {}
    loaded_items = getattr(main_window, "loaded_items", None) or []

    # Build a lookup from normalized/raw path and basename to item dict
    item_lookup: dict[str, dict] = {}
    for it in loaded_items:
        if not isinstance(it, dict):
            continue
        fp = it.get("file_path")
        if fp:
            item_lookup[fp] = it
            try:
                item_lookup[os.path.normcase(os.path.abspath(fp))] = it
            except Exception:
                pass
    for k, v in items_by_path.items():
        if isinstance(k, str) and isinstance(v, dict):
            item_lookup[k] = v
            try:
                item_lookup[os.path.normcase(os.path.abspath(k))] = v
            except Exception:
                pass

    order_index: dict[str, int] = {}
    for idx, it in enumerate(loaded_items):
        if isinstance(it, dict) and it.get("file_path"):
            fp = it["file_path"]
            order_index.setdefault(fp, idx)
            try:
                order_index.setdefault(os.path.normcase(os.path.abspath(fp)), idx)
            except Exception:
                pass

    def _get_item(p: str) -> dict:
        if p in item_lookup:
            return item_lookup[p]
        try:
            norm = os.path.normcase(os.path.abspath(p))
            if norm in item_lookup:
                return item_lookup[norm]
        except Exception:
            pass
        return {}

    def _get_grid_pos(p: str) -> int:
        if p in order_index:
            return order_index[p]
        try:
            norm = os.path.normcase(os.path.abspath(p))
            if norm in order_index:
                return order_index[norm]
        except Exception:
            pass
        return len(order_index)

    crit = str(getattr(main_window, "current_sort_criteria", "name") or "name").strip().lower()
    rev = bool(getattr(main_window, "sort_reverse", False))
    nat_key_fn = getattr(main_window, "_natural_name_key", None)

    def _name_sort_key(p: str):
        it = _get_item(p)
        name = (it.get("filename") or os.path.basename(p) or "").lower()
        if callable(nat_key_fn):
            try:
                return nat_key_fn(name)
            except Exception:
                pass
        return name

    def _mtime_sort_key(p: str) -> float:
        it = _get_item(p)
        if "mtime" in it and it["mtime"] is not None:
            try:
                return float(it["mtime"])
            except (TypeError, ValueError):
                pass
        try:
            return float(os.stat(p).st_mtime)
        except OSError:
            return 0.0

    def _size_sort_key(p: str) -> int:
        it = _get_item(p)
        if "size" in it and it["size"] is not None:
            try:
                return int(it["size"])
            except (TypeError, ValueError):
                pass
        try:
            return int(os.stat(p).st_size)
        except OSError:
            return 0

    if crit == "date":
        # Match main window's date sort convention (newest first by default when rev is False)
        return sorted(selected_paths, key=lambda p: (-_mtime_sort_key(p), _name_sort_key(p)), reverse=rev)
    if crit == "size":
        return sorted(selected_paths, key=lambda p: (_size_sort_key(p), _name_sort_key(p)), reverse=rev)
    if crit in ("grid", "loaded", "custom"):
        return sorted(selected_paths, key=_get_grid_pos, reverse=rev)

    return sorted(selected_paths, key=_name_sort_key, reverse=rev)


def open_make_grid_dialog(main_window):
    """Opens MakeGridDialog only when 1 to MAX_GRID_MAKER_IMAGES images are selected."""
    if main_window is None:
        return

    grid = getattr(main_window, "workspace_grid", None)
    raw_selected = getattr(grid, "selected_file_paths", None) if grid is not None else None
    selected = [
        p for p in (raw_selected or [])
        if isinstance(p, str) and p and os.path.isfile(p)
    ]

    if not selected:
        if hasattr(main_window, "set_status"):
            footer_text = f"Make Grid: select between 1 and {MAX_GRID_MAKER_IMAGES} images first."
            main_window.set_status(footer_text)
        return

    if len(selected) > MAX_GRID_MAKER_IMAGES:
        if hasattr(main_window, "set_status"):
            main_window.set_status(f"Make Grid: select {MAX_GRID_MAKER_IMAGES} or fewer images.")
        return

    selected = _sort_selected_paths_for_window(selected, main_window)

    default_dir = getattr(main_window, "current_folder", "") or os.path.dirname(selected[0])
    dlg = MakeGridDialog(selected, default_dir=default_dir, parent=main_window)
    try:
        if dlg.exec() == QDialog.DialogCode.Accepted and getattr(dlg, "saved_path", None):
            if hasattr(main_window, "set_status"):
                main_window.set_status(f"Saved grid image: {os.path.basename(dlg.saved_path)}")
    finally:
        dlg.deleteLater()
