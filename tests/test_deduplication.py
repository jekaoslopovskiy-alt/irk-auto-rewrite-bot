import math
import sys
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import imagehash

from src.services.deduplication import (
    DeduplicationService,
    calculate_hamming_distance,
    compute_text_fingerprint,
    compute_text_similarity,
    compute_video_signature,
    extract_stemmed_tokens,
)


def _reference_tfidf_cosine(text_a: str, text_b: str) -> float:
    """Independent reference implementation of 2-doc smooth TF-IDF cosine similarity."""
    toks_a = extract_stemmed_tokens(text_a)
    toks_b = extract_stemmed_tokens(text_b)
    if not toks_a or not toks_b:
        return 0.0
    if toks_a == toks_b:
        return 1.0

    def ngrams(toks):
        v = [t for t in toks if len(t) >= 2]
        c = Counter(v)
        for i in range(len(v) - 1):
            c[f"{v[i]} {v[i + 1]}"] += 1
        return c

    ca, cb = ngrams(toks_a), ngrams(toks_b)
    vocab = set(ca) | set(cb)
    if not vocab:
        return 0.0

    va, vb = [], []
    for term in vocab:
        df = (1 if term in ca else 0) + (1 if term in cb else 0)
        idf = math.log((1 + 2) / (1 + df)) + 1.0
        va.append(ca.get(term, 0) * idf)
        vb.append(cb.get(term, 0) * idf)

    dot = sum(x * y for x, y in zip(va, vb))
    na = math.sqrt(sum(x * x for x in va))
    nb = math.sqrt(sum(y * y for y in vb))
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0


class TestDeduplication(unittest.IsolatedAsyncioTestCase):
    def test_sklearn_not_imported(self) -> None:
        self.assertNotIn("sklearn", sys.modules)

    def test_tfidf_cosine_exact_equivalence(self) -> None:
        pairs = [
            (
                "ДТП на плотине ГЭС в Иркутске: столкнулись Toyota и Honda, пробка в сторону центра",
                "На плотине ГЭС в Иркутске произошло ДТП с участием Toyota и Honda, собралась пробка",
            ),
            (
                "В Свердловском округе на ул. Лермонтова провал асфальта у остановки",
                "В центре Иркутска обновили разметку на пешеходных переходах",
            ),
            ("Короткий тест 5 7", "Короткий тест 5 7"),
            ("5 7", "5 9"),
            ("", "ДТП на Байкальской"),
            ("   ", "   "),
        ]
        for a, b in pairs:
            with self.subTest(a=a[:30], b=b[:30]):
                got = compute_text_similarity(a, b)
                exp = _reference_tfidf_cosine(a, b)
                self.assertAlmostEqual(got, exp, places=12)

    def test_hamming_distance_matches_imagehash(self) -> None:
        pairs = [
            ("a1b2c3d4e5f60718", "a1b2c3d4e5f60719"),
            ("v:ffffffffffffffff", "v:0000000000000000"),
            ("1234567890abcdef", "1234567890abcdef"),
        ]
        for h1, h2 in pairs:
            c1 = h1.split(":", 1)[-1]
            c2 = h2.split(":", 1)[-1]
            expected = int(imagehash.hex_to_hash(c1) - imagehash.hex_to_hash(c2))
            self.assertEqual(calculate_hamming_distance(h1, h2), expected)

        self.assertEqual(calculate_hamming_distance("", "abcd"), 999)
        self.assertEqual(calculate_hamming_distance("abcd", "abcdef"), 999)
        self.assertEqual(calculate_hamming_distance("+123", "-123"), 999)
        self.assertEqual(calculate_hamming_distance("zzzz", "0000"), 999)

    def test_video_capture_always_released_on_error(self) -> None:
        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True
        mock_cap.get.side_effect = RuntimeError("corrupt stream")

        with patch("pathlib.Path.is_file", return_value=True), patch(
            "src.services.deduplication.cv2.VideoCapture", return_value=mock_cap
        ):
            res = compute_video_signature("dummy.mp4")

        self.assertIsNone(res)
        mock_cap.release.assert_called_once()

    async def test_find_duplicate_fingerprint_and_similarity(self) -> None:
        svc = DeduplicationService.__new__(DeduplicationService)
        svc.settings = SimpleNamespace(
            LOOKBACK_HOURS=48,
            DHASH_DISTANCE_THRESHOLD=8,
            SIMILARITY_THRESHOLD=0.68,
        )
        svc._ai_client = None
        svc._http_client = None

        sample = "Серьезное ДТП на Академическом мосту в Иркутске, движение затруднено в оба направления"
        fp = compute_text_fingerprint(sample)

        fake_session = AsyncMock()
        fake_res = MagicMock()
        fake_res.all.return_value = [
            (101, fp, sample, "ДТП на Академическом мосту", sample),
        ]
        fake_session.execute.return_value = fake_res

        is_dup, dup_id, score, reason = await svc.find_duplicate(
            session=fake_session,
            raw_text=sample,
            media_hashes=[],
        )
        self.assertTrue(is_dup)
        self.assertEqual(dup_id, 101)
        self.assertEqual(score, 1.0)
        self.assertIn("fingerprint", reason.lower())


if __name__ == "__main__":
    unittest.main()
