"""Run with python -m tests.browser_review in a Playwright Chromium environment."""
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright


class ArchiveFixture(BaseHTTPRequestHandler):
    # Chromium's native download can bypass Playwright's page routes.
    def do_GET(self):
        if self.path != '/api/backups/job/download':
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Disposition', 'attachment; filename=fixture.mcmbackup')
        self.end_headers()
        self.wfile.write(b'fixture archive')


def check_page(page, origin):
    app = Path(__file__).resolve().parents[1] / 'app'
    html = Environment(loader=FileSystemLoader(app / 'templates')).get_template('index.html').render(
        csrf_token='fixture', max_mib=1)
    item = dict(id='sample', name='测试', filename='test.yaml', size=5, sha256='a' * 64, version=2,
                enabled=True, status='ready', updated_at='2026-11-28T00:00:00Z', description='')
    job = dict(id='job', status='ready', size=50, created_at=item['updated_at'])
    state = dict(ready=True, snapshotting=False, max_upload_bytes=1048576)
    configs = [item]
    jobs = [job]
    list_failures = 0
    backup_list_failures = 0
    verification_status = 503
    status_failures = 0
    same_content = False
    held_backups = []
    hold_backup = False
    accept_backup = False
    held_previews = []
    calls = Counter()
    errors = []

    def serve(route):
        nonlocal list_failures, status_failures, backup_list_failures
        path = urlsplit(route.request.url).path
        method = route.request.method
        calls[path, method] += 1
        if path == '/':
            return route.fulfill(content_type='text/html', body=html)
        if path.startswith('/static/'):
            return route.fulfill(path=app / path[1:])
        if path == '/api/status':
            if status_failures:
                status_failures -= 1
                return route.fulfill(status=503, json={'detail': '状态暂不可用'})
            return route.fulfill(json=state)
        if path == '/api/configs':
            if list_failures:
                list_failures -= 1
                return route.fulfill(status=503, json={'detail': '暂时无法读取配置'})
            return route.fulfill(json=configs)
        if path == '/api/configs/slow/preview':
            held_previews.append(route)
            return
        if path == '/api/configs/sample/preview':
            return route.fulfill(content_type='text/plain', body='current: sample')
        if path == '/api/backups' and method == 'POST' and accept_backup:
            accepted = dict(job, id='accepted', status='queued')
            jobs.insert(0, accepted)
            return route.fulfill(status=202, json=accepted)
        if path == '/api/backups' and method == 'GET':
            if backup_list_failures:
                backup_list_failures -= 1
                return route.fulfill(status=503, json={'detail': '备份列表暂不可用'})
            if hold_backup:
                held_backups.append(route)
                return
            return route.fulfill(json=dict(items=jobs, used_bytes=50, quota_bytes=100, max_bytes=100))
        if path == '/api/backups/job/download':
            if method == 'HEAD':
                if verification_status == 200:
                    job.update(status='ready', error_code=None, can_reverify=False)
                return route.fulfill(status=verification_status, body='')
            return route.continue_()
        if path.endswith('/versions'):
            return route.fulfill(json=[dict(item, version=v, is_current=v == 2, sha256=str(2 if same_content else v) * 64,
                                            created_at=item['updated_at']) for v in (2, 1)])
        if path.endswith('/rollback') and same_content:
            return route.fulfill(status=409, json={'code': 'unchanged', 'detail': '相同内容'})
        return route.fulfill(status=409, json={'detail': f'{method} 操作失败'})

    page.route('**/*', serve)
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('dialog', lambda dialog: dialog.accept())
    page.goto(origin)
    expect(page.locator('#service-status')).to_have_text('运行正常')
    edge_status = page.locator('#edge-status')
    expect(edge_status).to_have_text('Cloudflare 边缘撤销：未启用')
    state['edge_revocation'] = dict(enabled=True, pending=2, overdue=True)
    page.locator('#refresh').click()
    expect(edge_status).to_have_text('有 2 个已撤销的链接尚未同步到 Cloudflare 拦截名单')
    state['edge_revocation'].update(pending=0, overdue=False)
    expect(edge_status).to_have_text('Cloudflare 边缘撤销：正常')
    page.locator('#backup-new').click()
    password = 'example-password-first'
    page.locator('#backup-password').fill(password)
    confirm = page.locator('#backup-confirm')
    confirm.fill(password + '-different')
    submit = page.locator('#backup-form [type=submit]')
    submit.click()
    expect(confirm).to_be_focused()
    expect(confirm).to_have_js_property('validationMessage', '两次密码不一致')
    assert calls['/api/backups', 'POST'] == 0
    confirm.fill(password)
    expect(confirm).to_have_js_property('validationMessage', '')
    submit.click()
    backup_error = page.locator('#backup-error')
    expect(backup_error).to_have_text('POST 操作失败')
    expect(backup_error).to_be_in_viewport()
    jobs.extend(dict(job, id=f'backup-{n}') for n in range(27))
    job['status'] = 'encrypting'
    page.locator('#backup-refresh').click()
    rows = page.locator('#backup-list article')
    expect(rows).to_have_count(28)
    # Count both live text updates and live alerts inserted with existing text.
    page.evaluate("""() => {
        window.deleteAlerts = 0;
        const list = document.querySelector('#backup-list');
        new MutationObserver(records => {
            for (const record of records) {
                for (const node of record.addedNodes) {
                    if (node.nodeType === Node.ELEMENT_NODE) {
                        const alerts = node.matches('[role=alert]') ? [node] : node.querySelectorAll('[role=alert]');
                        for (const alert of alerts) if (alert.textContent === 'DELETE 操作失败') window.deleteAlerts++;
                    } else if (node.textContent === 'DELETE 操作失败' && node.parentElement?.closest('[role=alert]')) {
                        window.deleteAlerts++;
                    }
                }
            }
        }).observe(list, {childList: true, subtree: true});
    }""")
    rows.last.get_by_role('button', name='删除').click()
    expect(rows.last.get_by_role('alert')).to_have_text('DELETE 操作失败')
    expect(rows.last.get_by_role('alert')).to_be_in_viewport()
    expect(rows.last.get_by_role('button')).to_be_in_viewport()
    assert page.evaluate('window.deleteAlerts') == 1
    backup_list_failures = 1
    list_error = page.locator('#backup-list-error')
    create_error = page.locator('#backup-create-error')
    expect(list_error).to_have_text('备份列表暂不可用')
    expect(create_error).to_have_text('POST 操作失败')
    expect(list_error).to_be_empty()
    for _ in range(2):
        page.wait_for_event('response', predicate=lambda r: urlsplit(r.url).path == '/api/backups', timeout=5000)
    expect(backup_error).to_have_text('POST 操作失败')
    expect(rows.last.get_by_text('DELETE 操作失败')).to_be_in_viewport()
    assert page.evaluate('window.deleteAlerts') == 1
    rows.last.get_by_role('button', name='删除').click()
    expect(rows.last.get_by_role('alert')).to_have_text('DELETE 操作失败')
    assert page.evaluate('window.deleteAlerts') == 2
    job['status'] = 'ready'
    jobs[:] = [job]
    page.locator('#backup-refresh').click()
    expect(rows).to_have_count(1)

    # A 202 must start polling even if its very first follow-up list read fails.
    accept_backup = True
    backup_list_failures = 1
    page.locator('#backup-new').click()
    page.locator('#backup-password').fill(password)
    confirm.fill(password)
    submit.click()
    expect(list_error).to_have_text('备份列表暂不可用')
    expect(page.locator('#backup-new')).to_be_disabled()
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text('等待处理')
    download = rows.last.get_by_role('link')
    download.focus()
    original_download = download.element_handle()
    jobs[0]['status'] = 'encrypting'
    expect(rows.first).to_contain_text('加密中')
    expect(download).to_be_focused()
    jobs[0]['status'] = 'ready'
    expect(rows.first).to_contain_text('已完成')
    expect(download).to_be_focused()
    assert original_download.evaluate('el => el === document.activeElement')
    expect(page.locator('#backup-new')).to_be_enabled()
    jobs[:] = [job]
    accept_backup = False

    # Deliver A only after B has been displayed and closed. Then drain the
    # microtasks in A's click handler before asserting the final dialog state.
    configs.append(dict(item, id='slow', name='慢响应'))
    page.locator('#refresh').click()
    slow = page.locator('.config-card[data-id="slow"] [data-action=preview]')
    with page.expect_request('**/api/configs/slow/preview'):
        slow.click()
    page.locator('.config-card[data-id="sample"] [data-action=preview]').click()
    expect(page.locator('#preview-content')).to_have_text('current: sample')
    page.locator('#preview-dialog [data-close]').click()
    expect(page.locator('#preview-dialog')).to_be_hidden()
    # Track consumption of the delayed body, not just receipt of its headers.
    page.evaluate("""() => {
        const text = Response.prototype.text;
        Response.prototype.text = async function() {
            const result = await text.call(this);
            if (this.url.endsWith('/slow/preview')) setTimeout(() => { window.slowPreviewDone = true; }, 0);
            return result;
        };
    }""")
    held_previews.pop().fulfill(content_type='text/plain', body='stale: slow')
    page.wait_for_function('window.slowPreviewDone')
    expect(page.locator('#preview-dialog')).to_be_hidden()
    expect(page.locator('#preview-content')).to_have_text('current: sample')
    configs.pop()
    page.locator('#refresh').click()
    expect(page.locator('.config-card')).to_have_count(1)

    page.locator('[data-action=history]').click()
    page.locator('#history-dialog').get_by_role('button', name='预览').first.click()
    expect(page.locator('#history-dialog:modal [role=alert]')).to_have_text('GET 操作失败')
    page.get_by_role('button', name='回滚到此版本').click()
    expect(page.locator('#history-dialog:modal [role=alert]')).to_have_text('POST 操作失败')
    page.locator('#history-dialog [data-close]').click()
    same_content = True
    page.locator('[data-action=history]').click()
    page.get_by_role('button', name='校验并修复当前文件').click()
    outcome = page.locator('#history-dialog:modal [role=status]')
    expect(outcome).to_have_text('当前文件完整，无需修复')
    expect(outcome).to_be_in_viewport()
    page.locator('#history-dialog [data-close]').click()
    badge = page.locator('[data-field=badge]')
    write_button = page.locator('[data-action=rename]')
    for status in ['pending', 'deleting']:
        item['status'] = status
        page.locator('#refresh').click()
        expect(badge).to_have_text('处理中')
        expect(write_button).to_be_disabled()
        if status == 'pending':
            list_failures = 1
            expect(page.locator('#service-status')).to_have_text('配置列表读取失败')
        else:
            status_failures = 1
            expect(page.locator('#service-status')).to_have_text('连接异常')
        item['status'] = 'ready'
        expect(badge).to_have_text('已启用')
        expect(write_button).to_be_enabled()
    state['ready'] = False
    item['status'] = 'pending'
    page.locator('#refresh').click()
    expect(badge).to_have_text('待恢复')
    expect(write_button).to_be_disabled()

    state['ready'] = True
    item['status'] = 'ready'
    page.locator('#refresh').click()
    expect(badge).to_have_text('已启用')
    job['status'] = 'encrypting'
    page.locator('#backup-refresh').click()
    expect(page.locator('#backup-new')).to_be_disabled()
    page.locator('summary').click()
    copy = page.locator('[data-action=copy]')
    copy.focus()
    before = calls.copy()
    state['snapshotting'] = True
    expect(write_button).to_be_disabled()
    state['snapshotting'] = False
    expect(write_button).to_be_enabled()
    # Wait through at least three complete 2-second polling intervals.
    while calls['/api/backups', 'GET'] < before['/api/backups', 'GET'] + 3:
        page.wait_for_event('response', predicate=lambda r: urlsplit(r.url).path == '/api/backups', timeout=5000)
    assert calls['/api/configs', 'GET'] == before['/api/configs', 'GET']
    expect(copy).to_be_focused()
    expect(page.locator('details')).to_have_js_property('open', True)

    # A remote change requires new card contents. Preserve the user's place here too.
    item['description'] = '新说明'
    page.evaluate("new BroadcastChannel('mcm').postMessage('refresh')")
    expect(page.locator('[data-field=description]')).to_have_text('新说明')
    expect(copy).to_be_focused()
    expect(page.locator('details')).to_have_js_property('open', True)
    assert page.locator('#list').get_attribute('aria-live') is None
    # Hold the terminal backup response until the earlier status response has reached the DOM.
    hold_backup = True
    state['snapshotting'] = True
    expect(page.locator('#service-status')).to_have_text('备份快照中')
    if not held_backups:
        page.wait_for_event('request', predicate=lambda r: urlsplit(r.url).path == '/api/backups')
    hold_backup = False
    state['snapshotting'] = False
    job['status'] = 'ready'
    held_backups.pop().fulfill(json=dict(items=jobs, used_bytes=50, quota_bytes=100, max_bytes=100))
    expect(page.locator('#service-status')).to_have_text('运行正常')
    expect(page.locator('#upload-top')).to_be_enabled()

    # A fresh tab has no accepted POST or cached job to trigger polling.
    job['status'] = 'encrypting'
    backup_list_failures = 1
    before = calls.copy()
    page.reload()
    expect(page.locator('#backup-list-error')).to_have_text('备份列表暂不可用')
    expect(page.locator('#backup-new')).to_be_disabled()
    expect(page.locator('#backup-list')).to_contain_text('加密中')
    expect(page.locator('#backup-list-error')).to_be_empty()
    assert calls['/api/backups', 'GET'] >= before['/api/backups', 'GET'] + 2
    job['status'] = 'ready'
    expect(page.locator('#backup-list')).to_contain_text('已完成')
    expect(page.locator('#backup-new')).to_be_enabled()

    # Start without cached configurations. Healthy status polls cannot mask a list outage.
    job['status'] = 'encrypting'
    list_failures = 3
    before = calls.copy()
    page.reload()
    for _ in range(3):
        expect(page.locator('#notice')).to_have_text('暂时无法读取配置')
        expect(page.locator('#service-status')).to_have_text('配置列表读取失败')
        expect(page.locator('#upload-top')).to_be_disabled()
        expect(page.locator('#empty')).to_be_hidden()
        expect(page.locator('#total')).to_have_text('—')
        if list_failures:
            page.wait_for_event('response', predicate=lambda r: urlsplit(r.url).path == '/api/configs', timeout=5000)
    expect(badge).to_have_text('已启用')
    expect(page.locator('#upload-top')).to_be_enabled()
    expect(page.locator('#notice')).to_be_hidden()
    assert calls['/api/configs', 'GET'] >= before['/api/configs', 'GET'] + 4
    configs.clear()
    page.locator('#refresh').click()
    expect(page.locator('#empty')).to_be_visible()
    expect(page.locator('#total')).to_have_text('0')
    for reason in ('archive_missing', 'archive_corrupt'):
        heads = calls['/api/backups/job/download', 'HEAD']
        gets = calls['/api/backups/job/download', 'GET']
        verification_status = 503
        job.update(status='failed', error_code=reason, can_reverify=True)
        jobs[:] = [job, dict(job, id='ordinary-failure', error_code='storage_error', can_reverify=False)]
        page.locator('#backup-refresh').click()
        recover = page.get_by_role('link', name='校验并下载')
        expect(recover).to_have_count(1)
        expect(rows.last).to_contain_text('存储读写失败')
        assert calls['/api/backups/job/download', 'HEAD'] == heads
        recover.click()
        expect(rows.first.get_by_role('alert')).to_contain_text('目录权限')
        assert calls['/api/backups/job/download', 'GET'] == gets
        verification_status = 200
        with page.expect_download() as download:
            recover.click()
        assert download.value.suggested_filename == 'fixture.mcmbackup'
        assert download.value.path().read_bytes() == b'fixture archive'
        expect(rows.first.get_by_role('link', name='下载加密备份')).to_be_visible()
        expect(rows.first).not_to_contain_text('目录权限')
    assert not errors, errors


if __name__ == '__main__':
    with ThreadingHTTPServer(('127.0.0.1', 0), ArchiveFixture) as server, sync_playwright() as driver:
        browser = driver.chromium.launch()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            check_page(browser.new_page(viewport={'width': 390, 'height': 700}), f'http://127.0.0.1:{server.server_port}')
        finally:
            browser.close()
            server.shutdown()
            thread.join()
    print('Chromium 管理页回归通过')
