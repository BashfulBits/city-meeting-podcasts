"""scripts/embedded_chapters_test_feed.py renders served MP3s into a static test site."""

import json

from citypods.records import episode_to_record
from scripts import embedded_chapters_test_feed as tf
from tests.test_embedded_chapters import _city, _episode, _served


def test_write_site_renders_feed_chapters_and_marks_test(tmp_path):
    ep = _served(tmp_path)
    out = tmp_path / "site"
    (out / _city().slug).mkdir(parents=True)
    (out / _city().slug / "artwork.jpg").write_bytes(b"\xff\xd8art")  # skip the network fetch
    feed = tf.write_site(_city(), [ep], "https://test.example", out, "https://site.example")
    xml = feed.read_text()
    assert f'url="{ep.embedded_audio["url"]}" type="audio/mpeg"' in xml
    assert "[TEST] City Council Regular Meeting" in xml and "[TEST] Testville Council" in xml
    chapters_link = f"https://test.example/{_city().slug}/chapters/{ep.uid}.json"
    assert chapters_link in xml
    doc = json.loads((out / _city().slug / "chapters" / f"{ep.uid}.json").read_text())
    assert doc["chapters"] and doc["chapters"][0]["startTime"] == 0


def test_served_episodes_keeps_only_episodes_with_an_mp3(tmp_path):
    served = _served(tmp_path)
    plain = _episode("plain")
    state = tmp_path / "state"
    src = state / "sources" / "testville"
    src.mkdir(parents=True)
    records = {e.uid: episode_to_record(e) for e in (served, plain)}
    (src / "episodes.json").write_text(json.dumps({"episodes": records}))
    assert [e.uid for e in tf.served_episodes(state, "testville")] == [served.uid]
