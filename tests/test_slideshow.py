"""TikTok photo posts with music become one video (_make_slideshow)."""
import json
import shutil
import subprocess

import pytest

import downloader as d


@pytest.mark.parametrize("n, order, total", [
    (1, [0], 6.0),
    (2, [0, 1], 10.0),
    (3, [0, 1, 2], 10.0),
    (4, [0, 1, 2, 3], 40 / 3),
    (5, [0, 1, 2, 3, 4], 50 / 3),
])
def test_slots(n, order, total):
    slots = d._slideshow_slots(n)
    assert [i for i, _ in slots] == order
    assert sum(sec for _, sec in slots) == pytest.approx(total)


@pytest.mark.parametrize("size, canvas", [
    ((1080, 1440), (1080, 1440)),
    ((1701, 2149), (1518, 1920)),
    ((4000, 1000), (1920, 480)),
])
def test_canvas_is_capped_and_even(size, canvas):
    assert d._slideshow_canvas(size) == canvas


def _photo(path, *, audio=False):
    return d.MediaItem(path=str(path), is_video=False, is_audio=audio)


def _download(monkeypatch, tmp_path, config, names, slideshow):
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    monkeypatch.setattr(d, "_resolve_share_link", lambda u: u)
    monkeypatch.setattr(d, "_extract_info", lambda opts, url: {"id": "p"})
    monkeypatch.setattr(d, "_make_slideshow", slideshow)
    return d._download_blocking("https://www.tiktok.com/@u/photo/1", config(), str(tmp_path))


def test_photos_with_music_become_one_video(monkeypatch, tmp_path, config):
    calls = []

    def fake(photos, music, work_dir):
        calls.append(([p.path.rsplit("/", 1)[1] for p in photos], music.path.rsplit("/", 1)[1]))
        out = tmp_path / "slideshow.mp4"
        out.write_bytes(b"video")
        return d.MediaItem(path=str(out), is_video=True, duration=10)

    result = _download(monkeypatch, tmp_path, config,
                       ["001-1.jpeg", "002-2.jpeg", "003-music.mp3"], fake)
    assert calls == [(["001-1.jpeg", "002-2.jpeg"], "003-music.mp3")]
    assert [(i.path.rsplit("/", 1)[1], i.is_video) for i in result.items] == [
        ("slideshow.mp4", True)]


def test_failed_slideshow_sends_photos_and_music_apart(monkeypatch, tmp_path, config):
    result = _download(monkeypatch, tmp_path, config,
                       ["001-1.jpeg", "002-music.mp3"], lambda *a: None)
    assert [(i.is_video, i.is_audio) for i in result.items] == [(False, False), (False, True)]


def test_photos_without_music_stay_photos(monkeypatch, tmp_path, config):
    def fail(*a):
        raise AssertionError("no slideshow without music")

    result = _download(monkeypatch, tmp_path, config, ["001-1.jpeg", "002-2.jpeg"], fail)
    assert len(result.items) == 2


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_real_slideshow(tmp_path):
    def run(*args):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)

    run("-f", "lavfi", "-i", "color=red:s=640x800", "-frames:v", "1", str(tmp_path / "a.jpg"))
    run("-f", "lavfi", "-i", "color=blue:s=600x800", "-frames:v", "1", str(tmp_path / "b.png"))
    # Music shorter than the video: it loops.
    run("-f", "lavfi", "-i", "sine=d=4", str(tmp_path / "m.mp3"))

    item = d._make_slideshow([_photo(tmp_path / "a.jpg"), _photo(tmp_path / "b.png")],
                             _photo(tmp_path / "m.mp3", audio=True), str(tmp_path))
    assert item and item.is_video and (item.width, item.height, item.duration) == (640, 800, 10)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,duration",
         "-of", "json", item.path], capture_output=True, text=True, check=True).stdout)
    assert [s["codec_name"] for s in probe["streams"]] == ["h264", "aac"]
    for stream in probe["streams"]:
        assert float(stream["duration"]) == pytest.approx(10, abs=0.05)

    # 5 s each: red, then blue, swiping left from 5.0 to 5.3 s.
    def pixel(at, x=320):
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", str(at), "-i", item.path, "-frames:v", "1",
             "-vf", f"crop=2:2:{x}:400,scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, check=True).stdout
        return max(range(3), key=lambda c: raw[c])

    assert [pixel(t) for t in (1, 4.9, 5.4, 9)] == [0, 0, 2, 2]
    # The swipe runs at full frame rate; the still stretches don't.
    frames = [float(t) for t in subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "frame=pts_time",
         "-of", "csv=p=0", item.path], capture_output=True, text=True, check=True).stdout.split()]
    assert sum(5.0 <= t < 5.3 for t in frames) >= 17
    assert len(frames) < 90
    assert max(b - a for a, b in zip(frames, frames[1:])) <= 0.55
    assert frames[-1] == pytest.approx(10 - 1 / 60, abs=0.005)
    # Mid-swipe the old photo is on the left, the new one on the right.
    assert (pixel(5.15, x=40), pixel(5.15, x=600)) == (0, 2)


def test_swipe_keeps_photo_times():
    graph, total = d._slideshow_filter(d._slideshow_slots(3))
    assert total == pytest.approx(10)
    assert "trim=duration=3.633[s0]" in graph and "trim=duration=3.333[s2]" in graph
    assert "offset=3.333[x1]" in graph and "offset=6.667[x2]" in graph
    assert graph.count("slideleft:duration=0.3") == 2
    assert "between(t,3.332,3.634)" in graph and "between(t,6.666,6.968)" in graph


def test_one_photo_has_no_swipe():
    graph, total = d._slideshow_filter(d._slideshow_slots(1))
    assert total == 6 and "xfade" not in graph
