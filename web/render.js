export const opLabels = {pair:'开通双送',pause:'暂缓复制',resume:'恢复复制',inspect:'校验候选',switch:'换线',finish:'结束收尾',profile:'更新传输设置',inspection:'校验候选','new-volume':'发现新卷',retire:'退役旧版本',reclaim:'释放退役对象'};
const sideNames = {headland:'岬侧',channel:'航道侧'};
const phaseNames = {solo:'独送',paired:'双送',draining:'收尾'};
const releaseNames = {pending:'待释放',removed:'已移除',absent:'本无对象',sharing:'共享保留',none:'未规划'};
const $ = id => document.getElementById(id);
function el(tag, text, className){
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function card(side, state){
  const active = side === state.route.active;
  const other = side === state.route.other;
  const volume = active ? state.route.active_volume : other ? state.route.other_volume : '';
  const role = active ? '活动线路' : other ? (state.route.phase === 'paired' ? '候选线路' : '旧线收尾') : '未接入';
  const out = el('section', undefined, active ? 'line active' : 'line');
  const meta = el('div', undefined, 'line-meta');
  meta.append(el('span', `在途 ${state.active_downloads[side]}`), el('span', volume ? `卷 ${volume.slice(0,8)}` : '卷 —'));
  if (other) meta.append(el('span', `待复制 ${state.backlog}${state.route.paused ? '（暂缓）' : ''}`));
  out.append(el('h3', sideNames[side]), el('span', role, 'role'), meta);
  return out;
}

export function render(state, busy){
  const {route, certificate, profile, recent, events, retired} = state;
  $('generation').textContent = `线路代次 ${route.generation}`;
  $('phase').textContent = phaseNames[route.phase];
  $('lanes').replaceChildren(card('headland', state),card('channel', state));
  $('certificate').textContent = certificate ? `回执边界 ${certificate.edge} · 检查 ${certificate.checked} 项 · ${certificate.clear ? '校验通过' : `缺 ${certificate.missing.length} 项，内容不符 ${certificate.mismatch.length} 项`}` : '尚无交接校验';
  const enabled = {pair:route.phase==='solo', pause:route.other&&!route.paused, resume:route.other&&route.paused,
    inspect:route.phase==='paired', switch:route.phase==='paired'&&certificate?.clear&&!state.backlog,
    finish:route.phase==='draining'&&!state.active_downloads[route.other]&&!state.backlog};
  document.querySelectorAll('[data-op]').forEach(button => {button.disabled = busy || !enabled[button.dataset.op];});
  $('profile-rev').textContent = `修订 ${profile.rev}`;
  const form = $('profile');
  for (const key of ['chunk_bytes','delay_ms']) {
    if (!form.elements[key].dataset.edited) form.elements[key].value = profile[key];
  }
  $('receipt-limit').textContent = recent.length ? `最近 ${recent.length} 条` : '';
  const retiredList = retired ?? [];
  $('retired-count').textContent = retiredList.length ? `已退役 ${retiredList.length} 项` : '尚无退役';
  $('retired').replaceChildren(...(retiredList.length ? retiredList.map(record => {
    const row = el('li');
    const physical = record.shared
      ? `共享保留 · 与在役版本 ${record.digest.slice(0,8)} 同字节`
      : `岬侧 ${releaseNames[record.physical.headland] ?? record.physical.headland} · 航道侧 ${releaseNames[record.physical.channel] ?? record.physical.channel}`;
    row.append(el('strong', `${record.family} / ${record.edition}`), el('span', physical));
    return row;
  }) : [el('li','尚无退役版本','empty')]));
  $('editions').replaceChildren(...(recent.length ? recent.map(record => {
    const row = el('tr');
    const download = el('a', '下载');
    download.href = `/cape/edition/${record.family}/${record.edition}`;
    download.download = `${record.family}-${record.edition}.bin`;
    const cell = el('td'); cell.append(download);
    row.append(el('td',record.receipt), el('td',`${record.family} / ${record.edition}`), el('td',`${record.bytes.toLocaleString('zh-CN')} 字节`),cell);
    return row;
  }) : [el('tr')]));
  if (!recent.length) {
    const cell = el('td', '尚无标定版本', 'empty'); cell.colSpan=4; $('editions').firstChild.append(cell);
  }
  $('events').replaceChildren(...(events.length ? events.map(event => {
    const row = el('li');
    row.append(el('time',new Date(event.recorded*1000).toLocaleTimeString('zh-CN',{hour12:false})),el('span',`${opLabels[event.event] ?? event.event} · 代次 ${event.generation}`));
    return row;
  }) : [el('li','暂无操作记录','empty')]));
}
