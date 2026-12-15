import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import React from 'react';
import * as jsxRuntime from 'react/jsx-runtime';
import { renderToStaticMarkup } from 'react-dom/server';

const source = await readFile(new URL('../frontend/src/components/agent/AgentResponseDetails.tsx', import.meta.url), 'utf8');
const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } }).outputText;
const mod = { exports: {} };
const resultSource = await readFile(new URL('../frontend/src/utils/playground/agentAssistantBlocks.ts', import.meta.url), 'utf8');
const resultJs = ts.transpileModule(resultSource, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
const resultModule = { exports: {} };
new Function('require', 'module', 'exports', resultJs)(name => { throw new Error(name); }, resultModule, resultModule.exports);
const dependencies = {
  'react/jsx-runtime': jsxRuntime,
  './AgentResponseDetails.css': {},
  './AgentMarkdown': { AgentMarkdown: ({ text }) => React.createElement('div', null, text) },
  '../../utils/playground/agentAssistantBlocks': resultModule.exports,
};
new Function('require', 'module', 'exports', js)(name => {
  assert.ok(name in dependencies, name); return dependencies[name];
}, mod, mod.exports);
const render = (details, props = {}) => renderToStaticMarkup(React.createElement(mod.exports.AgentResponseDetails, { details, ...props }));
const missing = { inputTokens: null, outputTokens: null, totalTokens: null, cachedInputTokens: null, reasoningTokens: null };
const details = () => ({ version: 1, steps: [], skills: [], usage: { ...missing, reportedSteps: 0, totalSteps: 1, complete: false } });

test('actual response details show the safe specific reason as text and preserve known preflight failures', () => {
  const html = render(undefined, { round: { id: 'network', requestId: 'network', status: 'error', outputTaskIds: [],
    error: 'RAW_ERROR_DO_NOT_USE', failure: { kind: 'configuration', outcomeUnknown: false,
      detail: '无法确认 Windows 物理直连出口，本次请求尚未提交。 <unsafe-markup>' } } });
  assert.match(html, /具体原因/);
  assert.match(html, /Windows 物理直连出口/);
  assert.match(html, /&lt;unsafe-markup&gt;/);
  assert.doesNotMatch(html, /<unsafe-markup>|RAW_ERROR_DO_NOT_USE|图片请求未完成/);
  assert.doesNotMatch(html, /<details[^>]* open/);
});

test('context diagnostics come from the persisted backend receipt inside optional details', () => {
  const html = render(undefined, { round: {
    id: 'receipt', requestId: 'request-receipt', outputTaskIds: [], status: 'done',
    contextDiagnostics: { contextScope: 'task', includedHistoryRoundCount: 2, attachedImageOccurrences: 1,
      fallbackReason: 'required_history_evidence', pixelBindings: [{ ref: 'round-3-reference-1', role: 'editing_target' }] },
    taskContext: { taskId: 'task-receipt', revision: 8, completeness: 'history_required',
      historyDependencies: [{ roundId: 'old-round', reason: 'unreconciled_user_addition' }] },
  } });
  assert.doesNotMatch(html.split('<details')[0], /上下文回执|任务版本|required_history_evidence|task-receipt/);
  assert.match(html, /请求附图次数<\/dt><dd>1/);
  assert.match(html, /带入历史轮次<\/dt><dd>2/);
  assert.match(html, /round-3-reference-1 · editing_target/);
  assert.match(html, /required_history_evidence/);
  assert.match(html, /任务版本<\/dt><dd>8/);
  assert.match(html, /不代表上游已收齐/);
  assert.doesNotMatch(html, /<details[^>]* open/);
  const legacy = render(undefined, { round: { id: 'old', requestId: 'old', outputTaskIds: [], status: 'done' } });
  assert.doesNotMatch(legacy, /上下文回执|任务来源|请求附图次数/);
});

test('successful and failed internal steps remain in optional details without raw arguments or receipts', () => {
  const html = render(undefined, { round: { id: 'steps', requestId: 'steps', status: 'done', outputTaskIds: [], responseOutput: [
    { type: 'function_call', call_id: 'history', name: 'read_task_history', status: 'completed', arguments: '{"private":"DO_NOT_RENDER_ARGUMENTS"}' },
    { type: 'function_call_output', call_id: 'history', output: '{"history":[],"private":"DO_NOT_RENDER_RECEIPT"}' },
    { type: 'function_call', call_id: 'update', name: 'update_task_context', status: 'completed' },
    { type: 'function_call_output', call_id: 'update', output: '{"error":"DO_NOT_RENDER_ERROR"}' },
  ] } });
  assert.doesNotMatch(html.split('<details')[0], /内部步骤|读取相关对话|整理创作要求/);
  assert.match(html, /内部步骤/); assert.match(html, /读取相关对话.*已完成/);
  assert.match(html, /整理创作要求.*执行失败/);
  assert.doesNotMatch(html, /DO_NOT_RENDER|<details[^>]* open/);
});

test('legacy and missing metadata render no empty sections or invented zero counts', () => {
  assert.equal(render(undefined), '');
  assert.equal(render(details()), '');
  const data = details();
  data.steps = [{ id: 'model:1', step: 1, kind: 'model', responseId: null, model: null, usage: missing, summaries: ['  '] }];
  assert.equal(render(data), '');
  const html = render(data, { modelInfo: { providerName: 'QA provider', requestedModel: 'qa-model', returnedModels: [] } });
  assert.match(html, /QA provider/);
  assert.match(html, /qa-model/);
  assert.doesNotMatch(html, /未提供|未记录|未读取|接口用量|公开摘要|高级信息|<dd>0<\/dd>/);
});

test('only reported input and output appear by default and a reported zero is preserved', () => {
  const data = details();
  data.usage = { ...data.usage, inputTokens: 120, outputTokens: 0, totalTokens: 120, complete: true };
  const html = render(data);
  const primary = html.split('<details')[0];
  assert.match(primary, /输入 token<\/dt><dd>120/);
  assert.match(primary, /输出 token<\/dt><dd>0/);
  assert.doesNotMatch(primary, /合计 token|缓存输入|推理 token|未提供/);
  assert.match(html, /<details class="agent-response-advanced"><summary>高级信息/);
  assert.doesNotMatch(html, /<details[^>]* open/);
  data.usage = { ...data.usage, outputTokens: null, totalTokens: null, complete: false };
  const partial = render(data);
  assert.match(partial, /部分调用/);
  assert.doesNotMatch(partial, /输出 token|<dd>0<\/dd>/);
  assert.match(partial, /缓存输入 token<\/dt><dd>未知（接口未提供）/);
});

test('cache writes and removed reasoning are distinct, reported per call and kept in advanced details', () => {
  const data = details();
  data.usage = { ...data.usage, inputTokens: 500, cachedInputTokens: 31, cacheWriteTokens: 47, totalSteps: 2 };
  data.steps = [
    { id: 'model:1', step: 1, kind: 'model', summaries: [], usage: { ...missing, cachedInputTokens: 31, cacheWriteTokens: 0 },
      reasoningRemoved: 3, prefixMismatch: 2, input_transformations: [{ id: 'PRIVATE_REASONING_ID' }] },
    { id: 'model:2', step: 2, kind: 'model', summaries: [], usage: { ...missing, cachedInputTokens: 0, cacheWriteTokens: 47 },
      reasoningRemoved: 0, prefixMismatch: 0 },
  ];
  const html = render(data);
  assert.doesNotMatch(html, /PRIVATE_REASONING_ID|缓存未命中|<details[^>]* open/);
  assert.doesNotMatch(html.split('<details')[0], /缓存写入|缓存输入|移除的推理项|前缀不匹配/);
  const [total, first, second] = html.split(/模型步骤 [12]/);
  assert.match(total, /缓存写入 token<\/dt><dd>47</);
  assert.match(first, /缓存输入 token<\/dt><dd>31</);
  assert.match(first, /缓存写入 token<\/dt><dd>0</);
  assert.match(first, /移除的推理项<\/dt><dd>3</);
  assert.match(first, /其中前缀不匹配<\/dt><dd>2</);
  assert.match(second, /缓存写入 token<\/dt><dd>47</);
  assert.match(second, /移除的推理项<\/dt><dd>0</);
  assert.match(second, /其中前缀不匹配<\/dt><dd>0</);
});

test('empty transformation receipts remain visible without token reports and missing metrics never become zero', () => {
  const data = details();
  const step = { id: 'model:1', step: 1, kind: 'model', summaries: [], usage: missing, reasoningRemoved: 0, prefixMismatch: 0 };
  data.steps = [step];
  assert.match(render(data), /移除的推理项<\/dt><dd>0</);
  step.model = 'legacy';
  for (const absent of [undefined, null, -1, 2.3, 'PRIVATE', Number.MAX_SAFE_INTEGER + 1]) {
    step.prefixMismatch = step.reasoningRemoved = data.usage.cacheWriteTokens = absent;
    const html = render(data);
    assert.match(html, /缓存写入 token<\/dt><dd>未知（接口未提供）/);
    assert.doesNotMatch(html, /移除的推理项|前缀不匹配|PRIVATE|<dd>0<\/dd>/);
  }
});

test('returned model and call budgets stay in collapsed advanced information', () => {
  const html = render(undefined, {
    modelInfo: { providerName: 'QA provider', requestedModel: 'requested-model', returnedModels: ['returned-model'] },
    request: { state: 'completed', usage: { responseStepsStarted: 2, imageJobsCreated: 1 }, authorization: { maxToolRounds: 5, maxImageJobs: 2 } },
  });
  const primary = html.split('<details')[0];
  assert.match(primary, /QA provider/);
  assert.match(primary, /requested-model/);
  assert.doesNotMatch(primary, /returned-model|模型步骤|生成图片|已完成|状态/);
  assert.match(html, /返回模型<\/dt><dd>returned-model/);
  assert.match(html, /模型步骤<\/dt><dd>2 \/ 5/);
  assert.match(html, /已提交<\/dt><dd>1/);
  assert.match(html, /成功<\/dt><dd>未记录/);
  assert.match(html, /本轮上限<\/dt><dd>2/);
});

test('round details count actual jobs, preserve reported cache zero, and show only measured stage durations', () => {
  const data = details(); data.usage = { ...data.usage, inputTokens: 40, cachedInputTokens: 0 };
  const round = {
    id: 'old', requestId: 'old-request', status: 'error', outputTaskIds: ['ok', 'fail'],
    execution: { version: 1, phase: 'failed', timings: { preparationMs: 20, modelResponseMs: 900, toolsMs: 300, resultProcessingMs: null }, modelSteps: [{ step: 1, state: 'completed', preparationMs: 20, headersMs: 100, firstEventMs: 250, responseMs: 900 }] },
  };
  const jobs = [
    { id: 'ok', status: 'accepted' },
    { id: 'fail', status: 'failed', error: '{"secret":"NEVER_RENDER"}', metadata: { failure: { kind: 'quota', message: 'NEVER_RENDER' }, execution: { timings: { queueMs: 50, providerMs: 200, resultWriteMs: null } } } },
    { id: 'unrelated', status: 'succeeded' },
  ];
  const html = render(data, { round, jobs });
  assert.match(html, /已提交<\/dt><dd>2/); assert.match(html, /成功<\/dt><dd>1/); assert.match(html, /失败<\/dt><dd>1/);
  assert.match(html, /缓存输入 token<\/dt><dd>0/); assert.match(html, /推理 token<\/dt><dd>未知（接口未提供）/);
  assert.match(html, /请求至响应头<\/dt><dd>0.100 秒/); assert.match(html, /请求至首个有效事件<\/dt><dd>0.250 秒/);
  assert.match(html, /结果处理<\/dt><dd>未记录/); assert.match(html, /图片接口<\/dt><dd>0.200 秒/);
  assert.match(html, /余额不足 · quota/); assert.doesNotMatch(html, /NEVER_RENDER|secret/);
  const legacy = render(undefined, { round: { ...round, execution: null }, jobs });
  assert.match(legacy, /本地准备<\/dt><dd>未记录/); assert.doesNotMatch(legacy, /0.000 秒/);
});

test('details show reported tokens, attributed skills and public summary without rendering hidden output', () => {
  const data = details();
  data.usage = { inputTokens: 120, outputTokens: 40, totalTokens: 160, cachedInputTokens: 0, reasoningTokens: 10, reportedSteps: 1, totalSteps: 1, complete: true };
  data.steps = [{ id: 'model:1', step: 1, kind: 'model', responseId: 'r', model: 'qa-model', usage: data.usage, summaries: ['公开摘要：比较两种构图。'], content: ['SECRET RAW REASONING'] }];
  data.skills = [{ skill: 'reverse', section: 'general', title: '图片反推', revision: '123456789', license: 'GPL-3.0', source: 'https://github.com/LunarXuan/image-prompt-reverse' }];
  const html = render(data);
  assert.match(html, /<dd>160<\/dd>/);
  assert.match(html, /<dd>0<\/dd>/);
  assert.match(html, /图片反推/);
  assert.match(html, /12345678/);
  assert.match(html, /公开摘要：比较两种构图/);
  assert.doesNotMatch(html, /SECRET RAW REASONING/);
  assert.match(html, /https:\/\/github.com\/LunarXuan\/image-prompt-reverse/);
  const primary = html.split('<details')[0];
  assert.match(primary, /已提供的技能指引/);
  assert.doesNotMatch(primary, /12345678|GPL-3.0|github.com|公开摘要：/);
  assert.match(html, /<details class="agent-response-summary"><summary>公开摘要/);
  assert.doesNotMatch(html, /<details[^>]* open/);
});

test('transport phases and exact request bytes stay inside collapsed advanced details for each step', () => {
  const round = {
    id: 'transport', requestId: 'transport-request', status: 'done', outputTaskIds: [],
    execution: { version: 1, phase: 'completed', timings: {}, modelSteps: [
      { step: 1, state: 'completed', preparationMs: 20, headersMs: 12500, firstEventMs: 12600, responseMs: 15000,
        connectionMs: 15, tlsMs: 485, uploadMs: 4000, waitHeadersMs: 8000, requestBytes: 3145728 },
      { step: 2, state: 'completed', preparationMs: 5, headersMs: 900, firstEventMs: 950, responseMs: 1300,
        connectionMs: null, tlsMs: null, uploadMs: 0, waitHeadersMs: 800, requestBytes: 2048 },
    ] },
  };
  const html = render(undefined, { round });
  const primary = html.split('<details')[0];
  assert.doesNotMatch(primary, /连接|TLS|上传|请求体大小|3.00 MiB|2.00 KiB/);
  assert.match(html, /<details class="agent-response-advanced"><summary>高级信息/);
  assert.doesNotMatch(html, /<details[^>]* open/);
  const first = html.split('文字模型步骤 1')[1].split('文字模型步骤 2')[0];
  assert.match(first, /连接（含 DNS \/ TCP）<\/dt><dd>0.015 秒/);
  assert.match(first, /TLS 握手<\/dt><dd>0.485 秒/);
  assert.match(first, /上传请求体<\/dt><dd>4.000 秒/);
  assert.match(first, /上传后等待响应头<\/dt><dd>8.000 秒/);
  assert.match(first, /请求体大小<\/dt><dd title="3145728 字节">3.00 MiB/);
  assert.match(first, /请求至响应头<\/dt><dd>12.500 秒/);
  assert.match(first, /请求至首个有效事件<\/dt><dd>12.600 秒/);
  const second = html.split('文字模型步骤 2')[1];
  assert.match(second, /连接（含 DNS \/ TCP）<\/dt><dd>未记录/);
  assert.match(second, /TLS 握手<\/dt><dd>未记录/);
  assert.match(second, /上传请求体<\/dt><dd>0.000 秒/);
  assert.match(second, /上传后等待响应头<\/dt><dd>0.800 秒/);
  assert.match(second, /请求体大小<\/dt><dd title="2048 字节">2.00 KiB/);
  assert.match(html, /不代表服务端已收齐/);
  assert.match(html, /并非纯模型耗时/);
});

test('legacy or partial transport measurements do not invent zero durations or byte counts', () => {
  const step = { step: 1, state: 'interrupted', preparationMs: 20, headersMs: null, firstEventMs: null, responseMs: 1500 };
  const round = {
    id: 'legacy', requestId: 'legacy-request', status: 'error', outputTaskIds: [],
    execution: { version: 1, phase: 'unknown', timings: {}, modelSteps: [step] },
  };
  const legacy = render(undefined, { round });
  for (const label of ['连接（含 DNS / TCP）', 'TLS 握手', '上传请求体', '上传后等待响应头', '请求体大小']) {
    assert.ok(legacy.includes(`${label}</dt><dd>未记录</dd>`), label);
  }
  assert.doesNotMatch(legacy, /0.000 秒|>0 B</);
  Object.assign(step, { connectionMs: 10, tlsMs: null, uploadMs: null, waitHeadersMs: null, requestBytes: null });
  const partial = render(undefined, { round });
  assert.match(partial, /连接（含 DNS \/ TCP）<\/dt><dd>0.010 秒/);
  assert.match(partial, /上传后等待响应头<\/dt><dd>未记录/);
  assert.match(partial, /请求体大小<\/dt><dd>未记录/);
  step.requestBytes = 0;
  assert.match(render(undefined, { round }), /请求体大小<\/dt><dd title="0 字节">0 B/);
  for (const invalid of [-1, NaN, Infinity, 1.25, Number.MAX_SAFE_INTEGER + 1]) {
    step.requestBytes = invalid;
    assert.match(render(undefined, { round }), /请求体大小<\/dt><dd>未记录/);
  }
});

test('several sections of the same skill have one compact skill name and retain source details', () => {
  const data = details();
  data.skills = ['overview', 'analysis'].map(section => ({ skill: 'reverse', section, title: '图片反推', revision: '123456789', license: 'GPL-3.0', source: 'https://github.com/LunarXuan/image-prompt-reverse' }));
  const html = render(data);
  assert.equal((html.split('<details')[0].match(/图片反推/g) || []).length, 1);
  assert.match(html, /基础规范/);
  assert.match(html, /图像分析/);
});

test('untrusted skill sources and text cannot create active HTML or javascript links', () => {
  const data = details();
  data.skills = [{ skill: 'x', section: '<img src=x onerror=alert(1)>', title: '<script>bad()</script>', revision: 'abc', license: 'MIT', source: 'javascript:alert(1)' }];
  const html = render(data);
  assert.doesNotMatch(html, /href=|<script|<img/);
  assert.match(html, /&lt;script&gt;/);
  data.skills[0].source = 'https://user:password@github.com/example/skill';
  assert.doesNotMatch(render(data), /href=|user:password/);
});
