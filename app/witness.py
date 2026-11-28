"""Durable external token witness and private JSON state files."""
import json
import logging
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .errors import MissingDatabase
from .restore_guard import token_fingerprint

HASH = re.compile(r'[0-9a-f]{64}')
MISMATCH = ('数据目录与最近一次 Token 变更记录不一致（可能被换回了旧快照），已停止启动以防旧链接复活。'
            '请用加密备份恢复；如确认当前数据正确并接受其中的链接，按运维文档移走 state/token-witness.json 后再启动。')


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('状态文件类型异常')
        return json.load(stream)


def write_json(path, value):
    if path.is_symlink():
        raise OSError('状态文件不能是符号链接')
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.state-', delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(json.dumps(value, separators=(',', ':')).encode('ascii'))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temp.unlink(missing_ok=True)


class Witness:
    def __init__(self, directory):
        self.path = directory / 'token-witness.json'

    def write(self, committed, pending=None):
        write_json(self.path, {'format': 1, 'committed': committed, 'pending': pending})

    def reconcile(self, con):
        current = token_fingerprint(con)
        try:
            record = read_json(self.path)
        except FileNotFoundError:
            self.write(current)
            logging.getLogger('mcm.storage').info('token_witness_initialized')
            return
        except (ValueError, OSError):
            raise MissingDatabase(MISMATCH) from None
        if (not isinstance(record, dict) or set(record) != {'format', 'pending', 'committed'}
                or type(record['format']) is not int or record['format'] != 1
                or not isinstance(record['committed'], str) or not HASH.fullmatch(record['committed'])
                or (record['pending'] is not None and not (isinstance(record['pending'], str) and HASH.fullmatch(record['pending'])))
                or current not in (record['committed'], record['pending'])):
            raise MissingDatabase(MISMATCH)
        if record['pending'] is not None:
            self.write(current)

    @contextmanager
    def transaction(self, db):
        with db.connect() as con:
            old = token_fingerprint(con)
            yield con
            new = token_fingerprint(con)
            if new != old:
                self.write(old, new)
        if new != old:
            self.write(new)
