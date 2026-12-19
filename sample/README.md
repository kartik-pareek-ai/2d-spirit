# Sample fixture

`sample/sample.mp4` is a tiny 1.0 second synthetic clip used by the end-to-end
test and by manual `--source sample` dry runs. It is not a viral video.

- Video: 144x256 (portrait 9:16), 24 fps, H.264, `testsrc2` colour test pattern.
- Audio: AAC, 48 kHz stereo, synthetic tone mixture (220/440/880 Hz) with a slow
  amplitude modulation. The tone is distinctive so the end-to-end test can prove
  the final video carries the original audio window.
- Duration: 1.0 s, so the pipeline uses the whole clip (no 50-55 s window is
  needed) and runs 24 animation frames at 24 fps.
- Size: about 18 KB, kept small so it is cheap to store in git and quick to
  animate in CI.

It was generated locally with ffmpeg:

```bash
ffmpeg -y -f lavfi -i "testsrc2=size=144x256:rate=24:duration=1.0,eq=saturation=1.25:contrast=1.05" \
  -f lavfi -i "aevalsrc=exprs='(0.30*sin(2*PI*220*t)+0.20*sin(2*PI*440*t)+0.10*sin(2*PI*880*t))*(0.65+0.35*sin(2*PI*2*t))':s=48000:d=1.0" \
  -c:v libx264 -preset veryslow -crf 34 -pix_fmt yuv420p -r 24 \
  -c:a aac -b:a 64k -ar 48000 -ac 2 -t 1.0 -movflags +faststart sample/sample.mp4
```

The fixture is small on purpose. The full pipeline (audio analysis, window
selection, crop/scale, real AnimeGANv3 inference, mux, quality gate, dry-run
uploads) still runs exactly as it does for a real clip.
