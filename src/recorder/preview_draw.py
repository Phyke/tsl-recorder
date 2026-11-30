"""Live-preview scaling: fit the whole frame in the widget (no crop) without blocking Record."""

from typing import TYPE_CHECKING

import cv2
import numpy as np

from recorder.config import PreviewSettings, settings
from recorder.frame_layout import PIPE_NV12, ensure_bgr

if TYPE_CHECKING:
    from recorder.devices import ConnectedCamera
    from recorder.frame_source import FrameSource
    from recorder.session import CameraSlot


# The camera types of the Preview settings: RealSense, Elgato, and Other (webcam, virtual, RealSense as UVC, fake).
def preview_settings_for(camera: ConnectedCamera | None) -> PreviewSettings:
    if camera is not None and camera.kind == "realsense":
        return settings.preview_realsense
    if camera is not None and camera.device_tag == "elgato":
        return settings.preview_elgato
    return settings.preview_other


def colorize_depth_preview(raw: np.ndarray) -> np.ndarray:
    """Jet preview of a uint16 depth buffer. Not used on the capture thread."""
    if raw.ndim != 2:  # noqa: PLR2004
        return ensure_bgr(raw)
    vis = cv2.convertScaleAbs(raw, alpha=255.0 / 4000.0)
    return cv2.applyColorMap(vis, cv2.COLORMAP_JET)


def downscale_for_preview(frame: np.ndarray, scale_percent: int) -> np.ndarray:
    bgr = ensure_bgr(frame)
    if scale_percent >= 100:  # noqa: PLR2004
        return bgr.copy()
    h, w = bgr.shape[:2]
    nw = max(1, w * scale_percent // 100)
    nh = max(1, h * scale_percent // 100)
    return cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)


# Scale the whole frame to fit in dest_w x dest_h with its own aspect ratio. Nothing is cut off. The image can be smaller
# than the box on one side: the image label centers it on its dark background, so no black bars are drawn.
def fit_bgr(bgr: np.ndarray, dest_w: int, dest_h: int) -> np.ndarray:
    dest_w = max(int(dest_w), 1)
    dest_h = max(int(dest_h), 1)
    h, w = bgr.shape[:2]
    if w < 1 or h < 1:
        return np.zeros((dest_h, dest_w, 3), dtype=np.uint8)
    scale = min(dest_w / float(w), dest_h / float(h))
    nw = max(1, min(dest_w, round(w * scale)))
    nh = max(1, min(dest_h, round(h * scale)))
    return cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)


def bgr_to_rgb_fit(frame: np.ndarray, dest_w: int, dest_h: int) -> np.ndarray:
    bgr = ensure_bgr(frame)
    return cv2.cvtColor(fit_bgr(bgr, dest_w, dest_h), cv2.COLOR_BGR2RGB)


# The values that the HUD drew on the preview before, as (name, value) rows for a label table next to the video.
# Device tag and Mode: the camera type of the app and the selected mode. Camera rate: the measured delivery, not the file
# stamp. File stamp: the fps in the MP4 file. Capture and Pipe: the ffmpeg DirectShow path of an Elgato ("—" without it).
# Preview rate: the preview copies each second (the Preview fps setting). Warning: an Elgato under 85 % of a high rate, or a
# RealSense color stream asked for a high rate.
def camera_values(slot: CameraSlot, src: FrameSource) -> list[tuple[str, str]]:
    cam = getattr(slot, "camera", None)
    kind = getattr(cam, "kind", "") if cam is not None else ""
    tag = str(getattr(src, "device_tag", "") or kind or "cam")
    w = int(getattr(src, "actual_width", 0) or getattr(src, "width", 0) or 0)
    h = int(getattr(src, "actual_height", 0) or getattr(src, "height", 0) or 0)
    slot_mode = getattr(slot, "mode", None)
    mode_fps = int(
        getattr(src, "requested_fps", 0)
        or (getattr(slot_mode, "fps", 0) if slot_mode is not None else 0)
        or getattr(src, "target_fps", 0)
        or 0
    )
    stamped = int(getattr(src, "target_fps", 0) or 0)
    camera_fps = float(getattr(src, "actual_fps", 0) or 0)
    preview_fps = 0.0
    est = getattr(slot, "estimate_preview_fps", None)
    if callable(est):
        live = est()
        if live and live > 1:
            preview_fps = float(live)
    ff = getattr(src, "_ffmpeg", None)
    capture = "ffmpeg DirectShow (OBS pin)" if ff is not None else "—"
    pipe = "—"
    if ff is not None:
        pipe = "NV12 (BGR deferred)" if getattr(ff, "pipe_pix_fmt", "") == PIPE_NV12 else "BGR24"
    warning = "none"
    if mode_fps >= settings.high_rate_fps and camera_fps < mode_fps * 0.85 and tag == "elgato":
        warning = f"~{camera_fps:.0f} fps, not {mode_fps}"
    elif kind == "realsense" and mode_fps >= settings.high_rate_fps:
        warning = "D400 color is not 120fps"
    return [
        ("Device tag", tag),
        ("Mode", f"{w}x{h}@{mode_fps}"),
        ("Camera rate", f"~{camera_fps:.0f} fps"),
        ("File stamp", f"{stamped} fps"),
        ("Capture", capture),
        ("Pipe", pipe),
        ("Preview rate", f"~{preview_fps:.0f} fps" if preview_fps > 1 else "—"),
        ("Warning", warning),
    ]
