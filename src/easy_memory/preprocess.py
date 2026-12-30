"""
零模型预清洗、脱敏、可见实体提取及固定证据映射。

@since 2026-12-28
@author Easy Coding With Qoder
"""

import base64
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .models import Evidence, EvidencePacket
from .util import CJK, clip_bytes, digest, normalize_text

REDACTED = "[已脱敏]"
PRIVATE_BLOCK = re.compile(r"(?is)-----BEGIN\s+[^\n-]*PRIVATE KEY-----.*?(?:-----END\s+[^\n-]*PRIVATE KEY-----|\Z)")
CREDENTIAL_KEY = (
    r"(?a:(?:[a-z0-9_-]*[_-])?(?:api[_-]?key|access[_-]?key(?:[_-]?id)?|secret(?:[_-]?(?:access[_-]?)?key)?"
    r"|private[_-]?key|client[_-]?secret|(?:auth|access|refresh|session)[_-]?token"
    r"|password|passwd|pwd|credential|token|auth))"
)
CREDENTIAL_OPTION = rf"--{CREDENTIAL_KEY}"
AUTH_HEADER = r"(?:(?:proxy-)?authorization|(?:set-)?cookie)"
SENSITIVE = re.compile(
    r"(?:[a-z][\w+.-]*://[^/\s:@]+:[^/\s@]+@[^\s]+"
    r"|(?<![a-z0-9_])(?:"
    r"bearer[ \t]+[a-z0-9._+/=-]+"
    r"|(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|mssql|jdbc)://[^\s]+"
    rf"|(?:{CREDENTIAL_OPTION}(?:[ \t]*=[ \t]*|[ \t]+)"
    rf"|(?<!-)[\"']?(?:{CREDENTIAL_KEY}|{AUTH_HEADER})[\"']?\s*[:=：]\s*)"
    r"(?:[^\n]*\\[ \t]*\n[ \t]*)*[^\n]+"
    r"|(?:github_pat_[a-z0-9_]{20,}|sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{12,}"
    r"|xox[baprs]-[a-z0-9-]{12,}|akia[a-z0-9]{16})(?![a-z0-9_])"
    r"|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]+))",
    re.IGNORECASE,
)
URL_REFERENCE = re.compile(r"(?ai:[a-z][a-z0-9+.-]*://[^\s]+)")
BASE64_CHAR = r"[A-Za-z0-9+/]"
BASE64_WRAPPED = "|".join(
    rf"(?:{BASE64_CHAR}{{{width}}}[ \t]*\n[ \t]*)+{BASE64_CHAR}{{2,{width}}}={{0,2}}"
    for width in (76, 64)
)
BASE64_LINE_END = r"(?=[ \t]*(?:\n|\Z))"
BASE64 = re.compile(
    rf"(?P<url>{URL_REFERENCE.pattern})"
    rf"|(?P<data_uri>(?i:data:[^\s;]+;base64,))(?:(?:{BASE64_WRAPPED}){BASE64_LINE_END}|{BASE64_CHAR}+=*)"
    rf"|(?<![A-Za-z0-9+/_\-.~@\\])(?:(?:{BASE64_WRAPPED}){BASE64_LINE_END}|{BASE64_CHAR}{{78,}}={{0,2}})"
    r"(?![A-Za-z0-9+/=_\-\\]|\.\w)"
)
JSON_START = re.compile(r"""\{(?=\s*")|\[(?=\s*(?:["'{\[]|-?[0-9]|true\b|false\b|null\b))""")
JSON_COLON = re.compile(r"\s*[:：]")
JSON_ARG_VALUE = re.compile(r"""\s*,\s*["']""")
PRIVATE_JSON_ARG = re.compile(CREDENTIAL_OPTION, re.IGNORECASE)
TOOL_BLOCK = r"tool[ _-]?(?:output|result)"
PRIVATE_JSON_KEY = re.compile(rf"(?:{TOOL_BLOCK}|reasoning|attachments?|diff[ _-]?str|{CREDENTIAL_KEY}|{AUTH_HEADER})",
                              re.IGNORECASE)
BLOCK_NAME = rf"(?:{TOOL_BLOCK}|reasoning|thinking|analysis|attachments?|diff[ _-]?str|system)"
BLOCK_TITLE = re.compile(rf"^[ \t]*{BLOCK_NAME}[ \t]*[:：]", re.IGNORECASE | re.MULTILINE)
LOG_LINE = (
    r"[ \t]*[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:[,.][0-9]{1,6})?(?:Z|[+-][0-9]{2}:?[0-9]{2})?[ \t]+"
    r"(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)[ \t]+\S[^\n]*"
)
LOG_EXCEPTION_END = (
    r"[ \t]*(?:[A-Za-z_]\w*\.)*[A-Za-z0-9_]*(?:Error|Exception|Warning|ExceptionGroup|KeyboardInterrupt|SystemExit)"
    r"[ \t]*(?::[^\n]*)?(?=\n|\Z)"
)
LOG_STACK = (
    r"[ \t]+(?:at[ \t]+[^ \t\n(]+\([^\n]*\)|\.\.\.[ \t]+[0-9]+[ \t]+more)[ \t]*(?=\n|\Z)"
    r"|[ \t]*(?:Caused by|Suppressed):[^\n]*"
    r"|[ \t]*Traceback \(most recent call last\):[ \t]*"
    rf"(?:\n(?!{LOG_LINE}|{LOG_EXCEPTION_END})[ \t]+\S[^\n]*)*+"
    rf"(?:\n{LOG_EXCEPTION_END})?"
)
STRUCTURED = re.compile(
    rf"^[ \t]*(?:{BLOCK_NAME}[ \t]*[:：][ \t]*(?:\n[ \t]*)?)?"
    r"(?P<fence>(?P<marker>[`~])(?P=marker){2,})[^\n]*\n.*?(?:^[ \t]*(?P=fence)(?P=marker)*[ \t]*$|\Z)"
    rf"|^[ \t]*(?P<title>{BLOCK_NAME})[ \t]*[:：].*?(?:^[ \t]*</(?P=title)[ \t]*>[ \t]*$|\Z)"
    rf"|<(?P<tag>{BLOCK_NAME})(?=[\s>])[^>]*>.*?(?:</(?P=tag)\s*>|\Z)|<!--.*?(?:-->|\Z)"
    r"|^[ \t]*(?:diff --git |@@ |\+\+\+ |--- |Index: )[^\n]*(?:\n(?:[ +\-@][^\n]*|\\ No newline[^\n]*))*"
    rf"|^(?:{LOG_LINE}(?:\n(?:{LOG_STACK}))*+(?:\n|\Z)){{6,}}"
    r"|^[ \t]*\{[^\n]{100,}\}[ \t]*$",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
PERSONAL = re.compile(r"(?i)(?:/Users/[^/\s]+|/home/[^/\s]+|[A-Z]:[\\/]Users[\\/][^\\/\s]+)(?=[/\\\s]|$)")
ENTITY = re.compile(r"(?<![\w./-])[A-Za-z_][A-Za-z0-9_-]*(?:(?:[.:/-])[A-Za-z0-9_][A-Za-z0-9_-]*)*(?![\w/-])")
PATH_WRAPPED = re.compile(
    r"\[(?P<label>[^\[\]\n]*)\]\((?P<target>(?:[^\s()]|\([^\s()]*\))+)\)"
    r"""|(?P<quote>["`]|(?<![A-Za-z0-9])')(?P<literal>[^\n]*?)(?P=quote)"""
    r"|“(?P<double>[^”\n]*)”|‘(?P<single>[^’\n]*)’"
)
CJK_PUNCTUATION = "，。、；：！？（）【】《》〈〉“”‘’「」『』…"
NFKC_SPAN = re.compile(rf"[^{CJK_PUNCTUATION}]+")
PATH_SEPARATOR = re.compile(rf"[\s{CJK_PUNCTUATION}]+")
PATH_BRACKETS = {"(": ")", "[": "]", "{": "}", "<": ">"}
LINE_REFERENCE = (
    r"(?:#L[0-9]+(?:C[0-9]+)?(?:-L?[0-9]+(?:C[0-9]+)?)?"
    r"|[:：][0-9]+(?:[:：][0-9]+)?(?:-[0-9]+(?:[:：][0-9]+)?)?)"
)
PATH_LINE_SUFFIX = re.compile(rf"{LINE_REFERENCE}\Z")
PATH_CHINESE_PROSE = re.compile(rf"{CJK.pattern}(?:\s*/\s*{CJK.pattern})+")
PATH_ATTACHED_SLASH = re.compile(r"(?<!\s)/|/(?!\s)")
PATH_SPACED = re.compile(
    rf"(?<![^\s{CJK_PUNCTUATION}])[A-Za-z0-9_@+.-]+[ \t]+/[ \t]+"
    rf"[^/\s{CJK_PUNCTUATION}]+\.[A-Za-z0-9][^/\s{CJK_PUNCTUATION}]*(?=\Z|[\s{CJK_PUNCTUATION}])"
)
COMPACT_HOST = r"(?:[a-z0-9-]+\.)+(?:com|org|net|edu|gov|io|dev|test|example|invalid|cn)"
PROTOCOL_RELATIVE = rf"//{COMPACT_HOST}(?::[0-9]+)?(?![A-Za-z0-9_.:-])"
ABS_PREFIX = r"(?:[A-Za-z]:[/\\]|~[/\\]|\.\.[/\\])"
ABS_ASCII_LEFT = r"[A-Za-z0-9_./\\]"
ABS_CHAR = rf"[^\s`<>{CJK_PUNCTUATION}]"
# 多字符键的冒号不是盘符；双斜杠只有明确连接网络主机时才保留。
ABS_UNIX = rf"(?:(?<![A-Za-z]:)|(?<={ABS_ASCII_LEFT}[A-Za-z]:))(?!(?ai:{PROTOCOL_RELATIVE}))/++"
ABS_REFERENCE = re.compile(
    rf"(?:(?<!{ABS_ASCII_LEFT}){ABS_PREFIX}"
    rf"|(?<![\w./\\]){ABS_UNIX}"
    rf"|(?<!{ABS_ASCII_LEFT}){ABS_UNIX}(?=[A-Za-z0-9_.+-]+/{ABS_CHAR}|"
    r"(?:Users|home|opt|etc|var|tmp|private|usr|bin|sbin|lib|srv|mnt|Volumes|Applications|Library|System|root|proc|sys|dev)"
    rf"(?=/|\b))){ABS_CHAR}+"
)
FILE_CHAR = r"[\w.+-]"
FILE_UNICODE_SEGMENT = rf"(?:(?a:{FILE_CHAR})*+(?![\x00-\x7f]){FILE_CHAR})"
# 行首没有显式分隔时不把中文动词并入相邻的 ASCII 文件名。
UNICODE_FILE_STEM = (
    rf"(?:(?<=[^\w/\\.\n]){FILE_UNICODE_SEGMENT}{FILE_CHAR}*"
    rf"|(?m:^){FILE_UNICODE_SEGMENT}+[0-9_.+-]*)"
)
BARE_FILE = re.compile(
    rf"(?:{UNICODE_FILE_STEM}|(?<![A-Za-z0-9_./@+-])\.?[A-Za-z0-9_][A-Za-z0-9_.+-]*)\."
    r"(?ai:pyi?|toml|jsonl?|ya?ml|ini|cfg|conf|xml|sql|[cm]?jsx?|tsx?|java|kt|gradle|go|rs|rb|sh|bash|zsh|"
    r"css|scss|html|txt|md|properties|lock|swift|c|cc|cpp|hpp?|csv|tsv|vue|svelte|proto|graphql|gql|"
    r"env|log|pdf|xlsx|docx|png|jpe?g|svg|wasm)"
    r"(?![A-Za-z0-9_/@+-]|\.[A-Za-z0-9_-])"
)
FILE_EXTENSION = r"\.[A-Za-z][A-Za-z0-9_+-]{0,11}"
BACKTICK_SPAN = re.compile(r"`([^`\n]+)`")
QUOTED_FILENAME = re.compile(rf"[^/\\\n]+?{FILE_EXTENSION}")
CODE_EXPRESSION = re.compile(r"[()\[\]{}=;<>|&$*?!]")
FILE_WITH_LINE = re.compile(
    rf"((?:{UNICODE_FILE_STEM}|(?<![A-Za-z0-9_./+-])[A-Za-z0-9_.+-]+){FILE_EXTENSION}){LINE_REFERENCE}"
    r"(?![A-Za-z0-9_+-]|\.[A-Za-z0-9_+-])"
)
FILE_REFERENCE = re.compile(rf"{FILE_WITH_LINE.pattern}|{BARE_FILE.pattern}")
REFERENCE_BRACKETS = {"(": ")", "[": "]"}
URL_CHAR = re.compile(r"[A-Za-z0-9._~:/?#@!$&*+,;=%-]")
URL_START = re.compile(
    r"(?ai:(?<![A-Za-z0-9_+./@-])(?:"
    r"(?P<scheme>(?!file://)[a-z][a-z0-9+.-]*://)"
    rf"|(?<!file:){PROTOCOL_RELATIVE}|{COMPACT_HOST}(?::[0-9]+)?/"
    rf"|(?P<port>{COMPACT_HOST}:[0-9]+(?![A-Za-z0-9_:-]|\.[A-Za-z0-9_-]))))"
)
IRI_SEGMENT = re.compile(r"(?=[^\x00-\x7f])\w[\w.~-]*(?=[/?#])")


@dataclass(frozen=True, slots=True)
class CleanText:

    """
    本地可保存的清洁正文和一票否决的敏感分类。

    @since 2026-12-28
    @author Easy Coding With Qoder
    """

    text: str

    sensitive: bool


def _base64_replacement(match: re.Match[str]) -> str:
    """
    保留普通 URL，扣留显式 Base64 数据 URI；裸编码不论换行均按含填充的规范长度判定。

    @param match 待分类的普通 URL、数据 URI 或 Base64 字面量。
    @return 统一脱敏标记或未命中敏感条件的原文。
    """
    if match["url"]:
        return match[0]
    if match["data_uri"]:
        return REDACTED

    encoded = "".join(match[0].split()).encode("ascii")
    if len(encoded) < 80 or len(encoded) % 4:
        return match[0]
    try:
        if base64.b64encode(base64.b64decode(encoded, validate=True)) == encoded:
            return REDACTED
    except ValueError:
        pass
    return match[0]


def redact(text: str) -> CleanText:
    """
    将明确敏感结构替换为统一标记，不保存原始值。

    @param text 已规范化候选文本。
    @return 替换结果和是否检测到敏感信号。
    """
    private, private_hits = PRIVATE_BLOCK.subn(REDACTED, text)
    # 先看完整编码，避免单行凭证规则先消耗首行、留下续行。
    encoded = BASE64.sub(_base64_replacement, private)
    redacted, sensitive_hits = SENSITIVE.subn(REDACTED, encoded)
    return CleanText(redacted, bool(private_hits or sensitive_hits or encoded != private))


def classify_sensitivity(text: str | None) -> bool:
    """
    从已处理证据识别禁止外发的持久标记；空摘录表示内容被完全扣留。

    @param text 入库摘录或 None。
    @return 是否应视为敏感。
    """
    return text is None or REDACTED in text


def normalize_visible_text(text: str) -> str:
    """
    统一字符宽度、换行和控制符，保留路径大小写及中文句读边界。

    @param text 原始或已清洗的正文。
    @return 可按相同字面约束比较的文本。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # 保留中文句读，以免落库后与文件名中的 ASCII 标点混淆。
    text = NFKC_SPAN.sub(lambda span: unicodedata.normalize("NFKC", span[0]), text)
    return "".join(ch for ch in text if ch in "\n\t" or not unicodedata.category(ch).startswith("C"))


def _without_private_json(text: str) -> CleanText:
    """
    扣留含禁止键或凭证 argv 的结构，不把字符串内的引号、括号当成边界。

    @param text 原样保留 JSON 分隔符的独立文本片段。
    @return 附带敏感信号的其余文本；边界损坏时从结构起点扣留到片段末尾。
    """
    kept, cursor, end = [], 0, 0
    while start := JSON_START.search(text, end):
        brackets = []
        quoted = None
        escaped = broken = sensitive = False
        for index in range(start.start(), len(text)):
            char = text[index]
            if quoted is not None:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == text[quoted]:
                    if not sensitive and brackets:
                        is_object = brackets[-1] == "}"
                        delimiter = JSON_COLON if is_object else JSON_ARG_VALUE
                        if delimiter.match(text, index + 1):
                            name = text[quoted + 1:index]
                            if char == '"' and "\\" in name:
                                try:
                                    name = json.loads(text[quoted:index + 1])
                                except json.JSONDecodeError:
                                    pass
                            names = PRIVATE_JSON_KEY if is_object else PRIVATE_JSON_ARG
                            sensitive = names.fullmatch(normalize_visible_text(name)) is not None
                    quoted = None
                continue

            if char == '"' or (char == "'" and brackets and brackets[-1] == "]"):
                quoted = index
            elif char in "{[":
                brackets.append("}" if char == "{" else "]")
            elif char in "}]":
                if brackets and char == brackets[-1]:
                    brackets.pop()
                    if not brackets and not broken:
                        end = index + 1
                        break
                else:
                    broken = True
        else:
            end = len(text)
        if sensitive:
            before = text[cursor:start.start()]
            prefix = before.rsplit("\n", 1)[-1].rstrip()
            # 同句的残缺前缀也标记扣留，避免本地规则把它当作完整陈述。
            if prefix and not prefix.endswith(("。", "！", "？", ".", "!", "?")):
                before += REDACTED
            kept.append(before)
            cursor = end
    if not kept:
        return CleanText(text, False)
    kept.append(text[cursor:])
    # 复用片段自带的换行，避免扣留内联对象后打断连续日志。
    return CleanText(kept[0] + "".join("\n" + part.removeprefix("\n") for part in kept[1:]), True)


def _clean_fragment(text: str) -> CleanText:
    """
    先扣留敏感 JSON，再清洗规范化后的剩余文本及其它非证据结构。

    @param text 与围栏隔离的独立文本片段或单个围栏区块。
    @return 片段内可保留的正文及敏感信号。
    """
    raw = _without_private_json(text)
    visible = normalize_visible_text(raw.text)
    normalized = _without_private_json(visible) if visible != raw.text else raw
    parts, start = [], 0
    sensitive = raw.sensitive or normalized.sensitive
    for block in STRUCTURED.finditer(normalized.text):
        parts.append(normalized.text[start:block.start()])
        sensitive = sensitive or BLOCK_TITLE.search(block[0]) is not None or redact(block[0]).sensitive
        start = block.end()

    parts.append(normalized.text[start:])
    clean = redact("\n".join(parts))
    return CleanText(clean.text, sensitive or clean.sensitive)


def _balanced_reference_end(text: str, start: int, chars: re.Pattern[str], *, iri: bool = False) -> int:
    """
    从引用正文起点向后扫描，遇外层或失配括号停止，剔除未闭合的末尾括号段。

    @param text 包含引用的可见文本。
    @param start 引用正文的起始下标。
    @param chars 括号外的合法单字符规则。
    @param iri 是否允许由明确分隔符夹住的国际化 URL 段。
    @return 平衡且合法的引用终点，不含终止符。
    """
    end, opened = start, []
    while end < len(text):
        char = text[end]
        if char in REFERENCE_BRACKETS:
            opened.append((REFERENCE_BRACKETS[char], end))
        elif char in ")]":
            if not opened or opened[-1][0] != char:
                break
            opened.pop()
        elif not chars.fullmatch(char):
            # 非 ASCII 段须在网址内有独立分隔，不把相邻中文正文当成网址。
            segment = IRI_SEGMENT.match(text, end) if iri and text[end - 1] in "/?#" else None
            if not segment:
                break
            end = segment.end()
            continue
        end += 1
    return opened[0][1] if opened else end


def _iter_url_spans(text: str) -> list[tuple[int, int]]:
    """
    定位外部 URL 的完整区间；支持嵌套括号，不吸收外层括号、句读或 file 协议。

    @param text 待扫描的可见文本。
    @return 按起点排序的互不重叠区间。
    """
    spans, end = [], 0
    for anchor in URL_START.finditer(text):
        if anchor.start() < end:
            continue
        start = anchor.end()
        end = start if anchor["port"] else _balanced_reference_end(text, start, URL_CHAR, iri=True)
        while end > start and text[end - 1] in ".,;:!?":
            end -= 1
        if not anchor["scheme"] or end > start:
            spans.append((anchor.start(), end))
    return spans


def without_compact_urls(text: str) -> str:
    """
    屏蔽边界明确的网络地址，不删除紧邻的正文或本地引用。

    @param text 待扫描路径的可见文本。
    @return 将网址替换为空格后的文本。
    """
    parts, start = [], 0
    for left, right in _iter_url_spans(text):
        parts.extend((text[start:left], " "))
        start = right
    return "".join((*parts, text[start:]))


def _bare_path(token: str) -> str:
    """
    只去裸路径外的句读和真正包裹整个路径的括号。

    @param token 含路径分隔符的独立裸字面量。
    @return 去除外部修饰后仍保留内部标点的字面量。
    """
    token = token.lstrip(",;:!?").rstrip(".,;:!?")
    while (closing := PATH_BRACKETS.get(token[:1])) and token.endswith(closing):
        opening, depth = token[0], 0
        for index, char in enumerate(token):
            if char == opening:
                depth += 1
            elif char == closing:
                depth -= 1
                if depth == 0:
                    break
        if depth or index != len(token) - 1:
            break
        token = token[1:-1]
    return token


def _path_literal(literal: str) -> str | None:
    """
    只比较本地文件引用，去掉文件协议和确定的行号后缀。

    @param literal 已去除外部引用语法的字面量。
    @return 保留文件名内部字符的路径，非路径返回 None。
    """
    if URL_REFERENCE.fullmatch(literal):
        scheme, literal = literal.split("://", 1)
        if scheme.lower() != "file":
            return None
    elif literal.startswith("//") and _iter_url_spans(literal) == [(0, len(literal))]:
        return None
    literal = PATH_LINE_SUFFIX.sub("", literal)
    token = literal.strip()
    if token == "/" or PATH_CHINESE_PROSE.fullmatch(token):
        return None
    if PATH_ATTACHED_SLASH.search(token) or PATH_SPACED.fullmatch(token):
        return literal
    return None


def extract_paths(text: str) -> set[str]:
    """
    提取 Markdown 文件目标、裸路径和引号路径，保留非行号后缀。

    @param text 待比较的候选正文或被引用证据。
    @return 统一字符宽度和路径分隔符后的路径集合，保留大小写。
    """
    text = normalize_visible_text(text).replace("\\", "/")
    paths, bare, start = set(), [], 0
    for match in PATH_WRAPPED.finditer(text):
        ref_start, ref_end = match.span()
        if ref_start < start:
            continue
        if match["target"] is not None:
            prefix = text[start:ref_start]
            # 同一字面量已有路径分隔符时，括号可能是文件名的一部分。
            if "/" in PATH_SEPARATOR.split(prefix)[-1]:
                continue
            bare.append(prefix)
            start = ref_end
            if path := _path_literal(match["target"]):
                paths.add(path)
            if "/" in match["label"]:
                paths.update(extract_paths(match["label"]))
            continue

        literal = match["literal"] or match["double"] or match["single"] or ""
        if "/" not in literal:
            continue
        bare.append(text[start:ref_start])
        if _iter_url_spans(literal):
            bare.append(literal)
            start = ref_end
            continue

        boundary = PATH_SEPARATOR.search(text, ref_end)
        start = boundary.start() if boundary else len(text)
        suffix = text[ref_end:start].rstrip(".,;:!?")
        if ref_start and suffix == PATH_BRACKETS.get(text[ref_start - 1]):
            suffix = ""
        if path := _path_literal(literal + suffix):
            paths.add(path)

    bare.append(text[start:])
    unwrapped = without_compact_urls("\n".join(bare))
    tokens = PATH_SEPARATOR.split(unwrapped)
    # 两侧都留空格时，仍将带目录名和文件名的写法作为完整引用核对。
    tokens.extend(match[0] for match in PATH_SPACED.finditer(unwrapped))
    for token in tokens:
        if "/" not in token:
            continue
        literal = _bare_path(token)
        absolute = [match[0] for match in ABS_REFERENCE.finditer(literal)]
        paths.update(path for ref in absolute or (literal,) if (path := _path_literal(ref)))
    return paths


def extract_compact_paths(text: str) -> set[str]:
    """
    为外发复核提取文件引用；带空格的反引号文件名不可拆开。

    @param text 待外发的清洗前或清洗后文本。
    @return 去除行号并保留大小写的本地文件引用，不含普通网址。
    """
    visible = normalize_visible_text(text).replace("\\", "/")
    local = without_compact_urls(visible)
    paths = extract_paths(visible)

    def unquote(match: re.Match[str]) -> str:
        """
        完整文件名只核对一次；其余反引号正文保留内部文件引用供后续扫描。

        @param match 一段反引号引用。
        @return 由空格隔开的内部原文；已提取完整文件名时只返回空格。
        """
        name = PATH_LINE_SUFFIX.sub("", match[1].strip())
        if QUOTED_FILENAME.fullmatch(name) and not CODE_EXPRESSION.search(name):
            paths.add(name)
            return " "
        return f" {match[1]} "

    bare = BACKTICK_SPAN.sub(unquote, local)
    paths.update(match[1] or match[0] for match in FILE_REFERENCE.finditer(bare))
    return paths


def sanitize_text(text: str, *, home: Path | None = None, project: Path | None = None) -> CleanText:
    """
    以区块为边界隔离敏感结构，保留清洁片段供本地治理。

    @param text 来源筛选后的正文或人工输入。
    @param home 用于屏蔽运行目录的真实路径。
    @param project 用于将项目路径转成相对引用的真实根目录。
    @return 清洁文本和禁止外发信号；无法安全分类时清空受影响内容。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    parts, start, sensitive = [], 0, False
    for block in STRUCTURED.finditer(text):
        if not block["fence"]:
            continue
        # 只用围栏切开 JSON 解析，避免字符串里的标签先截断敏感对象。
        clean = _clean_fragment(text[start:block.start()])
        parts.append(clean.text)
        sensitive = sensitive or clean.sensitive or _clean_fragment(block[0]).sensitive
        start = block.end()

    clean = _clean_fragment(text[start:])
    parts.append(clean.text)
    text = "\n".join(parts)
    if project is not None and project != Path("/"):
        text = text.replace(str(project) + "/", "./")
        text = re.sub(re.escape(str(project)) + rf"(?=[\s{CJK_PUNCTUATION}]|\Z)", "项目目录", text)
    for prefix in (home, Path.home()):
        if prefix is not None and prefix != Path("/"):
            text = re.sub(re.escape(str(prefix)) + r"(?=[/\s]|$)", "~", text)
    text = PERSONAL.sub("~", text)
    parts, start = [], 0
    for left, right in [*_iter_url_spans(text), (len(text), len(text))]:
        plain = ABS_REFERENCE.sub(lambda match: match[0] if match[0].startswith(("~/", "~\\")) else "[本地路径]",
                                  text[start:left])
        parts.extend((plain, text[left:right]))
        start = right
    text = "\n".join(" ".join(line.split()) for line in "".join(parts).splitlines() if line.strip()).strip()
    sensitive = sensitive or clean.sensitive or REDACTED in text
    if sensitive and not text.replace(REDACTED, "").strip(" \n:;,.，；。"):
        return CleanText("", True)
    return CleanText(text, sensitive)


def extract_entities(text: str) -> tuple[str, ...]:
    """
    提取可精确匹配的类名、路径、配置键等代码实体。

    @param text 清洁事实正文。
    @return 保留出现顺序且去重的规范化实体。
    """
    return tuple(dict.fromkeys(normalize_text(m[0]) for m in ENTITY.finditer(text)))


def cjk_bigrams(text: str) -> tuple[str, ...]:
    """
    对各连续 CJK 片段分别生成相邻二元词，不跨标点。

    @param text 规范化文本。
    @return 出现顺序稳定且去重的二元词。
    """
    return tuple(dict.fromkeys(m[0][i:i + 2] for m in CJK.finditer(text) for i in range(len(m[0]) - 1)))


def content_digest(role: str, text: str, sensitive: bool = False) -> str:
    """
    对脱敏后的语义内容计版本，不将原始秘密纳入摘要。

    @param role 证据角色。
    @param text 已清洁的正文。
    @param sensitive 是否含禁止外发标记。
    @return 可稳定比较的内容摘要。
    """
    return digest([role, text, "local" if sensitive else "text"])


def build_packet(project: str, rows, max_candidates: int, *, sensitive: bool = False,
                 excerpt_bytes: int | None = 1024) -> EvidencePacket:
    """
    按持久化序号构建证据包；本地可使用完整清洁摘录，外发默认保持单条 1024 字节。

    @param project 匿名项目键。
    @param rows 联接 job_events 的可用证据行，摘录已清洗。
    @param max_candidates 单包候选份数上限。
    @param sensitive 会话或包上下文是否禁止外发。
    @param excerpt_bytes 单条摘录的字节上限；None 表示本地使用完整摘录。
    @return 编号与实际证据一致的证据包。
    """
    evidence = tuple(Evidence(f"e{r['seq']}", r["role"],
                              r["excerpt"] if excerpt_bytes is None else clip_bytes(r["excerpt"], excerpt_bytes), r["id"])
                     for r in rows if r["excerpt"])
    return EvidencePacket(project, evidence, max_candidates, sensitive)
