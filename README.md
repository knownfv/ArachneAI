# Arachne

Arachne is a Windows desktop assistant with an HTML interface hosted by
`pywebview` and a Python desktop bridge in `arachne.py`.

## Install and start

Use the Python interpreter configured for Arachne (the implementation was
validated with Python 3.14). From the project directory, install the desktop
runtime, Windows desktop-control dependencies, and local transcription engine,
then start Arachne:

```powershell
python -m pip install pywebview faster-whisper pyautogui pywinauto pillow
python arachne.py
```

The first local transcription may download the configured Whisper model. The
default is `small.en`; set `ARACHNE_WHISPER_MODEL` before starting Arachne to
choose another faster-whisper model. Transcription runs only on this PC through
the desktop Python bridge; audio is not sent to an external transcription
service. Click **Assistant → Voice**, allow microphone access, then stop the
recording. The transcript appears in the chat input for review before sending.
Browser-only use does not provide transcription; launch Arachne with
`python arachne.py`.

## Windows desktop control

Desktop control is separate from Playwright and is disabled by default. In
Arachne, open **Settings → Windows Desktop Control → Enable for this session**
and confirm the permission dialog. Desktop vision and action planning require
the local Ollama runtime and a vision-capable model. Install Ollama for Windows,
start it, and download the default model:

```powershell
ollama pull qwen2.5vl:3b
```

The default model can be changed with `ARACHNE_DESKTOP_VISION_MODEL` before
starting Arachne. Ollama must be listening on `127.0.0.1:11434`; desktop
screenshots and task history are sent only to that loopback service, never to
n8n or another remote model. The settings panel reports whether the runtime
and selected model are ready. A screen task uses Windows UI Automation for
named controls when available and PyAutoGUI for mouse/keyboard input. Scrolling
is limited and checked against a before/after screenshot. Arachne takes a fresh
observation between actions and stops after 30 actions, three consecutive
action failures, or five minutes.

The setting is not persisted; enabling it again is required after restarting
the app. Consequential actions (for example deleting, submitting, purchasing,
or shutting down) require a separate confirmation.
Use **Emergency stop** in the top bar, the chat **Stop** button, or move the
pointer to the upper-left screen corner to trigger PyAutoGUI's failsafe. Closing
the Arachne window also disables desktop control.

The existing Playwright route is retained for supported browser-specific tasks
(including the existing YouTube search/play helper); other visual desktop tasks
use the local model and guarded desktop controller. Playwright remains optional
and independent.

## Camera vision setup

Camera preview does not require a model endpoint. Arachne asks for camera
permission only after **Camera** is clicked. Frames stay in memory and are sent
to the backend only when **Analyze current frame** is clicked. The backend
forwards that selected frame and your prompt to Arachne's existing n8n
`screen_vision` workflow using the same webhook as the rest of the app. No
separate vision URL, model setting, or API key is required in Arachne. The
workflow must be active and return a text answer (for example, an `output`,
`answer`, or `text` field). Camera footage is not continuously sent or saved.

Camera and microphone access each require an explicit browser/device
permission. Use the visible controls to start and stop them. Leaving the
Assistant view or closing the page stops active media tracks.

## Tests

Run the focused voice and camera-backend tests with:

```powershell
python -m unittest discover -s tests -p test_voice_transcription.py -v
```

Run the desktop-control tests with:

```powershell
python -m unittest discover -s tests -p test_desktop_control.py -v
```
