const reasons = {
  'invalid-label':'系列和版号需要使用字母、数字、短横线或下划线。',
  'edition-conflict':'该版号已发布，内容保持不变。', 'ticket-conflict':'该重投标识已绑定其他输入。',
  'candidate-has-backlog':'候选线仍有待落地内容。', 'candidate-volume-changed':'候选卷已变化，请重新校验。',
  'inspection-required':'当前候选线需要先通过校验。', 'previous-line-busy':'旧线仍有下载在途。',
  'previous-line-has-backlog':'旧线仍在同步收尾数据。', 'stale-generation':'线路代次已变化，请按当前状态重试。',
  'stale-profile':'传输设定已变化，请刷新后重试。', 'phase-conflict':'当前阶段无法执行此操作。',
  'edition-retired':'该版本已退役，不能再领取或恢复。', 'invalid-retirement-list':'退役清单格式不正确。',
  'depot-unavailable':'配送端暂不可达。', 'payload-too-large':'标定包上限为 2 MiB。',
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
