"""双基准阅读字间距计算、字符三分类及渲染输入层非破坏性分段标记。"""

from typing import Any, Literal

from weread_cli.core.config import DEFAULT_LETTER_SPACING_SCALE as DEFAULT_LETTER_SPACING_SCALE

LETTER_SPACING_STEP = 0.2
BASE_CJK_LETTER_SPACING_EM = 0.16
BASE_LATIN_LETTER_SPACING_EM = 0.02

SpacingCategory = Literal["cjk", "punct", "latin"]

CJK_SPACING_CLASS = "weread-cjk"
PUNCT_SPACING_CLASS = "weread-punct"
_SKIP_TAGS = frozenset({"svg", "style", "script", "head", "title", "pre", "code"})
_SKIP_CLASSES = frozenset({"weread-footnote-marker"})

_PUNCT_EXACT_CODEPOINTS = frozenset(
    {
        0x2014,  # — 破折号
        0x2015,  # ― 水平线
        0x2018,  # ‘ 左单引号
        0x2019,  # ’ 右单引号
        0x201C,  # “ 左双引号
        0x201D,  # ” 右双引号
        0x2025,  # ‥ 两点省略号
        0x2026,  # … 省略号
        0x2500,  # ─ 制表横线
        0x30FB,  # ・ 片假名中点
    }
)


def effective_letter_spacing(scale: float) -> tuple[float, float]:
    """根据非负阅读字间距倍率 scale 返回 (中文 em, 英文 em)。"""
    value = float(scale)
    if value < 0:
        raise ValueError("字间距倍率不能小于零。")
    return (
        round(BASE_CJK_LETTER_SPACING_EM * value, 6),
        round(BASE_LATIN_LETTER_SPACING_EM * value, 6),
    )


def classify_spacing_char(character: str) -> SpacingCategory:
    """将单个字符归类为东亚方块字 cjk、全角标点/连续符号 punct 或英文等 latin。"""
    code = ord(character)
    if code in _PUNCT_EXACT_CODEPOINTS:
        return "punct"
    if code == 0x3007:  # 〇 中文数字零
        return "cjk"
    if (
        0x4E00 <= code <= 0x9FFF  # CJK 统一表意文字基本区
        or 0x3400 <= code <= 0x4DBF  # CJK 扩展 A
        or 0xF900 <= code <= 0xFAFF  # CJK 兼容表意文字
        or 0x20000 <= code <= 0x323AF  # CJK 扩展 B–I
        or 0x2E80 <= code <= 0x2FDF  # CJK 部首与康熙部首
        or 0x31C0 <= code <= 0x31EF  # CJK 笔画
        or 0x3040 <= code <= 0x30FF  # 日文平假名与片假名（中点 0x30FB 已前置归为 punct）
        or 0x31F0 <= code <= 0x31FF  # 片假名音标扩展
        or 0xAC00 <= code <= 0xD7AF  # 韩文音节
        or 0x1100 <= code <= 0x11FF  # 韩文谚文字母
        or 0x3130 <= code <= 0x318F  # 韩文兼容字母
        or 0x3100 <= code <= 0x312F  # 注音符号
    ):
        return "cjk"
    if (
        0x3000 <= code <= 0x303F  # CJK 符号和标点（〇 已前置归为 cjk）
        or 0xFE10 <= code <= 0xFE1F  # 竖排标点
        or 0xFE30 <= code <= 0xFE4F  # CJK 兼容标点
        or 0xFF01 <= code <= 0xFF0F  # 全角标点（！至／）
        or 0xFF1A <= code <= 0xFF20  # 全角标点（：至＠）
        or 0xFF3B <= code <= 0xFF40  # 全角标点（［至｀）
        or 0xFF5B <= code <= 0xFF60  # 全角标点（｛至｠）
    ):
        return "punct"
    return "latin"


def split_spacing_runs(text: str) -> list[tuple[SpacingCategory, str]]:
    """按字符三分类把 text 合并切分为连续分段列表。"""
    if not text:
        return []
    runs: list[tuple[SpacingCategory, str]] = []
    current_category = classify_spacing_char(text[0])
    start = 0
    for index, character in enumerate(text[1:], start=1):
        category = classify_spacing_char(character)
        if category != current_category:
            runs.append((current_category, text[start:index]))
            current_category = category
            start = index
    runs.append((current_category, text[start:]))
    return runs


def _local_tag(element: Any) -> str:
    """提取 element 去除 XML 命名空间前缀后的小写标签名。"""
    return element.tag.rsplit("}", 1)[-1].lower() if isinstance(element.tag, str) else ""


def _tag_namespace(element: Any) -> str:
    """提取 element 标签中的 XML 命名空间前缀，无前缀时返回空串。"""
    if isinstance(element.tag, str) and element.tag.startswith("{") and "}" in element.tag:
        return element.tag.split("}", 1)[0] + "}"
    return ""


def _class_for_category(category: SpacingCategory) -> str | None:
    """返回字符分类对应的 CSS 类名；latin 继承根级字间距，无需额外类。"""
    if category == "cjk":
        return CJK_SPACING_CLASS
    if category == "punct":
        return PUNCT_SPACING_CLASS
    return None


def _append_class(element: Any, class_name: str) -> None:
    """向 element 追加 CSS 类名 class_name，避免覆盖已有类。"""
    existing = (element.get("class") or "").split()
    if class_name not in existing:
        existing.append(class_name)
        element.set("class", " ".join(existing))


def _should_skip(element: Any) -> bool:
    """判断 element 是否为 XML 注释等非元素节点，或属于代码块、SVG、样式与脚注标记等豁免区域。"""
    if not isinstance(element.tag, str):
        return True
    if _local_tag(element) in _SKIP_TAGS:
        return True
    classes = set((element.get("class") or "").split())
    return bool(classes & _SKIP_CLASSES)


def _split_weread_text(parent: Any, index: int, element: Any) -> int:
    """将 weread-text 按字符分类原地标记或拆分为同 data-weread-run 兄弟节点，返回消耗后的新索引偏移。"""
    text = element.text or ""
    runs = split_spacing_runs(text)
    if not runs:
        return 1
    if len(runs) == 1:
        class_name = _class_for_category(runs[0][0])
        if class_name is not None:
            _append_class(element, class_name)
        return 1

    original_tail = element.tail
    base_attrib = dict(element.attrib)
    first_category, first_chunk = runs[0]
    element.text = first_chunk
    element.tail = None
    first_class = _class_for_category(first_category)
    if first_class is not None:
        _append_class(element, first_class)

    inserted: list[Any] = []
    for category, chunk in runs[1:]:
        sibling = parent.makeelement(element.tag, dict(base_attrib))
        sibling.text = chunk
        class_name = _class_for_category(category)
        if class_name is not None:
            _append_class(sibling, class_name)
        inserted.append(sibling)

    inserted[-1].tail = original_tail
    for offset, sibling in enumerate(inserted, start=1):
        parent.insert(index + offset, sibling)
    return len(runs)


def _wrap_plain_text(
    parent: Any,
    text: str,
    *,
    insert_at: int,
    namespace: str,
) -> tuple[str | None, int]:
    """将普通容器中的裸文本 text 按三分类包装为 weread-ls 子节点，返回首段前置裸文本与插入数量。"""
    runs = split_spacing_runs(text)
    if not runs or all(category == "latin" for category, _ in runs):
        return text, 0

    leading_text: str | None = None
    last_inserted: Any = None
    inserted_count = 0
    wrapper_tag = f"{namespace}weread-ls"

    for category, chunk in runs:
        class_name = _class_for_category(category)
        if class_name is None:
            if last_inserted is None:
                leading_text = (leading_text or "") + chunk
            else:
                last_inserted.tail = (last_inserted.tail or "") + chunk
            continue
        node = parent.makeelement(wrapper_tag, {"class": class_name})
        node.text = chunk
        parent.insert(insert_at + inserted_count, node)
        last_inserted = node
        inserted_count += 1
    return leading_text, inserted_count


def apply_letter_spacing_spans(root: Any) -> None:
    """在排版输入树 root 上非破坏性标记中英文与标点字间距，不改动原始正文或锚点属性。"""
    if _should_skip(root):
        return
    namespace = _tag_namespace(root)
    if root.text:
        leading, inserted = _wrap_plain_text(root, root.text, insert_at=0, namespace=namespace)
        root.text = leading
        index = inserted
    else:
        index = 0

    while index < len(root):
        child = root[index]
        if _should_skip(child):
            step = 1
        elif _local_tag(child) == "weread-text" and len(child) == 0:
            step = _split_weread_text(root, index, child)
        else:
            apply_letter_spacing_spans(child)
            step = 1

        tail_owner = root[index + step - 1]
        if tail_owner.tail:
            leading_tail, inserted_tail = _wrap_plain_text(
                root,
                tail_owner.tail,
                insert_at=index + step,
                namespace=namespace,
            )
            tail_owner.tail = leading_tail
            step += inserted_tail
        index += step
