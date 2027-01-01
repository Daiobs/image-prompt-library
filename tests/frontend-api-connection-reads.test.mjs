import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import {clientCode} from './frontend-generation-submission-fixture.mjs';

const readsCode = ts.transpileModule(await readFile(new URL('../frontend/src/api/readJson.ts', import.meta.url), 'utf8'), {
  compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
}).outputText;
const providers = '/api/generation-providers';
const profiles = providers + '/openai-compatible/profiles';
const catalog = id => profiles + '/' + id + '/models';
const models = id => ({models: [{id}]});
const saved = {default_profile_id: 'a', profiles: [{id: 'a', model_catalog: models('new')}, {id: 'b'}]};
const deleted = {default_profile_id: 'b', profiles: [{id: 'b'}]};

// Exercise the same client and pending GETs used by the editor and the gallery.
function harness(t, reply) {
  const reads = {}, client = {}, requests = [], writes = [];
  new Function('exports', readsCode)(reads);
  new Function('exports', 'require', 'testEnv', clientCode)(client,
    name => name === './readJson' ? reads : {}, {VITE_DEMO_MODE: 'false', BASE_URL: '/'});
  t.mock.method(globalThis, 'fetch', (url, init) => {
    if (init.method) {
      writes.push([init.method, url]);
      return Promise.resolve(reply(url));
    }
    return new Promise(resolve => requests.push({url, signal: init.signal, finish: value => resolve(Response.json(value))}));
  });
  t.after(() => requests.forEach(request => request.finish({})));
  return {...client, requests, writes, gets: url => requests.filter(request => request.url === url)};
}

test('returning to a changed connection cannot adopt its old catalog, even if it arrives last', async t => {
  const {api, apiConnections, gets, writes} = harness(t, () => Response.json(saved));
  const old = apiConnections.catalog('a');
  const other = apiConnections.catalog('b');
  assert.equal(api.openAICompatibleModels('a'), old);
  await apiConnections.save('a', {base_url: 'https://new.invalid/v1', api_key: 'synthetic'});
  const current = apiConnections.catalog('a');
  assert.equal(gets(catalog('a')).length, 2);
  assert.equal(gets(catalog('a'))[0].signal.aborted, true);
  assert.equal(gets(catalog('b'))[0].signal.aborted, false);
  assert.equal(api.openAICompatibleModels('a'), current);
  assert.equal(api.openAICompatibleModels('b'), other);
  gets(catalog('a'))[1].finish(models('new'));
  assert.deepEqual(await current, models('new'));
  gets(catalog('a'))[0].finish(models('old'));
  assert.deepEqual(await old, models('new'));
  gets(catalog('b'))[0].finish(models('other'));
  assert.deepEqual(await other, models('other'));
  assert.deepEqual(writes, [['PUT', profiles + '/a']]);
});

test('reloading after deletion cannot bring back a profile from an earlier gallery read', async t => {
  const {api, apiConnections, gets, writes} = harness(t, () => Response.json(deleted));
  const previous = api.openAICompatibleProfiles();
  const provider = api.generationProviders();
  await apiConnections.remove('a');
  const current = apiConnections.list();
  assert.equal(gets(profiles).length, 2);
  assert.equal(api.openAICompatibleProfiles(), current);
  const updatedProvider = api.generationProviders();
  assert.equal(gets(providers).length, 2);
  gets(profiles)[0].finish(saved);
  gets(providers)[0].finish([{id: 'old'}]);
  gets(profiles)[1].finish(deleted);
  gets(providers)[1].finish([{id: 'current'}]);
  assert.deepEqual(await previous, deleted);
  assert.deepEqual(await current, deleted);
  assert.deepEqual(await provider, [{id: 'current'}]);
  assert.deepEqual(await updatedProvider, [{id: 'current'}]);
  assert.deepEqual(writes, [['DELETE', profiles + '/a']]);
});

test('an unconfirmed save never announces success or retries a mutation', async t => {
  const {apiConnections, gets, writes} = harness(t, () => Response.json({detail: 'rejected'}, {status: 422}));
  const pending = apiConnections.list();
  await assert.rejects(apiConnections.save('a', {display_name: 'unsaved'}), {status: 422});
  assert.equal(apiConnections.list(), pending);
  gets(profiles)[0].finish(saved);
  assert.deepEqual(await pending, saved);
  assert.deepEqual(writes, [['PUT', profiles + '/a']]);
});

test('changing the default leaves model reads alone and starts no idle GETs', async t => {
  const {apiConnections, requests, writes} = harness(t, () => Response.json(saved));
  const pending = apiConnections.catalog('a');
  await apiConnections.setDefault('a');
  assert.equal(apiConnections.catalog('a'), pending);
  assert.equal(requests.length, 1);
  requests[0].finish(models('current'));
  assert.deepEqual(await pending, models('current'));
  assert.deepEqual(writes, [['PUT', profiles + '/a/default']]);
});

test('a delayed write receipt cannot restore a deleted profile or an old model catalog', async t => {
  const responses = [];
  const {apiConnections, gets, writes} = harness(t, () => new Promise(resolve => responses.push(resolve)));
  const save = apiConnections.save('a', {display_name: 'delayed'});
  const remove = apiConnections.remove('a');
  responses[1](Response.json(deleted));
  await remove;
  const list = apiConnections.list();
  responses[0](Response.json(saved));
  await save;
  for (const read of gets(profiles)) read.finish(deleted);
  assert.deepEqual(await list, deleted);
  const first = apiConnections.save('a', {display_name: 'first'});
  const last = apiConnections.save('a', {display_name: 'last'});
  responses[3](Response.json(saved));
  await last;
  const active = apiConnections.catalog('a');
  responses[2](Response.json({profiles: [{id: 'a', model_catalog: models('obsolete')}]}));
  await first;
  for (const read of gets(catalog('a'))) read.finish(models('new'));
  assert.deepEqual(await active, models('new'));
  assert.deepEqual(writes.map(([method]) => method), ['PUT', 'DELETE', 'PUT', 'PUT']);
});

test('a delayed refresh POST cannot publish its pre-edit catalog to a new connection', async t => {
  let release;
  const delayed = new Promise(resolve => { release = resolve; });
  const {api, apiConnections, gets, writes} = harness(t, url =>
    url.endsWith('/refresh') ? delayed : Response.json(saved));
  const refresh = api.refreshOpenAICompatibleModels('a');
  await apiConnections.save('a', {base_url: 'https://new.invalid/v1', api_key: 'synthetic'});
  const current = apiConnections.catalog('a');
  release(Response.json(models('old')));
  await refresh;
  const latest = api.openAICompatibleModels('a');
  assert.equal(gets(catalog('a')).length, 2);
  gets(catalog('a')).at(-1).finish(models('new'));
  assert.deepEqual(await current, models('new'));
  assert.deepEqual(await latest, models('new'));
  assert.deepEqual(writes, [['POST', catalog('a') + '/refresh'], ['PUT', profiles + '/a']]);
});
