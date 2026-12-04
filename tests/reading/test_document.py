"""通过解析结果验证图文顺序与脚本隔离。"""

from weread_cli.core.models import Book, Chapter, ChapterDocument
from weread_cli.reading.document import ImageReference, parse_content


def test_image_stays_between_its_surrounding_paragraphs() -> None:
    """显示转换保持图文顺序，不显示或执行脚本。"""
    document = ChapterDocument(
        Book("reader", "book", "书"),
        Chapter("chapter", "章"),
        '<p>图片之前</p><img src="Images/pic" alt="示例图"><script>secret()</script><p>图片之后</p>',
        "epub",
    )
    assert parse_content(document) == [
        "图片之前",
        ImageReference("Images/pic", "示例图"),
        "图片之后",
    ]


def test_txt_does_not_interpret_angle_brackets_as_images() -> None:
    """TXT 中的 HTML 样例仍作为普通正文，不产生网络资源。"""
    document = ChapterDocument(
        Book("reader", "book", "书"), Chapter("chapter", "章"), '<img src="x">', "txt"
    )
    assert parse_content(document) == ['<img src="x">']


def test_svg_image_reference_is_not_silently_dropped() -> None:
    """SVG 中的图片引用也进入资源处理，加载失败时能显示缺图提示。"""
    document = ChapterDocument(
        Book("reader", "book", "书"),
        Chapter("chapter", "章"),
        '<svg><image xlink:href="Images/picture"/></svg>',
        "epub",
    )
    assert parse_content(document) == [ImageReference("Images/picture")]


def test_qqreader_footnote_img_is_not_treated_as_content_image() -> None:
    """微信读书脚注标记不作为正文插图收集，也不打断同行前后正文。"""
    document = ChapterDocument(
        Book("reader", "book", "书"),
        Chapter("chapter", "章"),
        '<p>前文<img alt="注释内容" class="qqreader-footnote" src="../Images/note.png"/>后文</p>'
        '<img src="https://res.weread.qq.com/real.png" alt="配图"/>',
        "epub",
    )
    assert parse_content(document) == [
        "前文后文",
        ImageReference("https://res.weread.qq.com/real.png", "配图"),
    ]


def test_lazy_image_uses_remote_source_only_for_placeholders() -> None:
    """空地址和内联占位图采用实际地址，普通 src 和不支持的方案保留原处理。"""
    document = ChapterDocument(
        Book("reader", "book", "书"),
        Chapter("chapter", "章"),
        '<img data-src="https://res.weread.qq.com/one.png">'
        '<img src="data:image/gif;base64,AAAA" data-src="https://res.weread.qq.com/two.png">'
        '<img src="Images/three.png" data-src="https://res.weread.qq.com/ignored.png">'
        '<img data-src="file:///outside.png">',
        "epub",
    )
    assert parse_content(document) == [
        ImageReference("https://res.weread.qq.com/one.png"),
        ImageReference("https://res.weread.qq.com/two.png"),
        ImageReference("Images/three.png"),
        ImageReference(""),
    ]
