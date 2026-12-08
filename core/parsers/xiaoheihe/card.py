"""小黑盒正文的截断与分段。

通用实现已抽到 ``core.long_text``，这里只保留小黑盒专用的段偏移映射。
"""

from ...long_text import split_card_text, split_forward_text

__all__ = ["find_split", "split_card_text", "split_forward_text"]


def find_split(segments: list[tuple[str, str]], cut: int) -> tuple[int, int]:
    """Map a character offset in the joined body to a segment index and offset.

    Args:
        segments: Ordered text and image segments.
        cut: Character offset in the text formed by joining text segments.

    Returns:
        The segment where the remainder begins and the offset inside it.
    """
    position = 0
    for index, (kind, value) in enumerate(segments):
        if kind != "text":
            continue
        end = position + len(value)
        if cut <= end:
            return index, cut - position
        if cut <= end + 2:  # 落在两段正文之间的 "\n\n" 分隔符里
            # 分隔符后的图片属于前一段，卡片仍会展示；余下从下一段正文开始
            for next_index in range(index + 1, len(segments)):
                if segments[next_index][0] == "text":
                    return next_index, 0
            return len(segments), 0
        position = end + 2
    return len(segments), 0
