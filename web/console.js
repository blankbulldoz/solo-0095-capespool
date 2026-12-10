import {api, config} from './actions.js';
import {opLabels, render} from './render.js';

const $ = id => document.getElementById(id);
let state;
let busy = false;
let refreshId = 0;

async function refresh(){
  const id = ++refreshId;
  try {
    const next = await api('state');
    if (id !== refreshId) return;
    state = next;
    $('connection').textContent = '已连接';
    render(state, busy);
  } catch {
    if (id !== refreshId) return;
    $('connection').textContent = '连接中断，正在重试';
  }
}

function notice(text, error){
  const output = $('notice');
  output.textContent = text;
  output.hidden = false;
  output.dataset.error = String(error);
}

async function run(action){
  if (busy || !state) return;
  busy = true;
  render(state, busy);
  try { notice(await action(), false); }
  catch (error) { notice(error.message, true); }
  finally { busy = false; await refresh(); }
}

$('operations').addEventListener('click', event => {
  const operation = event.target.dataset.op;
  if (!operation) return;
  run(async () => {
    const result = await api(`operation/${operation}`, config('POST',{generation:state.route.generation}));
    if (operation === 'inspect') return result.clear ? `校验通过，覆盖回执 ${result.edge}。` : `校验未通过，缺 ${result.missing.length} 项，内容不符 ${result.mismatch.length} 项。`;
    return `${opLabels[operation]}已完成。`;
  });
});
$('profile').addEventListener('input', event => {event.target.dataset.edited = '1';});
$('profile').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.target;
  run(async () => {
    const result = await api('profile',config('PUT',{rev:state.profile.rev,chunk_bytes:Number(form.elements.chunk_bytes.value),delay_ms:Number(form.elements.delay_ms.value)}));
    for (const key of ['chunk_bytes','delay_ms']) delete form.elements[key].dataset.edited;
    return `传输设置已更新至修订 ${result.rev}。`;
  });
});
$('retire').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.target;
  run(async () => {
    const family = form.elements.family.value, edition = form.elements.edition.value;
    const result = await api('retire', config('POST', {generation: state.route.generation, entries: [
      {family, edition, ticket: form.elements.ticket.value.trim()}]}));
    const item = result.retired[0];
    return `已退役 ${item.family} / ${item.edition}（${item.reason === 'retired-shared' ? '共享字节，仅逻辑退役' : '专用字节，待两侧释放'}）。`;
  });
});
let upload;
$('publish').addEventListener('submit', event => {
  event.preventDefault();
  const data = new FormData(event.target);
  const path = `edition/${encodeURIComponent(data.get('family'))}/${encodeURIComponent(data.get('edition'))}`;
  const file = event.target.elements.file.files[0];
  if (!upload || upload.path !== path || upload.file !== file) upload = {path,file,ticket:crypto.randomUUID()};
  run(async () => {
    const result = await api(upload.path,{method:'PUT',body:upload.file,headers:{'Idempotency-Key':upload.ticket}});
    return `发布已确认，回执 ${result.receipt}。`;
  });
});
refresh();
setInterval(refresh,1200);
