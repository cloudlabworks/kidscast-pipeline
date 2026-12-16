# KidsCast Pipeline

A local production prototype for short educational episodes. It validates a script, renders speech and captions, assembles a video, and checks for an adult's review before export. This is the source-only release of the Kiroween Firefly Deploy Factory prototype, not a competition submission or a hosted app.

## Try the example

Use Python 3.9 or newer. The visual pipeline requires Pillow, ffmpeg and ffprobe. Speech rendering uses macOS `say` and `afconvert` with installed system voices. No cloud account or model download is required.

```sh
python3 -m pip install Pillow
python3 -m unittest discover -s tests -v
python3 -m kidscast create firefly-demo
python3 -m kidscast render firefly-demo
python3 -m kidscast frames firefly-demo
python3 -m kidscast edit firefly-demo
python3 -m kidscast gate firefly-demo
```

Open the private review link printed in the terminal. Watch the episode and approve it only if it passes your own review. Then run `python3 -m kidscast export firefly-demo`. The local gate binds approval to the reviewed content. It is not identity authentication or a sandbox, and it does not verify factual accuracy or age suitability. Keep generated runtime files private.

The repository includes only source, tests and a fictional firefly script and shot list. It ships no recordings, voice assets, video, runtime files or personal data. The tests use synthetic audio and disposable directories. The fixture cites the U.S. National Park Service; it is not published as a reviewed lesson.

Kiro helped write the original development specifications; OpenClaw coding assistants implemented the prototype. The specifications and contest materials are not bundled. See [MIT License](LICENSE).
