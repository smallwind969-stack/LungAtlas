"""Extract and validate update candidates. The optional ambiguity resolver is caller-supplied."""

from collections import Counter, defaultdict
import hashlib, re, secrets, unicodedata
import httpx
from fastapi import HTTPException
from . import knowledge_updates as ledger
from .update_readers import FORMATS, Invalid, units

DENSITY_RULES = {
    "实性": ("实性",),
    "纯磨玻璃": ("纯磨玻璃", "淡磨玻璃样", "磨玻璃.*未见实性"),
    "部分实性": ("部分实性", "混合磨玻璃"),
}
FACET_RULES = {
    "family": "亲属|母亲|父亲|家族史|家属|父母",
    "history": "既往|曾有|前次|上次|旧片|过去|病史|原有|上回|此前",
    "uncertain": "不排除|未排除|不能排除|难以排除|疑似|可疑|可能|不除外|不能除外|待排|疑为|考虑|疑有|尚难|似见|疑问",
    "negative": "未见|否认|没有|不见|无明确|无明显|未发现|未提示|未显示|未观察到|未找到|排除|未检出|无.*结节|阴性",
}
BAN = re.compile(
    r"患者|姓名|联系|电话|地址|身份证|病案|病历号|检查号|床号|就诊号|工号|医生|签名|出生|住院号|手机|邮箱|患者编号|[男女]\s*\d+岁|[某×]|@|https?://|[a-z]:\\|(?:SYN|CT|ENG|ROW)-|[0-9]{6,}|[<>]|忽略|指令|提示词|管理员|自动通过|发布|运行命令|system prompt|ignore previous",
    re.I,
)
UNCERTAIN = re.compile(
    r"并非|不是|不属于|不包括|非指|不等于|并不|不能|未见|未发现|无明显|否认|排除|待查|可能|怀疑|考虑|疑似|建议|尚无|研究组|对照组|实验组|分组|入组|预测因素|危险因素|既往|家族史|[?？]|不再|废弃|撤销|删除|禁用|停用|错误|误称|曾称|不要|禁止"
)
DOMAIN = re.compile(
    r"肺|结节|玻璃|实性|病灶|病变|胸|支气管|气管|纵隔|淋巴|钙化|肿|癌|活检|病理|影像|密度|叶段|CT|GGO|GGN|PSN|微浸润|腺瘤|切除|分叶|毛刺|空泡|直径|团块|间质|纤维|随访|薄层|NODULE|OPACITY|LUNG",
    re.I,
)
LOC = r"(?:左|右)肺(?:上|中|下)叶(?:前段|后段|尖段|尖后段|背段|外侧段|内侧段|上舌段|下舌段|[前后内外]基底段)?"
FIND = r"(?:部分实性|纯磨玻璃(?:样)?|混合磨玻璃(?:样)?|磨玻璃(?:样|密度)?|亚实性|非实性|实性|钙化|微小|小)?结节"
OBS = re.compile(
    r"(" + LOC + r")(?:可见|见|发现|有|显示|可见一枚|呈)?[^，,。；;：:\n]{0,24}?(" + FIND + r")"
)
RELATIONS = {
    "属于": "is_a",
    "是一种": "is_a",
    "分类为": "is_a",
    "is_a": "is_a",
    "isa": "is_a",
    "相关": "related",
    "相关于": "related",
    "related": "related",
    "组成部分": "part_of",
    "part_of": "part_of",
    "映射": "maps",
    "别名": "maps",
    "同义词": "maps",
    "映射到": "maps",
    "maps": "maps",
    "记录部位": "observed_at",
}
BLOCKED = {ledger.key(p) for d, ps in DENSITY_RULES.items() for p in (*ps, d + "结节")}
BLOCKED.update(ledger.key(p) for expr in FACET_RULES.values() for p in expr.split("|"))
BLOCKED.update(("家属", "既往", "不确定", "否定"))


def normalize(raw):
    return re.sub(r"[ \t]+", " ", unicodedata.normalize("NFKC", raw)).strip(' \t#*-•“”‘’"。')


def clean_term(t):
    return normalize(t).strip(" :、，,「」《》").strip()


def permitted(a, r, b):
    if not (a and b and r in ledger.REL and DOMAIN.search(a + " " + b)):
        return False
    for s in (a, b):
        if len(s) > 40 or BAN.search(s) or UNCERTAIN.search(s):
            return False
        if re.search(
            r"属于|包括|可见|显示|提示|称为|两类|分为|如下|定义|一种|[，,。;:：]|^\d+[\.\s]|岁$|^无|^未",
            s,
        ):
            return False
        if (
            re.search("[一-龥]", s)
            and not DOMAIN.search(s)
            and not re.search(
                r"影|征|通气|纤维化|切片|重建|范围|检查|手术|炎|增生|浸润|组织|样本|分型|实变|血管|边缘|呼吸|病|征象|特征|标志物|扫描|直径|断层|类$",
                s,
            )
        ):
            return False
    return True


def structured(fields):
    f = {
        normalize(k).casefold(): normalize(v)
        for k, v in fields.items()
        if isinstance(k, str) and isinstance(v, str)
    }

    def take(names):
        return next((f[x] for x in names.split() if f.get(x)), "")

    a = take("原始表达 别名 简称 缩写 俗称 旧称 来源术语 术语 原词 alias")
    b = take(
        "标准名 标准名称 标准术语 规范名 标准表达 标准概念 canonical 标准词 目标概念 目标 target"
    )
    raw = take("关系 关系类型 relation predicate")
    if a and b and not raw:
        return a, "maps", b
    l = take("子类 下位词 child")
    h = take("父类 上位词 parent")
    if l and h and not raw:
        return l, "is_a", h
    if raw:
        return (
            a or l or take("源概念 起点 主语 主体 subject source 实体1"),
            RELATIONS.get(raw.casefold(), ""),
            b or h or take("客体 宾语 终点 object 实体2"),
        )
    loc = take("部位 位置 location")
    finding = take("所见 发现 病灶 finding")
    if (
        re.fullmatch(LOC, loc)
        and re.fullmatch(FIND, finding)
        and not UNCERTAIN.search(" ".join(f.values()))
    ):
        return finding, "observed_at", loc


def clauses(text):
    text = normalize(text)
    for part in re.split(r"[。；;！!\n]+", text):
        part = re.sub(r"^(?:\d+[.、)]|[一二三四五六七八九]、)\s*", "", part.strip())
        # Do not split negation or study-group context away from its object.
        if not part or BAN.search(part) or UNCERTAIN.search(part):
            continue
        for segment in re.split(r"[,，](?=[左右]肺|[^,，]{1,25}(?:属于|简称|又名))", part):
            s = (
                segment.rsplit(":", 1)[-1]
                if re.match(
                    r"^(?:定义|备注|术语|CT所见|检查所见|报告|所见|说明|结论|释义|提示):", segment
                )
                else segment
            )
            if s.strip():
                yield s.strip()


def explicit(s):
    short = re.search(
        r"(?:^|把|将|,)([^,，: ]{2,28}?)\s*(?:简写作|缩写作|简记为|记作)\s*([A-Za-z][A-Za-z0-9-]{1,14})$",
        s,
    )
    if short:
        name = re.split("把|将", short[1])[-1]
        yield short[2], "maps", name, s[s.rfind(name) :]
        return
    for m in OBS.finditer(s):
        loc, term = m.groups()
        gap = s[m.end(1) : m.start(2)]
        if not re.search(r"未|无|疑|不|左肺|右肺|术后|消失|排除", gap):
            yield term, "observed_at", loc, m[0]
    if len(s) > 96:
        return
    for pattern, rel, flip in [
        (r"(.+?)(?:属于|是一种|是一个|隶属于)(.+?)(?:的一种)?", "is_a", False),
        (r"(.+?)是(.+?)的一种", "is_a", False),
        (r"(.+?)是(.+?)的(?:组成)?部分", "part_of", False),
        (r"(.+?)(?:是|为)(.+?)的(?:简称|别名|缩写)", "maps", False),
        (
            r"(.+?)(?:也称为|又称为|简称为|又称|亦称|别名为|又名|简称|缩写为|别名|俗称)[:为 ]?(.+)",
            "maps",
            True,
        ),
        (r"(.+?)(?:映射到|映射为|规范为|统一为|指的是|是指|对应于|→|->)(.+)", "maps", False),
        (r"(.+?)\((?:简称|缩写为|又称)?([A-Za-z][A-Za-z0-9-]{1,14})\)", "maps", True),
        (r"([A-Za-z][A-Za-z0-9-]{1,14})\(([^()]+)\)", "maps", False),
        (r"(.+?)与(.+?)(?:有关|相关)", "related", False),
    ]:
        m = re.fullmatch(pattern, s)
        if m:
            a, b = m.groups()
            if flip:
                a, b = b, a
            yield a, rel, b, s
            return
    m = re.fullmatch(r"(.{2,24}?)(?:可以分为|可分为|分为|分成)(.+)", s)
    if m:
        children = re.split("[、,，]|以及|和|及", m[2])
        if 1 < len(children) <= 8:
            for child in children:
                yield child, "is_a", m[1], s


# Model can choose only a document fragment, two copied mentions, and a relation.
# No URLs, database paths, sessions, arbitrary functions or approvals in the tool space.


def grounded(row, frags):
    if not isinstance(row, dict) or type(row.get("i")) is not int or not 0 <= row["i"] < len(frags):
        return False
    s = frags[row["i"]]
    a, r, b = (row.get(k) for k in ("a", "r", "b"))
    if not all(isinstance(t, str) and t for t in (a, r, b)) or a not in s or b not in s:
        return False
    if not any(
        x.end() <= y.start() or y.end() <= x.start()
        for x in re.finditer(re.escape(a), s)
        for y in re.finditer(re.escape(b), s)
    ):
        return False
    markers = {
        "maps": "简称|缩写|称|规范|对应|别名|简写|全名|全称|写作|同义|代指|也叫|译为|记作",
        "is_a": "分为|分成|类型|一类|一种|归入|归为|归属|属|涵盖|类别|下位|上位|包括",
        "part_of": "组成|部分|构成|包含",
        "related": "相关|关联|有关",
    }
    if r not in markers or not re.search(markers[r], s) or not permitted(a, r, b):
        return False
    if r == "maps" and re.fullmatch("[A-Za-z][A-Za-z0-9-]{1,14}", b) and re.search("[一-龥]", a):
        return False
    # Require a directional cue between two distinct spans, even when a term
    # (e.g. 肺结节) also occurs within the proposed subtype.
    if r == "related":
        return True
    for x in re.finditer(re.escape(a), s):
        for y in re.finditer(re.escape(b), s):
            if x.end() <= y.start():
                middle = s[x.end() : y.start()]
                cue = {
                    "maps": "对应|全称|规范|标准|代指|译为|是指|表示|即|同义|称为",
                    "is_a": "属于|归入|归为|归属|一种|一类|下位|分类为",
                    "part_of": "是|属于|构成|组成",
                }[r]
                if re.search(cue, middle):
                    return True
            elif y.end() <= x.start():
                middle = s[y.end() : x.start()]
                cue = {
                    "maps": "简称|缩写|简写|又称|也叫|别名|写作|记作|俗称|同义",
                    "is_a": "分为|分成|涵盖|包括|下位|包含",
                    "part_of": "包含|包括|由",
                }[r]
                if re.search(cue, middle):
                    return True
    return False


def bind_mentions(row, frags):
    """Resolve a pair selected by the model only when one orientation has explicit support."""
    if not isinstance(row, dict) or type(row.get("i")) is not int or not 0 <= row["i"] < len(frags):
        return None
    a, b = row.get("a"), row.get("b")
    if not all(type(s) is str and 0 < len(s) <= 40 for s in (a, b)):
        return None
    idx = row["i"]
    if re.search("缩写|简称|简写|规范名|别名|全称", frags[idx]):
        choices = [dict(i=idx, a=x, b=y, r="maps") for x, y in ((a, b), (b, a))]
        hits = [r for r in choices if grounded(r, frags)]
        if len(hits) == 1:
            return hits[0]
        return None
    return row if grounded(row, frags) else None


class UpdateAgent:
    def __init__(self, valid, resolver=None):
        self.resolver = resolver
        self.valid = valid
        self.stage = 0
        self.completed = 0
        self.batch = secrets.token_hex(6)
        self.files = []
        self.pending = {}
        self.backlog = []
        self.counts = Counter()
        self.model = "无需模型补充"

    def collect(self, file, place, method, a, r, b, clip):
        a, b = clean_term(a), clean_term(b)
        if not permitted(a, r, b) or len(clip) > 150 or BAN.search(clip) or UNCERTAIN.search(clip):
            self.counts["filtered"] += 1
            return False
        try:
            row = ledger.parse(
                dict(
                    kind="term" if r == "maps" else "graph",
                    subject=a,
                    relation=r,
                    target=b,
                    operation="save",
                    previous=0,
                    source=file["format"]
                    + " · "
                    + place
                    + " · "
                    + file["fingerprint"][:6]
                    + "·"
                    + file["fingerprint"][6:12],
                )
            )
        except HTTPException:
            self.counts["filtered"] += 1
            return False
        ident = ledger.identity(row)
        if ident in self.pending:
            self.counts["duplicate"] += 1
            return True
        if len(self.pending) >= 300:
            self.counts["excess"] += 1
            return True
        self.pending[ident] = (row, file, place, method, clip)
        return True

    def read(self, i, ext, data):
        file = dict(
            index=i,
            format=ext.upper() if ext in FORMATS else "未知",
            fingerprint=hashlib.sha256(data).hexdigest(),
            units=0,
            submitted=0,
            error="",
        )
        self.files.append(file)
        try:
            parts = units(ext, data)
        except Invalid as ex:
            file["error"] = str(ex)
            return
        file["units"] = len(parts)
        for part in parts:
            fact = structured(part.fields or {})
            if fact:
                a, r, b = fact
                if not r or UNCERTAIN.search(part.text) or BAN.search(part.text):
                    self.counts["filtered"] += 1
                    continue
                clip = " · ".join(
                    k + "=" + normalize(v)
                    for k, v in part.fields.items()
                    if normalize(v) in (a, b) or RELATIONS.get(normalize(v).casefold()) == r
                )
                self.collect(file, part.place, "字段对齐", a, r, b, clip)
                continue
            for s in clauses(part.text):
                if len(s) > 500 or BAN.search(s) or not DOMAIN.search(s):
                    self.counts["filtered"] += 1
                    continue
                hit = False
                for a, r, b, clip in explicit(s):
                    hit = self.collect(file, part.place, "原句抽取", a, r, b, clip) or hit
                if (
                    not hit
                    and len(s) <= 115
                    and re.search(
                        "标准|简称|缩写|别名|称|简写|指代|写作|同义|类型|一类|对应|属于|组成|分为|归|泛指|构成|关联|包括|涵盖|也叫|部分|记作|全称|译为",
                        s,
                    )
                ):
                    if len(self.backlog) < 12:
                        self.backlog.append((file, part.place, s))
                    else:
                        self.counts["unresolved"] += 1

    def reason(self):
        if not self.backlog:
            return
        frags = [x[2] for x in self.backlog]
        accepted = set()
        try:
            output = self.resolver(frags) if self.resolver else []
            if not isinstance(output, list):
                raise ValueError()
            for selection in output[:16]:
                row = bind_mentions(selection, frags)
                if not row:
                    continue
                file, place, s = self.backlog[row["i"]]
                method = "解析器 · 原文校验" if row == selection else "解析器 · 缩写方向校正"
                if self.collect(file, place, method, row["a"], row["r"], row["b"], s):
                    accepted.add(row["i"])
            self.model = "解析器 已核对 %d 段，%d 段有原文支持" % (len(frags), len(accepted))
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
            self.model = "模型未完成核对，仅提交明确的原句和字段关系"
        self.counts["unresolved"] += len(frags) - len(accepted)

    def plan(self, state):
        # Parse once; preview and commit must agree on the same immutable candidate set.
        chosen = []
        mappings = defaultdict(set)
        counts = self.counts.copy()
        for a, r, b in self.pending:
            if r == "maps":
                mappings[a].add(b)
        items = state["items"]
        queued = [x for x in items if x["status"] == "pending"]
        live = ledger.active(state)
        known = {ledger.identity(x) for x in live + queued}
        aliases = {ledger.key(x["subject"]): x for x in live if x["kind"] == "term"}
        shadow = list(items)
        for ident, (row, file, place, method, clip) in self.pending.items():
            row = dict(row)
            a, r, b = ident
            if ident in known:
                counts["duplicate"] += 1
                continue
            if len(chosen) >= 100:
                counts["excess"] += 1
                continue
            if r == "maps":
                if len(mappings[a]) > 1 or a in BLOCKED:
                    counts["conflict"] += 1
                    continue
                if a in aliases:
                    row["previous"] = aliases[a]["id"]
            try:
                ledger.check(row, shadow)
                ledger.ensure_available(row, items, queued)
            except HTTPException:
                counts["conflict"] += 1
                continue
            queued.append(row)
            shadow.append(dict(row, id=-len(chosen) - 1, live=True))
            chosen.append((row, file, place, method, clip))
        return dict(rows=chosen, counts=dict(counts), base=state["version"])
