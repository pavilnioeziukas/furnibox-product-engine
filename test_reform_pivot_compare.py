import io
import re

import pytest
from openpyxl import Workbook, load_workbook

from test_reform_workspace import setup
from test_reform_approval_workflow import login
from webapp.reform_workspace import db, baseline, unpack
from webapp.reform_pivot_compare import parse, compare, PivotError, displayed_report


def xlsx(rows, title='Product MBOMs - Pivot'):
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(['Sum of Part Qty.'])
    ws.append(['SKU', 'MATERIAL_SKU', 'Total'])
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def send(client, path, content, filename='Poul.xlsx', **fields):
    client.get('/reform/pivot-compare')
    with client.session_transaction() as session:
        csrf = session['reform_csrf']
    return client.post('/reform/' + path, data={'csrf': csrf, 'file': (io.BytesIO(content), filename), **fields}, follow_redirects=True)


def seed(client, rows):
    response = send(client, 'pivot-compare/reference', xlsx(rows), label='BOM v10')
    assert response.status_code == 200
    return re.search(r'name="reference_id" value="([^"]+)"', response.text).group(1)


def test_complete_pivot_comparison_without_odoo_or_exchange_token(setup):
    app, first = setup
    second = login(app, 'other', 'other-password')
    with app.app_context(), db() as conn:
        original = baseline(conn)
    rid = seed(first, [('NOT-IN-ODOO', 'Supplier-001', 2), ('NOT-IN-ODOO', 'Old-part', 1), ('REMOVED-PARENT', 12345, 4), ('UNCHANGED', 'A', 1)])
    response = send(second, 'pivot-compare', xlsx([('UNCHANGED', 'A', '1,00'), ('NOT-IN-ODOO', 'Supplier-001', 3), ('NEW-PARENT', 'New-component', 5)]), reference_id=rid, scope='all')
    assert response.status_code == 200 and 'Quantity changed' in response.text
    with app.app_context(), db() as conn:
        row = conn.execute('SELECT * FROM pivot_comparisons').fetchone()
        report = unpack(row['payload'])
        key = row['id']
        assert (report['added'], report['removed'], report['changed'], report['unchanged']) == (1, 2, 1, 1)
        assert row['actor'] == 'other'
        assert baseline(conn) == original
        assert conn.execute('SELECT count(*) FROM drafts').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM submissions').fetchone()[0] == 0
    download = first.get(f'/reform/pivot-compare/results/{key}/download')
    out = load_workbook(io.BytesIO(download.data))
    assert out['Changes'].max_row == 5
    assert [c.value for c in out['Changes'][1]][1:3] == ['SKU', 'MATERIAL_SKU']
    assert out['Sources']['B1'].value == 'BOM v10'


def test_reference_replacement_does_not_rewrite_existing_report(setup):
    app, client = setup
    rid = seed(client, [('P', 'C', 1)])
    response = send(client, 'pivot-compare', xlsx([('P', 'C', 2)]), reference_id=rid)
    url = response.request.path
    before = client.get(url).data
    new_rid = seed(client, [('P', 'C', 100)])
    assert new_rid != rid
    assert client.get(url).data == before
    with app.app_context(), db() as conn:
        assert conn.execute('SELECT count(*) FROM pivot_references').fetchone()[0] == 2


def test_original_download_preserves_bytes_and_checks_owner(setup):
    app, outsider = setup
    app.config['REFORM_ADMIN_ENABLED'] = True
    admin = app.test_client()
    with admin.session_transaction() as session:
        session['authenticated'] = True
    uploader = login(app, 'other', 'other-password')
    rid = seed(admin, [('P', 'C', 1)])
    original = xlsx([('P', 'C', 2)])
    result = send(uploader, 'pivot-compare', original, reference_id=rid)
    assert result.status_code == 200
    url = result.request.path + '/original'
    history = '/reform/pivot-compare?view=history'

    for client in (uploader, admin):
        assert 'Download original' in client.get(history).text
        response = client.get(url)
        assert response.status_code == 200
        assert response.data == original
        assert response.headers['Content-Disposition'] == 'attachment; filename=Poul.xlsx'
        assert response.cache_control.no_store

    assert outsider.get(url).status_code == 404
    assert 'Download original' not in outsider.get(history).text
    assert app.test_client().get(url).status_code == 302

    with app.app_context(), db() as conn:
        conn.execute('DELETE FROM pivot_originals')
    assert admin.get(url).status_code == 404
    assert 'Original unavailable' in admin.get(history).text


def test_row_order_numeric_codes_and_zero_are_compared_as_values():
    a = parse(xlsx([('SKU', 12345, 1), ('SKU', '00012', 2)]))
    b = parse(xlsx([('SKU', '00012', '2.0'), ('SKU', 12345, 0)]))
    result = compare(a, b)
    assert result['unchanged'] == 1 and result['changed'] == 1
    assert result['changes'][0]['difference'] == '-1'
    assert result['changes'][0]['status'] == 'Quantity changed'


def test_all_validation_issues_are_reported_and_nothing_is_saved(setup):
    app, client = setup
    rid = seed(client, [('P', 'C', 1)])
    response = send(client, 'pivot-compare', xlsx([('P', 'C', 1), ('P', 'C', 2), ('P', None, 2), ('Q', 'F', '=1+1'), ('Z', 'F', 'NaN')]), reference_id=rid)
    assert response.status_code == 400
    assert '4 issues' in response.text and 'Duplicate' in response.text and 'formulas' in response.text
    with app.app_context(), db() as conn:
        assert conn.execute('SELECT count(*) FROM pivot_comparisons').fetchone()[0] == 0


def test_comparison_works_without_any_odoo_catalogue_or_open_version(setup):
    app, client = setup
    with app.app_context(), db() as conn:
        conn.execute('DELETE FROM state')
    rid = seed(client, [('P', 'C', 1)])
    page = send(client, 'pivot-compare', xlsx([('P', 'C', 1)]), reference_id=rid)
    assert 'No differences' in page.text


def test_unknown_reference_and_anonymous_access_are_rejected(setup):
    app, client = setup
    assert app.test_client().get('/reform/pivot-compare').status_code == 302
    response = send(client, 'pivot-compare', xlsx([('P', 'C', 1)]), reference_id='missing')
    assert response.status_code == 409
    template = client.get('/reform/pivot-compare/template')
    wb = load_workbook(io.BytesIO(template.data))
    assert wb.sheetnames[0] == 'Product MBOM Pivot' and '_Exchange' not in wb


def test_template_roundtrip_and_exact_code_changes():
    old = parse(xlsx([('P', 'part', 1), ('P', 'Zero', 0)]))
    new = parse(xlsx([('P', 'PART', 1), ('P', 'Zero', 0)], title='Product MBOM Pivot'))
    report = compare(old, new, 'all')
    assert (report['added'], report['removed'], report['changed'], report['unchanged']) == (1, 1, 0, 1)


def test_excel_macro_workbook_extension_and_invalid_file_message(setup):
    app, client = setup
    rid = seed(client, [('P', 'C', 1)])
    assert 'No differences' in send(client, 'pivot-compare', xlsx([('P', 'C', 1)]), filename='Poul.xlsm', reference_id=rid).text
    page = send(client, 'pivot-compare', b'not an Excel file', reference_id=rid)
    assert page.status_code == 400 and 'readable Excel workbook' in page.text


def test_partial_upload_removes_missing_components_but_ignores_absent_skus(setup):
    app, client = setup
    rid = seed(client, [('P', 'A', 1), ('P', 'B', 2), ('Q', 'C', 3)])
    response = send(client, 'pivot-compare', xlsx([('P', 'A', 4)]), reference_id=rid)
    url = response.request.path
    with app.app_context(), db() as conn:
        item = conn.execute('SELECT * FROM pivot_comparisons').fetchone()
        report = unpack(item['payload'])
        assert (report['changed'], report['removed'], report['ignored']) == (1, 1, 1)
    result_id = url.rsplit('/', 1)[1]
    out = load_workbook(io.BytesIO(client.get(f'{url}/download').data))
    assert out['Changes'].max_row == 3
    assert 'Complete version; missing rows are removals' in client.get(url + '?scope=all').text
    full = load_workbook(io.BytesIO(client.get(f'{url}/download?scope=all').data))
    assert full['Changes'].max_row == 4


def test_legacy_full_report_reconstructs_uploaded_rows_without_reupload(setup):
    app, client = setup
    original = parse(xlsx([('P', 'A', 1), ('P', 'B', 2), ('Q', 'C', 3), ('Q', 'D', 4)]))
    uploaded = parse(xlsx([('P', 'A', 5), ('Q', 'C', 3)]))
    legacy = compare(original, uploaded, 'all')
    legacy.pop('scope')
    assert legacy['removed'] == 2
    assert displayed_report(original, legacy)['changed'] == 1
    assert displayed_report(original, legacy)['removed'] == 2
    assert displayed_report(original, legacy)['unchanged'] == 1
    rid = seed(client, [('P', 'A', 1), ('P', 'B', 2), ('Q', 'C', 3), ('Q', 'D', 4)])
    from webapp.reform_workspace import pack
    with app.app_context(), db() as conn:
        conn.execute('INSERT INTO pivot_comparisons VALUES (?,?,?,?,?,?,?)', ('legacy', rid, 'Old-upload.xlsx', 'paul', '2026-10-30', 'hash', pack(legacy)))
    page = client.get('/reform/pivot-compare/results/legacy')
    assert 'Uploaded SKUs; missing components are removals' in page.text
    out = load_workbook(io.BytesIO(client.get('/reform/pivot-compare/results/legacy/download').data))
    assert out['Changes'].max_row == 4
    with app.app_context(), db() as conn:
        assert unpack(conn.execute("SELECT payload FROM pivot_comparisons WHERE id='legacy'").fetchone()[0]) == legacy


def test_partial_26_row_upload_against_7333_row_reference():
    before = [{'sku': 'SKU' if i < 26 else 'OTHER', 'material': str(i), 'quantity': '1', 'row': i + 3} for i in range(7333)]
    after = [{**r, 'quantity': '2' if i < 3 else '1'} for i, r in enumerate(before[:26])]
    old = compare(before, after, 'all')
    old.pop('scope')
    assert (old['removed'], old['changed'], old['unchanged']) == (7307, 3, 23)
    fixed = displayed_report(before, old)
    assert (fixed['removed'], fixed['changed'], fixed['unchanged'], len(fixed['changes'])) == (0, 3, 23, 3)


def test_component_replacement_is_added_and_removed_in_page_and_excel(setup):
    app, client = setup
    sku = 'FPACK-US-CAB03-HBI003'
    old_part = 'US-STIFFENER-SREW-574x100-NO'
    new_part = 'US-TOPVEN-SREW-726x576-NO'
    rid = seed(client, [(sku, old_part, 2), (sku, 'UNCHANGED', 1), ('OTHER', 'KEEP', 1)])
    response = send(client, 'pivot-compare', xlsx([(sku, new_part, 2), (sku, 'UNCHANGED', 1)]), reference_id=rid)
    assert old_part in response.text and new_part in response.text
    assert '>Removed</span>' in response.text and '>Added</span>' in response.text
    assert '<td>OTHER</td>' not in response.text
    out = load_workbook(io.BytesIO(client.get(response.request.path + '/download').data))
    rows = list(out['Changes'].values)[1:]
    assert {(r[0], r[2], r[3], r[4]) for r in rows} == {
        ('Removed', old_part, 2, None), ('Added', new_part, None, 2)}
    with app.app_context(), db() as conn:
        saved = unpack(conn.execute('SELECT payload FROM pivot_comparisons').fetchone()[0])
    assert (saved['added'], saved['removed'], saved['changed'], saved['unchanged'], saved['ignored']) == (1, 1, 0, 1, 1)


def with_non_bom(rows, bom_rows=None):
    wb = load_workbook(io.BytesIO(xlsx(bom_rows or [])))
    ws = wb.create_sheet('Non-BOM')
    ws.append(['Product code', 'Name', 'Category', 'Unit', 'Supplier Code'])
    for row in rows:
        ws.append(row)
    data = io.BytesIO()
    wb.save(data)
    return data.getvalue()


def confirm_result(client, url, **overrides):
    page = client.get(url)
    match = re.search(r'name="package_digest" value="([^"]+)"', page.text) or re.search(r'Package SHA256: ([0-9a-f]{64})', page.text)
    fingerprint = match.group(1)
    with client.session_transaction() as session:
        csrf = session['reform_csrf']
    return client.post(url + '/confirm', data={
        'csrf': csrf, 'confirm': 'yes', 'scope': 'uploaded',
        'package_digest': fingerprint, **overrides}, follow_redirects=True)


def test_non_bom_only_upload_and_single_confirmation_freezes_exact_package(setup):
    app, client = setup
    rid = seed(client, [('P', 'C', 1)])
    response = send(client, 'pivot-compare', with_non_bom([
        ('NEW-ITEM', 'New item', 'Accessories', 'vnt.', 'SUP-123'),
        ('HINGE-01', 'Existing item', '', 'vnt.', '')]), reference_id=rid, scope='all')
    assert response.status_code == 200 and 'NEW-ITEM' in response.text
    url = response.request.path
    with app.app_context(), db() as conn:
        saved = unpack(conn.execute('SELECT payload FROM pivot_comparisons').fetchone()[0])
        assert saved['changes'] == [] and saved['non_bom']['existing'] == 1
        assert len(saved['non_bom']['new']) == 1
    confirmed = confirm_result(client, url)
    assert confirmed.status_code == 200 and 'Confirmed by paul' in confirmed.text
    assert 'data-testid="submit-changes"' not in confirmed.text
    with app.app_context(), db() as conn:
        approval = conn.execute('SELECT * FROM pivot_confirmations').fetchone()
        assert approval['actor'] == 'paul' and approval['created']
        assert unpack(approval['payload'])['non_bom']['new'][0]['sku'] == 'NEW-ITEM'
        assert conn.execute('SELECT count(*) FROM pivot_confirmations').fetchone()[0] == 1
    out = load_workbook(io.BytesIO(client.get(url + '/download?scope=all').data))
    assert out['Changes'].max_row == 1
    assert out['New Non-BOM items']['A2'].value == 'NEW-ITEM'
    assert ('Confirmed by', 'paul') in list(out['Sources'].values)
    second = login(app, 'other', 'other-password')
    assert 'Confirmed by paul' in second.get(url).text


@pytest.mark.parametrize('cards,reason', [
    ([('NEW', '', 'Accessories', 'vnt.', '')], 'require Name'),
    ([('NEW', 'Name', '', 'vnt.', '')], 'require Name'),
    ([('NEW', 'Name', 'Accessories', 'Unknown', '')], 'unknown Unit'),
    ([('hinge-01', 'Name', 'Accessories', 'vnt.', '')], 'letter case'),
    ([('CAB-01', 'Name', 'Accessories', 'vnt.', '')], 'BOM parent'),
    ([('NEW', 'Name', 'Accessories', 'vnt.', ''), ('new', 'Name', 'Accessories', 'vnt.', '')], 'duplicate'),
    ([('NEW', '=1+1', 'Accessories', 'vnt.', '')], 'formulas'),
])
def test_non_bom_validation_rejects_whole_upload(setup, cards, reason):
    app, client = setup
    rid = seed(client, [('P', 'C', 1)])
    response = send(client, 'pivot-compare', with_non_bom(cards, [('P', 'C', 2)]), reference_id=rid)
    assert response.status_code == 400 and reason in response.text
    with app.app_context(), db() as conn:
        assert conn.execute('SELECT count(*) FROM pivot_comparisons').fetchone()[0] == 0


def test_confirmation_rejects_tampering_and_preserves_first_actor_and_scope(setup):
    app, client = setup
    rid = seed(client, [('P', 'C', 1), ('Q', 'D', 2)])
    response = send(client, 'pivot-compare', with_non_bom(
        [('NEW', 'Name', 'Accessories', 'vnt.', '')], [('P', 'C', 2)]), reference_id=rid)
    url = response.request.path
    assert confirm_result(client, url, package_digest='tampered').status_code == 409
    assert confirm_result(client, url, scope='all').status_code == 409
    assert confirm_result(client, url, confirm='').status_code == 400
    assert client.post(url + '/confirm', data={}).status_code == 400
    assert confirm_result(client, url).status_code == 200
    assert 'Confirmed by paul' in client.get(url + '?scope=all').text
    second = login(app, 'other', 'other-password')
    assert confirm_result(second, url).status_code == 200
    with app.app_context(), db() as conn:
        approvals = conn.execute('SELECT * FROM pivot_confirmations').fetchall()
        assert len(approvals) == 1 and approvals[0]['actor'] == 'paul'
        frozen = unpack(approvals[0]['payload'])
        assert frozen['scope'] == 'uploaded' and frozen['removed'] == 0
    assert client.application.test_client().post(url + '/confirm').status_code == 400
    # A later upload is a distinct package awaiting its own confirmation.
    newer = send(client, 'pivot-compare', xlsx([('P', 'C', 3)]), reference_id=rid)
    assert 'data-testid="submit-changes"' in newer.text


def test_non_bom_template_and_no_changes_cannot_be_confirmed(setup):
    app, client = setup
    template = load_workbook(io.BytesIO(client.get('/reform/pivot-compare/template').data))
    assert template.sheetnames == ['Product MBOM Pivot', 'Non-BOM']
    rid = seed(client, [('P', 'C', 1)])
    response = send(client, 'pivot-compare', xlsx([('P', 'C', 1)]), reference_id=rid)
    assert 'data-testid="submit-changes"' not in response.text


def test_single_approval_submits_legacy_version(setup):
    from test_reform_workspace import post
    app, client = setup
    app.config.pop('REFORM_APPROVALS_REQUIRED', None)
    response = post(client, 'save', action='bom', bom_id='1', quantity='1',
                    code='BOM', component_sku=['PANEL-01', 'HINGE-01'],
                    component_quantity=['3', '4'], component_id=['10', '11'], revision='0')
    assert response.status_code == 200
    response = post(client, 'submit', revision='1', confirm='yes')
    assert response.status_code == 200
    with app.app_context(), db() as conn:
        assert conn.execute('SELECT count(*) FROM submissions').fetchone()[0] == 1


def discard_result(client, url, **overrides):
    page = client.get(url)
    fingerprint = re.search(r'name="package_digest" value="([^"]+)"', page.text).group(1)
    with client.session_transaction() as session:
        csrf = session['reform_csrf']
    return client.post(url + '/discard', data={
        'csrf': csrf, 'scope': 'uploaded', 'package_digest': fingerprint,
        **overrides}, follow_redirects=True)


def test_focused_exchange_home_review_and_history(setup):
    app, client = setup
    rid = seed(client, [('P', 'C', 1)])
    home = client.get('/reform/pivot-compare').text
    assert 'Download template' in home and 'Upload and review changes' in home
    assert 'name="scope" value="uploaded"' in home
    assert '<select' not in home and 'Load another reference' not in home
    assert 'Load reference Pivot' not in home
    assert client.get('/reform/').location.endswith('/reform/pivot-compare')
    result = send(client, 'pivot-compare', xlsx([('P', 'C', 2)]), reference_id=rid)
    assert 'Check your changes' in result.text
    assert 'data-testid="submit-changes"' in result.text
    assert 'data-testid="discard-upload"' in result.text
    assert 'Upload and review changes' not in result.text
    assert 'Download template' not in result.text.split('<ol')[0]
    history = client.get('/reform/pivot-compare?view=history').text
    assert 'Poul.xlsx' in history and 'Ready for review' in history
    assert 'Upload and review changes' not in history


def test_discard_is_audited_and_blocks_submission_and_download(setup):
    app, client = setup
    rid = seed(client, [('P', 'C', 1)])
    response = send(client, 'pivot-compare', xlsx([('P', 'C', 2)]), reference_id=rid)
    url = response.request.path
    page = client.get(url)
    fingerprint = re.search(r'name="package_digest" value="([^"]+)"', page.text).group(1)
    assert discard_result(client, url, package_digest='stale').status_code == 409
    assert client.post(url + '/discard', data={}).status_code == 400
    assert discard_result(client, url).status_code == 200
    result = client.get(url)
    assert 'Upload discarded' in result.text and 'Discarded by paul' in result.text
    assert 'data-testid="submit-changes"' not in result.text
    assert client.get(url + '/download').status_code == 409
    with client.session_transaction() as session:
        csrf = session['reform_csrf']
    assert client.post(url + '/confirm', data={'csrf': csrf, 'scope': 'uploaded',
        'confirm': 'yes', 'package_digest': fingerprint}).status_code == 409
    with app.app_context(), db() as conn:
        audit = conn.execute('SELECT * FROM pivot_discards').fetchone()
        assert audit['actor'] == 'paul' and audit['created']
        assert audit['package_digest'] == fingerprint
        assert conn.execute('SELECT count(*) FROM pivot_comparisons').fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM pivot_confirmations').fetchone()[0] == 0
    assert 'Discarded' in client.get('/reform/pivot-compare?view=history').text
    corrected = send(client, 'pivot-compare', xlsx([('P', 'C', 3)]), reference_id=rid)
    assert 'data-testid="submit-changes"' in corrected.text


def test_other_user_cannot_discard_and_submitted_package_stays_locked(setup):
    app, client = setup
    rid = seed(client, [('P', 'C', 1)])
    response = send(client, 'pivot-compare', xlsx([('P', 'C', 2)]), reference_id=rid)
    url = response.request.path
    other = login(app, 'other', 'other-password')
    assert 'data-testid="discard-upload"' not in other.get(url).text
    assert discard_result(other, url).status_code == 403
    page = client.get(url)
    fingerprint = re.search(r'name="package_digest" value="([^"]+)"', page.text).group(1)
    assert confirm_result(client, url).status_code == 200
    with client.session_transaction() as session:
        csrf = session['reform_csrf']
    assert client.post(url + '/discard', data={'csrf': csrf, 'scope': 'uploaded',
        'package_digest': fingerprint}).status_code == 409
    assert 'data-testid="discard-upload"' not in client.get(url).text
