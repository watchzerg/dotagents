"""下载整理的分类规则与文件名转换，源自 bangou-shelf。"""

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

_EXPLICIT_TOKEN_BOUNDARY_CHARS: frozenset[str] = frozenset(
    " \t\n\r\f\v._-=+[](){}/\\|,;:'\"~!?@#%&*`<>《》「」【】〔〕〈〉"
)

_UNICODE_BOUNDARY_CATEGORIES: frozenset[str] = frozenset(("Z", "P"))


_HAN_MAP = str.maketrans(
    "佈傢傳區圖墰壇壓壜廻掃機發眎眡碼種維網縮罈罎聯視論迴逥閤髮",
    "布家传区图坛坛压坛回扫机发视视码种维网缩坛坛联视论回回合发",
)


def normalize_for_match(text: str) -> str:
    """依次转为简体、折叠大小写，最后做 NFKC 归一化。"""
    return unicodedata.normalize("NFKC", text.translate(_HAN_MAP).casefold())


def _is_token_boundary_char(ch: str) -> bool:
    """单字符是否为 token 分隔符（规范化后的 haystack / needle 侧邻接判断）。"""
    if ch in _EXPLICIT_TOKEN_BOUNDARY_CHARS:
        return True
    return unicodedata.category(ch)[0] in _UNICODE_BOUNDARY_CATEGORIES


def _haystack_contains_bounded_needle(hay: str, needle: str) -> bool:
    """``hay`` 中是否存在 ``needle`` 的一次出现，且该出现左右满足 token 边界。"""
    if not needle:
        return False
    start_search = 0
    hay_len = len(hay)
    needle_len = len(needle)
    while True:
        pos = hay.find(needle, start_search)
        if pos < 0:
            return False
        left_ok = pos == 0 or _is_token_boundary_char(hay[pos - 1])
        end_pos = pos + needle_len
        right_ok = end_pos >= hay_len or _is_token_boundary_char(hay[end_pos])
        if left_ok and right_ok:
            return True
        start_search = pos + 1


def first_matching_keyword(name: str, keywords: tuple[str, ...]) -> str | None:
    """按给定顺序返回首个命中的原始关键字，要求匹配位置两侧均有分隔符或已到串端。"""
    if not keywords:
        return None
    hay = normalize_for_match(name)
    for raw in keywords:
        if not raw:
            continue
        if _haystack_contains_bounded_needle(hay, normalize_for_match(raw)):
            return raw
    return None


def name_matches_any_keyword(name: str, keywords: tuple[str, ...]) -> bool:
    return first_matching_keyword(name, keywords) is not None


# CamelCase 拆词相关常量
# 两条规则：小写→大写边界；连续大写后遇到"大写+小写"时，在前一个大写前断开
_CAMEL_SPLIT_RE: re.Pattern[str] = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
# 关键词内已有分隔符时不做 CamelCase 展开，避免产生无意义变体（如 JAV-.VR）
_HAS_SEPARATOR_RE: re.Pattern[str] = re.compile(r"[._\- ]")

_DEFAULT_VARIANT_SEPARATORS: tuple[str, ...] = (".", "_", "-", " ")


def split_camelcase_tokens(keyword: str, no_split: frozenset[str]) -> list[str]:
    """拆分 CamelCase 词根，保留 VR、TGirls 等受保护的整词。"""
    if not no_split:
        return [t for t in _CAMEL_SPLIT_RE.split(keyword) if t]

    # 按词根长度降序排列，确保较长词根优先匹配
    sorted_ns = sorted(no_split, key=len, reverse=True)
    ns_pattern = "|".join(re.escape(w) for w in sorted_ns)
    # re.split 带捕获组时，结果交替为：未保护段、保护段、未保护段…
    parts = re.split(f"({ns_pattern})", keyword)

    tokens: list[str] = []
    for i, part in enumerate(parts):
        if not part:
            continue
        if i % 2 == 1:
            # 奇数位为捕获到的 no_split 词根，直接保留
            tokens.append(part)
        else:
            tokens.extend(t for t in _CAMEL_SPLIT_RE.split(part) if t)
    return tokens


def expand_keyword_to_variants(
    keyword: str,
    no_split: frozenset[str],
    separators: tuple[str, ...] = _DEFAULT_VARIANT_SEPARATORS,
) -> tuple[str, ...]:
    """为无分隔符的 CamelCase 关键字添加四种拆词变体。"""
    if _HAS_SEPARATOR_RE.search(keyword):
        return (normalize_for_match(keyword),)

    tokens = split_camelcase_tokens(keyword, no_split)
    if len(tokens) <= 1:
        return (normalize_for_match(keyword),)

    seen: list[str] = []

    def _add(v: str) -> None:
        n = normalize_for_match(v)
        if n not in seen:
            seen.append(n)

    _add(keyword)
    for sep in separators:
        _add(sep.join(tokens))
    return tuple(seen)


def expand_keywords_camelcase(
    keywords: tuple[str, ...],
    no_split: frozenset[str],
    separators: tuple[str, ...] = _DEFAULT_VARIANT_SEPARATORS,
) -> tuple[str, ...]:
    """按原有顺序展开关键字元组。"""
    result: list[str] = []
    for kw in keywords:
        if kw:
            result.extend(expand_keyword_to_variants(kw, no_split, separators))
    return tuple(result)


DEFAULT_CAMELCASE_NO_SPLIT_WORDS: frozenset[str] = frozenset(
    {
        "VR",
        "TGirls",
    }
)
"""CamelCase 拆词时不可细拆的词根黑名单。

用于 ``expand_keywords_camelcase``：黑名单内的词根在拆词时保持完整，
例如 ``VRedging`` 拆为 ``["VR", "edging"]`` 而非 ``["V", "Redging"]``。
可按需手工扩充。
"""

DEFAULT_JUNK_KEYWORDS: tuple[str, ...] = (
    "FC2-PPV",
    "RARBG_DO_NOT_MIRROR",
    "发布器",
    "社区回家指南",
    "论坛文宣",
    "美女直播",
    "手机网址",
    "新地址",
    "扫码",
    "二维码",
    "影视联盟",
    "安卓APP",
    "文宣",
    "手机版网址",
    "_ 1024_ b56",
    "种子压缩合集",
    "SIS001影视联盟",
    "宣传图",
    "論壇文宣",
)

DEFAULT_JUNK_CLEANUP_MAX_BYTES: int = 100 * 1024 * 1024
"""junk 关键字命中的文件须 ``st_size`` 严格小于该值（100MiB）才删除。

扩展名 / 0 字节规则不受此约束。
"""

DEFAULT_JUNK_KEYWORDS_EXPANDED: tuple[str, ...] = expand_keywords_camelcase(
    DEFAULT_JUNK_KEYWORDS, DEFAULT_CAMELCASE_NO_SPLIT_WORDS
)
"""``DEFAULT_JUNK_KEYWORDS`` 的 CamelCase 变体展开，全仓库只在此计算一次。"""

DEFAULT_JAV_VR_SERIAL_PREFIXES: frozenset[str] = frozenset(
    {
        "3DSVR",
        "AJVR",
        "AQUCO",
        "ASVR",
        "ATVR",
        "AVERV",
        "AVOPVR",
        "AVVR",
        "BIBIVR",
        "BIKMVR",
        "CAFR",
        "CAMI",
        "CAPI",
        "CASMANI",
        "CBIKMV",
        "CCVR",
        "CJVR",
        "CLVR",
        "COSVR",
        "CRVR",
        "DANDYVR",
        "DLVSS",
        "DOCVR",
        "DORI",
        "DOVR",
        "DPVR",
        "DSVR",
        "DTVR",
        "EBVR",
        "ETVTM",
        "EXBVR",
        "EXHQVR",
        "EXVR",
        "FCVR",
        "FSVR",
        "GOPJ",
        "HNVR",
        "HUNVR",
        "HVR",
        "IPVR",
        "JAVR",
        "JUVR",
        "KAVR",
        "KBVR",
        "KIVR",
        "KIWVR",
        "KMVR",
        "KOLVR",
        "MANIVR",
        "MAXVR",
        "MAXVRH",
        "MDVR",
        "MIVR",
        "MMCPVR",
        "MTVR",
        "MUM",
        "MXVR",
        "NHVR",
        "NJVR",
        "NKKVR",
        "OCVR",
        "OPG",
        "OYCVR",
        "PMAXVR",
        "PPVR",
        "PRDVR",
        "PRVR",
        "PXVR",
        "PYDVR",
        "PYMVR",
        "RCTVR",
        "RSRVR",
        "SAVR",
        "SCVR",
        "SIVR",
        "SPIVR",
        "SQTEVR",
        "TKRM",
        "TMAVR",
        "TPVR",
        "URVRSP",
        "VOVS",
        "VRGL",
        "VRKM",
        "VRTB",
        "VRVR",
        "VVVR",
        "WAVR",
        "WOW",
        "WPVR",
    }
)
"""番号前缀属于此集合的 JAV 视频归入 files_video_jav_vr；其余已识别番号归入 files_video_jav。"""

DEFAULT_JAV_FILENAME_STRIP_SUBSTRINGS: tuple[str, ...] = (
    "BBS-2048",
    "BIG-2048",
    "CHD-1080",
    "DHD-1080",
    "FUN-2048",
    "HJD-2048",
    "PP-168",
    "RH-2048",
    "XHD-1080",
    "CCTV-12306",
)

DEFAULT_VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".asf",
        ".mp4",
        ".avi",
        ".mkv",
        ".mov",
        ".wmv",
        ".flv",
        ".webm",
        ".rmvb",
        ".rm",
        ".mpg",
        ".mpeg",
        ".m4v",
        ".ts",
        ".m2ts",
        ".vob",
        ".divx",
        ".3gp",
    },
)

DEFAULT_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".bmp",
        ".gif",
        ".tiff",
    },
)

DEFAULT_SUBTITLE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".srt",
        ".ass",
        ".ssa",
        ".sub",
        ".vtt",
        ".idx",
        ".sup",
    },
)

DEFAULT_ARCHIVE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".zip",
        ".rar",
        ".7z",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
    },
)

DEFAULT_MUSIC_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".flac",
        ".ape",
        ".mp3",
        ".m4b",
        ".m4a",
        ".fxp",
        ".mka",
        ".cue",
        ".m3u",
        ".m3u8",
        ".wav",
        ".aac",
        ".ogg",
        ".opus",
        ".wma",
        ".aiff",
        ".aif",
        ".dsf",
        ".dff",
        ".wv",
        ".mpc",
        ".tta",
        ".pls",
    },
)

DEFAULT_MISC_FILE_DELETE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".tmp",
        ".temp",
        ".bak",
        ".old",
        ".url",
        ".lnk",
        ".mhtml",
        ".html",
        ".htm",
        ".nfo",
        ".chm",
        ".txt",
        ".xml",
        ".exe",
        ".scr",
        ".md",
        ".sfv",
        ".pdf",
        ".doc",
        ".docs",
        ".bat",
        ".cmd",
        ".pif",
        ".js",
        ".vbs",
        ".log",
        ".website",
        ".desktop",
        ".webloc",
        ".ds_store",
        ".torrent",
        ".rtf",
        ".ini",
        ".cfg",
        ".db",
        ".nzb",
        ".!ut",
        ".part",
        ".crdownload",
        ".aria2",
        ".ydl",
        ".apk",
        ".!qb",
        ".nrg",
        ".iso",
        ".dmg",
        ".mdf",
        ".mds",
        ".mdx",
        ".mht",
        ".dat",
        ".xltd",
    },
)

DEFAULT_RAW_MAIN_VIDEO_MIN_BYTES: int = 1024 * 1024 * 1024
"""主视频：视频文件 ``st_size`` 不小于该值（1GiB）。"""

DEFAULT_RAW_MAIN_VIDEO_DIR_SMALL_FILE_MAX_BYTES: int = 300 * 1024 * 1024
"""主视频目录里主视频以外的文件须 ``st_size`` 严格小于该值（300MiB）。"""

DEFAULT_RAW_VIDEO_BUCKET_MOVIE_KEYWORDS: tuple[str, ...] = ("AMZN",)

DEFAULT_RAW_VIDEO_BUCKET_US_VR_KEYWORDS: tuple[str, ...] = (
    "LethalHardcoreVR",
    "AsianSexVR",
    "VirtualTaboo",
    "VRLatina",
    "FuckPassVR",
    "TabooVR",
    "BadoinkVR",
    "CzechVR",
    "CzechVRFetish",
    "VRSpy",
    "VRCosplayX",
    "VirtualRealPorn",
    "RealJamVR",
    "VRedging",
    # 低优先级，排在后面
    "SLR",
    "VR",
)

DEFAULT_RAW_VIDEO_BUCKET_US_KEYWORDS: tuple[str, ...] = (
    "AcademyPOV",
    "AccidentalGangbang",
    "AllAnalAllTheTime",
    "AltErotic",
    "AnalVids",
    "Assylum",
    "BackroomCastingCouch",
    "BangSurprise",
    "BedroomBondage",
    "BoundGangBangs",
    "BrookelynneBriar",
    "CathysCraving",
    "CherryPimps",
    "Clips4Sale",
    "ClubSeventeen",
    "ClubSweethearts",
    "DefeatedSexFight",
    "DeviceBondage",
    "DevilsFilm",
    "DigitalPlayground",
    "DivineBitches",
    "DorcelClub",
    "DungeonSex",
    "EvilAngel",
    "ExploitedCollegeGirls",
    "FemdomEmpire",
    "FilthyTaboo",
    "FittingRoom",
    "FootsieBabes",
    "FrolicMe",
    "FTVGirls",
    "Futanari",
    "GangbangCreampie",
    "GirlsOutWest",
    "GroupBanged",
    "HardcoreGangBang",
    "HardTied",
    "Hogtied",
    "Hentaied",
    "HollandschePassie",
    "HouseOfTaboo",
    "HumiliationPOV",
    "iWantClips",
    "JacquieEtMichelTV",
    "JulesJordan",
    "JuliaAnnLive",
    "KarupsOW",
    "KendraJames",
    "LadySonia",
    "LegalPorno",
    "Lustery",
    "ManyVids",
    "MatureNL",
    "MaxineX",
    "MetArtX",
    "Milfy",
    "MistressT",
    "MomComesFirst",
    "PascalsSubSluts",
    "ParasitedPerverseFamily",
    "PinkoTGirls",
    "PissVids",
    "PornBox",
    "PornMegaLoad",
    "PowerFetish",
    "PrimalFetish",
    "Private",
    "PureTaboo",
    "RedXXX",
    "SexAndSubmission",
    "SexMex",
    "SexuallyBroken",
    "Shoplyfter",
    "Spizoo",
    "StrapLez",
    "SubmissiveCuckolds",
    "SweetSinner",
    "TabooHeat",
    "TadpolexStudio",
    "TeamSkeetSelects",
    "Teenslikeitbig",
    "TeensLoveBlackCocks",
    "TeenyTaboo",
    "TransAngels",
    "Wanilianna",
    "WankItNow",
    "WetAndPuffy",
    "WhenGirlsPlay",
    "WildOnCam",
    "WoodmanCastingX",
    "XevBellringer",
    "Z-Filmz",
    # 低优先级1
    "Beauty4K",
    "GirlCum",
    "OnlyFans",
    # 低优先级2
    "Kink",
    "Brazzers",
    "Babes",
    "Blacked",
    "Throated",
    "Taboo",
)

JAV_VIDEO_SMALL_DELETE_BYTES = 200 * 1024 * 1024
JAV_MISC_MAX_SIZE = 1024 * 1024

SERIAL_DIGIT_CHARS_MIN = 3
SERIAL_DIGIT_CHARS_MAX = 5
SERIAL_EFFECTIVE_DIGITS_MIN = 1
SERIAL_EFFECTIVE_DIGITS_MAX = 4


def _is_ascii_digits(raw: str) -> bool:
    """非空且只含 ASCII 数字 `0-9`（`str.isdigit` 还会接受全角等 Unicode 数字）。"""
    return raw.isascii() and raw.isdigit()


def effective_serial_digit_len(raw: str) -> int | None:
    """计算有效位数，全零数字串按原长度计算。"""
    if not _is_ascii_digits(raw):
        return None
    if set(raw) == {"0"}:
        return len(raw)
    return len(str(int(raw, 10)))


def serial_number_raw_is_valid(raw: str) -> bool:
    """原始数字串是否满足固定规则：仅 ASCII 数字、长度 3–5、有效位数 1–4。"""
    if not _is_ascii_digits(raw):
        return False
    if not (SERIAL_DIGIT_CHARS_MIN <= len(raw) <= SERIAL_DIGIT_CHARS_MAX):
        return False
    eff = effective_serial_digit_len(raw)
    if eff is None:
        return False
    return SERIAL_EFFECTIVE_DIGITS_MIN <= eff <= SERIAL_EFFECTIVE_DIGITS_MAX


@dataclass(frozen=True, slots=True)
class SerialId:
    """识别规则已校验并规范化的番号。"""

    prefix: str
    number: str

    def __str__(self) -> str:
        return f"{self.prefix}-{self.number}"


PREFIX_LETTERS_MIN = 2
PREFIX_LETTERS_MAX = 6

# 固定番号正则（模块加载时编译一次）：字母前缀 + 贪婪取尽的 ASCII 数字段；
# 数字段后不得紧跟任何 Unicode 数字（`\d`，含全角），如 `ABC-123４` 不识别；
# 数字段在 `match_serial_id` 中按领域规则校验
JAV_SERIAL_PATTERN = re.compile(
    rf"(?<![a-zA-Z])([a-zA-Z]{{{PREFIX_LETTERS_MIN},{PREFIX_LETTERS_MAX}}})"
    r"[-_]?([0-9]+)(?!\d)",
    re.IGNORECASE,
)


# 保守名单：只收画质、相机和分段用语。更短的常见缩写（如 CD、EP）可能是真实番号前缀，不收。
NON_SERIAL_PREFIXES: frozenset[str] = frozenset(
    "HD FHD UHD IMG DSC DSCN DSCF GOPR MVI VID PXL PART DISC DISK MOVIE SCENE LESSON".split()
)

_NOISE_PATTERN = re.compile(
    "|".join(
        rf"(?<![a-z]){re.escape(token)}(?!\d)" for token in DEFAULT_JAV_FILENAME_STRIP_SUBSTRINGS
    ),
    re.IGNORECASE,
)


def _domain_pattern(label: str) -> re.Pattern[str]:
    # 有 www. 或 @ 佐证时才认 me、tv 这类后缀，否则会删掉 `Call.me` 这样的标题文字。
    common = "com|net|org|cc|xyz"
    wide = f"{common}|me|tv|la|vip|club|info|top"
    return re.compile(
        rf"(?<![a-z0-9-])(?:{label}\.)+(?:{wide})@"
        rf"|(?<![a-z0-9-])www\.(?:{label}\.)+(?:{wide})(?![a-z0-9])"
        rf"|(?:\.|(?<![a-z0-9-])){label}\.(?:{common})(?![a-z0-9])",
        re.IGNORECASE,
    )


# 域名可以含横线（`site-123.com_ABC-123`），横线也可能只是番号与站名的分隔（`ABC-123-site.com`）。
_DOMAIN_PATTERNS = (_domain_pattern("[a-z0-9-]+"), _domain_pattern("[a-z0-9]+"))
_EMPTY_BRACKETS = re.compile(r"\[\s*\]|【\s*】|\(\s*\)|（\s*）")


def match_serial_id(text: str, pos: int = 0) -> tuple[SerialId, int, int] | None:
    """从 `pos` 起找第一个番号，返回番号及其在原文中的半开区间。"""
    while m := JAV_SERIAL_PATTERN.search(text, pos):
        prefix, raw = m.group(1).upper(), m.group(2)
        if prefix in NON_SERIAL_PREFIXES or not serial_number_raw_is_valid(raw):
            pos = m.start() + 1
            continue
        # 至少保留三位数字，超过三位时去掉多余的前导零。
        return SerialId(prefix, raw.lstrip("0").zfill(3)), m.start(), m.end()
    return None


def strip_filename_noise(filename: str) -> str:
    """移除站标与站点域名。域名含不含横线有歧义时，取能识别出番号的一种。"""
    base = _NOISE_PATTERN.sub("", filename)
    results = []
    for pattern in _DOMAIN_PATTERNS:
        result, count = pattern.subn("", base)
        if count:
            result = _EMPTY_BRACKETS.sub("", result)
        if match_serial_id(result):
            return result
        results.append(result)
    return results[0]


def recognize_serial_id(filename: str) -> SerialId | None:
    matched = match_serial_id(strip_filename_noise(filename))
    return matched[0] if matched else None


# `SDAB-001~050`、`SDAB-001-050` 是合集范围；`SDAB-047-720p` 不是。
_SERIAL_RANGE_TAIL = re.compile(r"\s*[-~～至到]\s*\d{3,5}(?![\dp])", re.IGNORECASE)


def directory_serial_id(names: list[str]) -> SerialId | None:
    """从最近一层起找目录名中的番号。最近的番号目录是多部作品的合集时不用。"""
    for name in names:
        working = strip_filename_noise(name)
        found: set[SerialId] = set()
        pos = 0
        while matched := match_serial_id(working, pos):
            serial_id, _, pos = matched
            if _SERIAL_RANGE_TAIL.match(working, pos):
                return None
            found.add(serial_id)
        if found:
            return found.pop() if len(found) == 1 else None
    return None


MAX_FILENAME_BYTES = 255


def truncate_utf8_to_max_bytes(text: str, max_bytes: int) -> str:
    """将字符串截断到 UTF-8 编码长度不超过 max_bytes（在完整码点边界截断）。"""
    if max_bytes <= 0:
        return ""
    encoded = text.encode()
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode(errors="ignore")


def split_for_budget(name: str, stem_room: int) -> tuple[str, str]:
    """把 basename 拆为 (stem, 扩展名)；扩展名过长使 stem 无剩余空间时，整名视为 stem。"""
    path = Path(name)
    ext = path.suffix
    if ext and path.stem and len(ext.encode()) < stem_room:
        return path.stem, ext
    return name, ""


def normalize_move_basename(filename: str) -> str:
    """在 UTF-8 码点边界裁剪名称，空间允许时保留扩展名。"""
    if len(filename.encode()) <= MAX_FILENAME_BYTES:
        return filename
    stem, ext = split_for_budget(filename, MAX_FILENAME_BYTES)
    return truncate_utf8_to_max_bytes(stem, MAX_FILENAME_BYTES - len(ext.encode())) + ext


FILENAME_SEPARATORS = " -_@#"


def generate_jav_filename(
    filename: str, directory_serial: SerialId | None = None
) -> tuple[str, SerialId | None]:
    """先去噪再识别番号，将番号提到开头，原位置用 -serialId 标记。

    文件名没有番号时在开头加目录的番号，目录也没有时保留原名。
    """
    path = Path(filename)
    suffix = path.suffix

    working = strip_filename_noise(filename)
    matched = match_serial_id(working)
    if matched is None:
        if directory_serial is None:
            return filename, None
        rest = working.removesuffix(suffix).strip(FILENAME_SEPARATORS)
        name = f"{directory_serial} {rest}" if rest else str(directory_serial)
        return normalize_move_basename(name + suffix), directory_serial
    serial_id, start, end = matched

    part1 = working[:start]
    part3_with_suffix = working[end:]
    part3 = part3_with_suffix.removesuffix(suffix) if suffix else part3_with_suffix
    part4 = suffix

    trimmed_part1 = part1.strip(FILENAME_SEPARATORS)
    trimmed_part3 = part3.strip(FILENAME_SEPARATORS)
    serial_id_str = str(serial_id)

    # 截断预算只在此处计算一次：先扣除关键部分（番号、分隔空格、占位符、扩展名），
    # 第1部分优先完整保留，余下预算给第3部分（第1部分非空时还要扣掉连接用的 "-"）；
    # 第1部分被截断时丢弃第3部分，避免按码点截断剩下的零头字节留给第3部分
    if trimmed_part1:
        fixed = f"{serial_id_str} -serialId{part4}"
    elif trimmed_part3:
        fixed = f"{serial_id_str} {part4}"
    else:
        fixed = f"{serial_id_str}{part4}"
    budget = MAX_FILENAME_BYTES - len(fixed.encode())
    safe_part1 = truncate_utf8_to_max_bytes(trimmed_part1, budget)
    budget -= len(safe_part1.encode()) + (1 if safe_part1 else 0)
    if safe_part1 != trimmed_part1:
        safe_part3 = ""
    else:
        safe_part3 = truncate_utf8_to_max_bytes(trimmed_part3, budget)

    if safe_part1:
        tail = f"-{safe_part3}" if safe_part3 else ""
        new_filename = f"{serial_id_str} {safe_part1}-serialId{tail}{part4}"
    elif safe_part3:
        new_filename = f"{serial_id_str} {safe_part3}{part4}"
    else:
        new_filename = f"{serial_id_str}{part4}"

    return new_filename, serial_id


def generate_sorted_dir(serial_id: SerialId) -> Path:
    """生成番号前缀的三级相对目录，例如 A/AB/ABCD。"""
    prefix = serial_id.prefix
    return Path(prefix[0]) / prefix[:2] / prefix


CHAIN_SEGMENT_SHORT_CHARS = 10


def merge_chain_segments_to_basename(segments: list[str]) -> str | None:
    """用空格合并目录段，避免 `show/001` 拼成番号形状。超长时至少保留每段的前十字，放不下则跳过。"""
    n = len(segments)
    sep_bytes = max(0, n - 1)
    enc_lens = [len(s.encode()) for s in segments]
    total_raw = sum(enc_lens) + sep_bytes
    if total_raw <= MAX_FILENAME_BYTES:
        return " ".join(segments)
    return _merge_oversized_chain_segments(
        segments,
        enc_lens=enc_lens,
        sep_bytes=sep_bytes,
    )


def _merge_oversized_chain_segments(
    segments: list[str],
    *,
    enc_lens: list[int],
    sep_bytes: int,
) -> str | None:
    long_indices = [i for i, s in enumerate(segments) if len(s) >= CHAIN_SEGMENT_SHORT_CHARS]
    short_indices = [i for i, s in enumerate(segments) if len(s) < CHAIN_SEGMENT_SHORT_CHARS]
    if not long_indices:
        return None

    fixed_short_bytes = sum(enc_lens[i] for i in short_indices)
    available_for_long = MAX_FILENAME_BYTES - sep_bytes - fixed_short_bytes
    if available_for_long <= 0:
        return None

    min_preserves: list[int] = []
    for i in long_indices:
        prefix = segments[i][:CHAIN_SEGMENT_SHORT_CHARS]
        min_preserves.append(len(prefix.encode()))
    sum_min = sum(min_preserves)
    if sum_min > available_for_long:
        return None

    slack = available_for_long - sum_min
    sum_long_orig = sum(enc_lens[i] for i in long_indices)
    if sum_long_orig <= 0:
        return None

    shares: list[int] = []
    for i in long_indices:
        shares.append((slack * enc_lens[i]) // sum_long_orig)
    distributed = sum(shares)
    remainder = slack - distributed

    targets: list[int] = [min_preserves[k] + shares[k] for k in range(len(long_indices))]
    for k in range(remainder):
        targets[k % len(targets)] += 1

    parts = list(segments)
    for k, seg_idx in enumerate(long_indices):
        parts[seg_idx] = truncate_utf8_to_max_bytes(segments[seg_idx], targets[k])

    merged = " ".join(parts)
    if len(merged.encode()) > MAX_FILENAME_BYTES:
        return None
    return merged


# movie 桶：保留 (原始关键词, 归一化变体元组) 的有序结构，用于保序首中即止匹配并返回原始关键词
_MOVIE_KW_ORDERED: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    (kw, expand_keyword_to_variants(kw, DEFAULT_CAMELCASE_NO_SPLIT_WORDS))
    for kw in DEFAULT_RAW_VIDEO_BUCKET_MOVIE_KEYWORDS
)
# US_VR 桶：保留 (原始关键词, 归一化变体元组) 的有序结构，用于保序首中即止匹配并返回原始关键词
_US_VR_KW_ORDERED: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    (kw, expand_keyword_to_variants(kw, DEFAULT_CAMELCASE_NO_SPLIT_WORDS))
    for kw in DEFAULT_RAW_VIDEO_BUCKET_US_VR_KEYWORDS
)
# US 桶：保留 (原始关键词, 归一化变体元组) 的有序结构，用于保序首中即止匹配并返回原始关键词
_US_KW_ORDERED: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    (kw, expand_keyword_to_variants(kw, DEFAULT_CAMELCASE_NO_SPLIT_WORDS))
    for kw in DEFAULT_RAW_VIDEO_BUCKET_US_KEYWORDS
)


# 普通英文单词，只有出现在名称开头才算片商。
_LEADING_ONLY_KEYWORDS = frozenset({"Private", "Babes", "Kink", "Taboo"})
# 通用 VR 字样，日本 VR 番号优先于它们。
_GENERIC_VR_KEYWORDS = frozenset({"SLR", "VR"})


def _starts_with_keyword(name: str, keyword: str) -> bool:
    text = normalize_for_match(name)
    start = next((i for i, ch in enumerate(text) if not _is_token_boundary_char(ch)), len(text))
    rest = text[start:].removeprefix(normalize_for_match(keyword))
    return rest != text[start:] and (not rest or _is_token_boundary_char(rest[0]))


def classify_video_bucket_and_subdir(
    stem: str, original_stem: str
) -> tuple[str, str | None, SerialId | None]:
    """先按桶顺序匹配关键字，再识别番号。关键字命中时用原始关键字作为子目录名。

    `original_stem` 是拼接目录名之前的名称，用于判断片商是否在开头。
    """
    serial_id = recognize_serial_id(stem)
    is_jav_vr = serial_id is not None and serial_id.prefix in DEFAULT_JAV_VR_SERIAL_PREFIXES
    for bucket, ordered in (
        ("movie", _MOVIE_KW_ORDERED),
        ("us_vr", _US_VR_KW_ORDERED),
        ("us", _US_KW_ORDERED),
    ):
        for keyword, variants in ordered:
            if not name_matches_any_keyword(stem, variants):
                continue
            if keyword in _GENERIC_VR_KEYWORDS and is_jav_vr:
                return "jav_vr", None, serial_id
            if keyword in _LEADING_ONLY_KEYWORDS and not any(
                _starts_with_keyword(name, keyword) for name in (stem, original_stem)
            ):
                continue
            return bucket, keyword, None
    if serial_id is None:
        return "misc", None, None
    return "jav_vr" if is_jav_vr else "jav", None, serial_id
