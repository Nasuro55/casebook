"""Resolve a patient and material date from explicit, local evidence."""

from datetime import date
from pathlib import PurePosixPath
import re
import unicodedata

from PIL import Image

from .patient_binding import normalize_name, name_key


DATE = r'\d{4}(?:[-_./年:]\d{1,2}[-_./月:]\d{1,2}日?|\d{4})'
FILING_NAME = re.compile(rf'^(.{{2,64}}?)[+＋]({DATE})(?:[_-]\d{{2,6}})?$', re.I)
NAME_VALUE = r"([\u3400-\u9fff·]{2,12}|[A-Za-z][A-Za-z.'-]*(?:[ \t]+[A-Za-z][A-Za-z.'-]*){1,4})"
LABEL_NAME = re.compile(r'(?:患者\s*姓名|病人\s*姓名|(?<!医师)(?<!医生)(?<!医护)姓名|patient\s+name)\s*[:：]\s*'
                        + NAME_VALUE, re.I)
HEADER_NAME = re.compile(r'(?m)^[ \t]*(?:患者|病人)\s*[:：]\s*' + NAME_VALUE)
LABEL_DATE = re.compile(r'(?:检查[日期时间]+|拍摄[日期时间]+|就诊[日期时间]+|报告[日期时间]+|摄片[日期时间]+|'
                        r'study\s+date|exam(?:ination)?\s+date|visit\s+date|report\s+date)\s*[:：]?\s*('
                        + DATE + r')(?!\d)', re.I)
HEADER_DATE = re.compile(r'(?m)^[ \t]*日期\s*[:：]\s*(' + DATE + r')(?!\d)')
PATH_DATE = re.compile(rf'(?<!\d)({DATE})(?!\d)')
FILE_CUE = re.compile(r'(?i)[ _+—–\-]+[前后](?=$|[ _+—–\-\d]|头|正|侧|照)|'
                      r'[ _+—–\-]*(?:治疗[前后]|矫治[前后]|术[前后]|初诊|复诊|头[正侧]|正位|侧位|正面|侧面|'
                      r'全景|曲面|口内|面像|照片|病例|病历|报告|咬合|上[颌E]|下[颌E]|DICOM|CBCT|CT\b)')
COMMON_SURNAMES = frozenset(
    '赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦许何吕施张孔曹严华金魏陶姜谢邹喻柏水窦章云苏潘葛范'
    '彭郎鲁韦马苗凤花方俞任袁柳唐罗薛雷贺倪汤滕殷毕郝邬安常傅皮卞齐康伍余元顾孟平黄和穆'
    '萧尹姚邵汪毛祁贝臧宋戴谈郁屈项祝董梁杜阮蓝闵季贾路娄江童颜郭梅盛林钟徐邱骆高夏蔡'
    '田胡凌霍虞万柯管卢莫房缪解应宗丁宣单洪包诸左石崔吉龚程嵇邢裴陆荣翁羊甄曲封费廉岑'
    '詹段邓甘厉戚麦米白简文宁龙涂包成熊焦薛景游易向卓谷叶肖谭贾马常牛武巫蒲代岳申金肖曾')
COMPOUND_SURNAMES = ('欧阳', '司马', '上官', '诸葛', '东方', '公孙', '慕容', '司徒', '夏侯', '令狐', '长孙', '万俟', '司空')
NONPERSON_WORDS = ('资料', '文档', '患者', '影像', '扫描', '医院', '医生', '医师', '样本', '原件', '图片',
                   '数据', '默认', '生日', '出生', '打印')
EMPTY_NAMES = {'unknown', 'anonymous', 'anonymized', '未命名', '匿名', '未知', '患者', '无名氏', '未填写'}


def usable_name(value):
    name = normalize_name(value) if value else None
    return name if name and name_key(name) not in EMPTY_NAMES else None


def material_day(value):
    if not value:
        return None
    text = unicodedata.normalize('NFKC', str(value)).strip()
    if re.fullmatch(r'\d{8}', text):
        parts = (text[:4], text[4:6], text[6:])
    else:
        match = re.fullmatch(r'(\d{4})[-_./年:](\d{1,2})[-_./月:](\d{1,2})日?(?:[ T].*)?', text)
        if not match:
            return None
        parts = match.groups()
    try:
        return date(*map(int, parts)).isoformat()
    except ValueError:
        return None


def file_labels(value, *, bare_name):
    value = unicodedata.normalize('NFKC', value).strip()
    if full := FILING_NAME.fullmatch(value):
        name, day = usable_name(full[1]), material_day(full[2])
        if name and day and not FILE_CUE.search(name) and not any(word in name for word in NONPERSON_WORDS):
            return name, day
    dates = {day for item in PATH_DATE.finditer(value) if (day := material_day(item[1]))}
    day = next(iter(dates)) if len(dates) == 1 and not any(v in value for v in ('出生', '生日', '打印')) else None
    if labeled := HEADER_NAME.match(value):
        return usable_name(labeled[1]), day
    before_date = PATH_DATE.split(value, maxsplit=1)[0].strip(' +_-—')
    cue = FILE_CUE.search(before_date)
    prefix = (before_date[:cue.start()] if cue else before_date).strip(' +_-—')
    candidate = re.sub(r'[\s_-]*\d{1,3}$', '', prefix)
    chinese = re.fullmatch(r'[\u3400-\u9fff]{2,4}', candidate)
    surname = candidate[:1] in COMMON_SURNAMES or (len(candidate) > 2 and candidate.startswith(COMPOUND_SURNAMES))
    if (bare_name or cue or day) and chinese and surname and not any(word in candidate for word in NONPERSON_WORDS):
        return usable_name(candidate), day
    return None, day


def filename_fields(relative_path):
    parts = PurePosixPath(relative_path.replace('\\', '/')).parts
    if not parts:
        return None, None
    file = PurePosixPath(parts[-1])
    bare = file.suffix.lower() in ('.pdf', '.dcm', '.dicom', '.jpg', '.jpeg', '.png', '.tif', '.tiff', '.bmp')
    name, day = file_labels(file.stem, bare_name=bare)
    for part in reversed(parts[:-1]):
        if part.endswith('!'):
            break
        directory_name, directory_day = file_labels(part, bare_name=False)
        if directory_name and (not name or name_key(directory_name) == name_key(name)):
            return name or directory_name, day or directory_day
    return name, day


def document_fields(texts):
    names, days = set(), set()
    header_days = set()
    for text in texts:
        text = unicodedata.normalize('NFKC', text)
        for value in LABEL_NAME.findall(text) + HEADER_NAME.findall(text):
            # PDF extraction may flatten adjacent Chinese field labels onto one line.
            value = re.split(r'性别|年龄|出生|病历号|编号|住院号|检查|拍摄|报告|就诊|日期', value)[0]
            if name := usable_name(value):
                names.add(name)
        for value in LABEL_DATE.findall(text):
            if day := material_day(value):
                days.add(day)
        for value in HEADER_DATE.findall(text):
            if day := material_day(value):
                header_days.add(day)
    return names, days or (header_days if names else set())


def parsed_fields(records, format_name):
    """Use explicit labels and patient-scoped structured fields as filing evidence."""
    names, days = document_fields(item['text'] for item in records if item.get('text'))
    if format_name == 'json':
        for item in records:
            text = item.get('text')
            if not text or item.get('kind') != 'value':
                continue
            keys = [part.replace('_', '').replace('-', '').casefold()
                    for part in item['ref'].strip('/').split('/')]
            key = keys[-1]
            patient_field = len(keys) == 2 and keys[0] in ('basic', 'patient', '基本信息', '患者')
            if key in ('patientname', '患者姓名', '姓名') and len(keys) <= 2 or patient_field and key == 'name':
                if name := usable_name(text):
                    names.add(name)
            if key in ('studydate', 'examdate', 'checkdate', 'visitdate', 'materialdate',
                       '检查日期', '就诊日期', '拍摄日期', '报告日期', '资料日期') and len(keys) <= 2:
                if day := material_day(text):
                    days.add(day)
    return names, days


def photo_day(path):
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            raw = exif.get(36867) or exif.get_ifd(34665).get(36867)
        return material_day(raw)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, Image.DecompressionBombError):
        return None
