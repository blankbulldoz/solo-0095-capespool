import {api, config} from './actions.js';

const $ = id => document.getElementById(id);

function shortDigest(value) {
  return value ? value.slice(0, 12) : '—';
}

export function renderSuites(state, busy) {
  const host = $('suite-list');
  if (!host || !state.suites) return;
  const currentId = state.suites.current?.suite || null;
  const recent = state.suites.recent || [];
  const pointer = $('suite-current');
  if (pointer) pointer.textContent = currentId ? `设备当前指针 · ${currentId}` : '设备当前指针 · 未设置';
  host.replaceChildren(...recent.map(record => {
    const row = document.createElement('div');
    row.className = 'suite-row' + (record.suite === currentId ? ' current' : '');
    const head = document.createElement('div');
    head.className = 'suite-head';
    const title = document.createElement('strong');
    title.textContent = record.suite;
    const badge = document.createElement('span');
    badge.className = 'suite-badge ' + record.status;
    badge.textContent = record.status === 'confirmed'
      ? `已确认 · 回执 ${record.receipt}`
      : `待补齐 · 缺 ${(record.missing || []).length} 件`;
    head.append(title, badge);
    const digests = document.createElement('div');
    digests.className = 'suite-digests';
    if (record.status === 'confirmed') {
      digests.textContent = (record.member_digests || []).map(shortDigest).join('   ');
      digests.title = (record.member_digests || []).join('\n');
    } else {
      digests.textContent = '仍缺：' + (record.missing || [])
        .map(m => `${m.role} ${m.family}/${m.edition}`).join('、');
    }
    const actions = document.createElement('div');
    actions.className = 'suite-actions';
    if (record.status === 'confirmed') {
      const button = document.createElement('button');
      button.textContent = record.suite === currentId ? '当前套件' : '启用为当前';
      button.disabled = busy || record.suite === currentId;
      button.dataset.suiteActivate = record.suite;
      actions.append(button);
    } else {
      const retry = document.createElement('button');
      retry.textContent = '重试确认';
      retry.disabled = busy;
      retry.dataset.suiteConfirm = record.suite;
      actions.append(retry);
    }
    row.append(head, digests, actions);
    return row;
  }));
  if (!recent.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '尚无成套套件；登记三个已发布版本后即可确认。';
    host.append(empty);
  }
}

function message(text, error) {
  const node = $('suite-message');
  if (!node) return;
  node.textContent = text;
  node.dataset.error = String(Boolean(error));
  node.hidden = false;
}

export function initSuites(refresh) {
  const form = $('suite-form');
  form?.addEventListener('submit', async event => {
    event.preventDefault();
    const fields = form.elements;
    const id = fields.suite_id.value.trim();
    const members = [];
    for (const [role, familyField, editionField] of [
      ['main', 'm1_family', 'm1_edition'],
      ['comp', 'm2_family', 'm2_edition'],
      ['note', 'm3_family', 'm3_edition'],
    ]) {
      const family = fields[familyField].value.trim();
      const edition = fields[editionField].value.trim();
      if (family && edition) members.push({role, family, edition});
    }
    if (!id || !members.length) {
      message('请填写套件标识，并至少给出一个 系列/版号 成员。', true);
      return;
    }
    try {
      const result = await api(`suite/${encodeURIComponent(id)}`, config('PUT', {members}));
      message(result.status === 'confirmed'
        ? `套件 ${id} 已确认，回执 #${result.receipt}，成员摘要已固定。`
        : `套件 ${id} 已登记但仍有成员未发布，补齐后用同一标识重试。`, false);
      if (result.status === 'confirmed') form.reset();
    } catch (error) {
      message(error.message, true);
    }
    await refresh();
  });

  $('suite-list')?.addEventListener('click', async event => {
    const activate = event.target.dataset.suiteActivate;
    const confirm = event.target.dataset.suiteConfirm;
    try {
      if (activate) {
        await api(`suite/${encodeURIComponent(activate)}/activate`, config('POST', {}));
        message(`设备当前指针已切到套件 ${activate}。`, false);
      } else if (confirm) {
        const result = await api(`suite/${encodeURIComponent(confirm)}/confirm`, config('POST', {}));
        message(result.status === 'confirmed'
          ? `套件 ${confirm} 已确认，成员摘要固定。`
          : `套件 ${confirm} 仍缺少成员。`, result.status !== 'confirmed');
      }
    } catch (error) {
      message(error.message, true);
    }
    await refresh();
  });
}
