"""只读 OOXML 导入。跳过不参与产品筛选的样式和行情列。"""

from collections import defaultdict
from pathlib import Path
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT.parent / "etf行情爬取"
FILES = ("ETF列表.xlsx", "ETF行情数据-跟踪指数关系.xlsx")
MARKETS = {"上海证券交易所": "SH", "深圳证券交易所": "SZ"}
TYPES = {"宽", "行", "题", "策", "风"}
CROSS = re.compile("港|AH|SHS|SSH|富时中国国企开放共赢", re.I)
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def rows(path, sheet, header, fields):
    def content(node):
        return "".join(n.text or "" for n in node.iter(NS + "t"))

    with ZipFile(path) as z:
        book = ET.fromstring(z.read("xl/workbook.xml"))
        sheets = {
            n.get("name"): n.get(
                "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
            )
            for n in book.iter(NS + "sheet")
        }
        targets = {
            r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        }
        target = posixpath.normpath(posixpath.join("xl", targets[sheets[sheet]])).lstrip("/")
        strings = (
            [content(item) for item in ET.fromstring(z.read("xl/sharedStrings.xml"))]
            if "xl/sharedStrings.xml" in z.namelist()
            else []
        )
        checked = False
        with z.open(target) as f:
            for _, row in ET.iterparse(f):
                if row.tag != NS + "row":
                    continue
                line = int(row.get("r"))
                values = dict.fromkeys(fields, "")
                for cell in row.iter(NS + "c"):
                    col = re.sub(r"\d+$", "", cell.get("r"))
                    if col not in fields:
                        continue
                    v = cell.findtext(NS + "v", "")
                    if cell.get("t") == "s":
                        v = strings[int(v)]
                    elif cell.get("t") == "inlineStr":
                        v = content(cell)
                    values[col] = v.strip()
                row.clear()
                if line == header:
                    if values != fields:
                        raise ValueError(f"{path.name} 表头变化 {values}")
                    checked = True
                elif line > header and any(values.values()):
                    if not checked:
                        raise ValueError(f"{path.name} 表头缺失")
                    yield line, values
        if not checked:
            raise ValueError(f"{path.name} 未找到表头")


def split_code(raw):
    match = re.fullmatch(r"(\d{1,6})(?:\.0+)?(?:\.(SH|SZ))?", raw.upper())
    if not match:
        raise ValueError(f"ETF 代码格式异常 {raw!r}")
    return match[1].zfill(6), match[2] or ""


def load(directory=SOURCE):
    main, links = defaultdict(list), defaultdict(list)
    for n, file in enumerate(FILES):
        args = (
            (
                "file",
                1,
                {
                    "A": "代码",
                    "B": "类型",
                    "C": "名称",
                    "T": "跟踪指数代码",
                    "U": "跟踪指数名称",
                    "X": "上市地",
                },
            )
            if n
            else ("Sheet1", 2, {"A": "代码", "B": "名称"})
        )
        for line, r in rows(directory / file, *args):
            if n and r["A"].startswith("数据来源") and not any(v for k, v in r.items() if k != "A"):
                continue
            try:
                code, suffix = split_code(r["A"])
            except ValueError as error:
                raise ValueError(f"{file} 第 {line} 行 {error}") from error
            (links if n else main)[code].append(dict(r, line=line, suffix=suffix))
    if not main or not links:
        raise ValueError("输入数据为空")
    return main, links
