import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["USE_REDIS"] = "False"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import song  # noqa: E402


def hit(key, skew=0.0):
    return {"key": key, "title": f"T{key}", "artist": f"A{key}", "url": None, "cover": None, "skew": skew}


class Offsets(unittest.TestCase):
    def test_short_clip_is_one_window(self):
        self.assertEqual(song.offsets(9), [0.0])

    def test_long_clip_has_three_windows_inside_audio(self):
        got = song.offsets(60)
        self.assertEqual(len(got), 3)
        self.assertTrue(all(0 <= o <= 60 - song.WINDOW for o in got))


class Decide(unittest.TestCase):
    def test_nothing(self):
        self.assertIsNone(song.decide([None, None]))

    def test_two_windows_agree_is_sure(self):
        r = song.decide([hit("1", 0.02), hit("1", 0.03)])
        self.assertEqual(r["key"], "1")
        self.assertTrue(r["sure"])

    def test_single_precise_match_is_sure(self):
        self.assertTrue(song.decide([hit("1", 0.0001), None])["sure"])

    def test_single_skewed_match_is_only_likely(self):
        self.assertFalse(song.decide([hit("1", 0.02)])["sure"])

    def test_disagreement_is_only_likely(self):
        r = song.decide([hit("1", 0.0001), hit("2", 0.0001)])
        self.assertFalse(r["sure"])

    def test_majority_wins_over_a_wrong_window(self):
        r = song.decide([hit("bad", 0.0001), hit("1", 0.01), hit("1", 0.01)])
        self.assertEqual(r["key"], "1")
        self.assertTrue(r["sure"])


class Identify(unittest.TestCase):
    def run_identify(self, answers, duration=60):
        calls = []

        async def fake_recognize(wav):
            calls.append(wav)
            a = answers[len(calls) - 1]
            if isinstance(a, Exception):
                raise a
            return a

        with mock.patch.object(song, "_duration", return_value=duration), \
                mock.patch.object(song, "_cut", return_value=True), \
                mock.patch.object(song, "_recognize", side_effect=fake_recognize):
            try:
                return asyncio.run(song.identify(Path("x.mp4"))), len(calls)
            except song.Busy:
                return "busy", len(calls)

    def test_stops_after_two_agreeing_windows(self):
        result, n = self.run_identify([hit("1", 0.02), hit("1", 0.02), hit("2")])
        self.assertEqual((result["key"], result["sure"], n), ("1", True, 2))

    def test_precise_first_window_needs_one_call(self):
        result, n = self.run_identify([hit("1", 0.0)])
        self.assertEqual((result["key"], n), ("1", 1))

    def test_rate_limit_without_any_match_is_busy(self):
        result, n = self.run_identify([song.Busy()])
        self.assertEqual((result, n), ("busy", 1))

    def test_rate_limit_after_a_match_keeps_the_match(self):
        result, _ = self.run_identify([hit("1", 0.02), song.Busy()])
        self.assertEqual(result["key"], "1")
        self.assertFalse(result["sure"])


class Resolve(unittest.TestCase):
    def test_platform_metadata_skips_shazam(self):
        with mock.patch.object(song, "identify") as ident:
            r = asyncio.run(song._resolve("u", Path("x"), {"track": "Believer", "artist": "Imagine Dragons"}))
        ident.assert_not_called()
        self.assertEqual((r["title"], r["artist"], r["sure"]), ("Believer", "Imagine Dragons", True))


class Render(unittest.TestCase):
    def test_found_escapes_and_links(self):
        text = song.render({**hit("1"), "title": "A&B <x>", "artist": "C", "sure": True, "url": "https://shazam.com/t/1"})
        self.assertIn("Qo'shiq topildi", text)
        self.assertIn("A&amp;B &lt;x&gt;", text)
        self.assertIn("https://shazam.com/t/1", text)
        self.assertIn("youtube.com/results?search_query=C+-+A%26B+%3Cx%3E", text)

    def test_likely_is_labelled(self):
        self.assertIn("Ehtimol", song.render({**hit("1"), "sure": False}))

    def test_not_found(self):
        self.assertIn("topilmadi", song.render(None))



class MediaKeyboard(unittest.TestCase):
    def buttons(self, url, media_type):
        import delivery
        markup = asyncio.run(delivery.media_keyboard(url, media_type))
        return [b.callback_data for row in markup.inline_keyboard for b in row] if markup else None

    def test_video_has_song_mp3_and_description(self):
        data = self.buttons("https://www.instagram.com/reel/abc/", "video")
        self.assertEqual([d.split(":")[:2] for d in data], [["m", "song"], ["m", "mp3"], ["m", "desc"]])

    def test_tiktok_mp3_reuses_the_tiktok_flow(self):
        self.assertTrue(self.buttons("https://www.tiktok.com/@a/video/1", "video")[1].startswith("tt:audio:"))

    def test_audio_has_no_mp3_button(self):
        self.assertEqual(len(self.buttons("https://youtu.be/abcdefghijk", "audio")), 2)

    def test_cover_has_no_buttons(self):
        self.assertIsNone(self.buttons("https://youtu.be/abcdefghijk", "photo"))


if __name__ == "__main__":
    unittest.main()
