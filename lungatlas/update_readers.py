"""Read uploaded bytes only. Never follow document links or open client paths."""

import csv, io, json, re, zipfile
from dataclasses import dataclass
from lxml import etree

FORMATS = {"txt", "md", "csv", "tsv", "json", "jsonl", "xlsx", "docx", "pdf", "xml"}
LIMIT = 6 * 1024 * 1024


class Invalid(ValueError):
    pass


@dataclass
class Unit:
    place: str
    text: str = ""
    fields: dict = None


def decoded(data):
    for enc in (
        ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    ):
        try:
            s = data.decode(enc)
            if "\0" not in s:
                return s
        except UnicodeError:
            pass
    raise Invalid("无法识别文本编码")


def xml(data):
    if re.search(rb"<!DOCTYPE|<!ENTITY", data, re.I):
        raise Invalid("不接收带外部声明的 XML")
    root = etree.fromstring(
        data,
        etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False),
    )
    if root.getroottree().docinfo.doctype:
        raise Invalid("不接收 DTD")
    return root


def table(rows, prefix):
    headers = []
    for i, row in rows:
        cells = [str(s or "").strip()[:2000] for s in row[:64]]
        if not any(cells):
            continue
        if (
            sum(
                bool(
                    re.fullmatch(
                        r"别名|缩写|简称|俗称|标准名(?:称)?|标准术语|标准表达|规范名|原始表达|原词|术语|来源术语|目标(?:概念)?|上位词|父类|子类|主体|客体|主语|宾语|起点|终点|关系|部位|所见|alias|source|target|subject|object|relation|predicate|canonical|parent|child",
                        v,
                        re.I,
                    )
                )
                for v in cells
            )
            >= 2
        ):
            headers = cells
            continue
        yield Unit(
            prefix + "第%d行" % i, "\n".join(cells), dict(zip(headers, cells)) if headers else {}
        )


def office(data, ext):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        parts = z.infolist()
        if (
            len(parts) > 1500
            or sum(p.file_size for p in parts) > 25 * 1024 * 1024
            or any(p.flag_bits & 1 or "vbaproject" in p.filename.lower() for p in parts)
        ):
            raise Invalid("文件加密、含宏或解压体积超过限制")
        if ext == "docx":
            root = xml(z.read("word/document.xml"))
            text = lambda p: "".join(x.text or "" for x in p.iter("{*}t"))
            n = m = 0
            for part in root.find("{*}body"):
                if part.tag.endswith("}p"):
                    n += 1
                    yield Unit("段落 %d" % n, text(part))
                elif part.tag.endswith("}tbl"):
                    m += 1
                    rows = (
                        (i, [text(tc) for tc in tr.findall("{*}tc")])
                        for i, tr in enumerate(part.findall("{*}tr"), 1)
                    )
                    yield from table(rows, "表 %d · " % m)
        else:
            strings = []

            def txt(el):
                return "".join(x.text or "" for x in el.iter("{*}t"))

            if "xl/sharedStrings.xml" in z.namelist():
                strings = [txt(si) for si in xml(z.read("xl/sharedStrings.xml")).findall("{*}si")]

            def cells(row):
                result = [""] * 64
                for cell in row.findall("{*}c"):
                    letters = re.match("[A-Z]{1,3}", cell.get("r", ""))
                    if not letters or cell.find("{*}f") is not None:
                        continue
                    n = 0
                    for ch in letters[0]:
                        n = n * 26 + ord(ch) - 64
                    if n > 64:
                        continue
                    val = cell.findtext("{*}v") or ""
                    if cell.get("t") == "s":
                        val = strings[int(val)]
                    if cell.get("t") == "inlineStr":
                        val = txt(cell)
                    result[n - 1] = val
                return result

            for path in sorted(z.namelist()):
                m = re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", path)
                if not m:
                    continue
                sheet = xml(z.read(path))
                rows = (
                    (int(row.get("r", i)), cells(row))
                    for i, row in enumerate(sheet.iter("{*}row"), 1)
                )
                yield from table(rows, "工作表 " + m[1] + " · ")


def records(value, place, depth=0):
    if depth > 15:
        raise Invalid("JSON 层级过深")
    if isinstance(value, dict):
        fields = {k: v for k, v in value.items() if isinstance(v, str)}
        if fields:
            yield Unit(place, "\n".join(fields.values()), fields)
        for i, child in enumerate(value.values(), 1):
            if isinstance(child, (list, dict)):
                yield from records(child, place + "." + str(i), depth + 1)
    elif isinstance(value, list):
        for i, child in enumerate(value, 1):
            yield from records(child, place + "." + str(i), depth + 1)
    elif isinstance(value, str):
        yield Unit(place, value)


def read(ext, data):
    if ext in ("docx", "xlsx"):
        yield from office(data, ext)
    elif ext == "pdf":
        import fitz

        with fitz.open(stream=data, filetype="pdf") as f:
            if f.needs_pass:
                raise Invalid("请使用未加密的 PDF")
            if f.page_count > 100:
                raise Invalid("PDF 超过 100 页，请拆分上传")
            for i, page in enumerate(f, 1):
                for j, block in enumerate(page.get_text("blocks", sort=True), 1):
                    if block[6] == 0:
                        yield Unit("第%d页 · 文本块%d" % (i, j), block[4].replace("\n", ""))
    elif ext == "xml":
        for i, el in enumerate(xml(data).iter(), 1):
            fields = {
                etree.QName(c).localname: c.text.strip()
                for c in el
                if isinstance(c.tag, str) and c.text and c.text.strip()
            }
            if fields:
                yield Unit("XML 节点 %d" % i, "\n".join(fields.values()), fields)
            elif i == 1 and el.text:
                yield Unit("根节点", el.text)
    elif ext in ("json", "jsonl"):
        text = decoded(data)
        for i, s in enumerate(text.splitlines() if ext == "jsonl" else [text], 1):
            if s.strip():
                yield from records(json.loads(s), "记录 " + str(i))
    elif ext in ("csv", "tsv"):
        text = decoded(data)
        try:
            sep = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|，").delimiter
        except csv.Error:
            sep = max(",;\t|，", key=text[:4096].count)
        reader = csv.reader(io.StringIO(text), delimiter=sep)
        yield from table(((reader.line_num, row) for row in reader), "")
    elif ext in ("txt", "md"):
        for i, line in enumerate(decoded(data).splitlines(), 1):
            if line.strip():
                yield Unit("第%d行" % i, line)
    else:
        raise Invalid("暂不支持此格式")


def units(ext, data):
    if not data:
        raise Invalid("文件为空")
    if len(data) > LIMIT:
        raise Invalid("单个文件不能超过 6 MB")
    result = []
    size = 0
    try:
        for unit in read(ext, data):
            if not unit.text.strip():
                continue
            size += len(unit.text)
            if len(result) >= 4000 or size > 600000:
                raise Invalid("文本较多，请拆分后重试")
            result.append(unit)
    except Invalid:
        raise
    except Exception:
        raise Invalid("格式不匹配、损坏或无法解析") from None
    if not result:
        raise Invalid("未提取到文字，扫描件请先转为可检索文本")
    return result
