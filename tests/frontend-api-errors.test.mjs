import assert from 'node:assert/strict';
import test from 'node:test';
import { clientCode as code, setReceipt, submissionClient } from './frontend-generation-submission-fixture.mjs';

function acceptedReceipt(jobId, itemId) {
  return {
    job: {id: jobId, status: 'accepted', accepted_image_id: 'saved-image'},
    item: {id: itemId, images: [{id: 'saved-image', item_id: itemId}]},
  };
}

for(const operation of ['job','set','accept'])test('lost '+operation+' reply is recovered via GET across reload without another POST',async()=>{
  const store=new Map(),calls=[];
  let ready=false;
  const original=operation==='job'?{id:'saved'}:operation==='set'?setReceipt(3):acceptedReceipt('old','saved');
  const fetch=async(url,init)=>{
    calls.push({url,init});
    if(init.method==='POST')throw new Error('reply dropped');
    assert.equal(url,'/api/generation-jobs/submissions/'+calls[0].init.headers['Idempotency-Key']);
    assert.equal(init.method,'GET');
    assert.equal(init.cache,'no-store');
    if(!ready)throw new Error('offline');
    return Response.json(original);
  };
  const job={provider:'openai_compatible',prompt_text:'  private synthetic  ',parameters:{output_compression:0}};
  const act=api=>operation==='job'?api.createGenerationJob(job):operation==='set'?api.createGenerationSet({job,count:3}):api.acceptGenerationJobAsNewItem('old',{title:'private synthetic'});
  await assert.rejects(act(submissionClient(fetch,store)),error=>!!error.pendingSubmission);
  assert.equal(store.size,1);
  assert.ok(!JSON.stringify([...store]).includes('private synthetic'));
  ready=true;
  assert.deepEqual(await act(submissionClient(fetch,store)),original);
  assert.deepEqual(calls.map(c=>c.init.method),['POST','GET','GET']);
  assert.equal(store.size,0);
});

test('an unconfirmed generation cannot silently replay on 404, but a new explicit action gets a new ID',async()=>{
  const store=new Map(),posts=[];
  const api=submissionClient(async(url,init)=>{
    if(init.method==='GET')return new Response(null,{status:404});
    posts.push(init.headers['Idempotency-Key']);
    if(posts.length===1)throw new Error('reply lost');
    return Response.json({id:'new'});
  },store);
  const act=()=>api.createGenerationJob({provider:'manual_upload',prompt_text:'example'});
  let pending;
  await assert.rejects(act(),error=>{pending=error.pendingSubmission;return !!pending;});
  await assert.rejects(act(),error=>error.pendingSubmission.id===pending.id);
  assert.equal(posts.length,1);
  api.releaseSubmission(pending);
  assert.equal((await act()).id,'new');
  assert.notEqual(posts[0],posts[1]);
});

test('pending action survives reordered object fields and simultaneously open clients',async()=>{
  const store=new Map(), calls=[];
  const fetch=async(url,init)=>{calls.push(init.method);throw new Error('offline');};
  const job={provider:'manual_upload',prompt_text:'x',parameters:{size:'auto',quality:'auto'}};
  const other={prompt_text:'x',parameters:{quality:'auto',size:'auto'},provider:'manual_upload'};
  const results=await Promise.allSettled([submissionClient(fetch,store).createGenerationJob(job),
    submissionClient(fetch,store).createGenerationJob(other)]);
  assert.ok(results.every(r=>r.status==='rejected'));
  assert.equal(calls.filter(m=>m==='POST').length,1);
  assert.equal(store.size,1);
});

test('another tab retrieving the receipt cannot turn a refresh into a second paid submission', async () => {
  const shared = new Map(), tabA = new Map(), tabB = new Map(), calls = [];
  const job = {prompt_text: 'same recipe', provider: 'openai_compatible'};
  let offline = true;
  const fetch = async (url, init) => {
    calls.push({url, method: init.method, id: init.headers?.['Idempotency-Key']});
    if (offline) throw Error('reply lost');
    return Response.json({id: init.method === 'GET' ? 'original' : 'new'});
  };
  const a = submissionClient(fetch, shared, tabA);
  await assert.rejects(a.createGenerationJob(job, 'gallery'), error => !!error.pendingSubmission);
  const original = a.pendingGeneration('gallery');
  offline = false;
  const b = submissionClient(fetch, shared, tabB);
  assert.equal((await b.createGenerationJob(job, 'gallery')).id, 'original');
  assert.equal(tabB.size + shared.size, 0);
  const refreshed = submissionClient(fetch, shared, tabA);
  assert.deepEqual(refreshed.pendingGeneration('gallery'), original);
  assert.equal((await refreshed.createGenerationJob(job, 'gallery')).id, 'original');
  assert.deepEqual(calls.map(c => c.method), ['POST', 'GET', 'GET', 'GET']);
  assert.ok(calls.slice(1).every(c => c.url === '/api/generation-jobs/submissions/' + calls[0].id));
  assert.equal(tabA.size, 0);
  assert.equal((await refreshed.createGenerationJob(job, 'gallery')).id, 'new');
  assert.notEqual(calls.at(-1).id, calls[0].id);
});

test('another tab starting a new request cannot replace the original tab’s receipt or lose its own', async () => {
  const shared = new Map(), tabA = new Map(), tabB = new Map(), posts = [], reads = [];
  const job = {prompt_text: 'same recipe'};
  let ready = false;
  const fetch = async (url, init) => {
    if (init.method === 'POST') {
      posts.push(init.headers['Idempotency-Key']);
      throw Error('reply lost');
    }
    reads.push(url);
    if (!ready) throw Error('offline');
    return Response.json({id: 'original'});
  };
  const a = submissionClient(fetch, shared, tabA);
  const b = submissionClient(fetch, shared, tabB);
  await assert.rejects(a.createGenerationJob(job, 'gallery'));
  const original = a.pendingGeneration('gallery');
  ready = true;
  await b.createGenerationJob(job, 'gallery');
  ready = false;
  await assert.rejects(b.createGenerationJob(job, 'gallery'));
  assert.equal(posts.length, 2);
  assert.notEqual(posts[0], posts[1]);
  const refreshed = submissionClient(fetch, shared, tabA);
  await assert.rejects(refreshed.createGenerationJob(job, 'gallery'), error => error.pendingSubmission.id === original.id);
  assert.equal(reads.at(-1), '/api/generation-jobs/submissions/' + posts[0]);
  refreshed.releaseSubmission(original);
  assert.equal(tabA.size, 0);
  assert.equal(shared.get(original.key), posts[1]);
  assert.equal(b.pendingGeneration('gallery').id, posts[1]);
  assert.equal(posts.length, 2);
});

test('a refresh during POST restores only this composer and an explicit release allows another intended action', async () => {
  const shared = new Map(), tab = new Map(), posted = [];
  let finish, signal;
  const started = new Promise(resolve => { signal = resolve; });
  const fetch = async (url, init) => {
    if (init.method === 'GET') return new Response(null, { status: 404 });
    posted.push({url, id: init.headers['Idempotency-Key']});
    if (posted.length === 1) {
      signal();
      return new Promise(resolve => { finish = resolve; });
    }
    if (url.endsWith('/accept')) return Response.json(acceptedReceipt('save', 'item'));
    return Response.json({id: 'job-' + posted.length});
  };
  const job = {prompt_text: 'private prompt', provider: 'openai_compatible'};
  const first = submissionClient(fetch, shared, tab).createGenerationJob(job, 'gallery');
  await started;
  const api = submissionClient(fetch, shared, tab);
  const action = api.pendingGeneration('gallery');
  assert.equal(action.id, posted[0].id);
  assert.equal(api.pendingGeneration('panel'), undefined);
  assert.equal(submissionClient(fetch, shared, new Map()).pendingGeneration('gallery'), undefined);
  assert.ok(!JSON.stringify([...tab, ...shared]).includes('private prompt'));
  await assert.rejects(api.checkSubmission(action), error => error.status === 404);
  await assert.rejects(api.createGenerationJob({...job, prompt_text:'changed draft'}, 'gallery'),
    error => error.pendingSubmission.id === action.id);
  assert.equal(posted.length, 1);
  assert.equal((await api.acceptGenerationJob('save')).item.id, 'item');
  assert.equal((await api.createGenerationJob({...job, prompt_text:'other composer'}, 'panel')).id, 'job-3');
  finish(new Response(null, {status: 503}));
  await assert.rejects(first, error => error.pendingSubmission.id === action.id);
  assert.deepEqual(api.pendingGeneration('gallery'), action);
  api.releaseSubmission(action);
  assert.equal((await api.createGenerationJob(job, 'gallery')).id, 'job-4');
  assert.equal((await api.createGenerationJob(job, 'gallery')).id, 'job-5');
  assert.equal(new Set(posted.map(entry => entry.id)).size, 5);
  assert.equal(shared.size + tab.size, 0);
});

test('a conflict, wrong response type or partial batch cannot acknowledge the pending generation', async () => {
  const shared = new Map(), tab = new Map();
  let response = 409, posts = 0;
  const fetch = async (_url, init) => {
    if (init.method === 'POST') { posts++; throw Error('lost'); }
    return typeof response === 'number' ? new Response(null, {status:response}) : Response.json(response);
  };
  const api = submissionClient(fetch, shared, tab);
  const job = {prompt_text:'synthetic'};
  await assert.rejects(api.createGenerationSet({job, count:3}, 'panel'));
  const action = submissionClient(fetch, shared, tab).pendingGeneration('panel');
  assert.equal(action.setCount, 3);
  const valid = setReceipt(3), {jobs} = valid;
  for (response of [409, 404, jobs[0], acceptedReceipt(jobs[0].id, 'item'), {...valid, jobs:jobs.slice(0, 2)},
    {...valid, jobs:[jobs[0], {...jobs[1], id:jobs[0].id}, jobs[2]]}, {...valid, total:5}]) {
    await assert.rejects(api.checkSubmission(action));
    assert.deepEqual(api.pendingGeneration('panel'), action);
  }
  response = valid;
  assert.deepEqual(await api.checkSubmission(action), response);
  assert.equal(posts, 1);
  assert.equal(tab.size + shared.size, 0);
});

for (const count of [3, 5, 10]) test('a damaged ' + count + '-image batch cannot acknowledge the original request', async () => {
  const shared = new Map(), tab = new Map(), calls = [];
  const valid = setReceipt(count), {jobs} = valid;
  const changedJob = change => ({...valid, jobs: jobs.map((job, i) => i === 1 ? {...job, ...change} : job)});
  let response = {...valid, jobs: jobs.map((job, i) => ({
    ...job, generation_group_id: i === 1 ? 'batch-b' : valid.generation_group_id, generation_group_index: 1,
  }))};
  const fetch = async (url, init) => {
    calls.push({url, method: init.method, id: init.headers?.['Idempotency-Key']});
    return Response.json(response);
  };
  const api = submissionClient(fetch, shared, tab);
  const payload = {job: {prompt_text: 'same batch'}, count};
  await assert.rejects(api.createGenerationSet(payload, 'gallery'), error => !!error.pendingSubmission);
  const action = api.pendingGeneration('gallery');
  const reloaded = submissionClient(fetch, shared, tab);
  for (response of [
    changedJob({generation_group_id: 'batch-b'}), changedJob({generation_group_size: count + 1}),
    changedJob({generation_group_index: 1}), {...valid, jobs: [jobs[1], jobs[0], ...jobs.slice(2)]},
    {...valid, generation_group_id: 'wrong'}, {...valid, total: undefined},
    ...[undefined, '  ', 123].map(id => ({
      ...valid, generation_group_id: id, jobs: jobs.map(job => ({...job, generation_group_id: id})),
    })),
  ]) {
    await assert.rejects(reloaded.checkSubmission(action));
    assert.deepEqual(reloaded.pendingGeneration('gallery'), action);
    assert.equal(shared.get(action.key), action.id);
  }
  response = valid;
  assert.deepEqual(await reloaded.checkSubmission(action), valid);
  assert.equal(calls[0].method, 'POST');
  assert.equal(calls[0].id, action.id);
  assert.ok(calls.slice(1).every(c => c.method === 'GET' && c.url === '/api/generation-jobs/submissions/' + action.id));
  assert.equal(tab.size + shared.size, 0);
});

test('batch validation also applies when the caller does not store a composer draft', async () => {
  const shared = new Map(), valid = setReceipt(3), methods = [];
  let response = {...valid, jobs: valid.jobs.toReversed()};
  const api = submissionClient(async (_url, init) => {
    methods.push(init.method);
    return Response.json(response);
  }, shared);
  const submit = () => api.createGenerationSet({job: {prompt_text: 'batch'}, count: 3});
  await assert.rejects(submit(), error => !!error.pendingSubmission);
  response = valid;
  assert.deepEqual(await submit(), valid);
  assert.deepEqual(methods, ['POST', 'GET', 'GET']);
});

test('failed receipt storage cannot cause a POST or a false report that submission is in doubt', async () => {
  for (const index of [0, 1]) {
    const storage = [new Map(), new Map()];
    storage[index].set = () => { throw Error('quota exceeded'); };
    let calls = 0;
    const api = submissionClient(async () => calls++, ...storage);
    await assert.rejects(api.createGenerationJob({prompt_text:'test'}, 'gallery'), error => !!error.rejectedSubmission);
    assert.equal(calls, 0);
    assert.equal(api.pendingGeneration('gallery'), undefined);
  }
});

test('a manually resumed save conflicting with its live original keeps the original receipt identity', async () => {
  const shared = new Map(), tab = new Map(), calls = [], ids = [];
  const original = acceptedReceipt('job', 'target');
  let committed = false;
  const fetch = async (url, init) => {
    calls.push(init.method);
    if (init.method === 'GET') {
      assert.equal(url, '/api/generation-jobs/submissions/' + ids[0]);
      return committed ? Response.json(original) : new Response(null, { status:404 });
    }
    ids.push(init.headers['Idempotency-Key']);
    if (ids.length === 1) throw Error('response lost');
    return Response.json({detail:'Generation job is already being accepted'}, {status:409});
  };
  const save = () => submissionClient(fetch, shared, tab).acceptGenerationJobIntoItem('job', 'target');
  await assert.rejects(save(), error => error.pendingSubmission.id === ids[0]);
  await assert.rejects(save(), error => error.pendingSubmission?.id === ids[0]);
  assert.equal(tab.size, 0);
  assert.deepEqual(ids, [ids[0], ids[0]]);
  committed = true;
  assert.deepEqual(await save(), original);
  assert.deepEqual(calls, ['POST', 'GET', 'GET', 'POST', 'GET', 'GET']);
  assert.equal(shared.size, 0);
});

test('a receipt from a different job or target item cannot complete an interrupted acceptance', async () => {
  const shared = new Map(), tab = new Map();
  let response = acceptedReceipt('other', 'target'), posts = 0;
  const fetch = async (_url, init) => {
    if (init.method === 'POST') posts++;
    return Response.json(response);
  };
  const save = () => submissionClient(fetch, shared, tab).acceptGenerationJobIntoItem('job', 'target');
  await assert.rejects(save(), error => !!error.pendingSubmission);
  response = acceptedReceipt('job', 'other');
  await assert.rejects(save(), error => !!error.pendingSubmission);
  response = acceptedReceipt('job', 'target');
  assert.deepEqual(await save(), response);
  assert.equal(posts, 1);
  assert.equal(shared.size + tab.size, 0);
});

test('an acceptance without an accepted job and matching image never clears the original receipt', async () => {
  const shared = new Map(), tab = new Map(), calls = [];
  const valid = acceptedReceipt('job', 'target'), {job, item} = valid;
  let response = {job: {id: 'job', status: 'failed', accepted_image_id: null}, item: {id: 'target', images: []}};
  const api = submissionClient(async (url, init) => {
    calls.push({url, method: init.method, id: init.headers?.['Idempotency-Key']});
    return Response.json(response);
  }, shared, tab);
  const save = () => api.acceptGenerationJobIntoItem('job', 'target');
  let action;
  await assert.rejects(save(), error => {
    action = error.pendingSubmission;
    return !!action;
  });
  for (response of [
    {...valid, job: {...job, status: 'failed'}}, {...valid, job: {...job, accepted_image_id: null}},
    {...valid, item: {...item, images: []}}, {...valid, item: {...item, images: [{id: 'other'}]}},
    {job: {...job, accepted_image_id: ' '}, item: {...item, images: [{id: ' '}]}},
  ]) {
    await assert.rejects(api.checkSubmission(action));
    await assert.rejects(save(), error => error.pendingSubmission.id === action.id);
    assert.equal(shared.get(action.key), action.id);
  }
  response = {...valid, item: {...item, images: [{id: 'other'}, ...item.images]}};
  assert.deepEqual(await save(), response);
  assert.equal(calls[0].method, 'POST');
  assert.equal(calls[0].id, action.id);
  assert.ok(calls.slice(1).every(c => c.method === 'GET' && c.url === '/api/generation-jobs/submissions/' + action.id));
  assert.equal(shared.size + tab.size, 0);
});

function apiFor(response) {
  const exports={};let calls=0;
  const dependencies={'./generationSubmission':{},'./readJson':{readJson:()=>{}},'../utils/searchSort':{DEFAULT_ITEM_SORT:'updated_desc'},'../utils/quickCapture':{captureFormData:()=>new FormData()}};
  new Function('exports','require','fetch','testEnv',code)(exports,name=>{
    assert.ok(name in dependencies,`unexpected dependency ${name}`);return dependencies[name];
  },async (url,init)=>{calls++;assert.equal(url,'/api/generation-jobs/synthetic/result');assert.equal(init.method,'POST');return response;},{VITE_DEMO_MODE:'false',BASE_URL:'/'});
  return {api:exports.api,calls:()=>calls};
}
for(const [body,message] of [
  [JSON.stringify({detail:{code:'image_pixels_exceeded',message:'图片为 5000 × 4000，超过 1600 万像素。'}}),'图片为 5000 × 4000，超过 1600 万像素。'],
  [JSON.stringify({detail:'Legacy upload error'}),'Legacy upload error'],
  ['Plain server error','Plain server error'],
]) test(`actual Gallery upload API displays its response message: ${message}`,async()=>{
  const h=apiFor(new Response(body,{status:400}));
  await assert.rejects(h.api.uploadGenerationResult('synthetic',new File(['synthetic'],'fake.jpg')),error=>error.message===message);
  assert.equal(h.calls(),1);
});
