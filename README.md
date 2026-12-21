# PeakCuts Clip Hunter

Local, unlimited VOD clip finder and 9:16 split-screen formatter for Twitch VODs and YouTube videos.
Runs entirely on your Windows PC at http://localhost:5000 - no accounts, no API keys, no caps.

## Folder structure

```
PeakCuts/
├── app.py
├── requirements.txt
├── setup.bat
├── run.bat
├── ffmpeg.exe                  <- you add this (required)
├── TwitchDownloaderCLI.exe     <- you add this (Twitch chat analysis only)
├── presets.json                <- per-streamer TOP/BOTTOM crop layouts (created automatically)
├── templates/
│   └── index.html
├── exports/                    <- created automatically
│   └── <channel>_<date>/
│       ├── raw/                01_01h24m15s_hype96_raw.mp4
│       └── shorts_9x16/        01_01h24m15s_hype96_9x16.mp4
└── cache/
    ├── scan_<platform>_<id>.json  <- saved scan per VOD (moments, timeline, clipped-clip records)
    ├── chat_<id>.json             <- cached Twitch chat logs (safe to delete)
    ├── detect/                    <- last frame used for webcam detection (safe to delete)
    ├── sources/                   <- footage kept so clips can be edited without downloading (max 8 GB)
    ├── uploads/                   <- copies of videos you uploaded (safe to delete)
    └── clips_index.json           <- how each exported clip was made (times, link, layout)
```

## Updating

Double-click **update.bat**. It downloads the latest version from https://github.com/Xerix35/peakcuts, backs up the
files it replaces into `backups/`, installs new Python packages when needed, and never touches your exports, saved
scans, presets, venv or the .exe tools. Then restart `run.bat` and press Ctrl + F5 in the browser.

## Setup (about 2 minutes)

1. Install **Python 3.9+** from https://www.python.org/downloads/ (tick "Add python.exe to PATH").
2. Put all files in one folder, keeping `index.html` inside a `templates` subfolder.
3. **FFmpeg** (required): download `ffmpeg-release-essentials.zip` from https://www.gyan.dev/ffmpeg/builds/,
   unzip, and copy `bin\ffmpeg.exe` next to `app.py`. (Or run `winget install Gyan.FFmpeg`.)
4. **TwitchDownloaderCLI** (only for Twitch): download `TwitchDownloaderCLI-...-Windows-x64.zip` from
   https://github.com/lay295/TwitchDownloader/releases and copy `TwitchDownloaderCLI.exe` next to `app.py`.
5. Double-click **setup.bat** (once).
6. Double-click **run.bat** - Chrome opens on http://localhost:5000.

The header pills show whether FFmpeg, yt-dlp and TwitchDownloaderCLI are detected. Click a red pill for help.
You can add the tools while the app is running; no restart is needed.

## How it works

- **Twitch**: chat is downloaded with TwitchDownloaderCLI, scored in rolling 10-second windows
  (messages vs. the stream average, boosted by hype words/emotes), spikes within 20 s are merged,
  and the top moments are shown with the chat that caused them. Chat logs are cached in `cache/`.
- **YouTube**: the "Most Replayed" heatmap peaks are ranked; timestamps viewers wrote in top comments boost
  and refine them. Videos without heatmap data are reported cleanly in the UI.
- **Cutting**: only the selected section is downloaded (`yt-dlp --download-sections` equivalent, frame-accurate),
  then re-encoded with FFmpeg (`libx264` CRF 17 + `aac`).
- **9:16**: 1080x1920, cam crop on top, gameplay crop on the bottom, optional hook title kept inside the
  safe area (clear of the right-side icons and bottom caption zone).
- Export folders use the VOD's upload date when known, otherwise today's date.

## Your own video (upload)

The **Your own video** panel takes a video file from your PC (drag & drop or *Choose video file*; mp4, mov, mkv,
webm, avi, ...). PeakCuts copies it into `cache/uploads/` (your original is never touched), shows it in a player and
auto-detects the webcam (boxed or green-screen) about a third into the clip - or press **Auto-Detect Cam** at the
position you paused on. Trim with Start / End (or the *here* buttons), pick **Short / 16:9 original / Both** and the
short size, then **Render**. Files go to `exports/My_Uploads/` and show up in My Clips, where they can be edited
without any download. *Recent uploads* re-opens earlier uploads; the trash button deletes only PeakCuts' copy.

## Short sizes

**Short size** in the 9:16 settings (and in the upload panel) picks the split-screen format for every export:
**9:16** (1080x1920, TikTok / Reels / Shorts), **4:5** (1080x1350, Instagram / Facebook feed) or **1:1**
(1080x1080). Files go to `shorts_9x16/`, `shorts_4x5/` or `shorts_1x1/`. Switching it refits the cam's top zone
and the gameplay crop; 16:9 original is always available as the raw format.

## Quick Clip (any link + timestamp)

Under the scan controls: paste a Twitch VOD or YouTube link and type a timestamp. With no End, the clip runs from the
Pre-Peak Buffer before to the Post-Peak Buffer after it; with an End you get exactly that range (up to 10 minutes).
**Instant Preview** plays it with no download (nudge the times there), **Clip & Render** cuts just that part as
9:16, raw 16:9 or both, saved as `quick_<start>-<end>_9x16.mp4` / `_raw.mp4` in the streamer's exports folder.
The 9:16 layout uses that streamer's saved preset, else your current layout for the same streamer, else the
webcam is auto-detected at that moment.

## My Clips + editing exported clips

**My Clips** (bottom of the page) lists every clip in `exports/`. **Edit** (also on clip cards, Quick Clip results
and in the preview player) opens the editor: watch the clip, change Start / End (or press *here* to use the video
position), switch **9:16 / 16:9 / Both**, use the clip's own layout or the one currently set on the page, and add
a hook title. **Render edit** saves a new file; tick **Replace** to move the old file into `exports/_old/`.

Edits re-render from footage already on your PC: clips keep their downloaded footage in `cache/sources/`
(oldest files are removed above 8 GB), and a raw 16:9 copy works too. Times outside that footage download just
that part again. Clips made before this version: 16:9 clips can be re-rendered into any format, 9:16-only clips
can be trimmed (re-cut them once to change their format).

## Formats per clip

Each clip card has **9:16 / 16:9 / Both** buttons. Cards follow the global format until you pick one;
**Set all clips to** above the list switches every clip at once. Batch Export renders each clip in its own format.

## Instant Preview (zero download)

Every moment card has an **Instant Preview** button. It opens the Twitch (or YouTube) player in a modal, jumped to that
card's current Start time (including your -2s / +2s nudges). Nothing is downloaded and nothing is saved. The modal shows
Start -> End and the clip length, lets you nudge again, and has **Cut & Render 9:16** (renders that clip as a vertical
short right away) and **Close** (removes the player so audio stops immediately). The Twitch embed only works when the app
is opened as `http://localhost:5000` (what run.bat does). Sub-only VODs may refuse to play in the embed: use
**Open on site**.

## Webcam auto-detection and per-streamer presets

**Auto-Detect Cam** (next to the layout presets, in the TOP ZONE controls, and inside Instant Preview) grabs 5 frames
0.8 s apart at the top hype moment (or the moment you're previewing) and analyses them with OpenCV:

1. **Face anchor.** It finds the streamer's face and ignores small faces or faces that move around in gameplay.
2. **Boxed cam.** It looks for a webcam rectangle whose border lines stay put in all 5 frames and run unbroken, including
   right above the head and right under the face/torso. A gameplay line behind a green-screen streamer is hidden by
   their body there, so it is rejected. It snaps to the **outer edges of the whole webcam box**.
3. **Green-screen cam.** With no border, it cuts the streamer out of the gameplay with OpenCV GrabCut (hair,
   headphones, shoulders, body) in 3 frames and crops to that silhouette. Only as much gameplay is included as the
   keyed cam itself shows. Where the streamer is cut by a straight line (top of the head cut flat, a shoulder
   cut vertically), that line is the camera image's edge and the crop snaps exactly to it. If the body runs into the bottom of the screen, the crop goes to the bottom. The box is
   never slid into gameplay.

The **TOP ZONE height (split) is set from the cam's shape**, so the whole cam fits at full width. **Fit whole cam**
(default) never cuts the cam. If the split limit (25–60 %) prevents a perfect fit, the leftover space gets a blurred
copy of the cam. **Fill (crop)** fills the zone and may cut the cam's edges. The gameplay crop is slid away from the
cam where possible, keeping the screen centre inside it.

**View detection** (or clicking the small crop preview) opens the analysed frame with the cam box (violet), the
silhouette (cyan), the face (yellow) and the gameplay crop (green) drawn on it.

Detection runs automatically after a scan when there is no saved preset for that streamer (the result is remembered
for that VOD). Presets and stored detections made by the older face-only detector are re-detected automatically.
**Save Preset**, or exporting any 9:16 clip, stores the TOP + BOTTOM crops and the split in
`presets.json` under that streamer's channel. Every later VOD from that streamer loads the preset automatically,
and no detection runs.

OpenCV is installed by setup.bat (`opencv-python-headless` 4.x, which includes the face-detector file). After
updating, run **setup.bat** once more.

## Max Clips to Find

Type any number from 1 to 200 (or use the 10 / 25 / 50 / 100 buttons). Peaks closer than 20 s are merged,
so a short VOD or range can have fewer distinct moments than you ask for; PeakCuts then says how many it found.
Asking for more clips than a saved scan holds re-scans automatically; asking for fewer just shows the top ones.

## Scan range, saved scans and "Saved" moments

- **Scan From / Scan To** (HH:MM:SS or MM:SS; `1h25m30s` and plain seconds also work). Leave either or both blank for the
  start / end of the VOD. **Reset Range** clears both. Twitch chat and YouTube heatmap / comments are filtered to the
  window *before* the baseline speed and the peaks are calculated.
- Every finished scan is saved to `cache/scan_<platform>_<videoid>.json` (one file per VOD, holding the latest scan).
  Scanning the same VOD and range again, or refreshing the page, loads it instantly. Tick **Force rescan** to analyse
  it again. A different Scan From / To always rescans. **Saved scans** + **Load Saved Scan** reloads any past VOD.
  Scans saved by the previous version in `scans/` are copied into `cache/` on start (the old files are kept).
- Each exported clip is recorded in that JSON (moment index, timestamp, export mode, output file paths). When a scan is
  loaded or run, the app also checks the VOD's folder in `exports/` for files named like
  `01_01h24m15s_hype96_9x16.mp4`, so older clips are recognised too. Moments with an existing clip show a **SAVED**
  badge with **Preview**, **Open** (your default video player) and **Show in folder** buttons.
- Exports never overwrite or delete anything: cutting the same moment again saves `..._v2.mp4`, `..._v3.mp4`, and so on.

## Troubleshooting

- **Something failed?** The console window that `run.bat` opened prints the full Python traceback, the complete yt-dlp
  output, and the exact FFmpeg command plus its stderr. Copy that text when asking for help.

- **YouTube errors / "Sign in to confirm" / signature problems**: update yt-dlp:
  `venv\Scripts\python -m pip install -U "yt-dlp[default]"`. Recent yt-dlp versions may also want a JavaScript
  runtime such as Deno for YouTube (`winget install DenoLand.Deno`).
- **Heatmap on long VODs is coarse** (~100 segments), so peaks are approximate; comment timestamps snap them when available.
- **Hook title shows no font / odd font**: drop any `.ttf` file named `font.ttf` next to `app.py`.
- **Sub-only or deleted Twitch VODs** can't be scanned.
