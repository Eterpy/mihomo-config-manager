"""Permanently deny tokens on a retired host using its configured edge endpoint."""
import hashlib
import sqlite3
from contextlib import closing

from .edge import push_batch
from .settings import Settings


def main():
    settings = Settings.from_env()
    if not settings.edge_revocation_url:
        raise SystemExit('请先配置边缘撤销')
    if input('此操作会永久拦截本机全部现有订阅链接。确认下线本机请输入 REVOKE ALL：') != 'REVOKE ALL':
        raise SystemExit('已取消')
    db = settings.data_dir / 'db/manager.sqlite3'
    confirmed = 0
    try:
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as con:
            rows = con.execute('SELECT token FROM configs')
            while batch := rows.fetchmany(500):
                push_batch(settings, [hashlib.sha256(token.encode()).hexdigest() for token, in batch])
                confirmed += len(batch)
    except Exception:
        raise SystemExit(f'已确认 {confirmed} 条，推送未完成。修复连接后可重新运行。') from None
    print(f'Cloudflare 已确认 {confirmed} 条撤销')


if __name__ == '__main__':
    main()
