# car-edit: music-synced car photo edit

`make_edit.py` analyses a song and builds a vertical (9:16) video from car photos:

| In the music | In the video |
|---|---|
| kick / 808 bass hits | zoom punch, camera shake, brightness pump |
| snares / claps | RGB split, glitch hits, whip transitions |
| hi-hats / treble | glow (bloom), small jitter |
| build-up | faster and faster cuts, slow push-in, strobe on the last 2 beats |
| drop | white flash + zoom blur, heavy shake, 1–2 beat cuts |
| calm parts | long slow pans, blue-only colour grade, crossfades |

```bash
pip install numpy scipy librosa opencv-python-headless soundfile
python3 make_edit.py song.mp3 input/*.jpg --shots shots.json -o out/edit.mp4
#   --length 30     clip length, built around the biggest drop (default 30 s)
#   --full          whole song
#   --start 42      force the clip start
#   --landscape     16:9 instead of 9:16
#   --scale 0.5     quick low-res preview
```

`shots.json` holds the hand-picked camera moves (logo, headlights, windows…) per photo file name.
A `*.timeline.json` next to the output lists the detected tempo, drops, sections and every cut.
