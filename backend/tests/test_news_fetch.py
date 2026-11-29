"""抓取层的体积护栏单测：压缩包再小，解压后也不能无限膨胀。"""

from __future__ import annotations

import gzip
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.news_fetch import MAX_UNCOMPRESSED_BYTES, FeedError, decompress_body


def test_gzip_body_over_limit_is_rejected():
    payload = b"\0" * (MAX_UNCOMPRESSED_BYTES + 1024)
    bomb = gzip.compress(payload, compresslevel=9)
    assert len(bomb) < MAX_UNCOMPRESSED_BYTES // 10, "构造的压缩包应远小于解压上限"
    with pytest.raises(FeedError, match="解压后超过"):
        decompress_body(bomb, "gzip")


def test_gzip_body_within_limit_is_decoded():
    raw = b"<rss><channel><title>ok</title></channel></rss>" * 10
    assert decompress_body(gzip.compress(raw), "gzip") == raw
