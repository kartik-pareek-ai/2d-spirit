from pathlib import Path

import pytest

from vta.queue import LinkQueue, QueueError


def test_missing_file_is_empty_queue(tmp_path: Path):
    queue = LinkQueue(tmp_path / "queue" / "links.txt")
    assert queue.links() == []
    assert queue.peek() is None


def test_comments_and_blank_lines_are_ignored_and_order_is_fifo(tmp_path: Path):
    path = tmp_path / "links.txt"
    path.write_text(
        "# daily queue\n\nhttps://example.com/one\n# next\nhttps://example.com/two\n",
        encoding="utf-8",
    )
    queue = LinkQueue(path)
    assert queue.links() == ["https://example.com/one", "https://example.com/two"]
    assert queue.peek() == "https://example.com/one"


def test_remove_first_keeps_comments_and_remaining_links(tmp_path: Path):
    path = tmp_path / "links.txt"
    path.write_text("# header\nhttps://example.com/one\n\nhttps://example.com/two\n", encoding="utf-8")
    queue = LinkQueue(path)
    removed = queue.remove_first(expected="https://example.com/one")
    assert removed == "https://example.com/one"
    text = path.read_text(encoding="utf-8")
    assert "# header" in text
    assert "example.com/one" not in text
    assert queue.links() == ["https://example.com/two"]
    assert queue.remove_first() == "https://example.com/two"
    assert queue.links() == []
    assert "# header" in path.read_text(encoding="utf-8")


def test_remove_first_refuses_when_head_changed(tmp_path: Path):
    path = tmp_path / "links.txt"
    path.write_text("https://example.com/new\nhttps://example.com/old\n", encoding="utf-8")
    queue = LinkQueue(path)
    with pytest.raises(QueueError, match="queue head changed"):
        queue.remove_first(expected="https://example.com/old")
    assert queue.links() == ["https://example.com/new", "https://example.com/old"]


def test_remove_on_empty_queue_raises(tmp_path: Path):
    queue = LinkQueue(tmp_path / "links.txt")
    with pytest.raises(QueueError, match="empty"):
        queue.remove_first()


def test_invalid_line_is_reported_and_add_validates(tmp_path: Path):
    path = tmp_path / "links.txt"
    path.write_text("https://example.com/ok\nnot a link\n", encoding="utf-8")
    queue = LinkQueue(path)
    with pytest.raises(QueueError, match="http"):
        queue.links()
    queue.add("https://example.com/added")
    with pytest.raises(QueueError):
        queue.add("ftp://example.com/nope")


def test_add_appends_to_fifo_order(tmp_path: Path):
    path = tmp_path / "links.txt"
    path.write_text("# header\nhttps://example.com/first\n", encoding="utf-8")
    queue = LinkQueue(path)
    queue.add("https://example.com/second")
    assert queue.links() == ["https://example.com/first", "https://example.com/second"]
