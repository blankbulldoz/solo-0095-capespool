"""落地 JSONL 输入的读入与校验。

每条记录都带 source 定位（文件名 + 行号），复查清单逐项可回查原记录。
读入只做结构校验，不做任何基于时间的猜测性配对。
"""
import json
import os
import re
from dataclasses import dataclass

from review.model import DEVICE_FIELDS, DIGEST_PATTERN, GATEWAY_FIELDS, TRANSFER_ID_PATTERN

ID_RE = re.compile(TRANSFER_ID_PATTERN)
DIGEST_RE = re.compile(DIGEST_PATTERN)


@dataclass(frozen=True)
class Locator:
    file: str
    line: int

    def as_dict(self):
        return {'file': self.file, 'line': self.line}


@dataclass(frozen=True)
class EvidenceRecord:
    kind: str           # 'gateway' 或 'device'
    locator: Locator
    data: dict
    supplement: bool = False


class EvidenceError(ValueError):
    pass


def _read_jsonl(path, kind, supplement=False):
    records = []
    required = GATEWAY_FIELDS if kind == 'gateway' else DEVICE_FIELDS
    with open(path, 'r', encoding='utf-8') as stream:
        for number, raw in enumerate(stream, 1):
            text = raw.strip()
            if not text:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError as error:
                raise EvidenceError(f'{path}:{number} 不是合法 JSON：{error}') from error
            if not isinstance(data, dict):
                raise EvidenceError(f'{path}:{number} 记录必须是 JSON 对象')
            missing = [field for field in required if field not in data]
            if missing:
                raise EvidenceError(f'{path}:{number} 缺少字段 {missing}')
            records.append(EvidenceRecord(kind, Locator(path, number), data, supplement))
    return records


def read_gateway(paths):
    """paths 可为单路径（str/Path）或 (主路径, 补证路径...)；补证记录单独标注来源。"""
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    rows = []
    for index, path in enumerate(paths):
        rows.extend(_read_jsonl(os.fspath(path), 'gateway', supplement=index > 0))
    return rows


def read_device(path):
    return _read_jsonl(os.fspath(path), 'device')


def valid_id(value):
    return isinstance(value, str) and bool(ID_RE.fullmatch(value))


def valid_digest(value):
    return isinstance(value, str) and bool(DIGEST_RE.fullmatch(value))
