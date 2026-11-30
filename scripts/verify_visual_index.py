"""Offline regression tests for ingest, reanalysis, and old failed-source indexes."""
import sqlite3
import sys
import unittest
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db
from app.api import routes_ingest, routes_mcp
from app.config import load_settings
from app.ingest import pipeline, videofile
from app.ingest.base import MediaResult, SourceMetadata
from app.rag import chat, vision
from app.rag.chunker import Chunk


class FixedEmbedding:
    model_name = "fixture"
    dim = 4

    def embed_query(self, text):
        return np.array([1, 0, 0, 0], dtype=np.float32)

    def embed_chunks(self, title, texts):
        return [self.embed_query(t) for t in texts]


class VisualIndexTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.settings = replace(load_settings(require_keys=False), data_dir=self.root,
                                db_path=self.root / "test.db", anthropic_api_key="fixture", groq_api_key="")
        self.conn = stack.enter_context(closing(db.connect(self.settings.db_path)))
        db.init_schema(self.conn)
        self.embed = FixedEmbedding()
        self.frame = self.root / "sample.jpg"
        Image.new("RGB", (8, 8), "white").save(self.frame)
        self.url = "https://youtu.be/abcdefghijk"
        self.meta = SourceMetadata("youtube", "abcdefghijk", "Fixture", self.url, None, 1)
        self.fetch = stack.enter_context(patch.object(pipeline.dispatcher, "fetch"))
        self.fetch.return_value = MediaResult(self.meta, audio_path=self.frame)
        stack.enter_context(patch.object(pipeline, "has_audio_stream", return_value=False))
        stack.enter_context(patch.object(videofile, "download_video", return_value=self.frame))
        stack.enter_context(patch.object(vision, "extract_keyframes", return_value=[(self.frame, 0.0)]))
        self.frames = stack.enter_context(patch.object(vision, "analyze_frames", return_value=[Chunk("oldmarker", 0, 1)]))
        self.images = stack.enter_context(patch.object(vision, "analyze_images", return_value=[Chunk("imagemarker", 0, 1)]))
        stack.enter_context(patch.object(pipeline, "_finalize_display_title"))
        stack.enter_context(patch.object(routes_mcp, "get_embedder", return_value=self.embed))

    def ingest(self):
        return pipeline.ingest_url(self.url, self.settings, self.conn, self.embed).source_id

    def reanalyze(self, source_id):
        return pipeline.reanalyze_vision(source_id, self.settings, self.conn, self.embed)

    def assert_index(self, expected):
        with closing(db.connect(self.settings.db_path)) as reader:
            rows = reader.execute("SELECT chunk_id, text FROM chunks").fetchall()
            self.assertCountEqual([r["text"] for r in rows], expected)
            ids = {r["chunk_id"] for r in rows}
            self.assertEqual({r[0] for r in reader.execute("SELECT chunk_id FROM chunk_vectors")}, ids)
            for text in ["oldmarker", "newmarker", "audiomarker", "imagemarker", "captionmarker"]:
                self.assertEqual(bool(routes_ingest.quick_search(text, reader)["hits"]), text in expected)

    def start_reanalysis(self):
        sid = self.ingest()
        pipeline._write_chunks(self.conn, sid, "fixture", self.embed, [Chunk("audiomarker", 1, 2)], "audio", [])
        self.conn.commit()
        self.frames.return_value = [Chunk("newmarker", 2, 3), Chunk("newmarker", 3, 4)]
        return sid

    def test_replace_and_repeat_keep_audio(self):
        sid = self.start_reanalysis()
        for _ in range(2):
            self.assertEqual(self.reanalyze(sid), 2)
            self.assert_index(["newmarker", "newmarker", "audiomarker"])

    def test_empty_analysis_keeps_old_results(self):
        sid = self.start_reanalysis()
        self.frames.return_value = []
        self.assertEqual(self.reanalyze(sid), 0)
        self.assert_index(["oldmarker", "audiomarker"])

    def test_partial_vector_write_rolls_back(self):
        sid = self.start_reanalysis()
        vectors = [self.embed.embed_query("first"), np.zeros(3, dtype=np.float32)]
        with patch.object(self.embed, "embed_chunks", return_value=vectors), self.assertRaises(sqlite3.Error):
            self.reanalyze(sid)
        self.assert_index(["oldmarker", "audiomarker"])

    def test_cover_failure_keeps_old_results(self):
        sid = self.start_reanalysis()
        with patch.object(vision, "save_cover_thumbnail", side_effect=OSError("test")), self.assertRaises(OSError):
            self.reanalyze(sid)
        self.assert_index(["oldmarker", "audiomarker"])

    def failed_then_retry(self, expected):
        conflict = self.root / "thumbnails"
        conflict.touch()
        with self.assertRaises(FileExistsError):
            self.ingest()
        self.assertEqual(self.conn.execute("SELECT status FROM sources").fetchone()[0], "failed")
        self.assert_index([])
        self.assertFalse(chat.retrieve(self.conn, self.embed, expected[0]))
        conflict.unlink()
        sid = self.ingest()
        self.assertEqual(self.ingest(), sid)
        self.assert_index(expected)

    def test_failed_image_and_retry_with_caption(self):
        self.fetch.return_value = MediaResult(self.meta, image_paths=[self.frame], caption="captionmarker")
        def billed(*args):
            db.record_usage(self.conn, "fixture", "fixture", 1, 1, 0)
            return [Chunk("imagemarker", 0, 1)]
        self.images.side_effect = billed
        self.failed_then_retry(["captionmarker", "imagemarker"])

    def test_failed_silent_video_and_retry(self):
        self.failed_then_retry(["oldmarker"])

    def test_unavailable_image_analysis_preserves_caption(self):
        self.fetch.return_value = MediaResult(self.meta, image_paths=[self.frame], caption="captionmarker")
        self.images.side_effect = OSError("test")
        self.ingest()
        self.assert_index(["captionmarker"])

    def test_partial_image_embedding_preserves_only_caption(self):
        self.fetch.return_value = MediaResult(self.meta, image_paths=[self.frame], caption="captionmarker")
        self.images.return_value = [Chunk("imagemarker", 0, 1)] * 2
        embed = self.embed.embed_chunks
        def partial(title, texts):
            vectors = embed(title, texts)
            if len(vectors) == 2:
                vectors[-1] = np.zeros(3, dtype=np.float32)
            return vectors
        with patch.object(self.embed, "embed_chunks", side_effect=partial):
            self.ingest()
        self.assert_index(["captionmarker"])

    def test_legacy_failed_sources_are_hidden_before_ranking(self):
        sid = self.ingest()
        self.conn.execute("UPDATE sources SET status='failed' WHERE source_id=?", (sid,))
        pipeline._write_chunks(self.conn, sid, "fixture", self.embed, [Chunk("oldmarker", 0, 1)] * 25, "visual", [])
        self.conn.commit()
        self.assertFalse(routes_ingest.quick_search("oldmarker", self.conn)["hits"])
        self.assertIsNone(chat.whole_source(self.conn, sid))
        self.assertNotIn("oldmarker", routes_mcp._get_source(self.conn, {"source_id": sid}))
        for status in ("ready", "enriched"):
            if status == "ready":
                self.url = "https://youtu.be/abcdefghijl"
                self.frames.return_value = [Chunk("newmarker", 0, 1)]
                current = self.ingest()
            self.conn.execute("UPDATE sources SET status=? WHERE source_id=?", (status, current))
            self.conn.commit()
            # Nonsense keyword forces retrieval through vectors alone.
            self.assertEqual([c.source_id for c in chat.retrieve(self.conn, self.embed, "arbitrary", top_k=1)], [current])
            result = routes_mcp._search_knowledge(self.conn, self.settings, {"query": "oldmarker"})
            self.assertNotIn(f"source_id={sid}|", result)
            self.assertIn(f"source_id={current}|", result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
