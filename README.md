# tsl-recorder

The TSL recorder app: the Setup, Record, and Library pages in one window.

This version is the poc1 main app of `realsense-recorder` (commit `93df15b`, the `uv run poc1` app). The user interface uses PySide6 instead of tkinter. The camera, recording, and export code is the poc1 code. Only its import lines are changed.

## Run

```powershell
uv sync
uv run recorder
```

Options:

- `--slots N`: the number of camera slots at the start (2 or more). Default: the "Camera slots at start" setting (2).
- `--out-dir PATH`: the save folder. Default: the last Save folder, else `./recordings/deliverable1`.

## Settings

The Settings tab saves its values in `settings.json` in the project folder. Each station PC has its own file, so git does not track it.

- General: Station (Not set, Station A, Station B). Record writes it into each recording report as `station`.
- General: Camera slots at start (2 to 8). The change applies at the next start.
- Interface: Font size (8 to 24 pt, default 16). The change applies at once.
- Preview: one column for each camera type (RealSense, Elgato, Other). Other is a webcam, the OBS virtual camera, a RealSense opened as UVC, or the fake camera. The change applies at the next preview frame.
  - Preview fps (5, 10, 15, 30, 60, default 15).
  - Preview resolution (x1, x0.75, x0.5, x0.25 of the camera frame). Default: Elgato x0.5, RealSense x0.75, Other x1. The RealSense depth view uses the RealSense value.
  - The preview has no HUD text on the video. The camera values are in a table under the Setup preview and in the Camera group of each Record tile. An old `settings.json` with the removed HUD keys (`font_px`, `color`) still loads. The app ignores these keys and does not write them again.
- Recording: one column for each camera type (RealSense, Elgato, Other). A row has a list only for the camera types that use it. The defaults are the values of the code before this page. The note of each row says when a change applies (the next Start preview or the next Record).
  - MP4 queue (default 512 frames) and MP4 queue at the deep rate (default 4800 frames; also for the fake camera). The note shows the RAM of a full queue.
  - Deep rate from (default 60 fps).
  - Driver buffer (default 1 frame) and driver buffer at the deep rate (default 4 frames): Elgato and Other.
  - Elgato only: OBS-pin driver buffer (default 8 frames), ffmpeg input buffer (default 20M), ffmpeg frame queue (default 8 frames), .db3 queue (default 512 frames), .db3 JPEG quality (default 80), .db3 drain limit at Stop (default 25 s).
  - MP4 drain limit at Stop (default 60 s), MP4 codec (default Auto), system monitor interval (default 1000 ms).
  - A change on this page waits for the Apply button at the top of the page. The text next to Apply shows the count of the changes that wait. A reset of this page (or Reset all) also waits for Apply.
  - Apply saves the changes. If a change applies at the next Start preview, Apply stops all running previews, and the status bar tells you to start them again.
  - Apply is off while a preview starts or a recording runs.
  - The changes that wait are not saved. If you close the app before Apply, they are lost.
- The header line has the app name, the tabs, the camera count, and the build id.
- The Record tab has a top row: the Topic box (the name of the save folder), the Sentence field with − and +, the take length, and the Record, Stop and "Discard take" buttons.
- Under the top row, the message line shows the status text and then the automatic Record check, with the Last report and Open save folder buttons at the right. A text with more lines shows as one line, and a long text wraps. The status bar under the pages is hidden on the Record tab.
  - The Record check is red, with Record off, when two or more 1920x1080 cameras at 90 fps or more are armed.
  - The Record check is amber, with Record on, when an Elgato asked for 90 fps or more but delivers less than 85 % of it (the HDMI signal is not 1080p120).
- The Record tab has a Sentence field before the Record button: a plain number (0 to 999999, no leading zero), or empty.
  - With a number, the file names of each camera start with `<number>-<prefix>`, for example `12-m_<date>_<time>.mp4`. Empty: the file names start with the prefix only.
  - The − and + buttons change the number. + on an empty field gives 1, and − stops at 0.
  - The header of each camera tile shows the camera and the start of its file name, for example `Camera 1` and `12-m`: of the next take, or of the running take while Record runs.
  - After a successful save, the number goes up by 1. A successful save: each camera of the take has frames and its MP4 file, and no checked .bag is missing. A take with frame drops counts as saved.
  - If the save folder already has an MP4 that starts with `<number>-<prefix>_` for an armed camera, Record asks "Record sentence N again?" and lists those MP4 files. No is the default button, so Enter does not record. No cancels the Record. A discarded take is in `<save folder>_discarded`, so it does not count.
  - The field and its buttons are off while Record runs. `settings.json` keeps the number. A reset on the Settings tab does not change it.
- The Record tab has a "Discard take" button next to Stop, for a take that is not good (a wrong sign, or another problem).
  - During Record, it stops the take at once. It does not wait for the MP4 drain or the .db3 drain, and it does not fix the MP4 fps.
  - After a save, it is on until the next Record. During the normal Stop and save, it is off.
  - It moves each file and folder of the take, also the files in `meta/`, to the folder `<save folder>_discarded` next to the save folder. The validator reads all subfolders of a folder, so this folder is not in the save folder. A save folder at a drive root (for example `E:\`) cannot use Discard.
  - The sentence number goes back to the number of the discarded take, so the next Record redoes the same sentence.
  - It does not ask first. The files stay in `<save folder>_discarded` until you delete them.
  - The Last take group of each camera of the take shows the gray result "Discarded" and the text "files in _discarded". The header badge shows Ready.
- The Record tab shows the length of the take before the Record button (mm:ss). It counts in red while Record runs. At Stop, it stops and stays in gray until the next Record.
- The Record tab shows one tile for each camera. The tile header has the camera, the start of the file name of the take, a badge, and a detail text. Under the header are 3 groups: Queues, Camera, and Last take. Under the groups is the video.
  - The header badge shows the camera now. Gray: Preview off, Not armed. Green: Ready, also after a save or a Discard. Red: Recording. Amber: Starting, Stopping, Draining MP4, Finishing .db3, Saving, Fixing fps. Dark red: Failed.
  - The groups are side by side, in this order, when the tile is wide enough. Else, the Queues group is over the Camera group, and the Last take group is next to them. The layout changes only when the tile size changes.
  - The video shows the whole frame with no crop. The app draws a tile again only for a new frame or a new tile size.
- The Queues group is a table with the columns Queue, Fill, In queue, and Dropped. It always has 5 rows, in the order of the frames: Real-time buffer, ffmpeg queue, MP4 queue, .db3 queue, Recorder queue.
  - A row of a queue that the camera does not use has gray text across the Fill, In queue and Dropped columns: "not used by this camera". The .db3 queue of a RealSense with "Also save bag with MP4" shows "the SDK writes the .db3: no count", because the app cannot read the queue of the RealSense SDK .db3 writer. With no preview, each row shows "—".
  - A fill bar is green below half full, amber below 90 %, and red from 90 %.
  - Real-time buffer: the ffmpeg `-rtbufsize` buffer. It has no fill bar, because ffmpeg writes a line only when the buffer drops a frame. The row shows the count of these drops and the fill at the last drop. The count starts at Record and stops at Stop. Before the first take, it counts from the preview start. These drops are part of "Dropped frames" in the Last take group. The report has them as `dropped_capture_frames`, the name that the validator reads.
  - ffmpeg queue: the frames between the ffmpeg pipe reader and the capture thread. The capture thread takes them in order, the oldest first, so a short stall of the capture thread loses no frame. When the queue is full, the pipe reader removes the oldest frame and counts it. The row shows this count, from Record to Stop (before the first take, from the preview start). The report has it as `dropped_ffmpeg_queue`. It is part of "Dropped frames" in the Last take group. Without ffmpeg, both report fields are `null`.
  - MP4 queue, "at Stop": the frames still in the queue when the MP4 drain limit at Stop ends. Stop deletes them. The Dropped column shows this count after the queue drops, for example `0 + 12 at Stop`. The report has it as `dropped_at_stop`, and the queue drops as `dropped_processor_queue`. Both counts are part of "Dropped frames" in the Last take group.
  - Draining MP4: the detail text in the tile header shows the frames left in the MP4 queue and the seconds left of the MP4 drain limit at Stop.
- The Camera group shows the values that the HUD showed on the video before: Device tag, Mode, Camera rate (the measured rate), File stamp (the fps in the MP4 file), Capture and Pipe (the ffmpeg path of an Elgato, else "—"), Preview rate, and Warning.
- The Last take group shows the take name and its result: Saved (green), Saved with drops (orange), Failed (dark red), or Discarded (gray). While Record runs, it shows the take before. Its rows come from the report of the take. A problem value is bold amber.
  - Video codec: amber when the file is MPEG-4 (mp4v) but the MP4 codec setting asked for another codec.
  - Frames read, Frames encoded, Frames in MP4: the report fields `frames_read_by_camera`, `frames_processed`, and `frames_written`.
  - Dropped frames: the total of all drop counts (`dropped_capture_frames`, `dropped_ffmpeg_queue`, `dropped_processor_queue`, `dropped_at_stop`, `dropped_recorder_queue`, `bag_dropped`). Amber above 0.
  - Missing frames: the frame numbers that the capture thread gave but the MP4 writer never got (from `sequence_gaps`). Amber above 0.
  - Slow encodes: the slow MP4 encodes of all encoded frames, for example `0 of 840`. Amber above 0.
  - MP4 fps fix: "not needed", "done" with the new fps, or "needed" with the suggested fps (amber).
- RealSense: each take also writes `meta/<name>_frames.csv`, with one row for each MP4 frame in the MP4 order: `mp4_frame` (the frame index in the MP4), `barcode_seq` (the barcode in the frame), and `camera_frame_number` (the RealSense SDK frame number of the image). The .db3 has the same SDK frame numbers, so the file matches each MP4 frame to its .db3 frame.
- Each page has a "Reset this page to defaults" button, and "Reset all settings to defaults" is under the list of pages. Each button asks first. A reset does not change the Save folder.
- The Save folder on the Setup tab is also saved when it changes.
- The Setup tab: each preview takes the free height of the window (260 px or more), and shows the whole frame with no crop. A table under the preview shows the camera values of the Camera group. The text next to the Start preview and Stop preview buttons shows only a problem: an error of the camera, or an Elgato that delivers less than 85 % of its high rate.
- The status bar: after Start preview, the preview count updates when the frames arrive. A Library message (the file count, the file that plays) shows only on the Library tab.
- If `settings.json` has a bad value, the app starts with the default settings and shows the bad key. The next change on the Settings tab replaces the file.

`src/recorder/config.py` holds all the settings in one object, `settings`. Each module reads `settings.<name>`.

- The fields (`font_size`, `save_folder`, `camera_slots`, `station`, `sentence_number`, `preview_elgato`, `preview_realsense`, `preview_other`, `recording_realsense`, `recording_elgato`, `recording_other`) come from `settings.json`.
- The fixed values (for example `high_rate_fps`, `ui_tick_ms`, `uvc_preset_modes`) are in git, so both stations use the same values. `settings.json` cannot change them.

## How to use tab

The How to use tab shows the steps, the multi-camera rules, the notes about "Also save bag with MP4", the Library steps, and the notes about the files. These texts were on the Setup tab, on the Record tab, on the Library tab, and in each camera card. Each hint is on one line only.

## Layout

- `src/recorder/gui.py`: the main window (Setup, Record, and Library pages).
- `src/recorder/config.py`: the settings and the fixed values.
- `src/recorder/cards.py`: the camera card on the Setup page.
- `src/recorder/record_tile.py`: the camera tile on the Record page.
- `src/recorder/library.py`: the Library page (browse, play, and export to MP4).
- `src/recorder/review.py`: the review prompt after a recording is saved.
- `src/recorder/theme.py`: the colors and the shared widget helpers.
- `src/recorder/ui_bridge.py`: runs a function on the Qt UI thread from a worker thread.
- All other files in `src/recorder/` are the poc1 modules.
