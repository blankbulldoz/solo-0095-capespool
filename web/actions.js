const reasons = {
  'invalid-label':'系列和版号需要使用字母、数字、短横线或下划线。',
  'edition-conflict':'该版号已发布，内容保持不变。', 'ticket-conflict':'该重投标识已绑定其他输入。',
  'candidate-has-backlog':'候选线仍有待落地内容。', 'candidate-volume-changed':'候选卷已变化，请重新校验。',
  'inspection-required':'当前候选线需要先通过校验。', 'previous-line-busy':'旧线仍有下载在途。',
  'previous-line-has-backlog':'旧线仍在同步收尾数据。', 'stale-generation':'线路代次已变化，请按当前状态重试。',
  'stale-profile':'传输设定已变化，请刷新后重试。', 'phase-conflict':'当前阶段无法执行此操作。',
  'depot-unavailable':'配送端暂不可达。', 'payload-too-large':'标定包上限为 2 MiB。',
  'suite-incomplete':'套件仍有成员未发布：请补齐后用同一套件标识与成员清单重试。',
  'suite-conflict':'同一套件标识已绑定不同成员，原套件已保留，拒绝更换成员。',
  'suite-not-confirmed':'套件尚未确认，设备不能领取半成品。',
  'suite-missing':'套件标识不存在，请先登记。',
  'suite-pointer-unset':'设备还没有当前套件指针。',
  'invalid-suite-body':'套件请求需要 {"members":[...]} 成员清单。',
  'invalid-suite-members':'套件成员数量需在 1 到 12 之间。',
  'suite-member-duplicate':'同一套件内不能重复引用同一成员。',
};

export async function api(path, options){
  const response = await fetch(`/cape/${path}`, options);
  if (!response.ok) {
    const result = await response.json();
    throw new Error(reasons[result.reason] ?? `请求未完成（${response.status}）`);
  }
  return response.json();
}

export function config(method, body){
  return {method, headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)};
}
