#!/usr/bin/env python
"""Build a throwaway podcast feed of chaptered MP3s for podcast-app checks (review/62 §13.5).

While serving is off (``reference_chapter_overlays_enabled`` unset), production stores chaptered
MP3s (``ep.embedded_audio``) but no feed points at them. This renders a small feed of episodes that
have one, with the production renderer and ``embedded_chapters=True``, so apps see exactly what
step (f) would serve: the ``audio/mpeg`` enclosure on the production CDN, the chapters JSON from
the stored plan and the agenda TOC in the notes.

Read-only against production: it downloads only ``state/sources/<key>/episodes.json`` for the
sources asked for (or each source's own city artwork from the public site). It writes a static
site to ``--out``:

    <out>/<slug>/audio_feed.xml
    <out>/<slug>/chapters/<uid>.json
    <out>/<slug>/artwork.jpg

Host ``<out>`` anywhere that serves ``.xml``/``.json`` with the right content types (e.g. a
throwaway Cloudflare Worker with static assets), with ``--base-url`` set to that host. Every
episode title is prefixed ``[TEST]`` and the feed title says it is a test feed.

Usage:
    PYTHONPATH=. python scripts/embedded_chapters_test_feed.py \\
        --base-url https://cp-mp3-test.example.workers.dev --out /tmp/cp-mp3-test --limit 5
    # restrict to particular sources (default: every source, which pulls every episodes.json)
    ... --source fe4d235eef5a --source b6f44ce9e366
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
from dataclasses import replace
from pathlib import Path

from citypods import embedded_chapters as embedded
from citypods.config import load_city_configs, load_site_config
from citypods.feeds import build_rss, chapters_json
from citypods.records import load_records, record_to_episode, records_path, source_key
from citypods.state import resolve_state_dir
from citypods.statesync import STATE_PREFIX
from citypods.storage import make_storage


def pull_sources(storage, state_dir: Path, keys: list[str]) -> list[str]:
    """Download each source's episodes.json; return the keys that were found."""
    found = []
    for key in sorted(set(keys)):
        if storage.get_file(
            f"{STATE_PREFIX}/sources/{key}/episodes.json", records_path(state_dir, key)
        ):
            found.append(key)
    return found


def served_episodes(state_dir: Path, key: str) -> list:
    """Episodes of one source that have a servable chaptered MP3, newest first."""
    eps = [record_to_episode(rec) for rec in load_records(state_dir, key).values()]
    eps = [ep for ep in eps if embedded.served_plan(ep)]
    return sorted(eps, key=lambda ep: ep.published, reverse=True)


def write_site(city, episodes: list, base_url: str, out: Path, site_url: str) -> Path:
    test_city = replace(
        city,
        podcast_title=f"[TEST] {city.podcast_title} (chaptered MP3 check)",
        max_episodes=max(city.max_episodes, len(episodes)),
    )
    test_eps = [replace(ep, title=f"[TEST] {ep.title}") for ep in episodes]
    city_dir = out / city.slug
    (city_dir / "chapters").mkdir(parents=True, exist_ok=True)
    feed = build_rss(
        test_city, test_eps, "audio", base_url, meeting_pages=False, embedded_chapters=True
    )
    (city_dir / "audio_feed.xml").write_text(feed)
    for ep in test_eps:
        (city_dir / "chapters" / f"{ep.uid}.json").write_text(
            chapters_json(ep, embedded_chapters=True)
        )
    art = city_dir / "artwork.jpg"
    if not art.exists():
        try:
            with urllib.request.urlopen(f"{site_url}/{city.slug}/artwork.jpg", timeout=30) as r:
                art.write_bytes(r.read())
        except OSError as exc:
            print(f"warning: {city.slug}: no artwork ({exc})", file=sys.stderr)
    return city_dir / "audio_feed.xml"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="where --out will be hosted")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--limit", type=int, default=5, help="episodes per feed")
    parser.add_argument("--max-feeds", type=int, default=3)
    parser.add_argument("--site-config", default="config/site_config.yml")
    parser.add_argument("--config-dir", default="config")
    parser.add_argument("--output-dir", default="docs")
    args = parser.parse_args(argv)

    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    by_key = {source_key(city): city for city in cities}
    storage = make_storage(site_config, "https://example.invalid", args.output_dir)
    if storage is None:
        print("needs a configured storage backend (B2 credentials)", file=sys.stderr)
        return 1
    state_dir = resolve_state_dir(site_config, args.output_dir)
    domain = str(site_config.get("custom_domain") or "").strip()
    site_url = f"https://{domain}" if domain else ""

    keys = args.source or sorted(by_key)
    found = pull_sources(storage, state_dir, keys)
    feeds = []
    for key in found:
        city = by_key.get(key)
        eps = served_episodes(state_dir, key)[: args.limit] if city else []
        if not eps:
            continue
        feeds.append(write_site(city, eps, args.base_url.rstrip("/"), args.out, site_url))
        print(f"{city.slug}: {len(eps)} episode(s)")
        for ep in eps:
            plan = embedded.served_plan(ep)
            toc = sum(1 for entry in plan if entry.toc)
            print(f"  {ep.uid} {ep.published:%Y-%m-%d} {toc} chapters, {len(plan) - toc} slides")
        if len(feeds) >= args.max_feeds:
            break
    if not feeds:
        print("no episode with a chaptered MP3 in the selected sources", file=sys.stderr)
        return 1
    for path in feeds:
        print(f"{args.base_url.rstrip('/')}/{path.relative_to(args.out)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
