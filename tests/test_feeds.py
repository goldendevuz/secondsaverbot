import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["USE_REDIS"] = "False"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import feeds  # noqa: E402
import subscriptions  # noqa: E402

ATOM = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/">
 <title>Channel</title>
 <entry><id>yt:video:aaaaaaaaaaa</id><title>Old</title><link rel="alternate" href="https://www.youtube.com/watch?v=aaaaaaaaaaa"/>
  <published>2026-01-01T00:00:00+00:00</published></entry>
 <entry><id>yt:video:bbbbbbbbbbb</id><title>New</title><link rel="alternate" href="https://www.youtube.com/watch?v=bbbbbbbbbbb"/>
  <published>2026-02-01T00:00:00+00:00</published>
  <media:group><media:title>New</media:title><media:thumbnail url="https://i.ytimg.com/vi/bbbbbbbbbbb/hq.jpg"/>
  <media:description>About it</media:description></media:group></entry>
</feed>"""

RSS = b"""<rss version="2.0"><channel><title>Blog &amp; News</title>
 <item><title>Post</title><link>https://example.com/p</link><guid>p1</guid>
 <description>&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;/p&gt;</description>
 <pubDate>Mon, 02 Feb 2026 10:00:00 +0000</pubDate></item></channel></rss>"""


class ParseTests(unittest.TestCase):
    def test_youtube_atom_newest_first(self):
        title, entries = feeds.parse(ATOM)
        self.assertEqual(title, "Channel")
        self.assertEqual([e["title"] for e in entries], ["New", "Old"])
        self.assertEqual(entries[0]["link"], "https://www.youtube.com/watch?v=bbbbbbbbbbb")
        self.assertEqual(entries[0]["summary"], "About it")
        self.assertTrue(entries[0]["image"].endswith("hq.jpg"))

    def test_rss(self):
        title, entries = feeds.parse(RSS)
        self.assertEqual((title, entries[0]["id"], entries[0]["summary"]), ("Blog & News", "p1", "Hello world"))

    def test_rejects_entities_and_pages(self):
        for body in (b'<!DOCTYPE x [<!ENTITY a "b">]><rss/>', b"<html></html>", b"not xml"):
            with self.assertRaises(feeds.FeedError):
                feeds.parse(body)

    def test_page_discovery(self):
        page = b'<html><head><link rel="alternate" type="application/rss+xml" href="/feed.xml"></head>'
        self.assertEqual(feeds.discover(page, "https://example.com/blog"), "https://example.com/feed.xml")

    def test_channel_links(self):
        self.assertTrue(feeds.is_youtube_page("https://www.youtube.com/@blender"))
        self.assertTrue(feeds.is_youtube_page("https://youtube.com/playlist?list=PL123"))
        self.assertFalse(feeds.is_youtube_page("https://www.youtube.com/watch?v=bbbbbbbbbbb"))


class SafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_addresses_are_refused(self):
        for url in ("http://127.0.0.1/", "http://localhost/", "http://100.87.98.68/", "http://10.0.0.5/rss",
                    "http://169.254.169.254/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://127.1/",
                    "ftp://example.com/", "http://example.com:6379/"):
            with self.assertRaises(feeds.FeedError, msg=url):
                await feeds.fetch(url)

    async def test_channel_address_resolves_without_network(self):
        channel = "UC" + "a" * 22
        self.assertEqual(await feeds.resolve(f"youtube.com/channel/{channel}"),
                         f"{feeds.YOUTUBE_FEED}?channel_id={channel}")
        self.assertEqual(await feeds.resolve("https://www.youtube.com/playlist?list=PLx"),
                         f"{feeds.YOUTUBE_FEED}?playlist_id=PLx")


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        feeds._memory.clear()
        self.entries = feeds.parse(ATOM)[1]

        async def load(url):
            return url, "Channel", list(self.entries), ""

        patcher = mock.patch.object(feeds, "load", load)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_only_later_items_are_announced_once(self):
        feed = await feeds.subscribe(1, "https://example.com/rss")
        got = []

        async def announce(feed_id, feed, entry):
            got.append(entry["title"])

        await feeds.check(announce)
        self.assertEqual(got, [])
        self.entries.insert(0, {**self.entries[0], "id": "fresh", "title": "Fresh"})
        await feeds.check(announce)
        await feeds.check(announce)
        self.assertEqual(got, ["Fresh"])
        self.assertFalse(await feeds.unsubscribe(2, feed["id"]))
        self.assertTrue(await feeds.unsubscribe(1, feed["id"]))
        self.assertEqual(await feeds.all_feeds(), {})

    async def test_limit(self):
        for n in range(feeds.PER_USER):
            await feeds.subscribe(1, f"https://example.com/{n}")
        with self.assertRaises(feeds.FeedError):
            await feeds.subscribe(1, "https://example.com/one-more")
        self.assertEqual(await feeds.subscriptions(2), [])

    async def test_new_video_card_offers_qualities(self):
        async def info(url):
            return {"title": "New <video>", "channel": "C", "channel_id": "UC1", "sizes": {360: 10, 720: 20},
                    "thumbnail": "https://i.ytimg.com/x.jpg"}

        with mock.patch.object(subscriptions, "fetch_youtube_info", info):
            text, markup, picture = await subscriptions.build_announcement("abc", {"title": "C"}, self.entries[0])
        data = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn("dl:720:bbbbbbbbbbb", data)
        self.assertIn("unsub:abc", data)
        self.assertNotIn("sub:UC1", data)
        self.assertIn("New &lt;video&gt;", text)
        self.assertEqual(picture, "https://i.ytimg.com/x.jpg")


if __name__ == "__main__":
    unittest.main()
