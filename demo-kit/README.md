# Demo recording kit (made against `wallet-ledger` @ 6d4356a)

Records a silent, captioned demo of the wallet API with Playwright and ffmpeg. Every request is real and goes to the running stack.

- `server.py` serves `demo.html` on :8100 and passes `/api/*` through to `http://localhost:8000` unchanged, so the page is same-origin and needs no CORS.
- `demo.html` holds the steps. Each step shows a title and a one-line caption, the request in curl style, then the real status, the key headers and the JSON.
- `record.js` records the page at 1280x720 with Playwright `recordVideo` into `raw_video/`. Convert the output with:
  `ffmpeg -i raw_video/*.webm -c:v libx264 -pix_fmt yuv420p demo.mp4`
- `make_cues.py` builds the step and timestamp cue sheet from the run log.
- `demo_flow_silent_6d4356a.mp4` (2:57) and `cue_sheet_from_6d4356a.md` are the old take, recorded against the old code.

To use it against the final code, update the steps in `demo.html`:
- use the brief's endpoint paths;
- poll `GET /admin/reconciliation/runs/{id}` after the 202;
- relabel the title card.
