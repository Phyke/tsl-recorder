"""
Wires the pipeline exactly as specified:

    camera_handler --sub--> stream_viewer
    camera_handler --sub--> processor (compression) --> recorder

Supports preview-only mode (live GUI) and recording mode (processor+recorder
armed). Frame drops on the record path are counted; preview may drop-oldest.
"""

import contextlib
import csv
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from recorder.bag_recorder import start_bag_recording, stop_bag_recording
from recorder.camera_handler import CameraHandler, FrameEnvelope
from recorder.config import RecordingSettings, recording_settings_for, settings
from recorder.device_enum import quiet_opencv
from recorder.frame_source import FrameSource
from recorder.monitor import SystemMonitor
from recorder.processor import Processor
from recorder.recorder import Recorder
from recorder.stream_viewer import StreamViewer
from recorder.uvc_rosbag import UvcRos2Bag

logger = logging.getLogger("poc1.pipeline")

# The report fields of the dropped frames of a take, of all kinds. Their sum is the dropped count of a saved take.
DROP_KEYS = (
    "dropped_capture_frames", "dropped_ffmpeg_queue", "dropped_processor_queue", "dropped_at_stop", "dropped_recorder_queue",
    "bag_dropped",
)


class CvCaptureSource:
    """Wraps cv2.VideoCapture (webcam / virtual cam / capture card)."""

    def __init__(
        self,
        device_index: int,
        width: int,
        height: int,
        fps: int,
        backend: int | None = None,
    ) -> None:
        self.device_index = device_index
        self.width = width
        self.height = height
        self.target_fps = fps
        self._backend = cv2.CAP_DSHOW if backend is None else backend
        self._cap: cv2.VideoCapture | None = None
        self.actual_fps: float = 0.0
        self.actual_width: int = width
        self.actual_height: int = height
        self.allow_fps_remux: bool = True  # webcam: fix playback when HW lies about fps

    def start(self) -> None:
        with quiet_opencv():
            self._cap = cv2.VideoCapture(self.device_index, self._backend)
            if not self._cap.isOpened() and self._backend == cv2.CAP_DSHOW:
                self._cap.release()
                self._cap = cv2.VideoCapture(self.device_index, cv2.CAP_MSMF)
                self._backend = cv2.CAP_MSMF
            if not self._cap.isOpened():
                msg = f"Could not open capture device index={self.device_index}"
                raise RuntimeError(msg)
            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            self._cap.set(cv2.CAP_PROP_FPS, self.target_fps)
            buf = recording_settings_for(getattr(self, "device_tag", "")).driver_buffer_frames
            if not self._cap.set(cv2.CAP_PROP_BUFFERSIZE, float(buf)):
                logger.warning("Camera %d: the driver refused buffer size %d", self.device_index, buf)
            self.actual_fps = float(self._cap.get(cv2.CAP_PROP_FPS) or 0)
            self.actual_width = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH) or self.width)
            self.actual_height = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or self.height)
            if self.actual_width > 0:
                self.width = self.actual_width
            if self.actual_height > 0:
                self.height = self.actual_height
        logger.info(
            "CvCaptureSource: %dx%d@%d (device reports %.1ffps)",
            self.width, self.height, self.target_fps, self.actual_fps,
        )

    def stop(self) -> None:
        if self._cap:
            self._cap.release()
            self._cap = None

    def read(self) -> np.ndarray | None:
        if self._cap is None:
            return None
        ok, frame = self._cap.read()
        return frame if ok else None


@dataclass
class Pipeline:
    source: FrameSource
    on_preview_frame: Callable[[FrameEnvelope], None]
    output_path: Path | None = None
    monitor_csv: Path | None = None
    # The station name ("" when not set); the session sets it before each Record, and the report writes it.
    station: str = ""

    def __post_init__(self) -> None:
        self.camera_handler = CameraHandler(source=self.source)
        self.processor = Processor(in_queue=self.camera_handler.processor_queue)
        self.viewer = StreamViewer(
            in_queue=self.camera_handler.viewer_queue, on_frame=self.on_preview_frame
        )
        self.recorder: Recorder | None = None
        self.monitor: SystemMonitor | None = None
        self.preview_started = False
        self.last_report: dict = {}
        self.active_bag_path: Path | None = None
        self._bag_written: Path | None = None
        self._uvc_bag = None
        # The ffmpeg real-time buffer drops at the record start, and the drops and the last fill % of the last take (fixed at Stop).
        self._rtbuf_base = 0
        self._rtbuf_take: tuple[int, int] | None = None
        # The frames dropped from the full ffmpeg queue: the count at the record start, and the count of the last take (fixed at Stop).
        self._ffq_base = 0
        self._ffq_take: int | None = None
        self._record_held = False
        self._pending_uvc_bag: Path | None = None
        self._record_allow_remux = True
        self._record_output_path: Path | None = None
        # The step of the record start or stop, for the status line of the Record tab (see record_status).
        self.record_phase = ""

    def start_preview(self) -> None:
        if self.preview_started:
            return
        self.viewer.start()
        self.camera_handler.start()
        self.preview_started = True
        logger.info("Preview started")

    def arm_sdk_bag(self, bag_path: Path) -> Path:
        """Restart RealSense with enable_record_to_file before MP4 arming.

        Preview stays unarmed. Elgato must not call this (ROS2 bag is deferred).
        """
        tag = str(getattr(self.source, "device_tag", "") or "")
        if tag == "elgato":
            msg = "Elgato bag starts after Record frames are flowing"
            raise RuntimeError(msg)
        self.record_phase = "starting"
        self.camera_handler.pause_reads()
        try:
            active = start_bag_recording(self.source, bag_path)
            self.active_bag_path = Path(active)
        finally:
            self.camera_handler.resume_reads()
        return self.active_bag_path

    def _resume_paused_bag(self) -> None:
        """Unpause the SDK recorder on the same beat as the RealSense MP4."""
        if not getattr(self.source, "bag_start_paused", False):
            return
        resume = getattr(self.source, "resume_bag", None)
        if not callable(resume):
            return
        try:
            resume()
            logger.info("RealSense .db3 resumed with MP4 arm")
        except Exception:
            logger.exception(
                "Could not resume paused RealSense bag; file may already be writing"
            )
            with contextlib.suppress(AttributeError):
                self.source.bag_start_paused = False

    def start_recording(
        self,
        output_path: Path,
        monitor_csv: Path,
        bag_path: Path | None = None,
        *,
        hold: bool = False,
    ) -> None:
        rec = self._begin_record()
        if not self.preview_started:
            self.start_preview()
        self.output_path = output_path
        self.monitor_csv = monitor_csv
        prearmed_bag = self.active_bag_path
        self._bag_written = None
        self._uvc_bag = None
        self.processor.sidecar_bag = None

        # Fresh queues so a previous take cannot leak frames into this one.
        self.camera_handler.processor_queue.clear()
        self.processor.out_queue.clear()

        tag = str(getattr(self.source, "device_tag", "") or "")
        # Defer Elgato ROS2 bag until Record frames are flowing. Starting the
        # bag writer before arm raced DirectShow and left frames_read==0 while
        # the HUD still showed a stale ~59 from preview.
        # The .db3 queue is attached now, and only its writer thread starts later (see _attach_uvc_bag).
        pending_uvc_bag: Path | None = None
        if bag_path is not None:
            if tag == "elgato":
                pending_uvc_bag = self._attach_uvc_bag(Path(bag_path), rec)
                self.active_bag_path = None
            elif prearmed_bag is not None:
                self.active_bag_path = prearmed_bag
            else:
                self.camera_handler.pause_reads()
                try:
                    active = start_bag_recording(self.source, bag_path)
                    self.active_bag_path = Path(active)
                finally:
                    self.camera_handler.resume_reads()
        else:
            self.active_bag_path = None

        # Capture cards / UVC often advertise 120 while HDMI only sends ~60.
        self._requested_fps = int(
            getattr(self.source, "requested_fps", None)
            or getattr(self.source, "target_fps", 30)
            or 30
        )
        self.source.requested_fps = self._requested_fps
        self._align_capture_fps()

        # Compression lives in the processor; recorder only accounts encoded tokens.
        self.processor.configure_output(
            output_path=output_path,
            width=self.source.width,
            height=self.source.height,
            fps=self.source.target_fps,
        )
        # Remux safety net for devices that still drift after stamping.
        allow_remux = bool(getattr(self.source, "allow_fps_remux", True))
        if tag == "elgato":
            allow_remux = True
        self.recorder = Recorder(
            out_queue=self.processor.out_queue,
            output_path=output_path,
            width=self.source.width,
            height=self.source.height,
            fps=self.source.target_fps,
            fourcc=self.processor.chosen_fourcc,
            codec_label=self.processor.codec_label,
            correct_container_fps=allow_remux,
        )
        self.monitor = SystemMonitor(output_csv=monitor_csv, interval_s=rec.monitor_interval_ms / 1000)

        # Workers first (queue must drain), then arm. Puts are non-blocking so
        # arming cannot stall the Elgato read loop.
        self.processor.start()
        self.recorder.start()
        self.monitor.start()
        self._pending_uvc_bag = pending_uvc_bag
        self._record_allow_remux = allow_remux
        self._record_output_path = output_path
        if hold:
            # Writers are ready, but no camera file grows until release_recording.
            self._record_held = True
            logger.info("Recording held -> %s (tag=%s)", output_path, tag or "camera")
            return
        self._record_held = False
        self.release_recording()
        self.finish_record_arm()

    # The Elgato .db3: its queue is attached to the processor before the first Record frame, so the .db3 gets each frame
    # from frame 0. Only the writer thread starts later (finish_record_arm); the queue holds the frames until then.
    def _attach_uvc_bag(self, path: Path, rec: RecordingSettings) -> Path:
        self._uvc_bag = UvcRos2Bag(
            path,
            queue_frames=rec.db3_queue_frames,
            jpeg_quality=rec.db3_jpeg_quality,
            drain_s=float(rec.db3_drain_s),
        )
        self.processor.sidecar_bag = self._uvc_bag
        return path

    # The start of a Record: the status line shows Starting, and the processor takes the MP4 codec and the drain
    # limit of the Recording settings of this camera type.
    def _begin_record(self) -> RecordingSettings:
        self.record_phase = "starting"
        rtbuf = self._ffmpeg_rtbuf()
        self._rtbuf_base = rtbuf[0] if rtbuf is not None else 0
        self._rtbuf_take = None
        ffq = self._ffmpeg_queue()
        self._ffq_base = ffq[2] if ffq is not None else 0
        self._ffq_take = None
        rec = recording_settings_for(str(getattr(self.source, "device_tag", "") or ""))
        self.processor.codec = rec.mp4_codec
        self.processor.drain_s = float(rec.mp4_drain_s)
        return rec

    def flush_record_start(self) -> None:
        """Drop frames already sitting in the capture buffer before this take."""
        flush = getattr(self.source, "flush_to_live", None)
        if callable(flush):
            try:
                flush()
            except Exception:
                logger.exception("flush_to_live failed")

    def release_recording(self) -> None:
        """Flush, then start this camera's files. Single-camera Record uses this."""
        self.flush_record_start()
        self.commit_recording()

    def commit_recording(self) -> None:
        """Resume a paused .db3 and enable the MP4. No flush, no frame wait."""
        self._resume_paused_bag()
        self.camera_handler.enable_recording()
        self._record_held = False

    def finish_record_arm(self) -> None:
        """Wait until frames are flowing, then start the Elgato ROS2 bag."""
        output_path = self._record_output_path or self.output_path
        if output_path is None:
            msg = "Record was released before a writer was prepared"
            raise RuntimeError(msg)
        allow_remux = bool(self._record_allow_remux)
        monitor_csv = self.monitor_csv
        pending_uvc_bag = self._pending_uvc_bag
        tag = str(getattr(self.source, "device_tag", "") or "")
        rec = recording_settings_for(tag)
        if not self.camera_handler.wait_recorded_frames(2.0):
            logger.warning(
                "Record armed but frames_read=0 (tag=%s) — recovering capture",
                tag,
            )
            try:
                self.processor.stop()
            except Exception:
                logger.debug("Could not stop the processor", exc_info=True)
            try:
                self.recorder.stop()
            except Exception:
                logger.debug("Could not stop the recorder", exc_info=True)
            try:
                self.monitor.stop()
            except Exception:
                logger.debug("Could not stop the monitor", exc_info=True)
            self.camera_handler.recover_capture()
            self.processor.configure_output(
                output_path=output_path,
                width=self.source.width,
                height=self.source.height,
                fps=self.source.target_fps,
            )
            self.recorder = Recorder(
                out_queue=self.processor.out_queue,
                output_path=output_path,
                width=self.source.width,
                height=self.source.height,
                fps=self.source.target_fps,
                fourcc=self.processor.chosen_fourcc,
                codec_label=self.processor.codec_label,
                correct_container_fps=allow_remux,
            )
            self.monitor = SystemMonitor(output_csv=monitor_csv, interval_s=rec.monitor_interval_ms / 1000)
            self.camera_handler.processor_queue.clear()
            self.processor.out_queue.clear()
            self.processor.start()
            self.recorder.start()
            self.monitor.start()
            self._resume_paused_bag()
            self.camera_handler.enable_recording()
            if not self.camera_handler.wait_recorded_frames(2.5):
                try:
                    self.camera_handler.disable_recording()
                except Exception:
                    logger.debug("Could not disable recording", exc_info=True)
                try:
                    self.processor.stop()
                except Exception:
                    logger.debug("Could not stop the processor", exc_info=True)
                try:
                    self.recorder.stop()
                except Exception:
                    logger.debug("Could not stop the recorder", exc_info=True)
                try:
                    self.monitor.stop()
                except Exception:
                    logger.debug("Could not stop the monitor", exc_info=True)
                if output_path.exists() and output_path.stat().st_size == 0:
                    output_path.unlink(missing_ok=True)
                msg = (
                    f"Record got 0 frames from {tag or 'camera'} after capture recovery.\n"
                    "Stop all previews → Start preview on this camera alone → wait for "
                    "moving live video → Record with bag unchecked first."
                )
                raise RuntimeError(msg)

        if pending_uvc_bag is not None and self._uvc_bag is not None:
            self._uvc_bag.start()
            self.active_bag_path = pending_uvc_bag
            self._pending_uvc_bag = None

        logger.info(
            "Recording started -> %s (compression=%s bag=%s fps=%s requested=%s read=%d)",
            output_path,
            self.processor.codec_label,
            bool(self.active_bag_path),
            self.source.target_fps,
            getattr(self, "_requested_fps", self.source.target_fps),
            int(self.camera_handler.frames_read),
        )
        self.record_phase = "recording"

    def _align_capture_fps(self) -> None:
        """Stamp MP4 at the real delivery rate. Never steal the live UVC handle."""
        from recorder.devices import honest_container_fps

        tag = str(getattr(self.source, "device_tag", "") or "")
        if tag not in {"elgato", "uvc"}:
            return
        # Prefer live camera-handler delivery rate over open-time sample / UI paint.
        # Do NOT sleep here — blocking Record start raced Elgato reads and
        # contributed to "0 frames captured" on both stations.
        rate = float(getattr(self.source, "actual_fps", 0) or 0)
        requested = int(getattr(self, "_requested_fps", self.source.target_fps) or 30)
        try:
            live = float(self.camera_handler.live_delivery_fps() or 0)
            if live >= settings.min_live_fps:
                rate = max(rate, live)
        except Exception:
            logger.debug("Could not read the live delivery fps", exc_info=True)
        hint = float(getattr(self, "preview_fps_hint", 0) or 0)
        # Preview paint is capped (~15Hz) — only use it if we have no better signal.
        if rate < settings.min_live_fps and hint >= settings.min_live_fps:
            rate = hint
        if rate < settings.min_live_fps:
            return
        self.source.actual_fps = rate
        stamped = honest_container_fps(rate, requested)
        if stamped != int(self.source.target_fps):
            logger.warning(
                "%s Record stamp %dfps → %dfps (measured ~%.1f). "
                "Quit OBS; keep 1920x1080@120 for true 120.",
                tag,
                requested,
                stamped,
                rate,
            )
        else:
            logger.info(
                "%s Record stamp %dfps (live ~%.1f)",
                tag,
                stamped,
                rate,
            )
        self.source.target_fps = stamped

    def _align_elgato_fps(self) -> None:
        self._align_capture_fps()

    # discard: the take is not kept (Discard take), so the stop removes the frames that wait in the MP4 queue and the .db3
    # queue, and does not fix the MP4 fps.
    def stop_recording(self, *, discard: bool = False) -> dict:
        """Stop record path, keep preview alive if it was running."""
        self.record_phase = "stopping"
        expected_bag = None
        if self.active_bag_path is not None:
            expected_bag = (
                getattr(self.source, "bag_final_path", None)
                or getattr(self.source, "active_bag_path", None)
                or self.active_bag_path
            )
        try:
            self.camera_handler.disable_recording()
        except Exception:
            logger.exception("disable_recording failed")
        rtbuf = self._ffmpeg_rtbuf()
        self._rtbuf_take = (max(rtbuf[0] - self._rtbuf_base, 0), rtbuf[1]) if rtbuf is not None else None
        ffq = self._ffmpeg_queue()
        self._ffq_take = max(ffq[2] - self._ffq_base, 0) if ffq is not None else None
        if discard:
            self.camera_handler.processor_queue.discard_all()
            if self._uvc_bag is not None:
                self._uvc_bag.discard_queued()
        # Pause the .db3 on the same beat the MP4 stops accepting frames.
        # Doing this after pause_reads lets the SDK keep writing while Python
        # has already stopped, or the other way around if the queue still drains.
        if self._uvc_bag is None:
            pause_bag = getattr(self.source, "pause_bag", None)
            if callable(pause_bag):
                try:
                    pause_bag()
                except Exception:
                    logger.exception("pause_bag at stop failed")
        if self._uvc_bag is None:
            try:
                self.camera_handler.pause_reads()
                try:
                    self._bag_written = stop_bag_recording(self.source)
                finally:
                    self.camera_handler.resume_reads()
            except Exception:
                logger.exception("stop_bag_recording failed")
                self._bag_written = None
                try:
                    self.camera_handler.resume_reads()
                except Exception:
                    logger.debug("Could not resume reads", exc_info=True)
        if self.processor:
            self.record_phase = "draining_mp4"
            try:
                self.processor.stop()
            except Exception:
                logger.exception("processor.stop failed")
        bag_dropped = 0
        bag_frames = 0
        if self._uvc_bag is not None:
            self.record_phase = "finishing_db3"
            try:
                bag_dropped = int(getattr(self._uvc_bag, "dropped", 0) or 0)
                bag_frames = int(getattr(self._uvc_bag, "frames_written", 0) or 0)
                self._bag_written = self._uvc_bag.stop() or self.active_bag_path
                bag_dropped = int(getattr(self._uvc_bag, "dropped", bag_dropped) or 0)
                bag_frames = int(getattr(self._uvc_bag, "frames_written", bag_frames) or 0)
            except Exception:
                logger.exception("UVC ROS2 bag stop failed")
            self._uvc_bag = None
            self.processor.sidecar_bag = None
        self.record_phase = "saving"
        if self.recorder:
            try:
                self.recorder.stop()
            except Exception:
                logger.exception("recorder.stop failed")
        if self.monitor:
            try:
                self.monitor.stop()
            except Exception:
                logger.exception("monitor.stop failed")
        report = self.report()
        report["bag_dropped"] = bag_dropped
        report["bag_frames_written"] = bag_frames
        if bag_dropped > 0:
            report["bag_queue_overflow"] = True
            logger.warning(
                "Elgato ROS2 bag dropped %d frame(s) (queue overflow) — MP4 path separate",
                bag_dropped,
            )
        if hasattr(self, "_requested_fps"):
            report["requested_fps"] = int(self._requested_fps)
        self.last_report = report
        if self.output_path:
            try:
                if self.monitor_csv is not None:
                    report_path = Path(self.monitor_csv).with_name(
                        f"{self.output_path.stem}.report.json"
                    )
                else:
                    report_path = self.output_path.with_suffix(".report.json")
                report_path.parent.mkdir(parents=True, exist_ok=True)
                report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
                report["report_path"] = str(report_path)
            except Exception:
                logger.exception("could not write report json")
            self._write_frames_csv()
        logger.info("Recording stopped: %s", report)
        is_uvc_bag = str(getattr(self.source, "device_tag", "") or "") == "elgato"
        if expected_bag is not None and not self._bag_written and not is_uvc_bag:
            # Last chance: bag file may exist even if stop helper returned None.
            candidate = Path(expected_bag)
            if candidate.exists() and candidate.stat().st_size > 0:
                self._bag_written = candidate
                report["bag_path"] = str(candidate)
                report["bag_recorded"] = True
                self.last_report = report
            else:
                msg = (
                    f"MP4 was saved, but RealSense .bag was not "
                    f"(expected {Path(expected_bag).name}).\n"
                    "Close RealSense Viewer, use USB 3, check Also save RealSense .bag, "
                    "then Record again."
                )
                self.record_phase = "failed"
                raise RuntimeError(msg)
        # Auto-fix Elgato/webcam playback when stamp still disagrees with delivery.
        if (
            not discard
            and self.recorder is not None
            and report.get("fps_mismatch")
            and (
                getattr(self.source, "device_tag", "") == "elgato"
                or bool(getattr(self.source, "allow_fps_remux", False))
            )
        ):
            self.record_phase = "fixing_fps"
            try:
                if self.convert_container_fps():
                    report = self.last_report or self.report()
            except Exception:
                logger.exception("auto FPS convert failed")
        self.record_phase = "saved"
        return report

    # The status of this camera on the Record tab: the phase, the detail text, and the queues (record_queues).
    # The phase is "" when no record start or stop has happened yet, and "saved_dropped" for a saved take with dropped frames.
    def record_status(self) -> tuple[str, str, list[tuple[str, float | None, str, str]]]:
        queues = self.record_queues()
        mp4_queue = self.camera_handler.processor_queue
        bag = self._uvc_bag
        if self.record_phase == "recording":
            text = "Writing the MP4"
            if bag is not None:
                text = "Writing the MP4 and the .db3"
            elif self.active_bag_path is not None:
                text = "Writing the MP4. The RealSense SDK writes the .db3 (its queue is not readable)."
            return "recording", text, queues
        if self.record_phase == "saved":
            report = self.last_report
            dropped = sum(int(report.get(key, 0) or 0) for key in DROP_KEYS)
            text = f"{report.get('frames_written', 0)} frames written, {dropped} dropped"
            return ("saved_dropped" if dropped else "saved"), text, queues
        statuses = {
            "starting": "Opening the writers…",
            "stopping": "No new frames; the .db3 closes…",
            "draining_mp4": f"{mp4_queue.qsize()} frames left in the MP4 queue" + self._drain_countdown(),
            "finishing_db3": f"{bag.queued() if bag is not None else 0} frames left in the .db3 queue",
            "saving": "Closing the files…",
            "fixing_fps": "Fixing the MP4 playback speed…",
            "failed": "The message line above gives the cause",
            "discarded": "The files of the take are in the _discarded folder",
        }
        return self.record_phase, statuses.get(self.record_phase, ""), queues

    # One row for each MP4 frame, in the MP4 order: the frame index in the MP4, the barcode seq, and the camera frame
    # number (the RealSense SDK frame number, the same number as in the .db3). The file is next to the report
    # (<name>_frames.csv). Only a source with frame numbers (the RealSense) writes it.
    def _write_frames_csv(self) -> None:
        log = self.processor.frame_log
        if self.output_path is None or not any(number is not None for _seq, number in log):
            return
        name = f"{self.output_path.stem}_frames.csv"
        path = Path(self.monitor_csv).with_name(name) if self.monitor_csv is not None else self.output_path.with_name(name)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["mp4_frame", "barcode_seq", "camera_frame_number"])
                writer.writerows((index, seq, "" if number is None else number) for index, (seq, number) in enumerate(log))
            logger.info("Frames CSV: %d rows -> %s", len(log), path)
        except OSError:
            logger.exception("could not write the frames CSV")

    # The time left of the MP4 drain limit at Stop, for the Draining MP4 text. Empty before the drain starts.
    def _drain_countdown(self) -> str:
        left = self.processor.drain_seconds_left()
        if left is None:
            return ""
        return f", {left} s left of the {self.processor.drain_s:g} s drain limit"

    # The buffers and queues of this camera that the app can read, in the order of the frames: (name, fill from 0 to 1
    # or None for no bar, the frames in the queue, the dropped frames). The real-time buffer has no fill value: ffmpeg
    # reports only its drops, and the fill at the last drop. The drops of the real-time buffer and of the ffmpeg queue
    # count from the record start, and are fixed at Stop. The .db3 queue is in the list only while a .db3 is open.
    def record_queues(self) -> list[tuple[str, float | None, str, str]]:
        queues: list[tuple[str, float | None, str, str]] = []

        def add(name: str, queued: int, limit: int, dropped: int) -> None:
            queues.append((name, queued / max(limit, 1), f"{queued} / {limit}", str(dropped)))

        rtbuf = self._ffmpeg_rtbuf()
        if rtbuf is not None:
            drops, percent = self._rtbuf_take or (max(rtbuf[0] - self._rtbuf_base, 0), rtbuf[1])
            queues.append(("Real-time buffer", None, f"last drop {percent} % full" if drops else "—", str(drops)))
        ffq = self._ffmpeg_queue()
        if ffq is not None:
            add("ffmpeg queue", ffq[0], ffq[1], self._ffq_take if self._ffq_take is not None else max(ffq[2] - self._ffq_base, 0))
        mp4_queue = self.camera_handler.processor_queue
        add("MP4 queue", mp4_queue.qsize(), mp4_queue.maxsize, mp4_queue.dropped_count)
        # The frames that Stop deleted at the end of the drain limit: a separate count, after the queue drops.
        if self.processor.dropped_at_stop:
            name, fill, queued, dropped = queues[-1]
            queues[-1] = (name, fill, queued, f"{dropped} + {self.processor.dropped_at_stop} at Stop")
        bag = self._uvc_bag
        if bag is not None:
            add(".db3 queue", bag.queued(), bag.queue_limit, bag.dropped)
        recorder_queue = self.processor.out_queue
        add("Recorder queue", recorder_queue.qsize(), recorder_queue.maxsize, recorder_queue.dropped_count)
        return queues

    # The ffmpeg real-time buffer of the source (drops since the lock, fill % at the last drop), or None without ffmpeg.
    def _ffmpeg_rtbuf(self) -> tuple[int, int] | None:
        rtbuf = getattr(self.source, "ffmpeg_rtbuf", None)
        return rtbuf() if callable(rtbuf) else None

    # The ffmpeg frame queue of the source (frames in it, size, drops since the lock), or None without ffmpeg.
    def _ffmpeg_queue(self) -> tuple[int, int, int] | None:
        ffq = getattr(self.source, "ffmpeg_queue", None)
        return ffq() if callable(ffq) else None

    def stop(self) -> dict:
        """Full shutdown (recording + preview + camera)."""
        report: dict = {}
        if self.camera_handler.is_recording:
            report = self.stop_recording()
        self.camera_handler.stop()
        self.viewer.stop()
        self.preview_started = False
        return report or self.last_report

    def report(self) -> dict:
        recorder_summary = self.recorder.summary() if self.recorder else {
            "frames_written": 0,
            "sequence_gaps": [],
            "dropped_before_recorder": 0,
            "codec": "",
            "fourcc": "",
            "output_path": "",
        }
        read = self.camera_handler.frames_read
        written = recorder_summary["frames_written"]
        gaps = recorder_summary["sequence_gaps"]
        dropped_proc = self.camera_handler.processor_queue.dropped_count
        dropped_rec = recorder_summary["dropped_before_recorder"]
        dropped_stop = self.processor.dropped_at_stop
        # The ffmpeg drops of the take, fixed at Stop (None without ffmpeg): the real-time buffer, and the full ffmpeg queue.
        dropped_capture = self._rtbuf_take[0] if self._rtbuf_take is not None else None
        dropped_ffq = self._ffq_take
        proc_summary = self.processor.summary()
        no_drops = (
            read > 0
            and read == written
            and not gaps
            and dropped_proc == 0
            and dropped_rec == 0
            and dropped_stop == 0
            and not dropped_capture
            and not dropped_ffq
        )
        no_capture = read == 0
        requested = int(getattr(self, "_requested_fps", self.source.target_fps) or 30)
        measured = float(recorder_summary.get("measured_fps") or 0)
        if measured < settings.min_live_fps:
            measured = float(getattr(self.source, "actual_fps", 0) or 0)
        container = recorder_summary.get("container_fps", self.source.target_fps)
        tag = str(getattr(self.source, "device_tag", "") or "")
        r7_120_ok = bool(
            tag == "elgato"
            and no_drops
            and measured >= settings.elgato_120_min_fps
        )
        hdmi_not_120 = bool(tag == "elgato" and requested >= settings.high_rate_fps and measured < requested * 0.85)
        return {
            "station": self.station,
            "frames_read_by_camera": read,
            "frames_processed": self.processor.frames_processed,
            "frames_written": written,
            "sequence_gaps": gaps,
            "dropped_viewer_queue": self.camera_handler.viewer_queue.dropped_count,
            "dropped_processor_queue": dropped_proc,
            "dropped_recorder_queue": dropped_rec,
            # The frames still in the MP4 queue when the drain limit at Stop ended (not part of dropped_processor_queue).
            "dropped_at_stop": dropped_stop,
            # The ffmpeg real-time buffer (-rtbufsize) drops between Record and Stop, under the name that the validator reads.
            "dropped_capture_frames": dropped_capture,
            # The frames that the pipe reader removed from the full ffmpeg queue between Record and Stop.
            "dropped_ffmpeg_queue": dropped_ffq,
            "codec": proc_summary.get("codec") or recorder_summary.get("codec", ""),
            "fourcc": proc_summary.get("fourcc") or recorder_summary.get("fourcc", ""),
            "output_path": recorder_summary.get("output_path", ""),
            "width": self.source.width,
            "height": self.source.height,
            "target_fps": self.source.target_fps,
            "requested_fps": requested,
            "measured_fps": measured,
            "container_fps": container,
            "fps_corrected": recorder_summary.get("fps_corrected", False),
            "fps_mismatch": recorder_summary.get("fps_mismatch", False),
            "suggested_container_fps": recorder_summary.get(
                "suggested_container_fps", self.source.target_fps
            ),
            "slow_writes": recorder_summary.get("slow_writes", 0),
            "slow_encodes": proc_summary.get("slow_encodes", 0),
            "compression_stage": "processor",
            "bag_path": str(self._bag_written) if self._bag_written else "",
            "bag_recorded": bool(self._bag_written),
            "bag_dropped": 0,
            "bag_frames_written": 0,
            "no_frame_drops": no_drops,
            "no_capture": no_capture,
            "r7_120_ok": r7_120_ok,
            "hdmi_not_120hz": hdmi_not_120,
            "device_tag": tag,
        }

    def convert_container_fps(self) -> bool:
        """Optional remux to measured FPS. Safe to call from a worker thread."""
        if self.recorder is None:
            return False
        ok = self.recorder.convert_container_fps()
        if ok and self.output_path:
            report = self.report()
            if self.monitor_csv is not None:
                report_path = Path(self.monitor_csv).with_name(
                    f"{self.output_path.stem}.report.json"
                )
            else:
                report_path = self.output_path.with_suffix(".report.json")
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report["report_path"] = str(report_path)
            report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
            self.last_report = report
        return ok
