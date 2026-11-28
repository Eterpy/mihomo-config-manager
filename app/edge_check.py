"""Check signatures and connectivity without disclosing credentials."""
import secrets
from .edge import read_queue, signed_request
from .settings import Settings


def main():
    settings = Settings.from_env()
    if not settings.edge_revocation_url:
        print('Cloudflare 边缘撤销未启用')
        return
    try:
        result = signed_request(settings, [secrets.token_hex(32)], check=True)
        if type(result.get('revoked')) is not bool:
            raise ValueError()
        pending = len(read_queue(settings.state_dir / 'edge-revocations.json'))
    except Exception:
        raise SystemExit('自检失败，请核对共享密钥、Worker 路由及队列权限') from None
    print(f'签名与连接正常，待同步 {pending} 条')


if __name__ == '__main__':
    main()
