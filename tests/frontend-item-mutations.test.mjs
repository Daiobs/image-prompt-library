import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';

async function compile(file) {
  const source = (await readFile(new URL('../frontend/src/' + file, import.meta.url), 'utf8')).replace('import.meta.env.VITE_APP_VERSION', '""');
  return ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
}
function evaluate(code, dependencies, { timers = new Map(), confirm = () => false } = {}) {
  let nextTimer = 0;
  const module = { exports: {} };
  const window = {
    localStorage: { getItem: () => 'en', setItem() {} }, addEventListener() {}, removeEventListener() {},
    setTimeout(callback) { timers.set(++nextTimer, callback); return nextTimer; },
    clearTimeout(key) { timers.delete(key); }, matchMedia: () => ({ matches: true }),
  };
  const document = { documentElement: {}, addEventListener() {}, removeEventListener() {} };
  new Function('require', 'module', 'exports', 'window', 'document', 'location', 'HTMLElement', 'confirm', code)(name => {
    assert.ok(name in dependencies, name);
    return dependencies[name];
  }, module, module.exports, window, document, { search: '' }, class {}, confirm);
  return module.exports;
}
const app = await compile('App.tsx'), detail = await compile('components/ItemDetailModal.tsx');
const utils = {};
for (const name of ['prompts', 'editorPrompts', 'images', 'searchSort']) {
  utils[name] = evaluate(await compile('utils/' + name + '.ts'), {});
}
const jsx = (type, props) => ({ type, props });
const nodes = value => Array.isArray(value) ? value.flatMap(nodes)
  : value?.props ? [value, ...nodes(value.props.children)] : [];
const t = key => key;
const item = id => ({
  id, title: id, tags: [{ id: 'base', name: 'base' }], favorite: false, images: [],
  prompts: [{ id, language: 'en', text: id + ' prompt', is_original: true, is_primary: true }],
});
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

// Keep the real App navigation and detail controls, with independently scheduled reads and writes.
async function mount(code, api, props = {}, environment = {}) {
  const slots = [], effects = [];
  let cursor, dirty, tree;
  const hooks = {
    useState(initial) {
      const i = cursor++;
      if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial;
      return [slots[i], hooks.useCallback(value => {
        const next = typeof value === 'function' ? value(slots[i]) : value;
        if (!Object.is(slots[i], next)) { slots[i] = next; dirty = true; }
      }, [])];
    },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial }; },
    useMemo(callback, deps) {
      const i = cursor++, previous = slots[i];
      if (!previous || deps.some((value, j) => !Object.is(value, previous.deps[j]))) slots[i] = { deps, value: callback() };
      return slots[i].value;
    },
    useCallback(callback, deps) { return hooks.useMemo(() => callback, deps); },
    useEffect(callback, deps) {
      const i = cursor++, previous = slots[i];
      if (!previous || deps.some((value, j) => !Object.is(value, previous.deps[j]))) {
        slots[i] = { deps };
        effects.push(() => { previous?.cleanup?.(); slots[i].cleanup = callback(); });
      }
    },
  };
  hooks.useLayoutEffect = hooks.useEffect;
  const deps = {
    react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx }, 'lucide-react': new Proxy({}, { get: (_, name) => name }),
    './TrashModal.css': {}, './api/client': { isDemoMode: false, api: {
      clusters: async () => [], tags: async () => [], items: async () => ({ total: 2 }),
      config: async () => ({}), updateStatus: async () => ({}), item: async id => item(id), ...api,
    } },
    './utils/localPreferences': { readLocalPreferences: () => ({}) },
    './hooks/useDebouncedValue': { useDebouncedValue: value => value },
    './hooks/useItemsQuery': { useItemsQuery: () => ({ data: { items: [item('A'), item('B')] }, dataScope: {} }) },
    './hooks/useGalleryTitleUpdates': { useGalleryTitleUpdates: () => () => {} },
    './hooks/useModalFocus': { useModalFocus: () => ({}) },
    './utils/defaultAiProvider': { resolveDefaultAiProvider: () => '', isAiProvider: () => true },
    './utils/appearance': { loadAppearance: () => '', applyAppearance() {} },
    './utils/i18n': { normalizeUiLanguage: () => 'en', makeTranslator: () => t },
    './utils/demoTitles': { localizedDemoTitle: record => record.title },
    './utils/quickCaptureLabels': { quickCaptureLabels: () => ({}) }, './utils/clipboard': {},
  };
  for (const [name, value] of Object.entries(utils)) deps['./utils/' + name] = value;
  for (const [name, value] of Object.entries(deps)) if (name.startsWith('./')) deps['.' + name] = value;
  for (const name of ['TopBar', 'FiltersPanel', 'ExploreView', 'CardsView', 'ItemDetailModal', 'ItemEditorModal', 'TrashModal', 'QuickCaptureModal', 'gallery/GalleryWorkspace', 'agent/AgentWorkspace', 'ConfigPanel', 'BatchActionDialog']) {
    deps['./components/' + name] = { __esModule: true, default: name, trashLabels: () => ({}) };
  }
  const Component = evaluate(code, deps, environment).default;
  const flush = async () => {
    for (let i = 0; i < 12; i++) {
      if (dirty) {
        dirty = false; cursor = 0;
        tree = Component({ id: 'B', t, uiLanguage: 'en', preferredLanguage: 'en', clusters: [], tags: [], onChanged() {}, ...props });
        effects.splice(0).forEach(run => run());
      }
      await Promise.resolve();
    }
    assert.equal(dirty, false);
  };
  dirty = true; await flush();
  const all = name => nodes(tree).filter(n => n.type === name || n.props.className?.split(' ').includes(name)).map(n => n.props);
  return { flush, all, find: name => all(name)[0], unmount: () => slots.forEach(slot => slot?.cleanup?.()) };
}

test('an unconfirmed card favorite keeps the selected collection visible while offline', async () => {
  const collection = { id: 'c', name: 'Current' };
  let reads = 0;
  const h = await mount(app, {
    clusters: async () => {
      if (reads++) throw Error('offline');
      return [collection];
    },
    favorite: async () => { throw Error('offline'); },
  });
  h.find('FiltersPanel').onSelect(collection); await h.flush();
  assert.equal(h.find('TopBar').collectionName, 'Current');
  await h.find('CardsView').onFavorite('A'); await h.flush();
  assert.equal(h.find('TopBar').collectionName, 'Current');
  assert.equal(h.find('TopBar').hasActiveFilter, true);
  assert.equal(reads, 1);
  h.unmount();
});

test('a card favorite ignores repeated clicks while pending and reports failure before a manual retry', async () => {
  const pending = deferred(), calls = [];
  const h = await mount(app, { favorite: id => {
    calls.push(id);
    return calls.length === 1 ? pending.promise : Promise.resolve(item(id));
  } });
  const toggle = h.find('CardsView').onFavorite;
  toggle('A'); toggle('A'); toggle('B'); await h.flush();
  assert.deepEqual(calls, ['A', 'B']);
  pending.reject(new Error('offline')); await h.flush();
  assert.match(h.find('toast').className, /error/);
  assert.equal(h.find('toast-title').children, 'favoriteUnconfirmed');
  h.find('CardsView').onFavorite('A'); await h.flush();
  assert.deepEqual(calls, ['A', 'B', 'A']);
  h.unmount();
});

for (const failure of [false, true]) {
  test('opening B cancels a late card edit ' + (failure ? 'failure' : 'response') + ' for A', async () => {
    const read = deferred();
    const h = await mount(app, { item: () => read.promise });
    const openDetail = h.find('CardsView').onOpen;
    const pending = h.find('CardsView').onEdit(item('A')); await h.flush();
    assert.equal(h.find('CardsView').editingItemId, 'A');
    assert.equal(h.find('CardsView').onOpen, openDetail, 'memoized cards keep a stable open handler');
    openDetail('B'); await h.flush();
    assert.equal(h.find('ItemDetailModal').id, 'B');
    h.find('ItemDetailModal').onEdit(item('B')); await h.flush();
    if (failure) read.reject(Error('late A')); else read.resolve(item('A'));
    await pending; await h.flush();
    assert.equal(h.find('ItemEditorModal').item.id, 'B');
    assert.equal(h.find('CardsView').editingItemId, undefined);
    assert.equal(h.find('toast'), undefined);
  });
}

test('repeating edit A shares its pending read and A → B → A keeps only the newest response', async () => {
  const reads = [];
  const h = await mount(app, { item: id => {
    const read = { id, ...deferred() }; reads.push(read); return read.promise;
  } });
  const edit = h.find('CardsView').onEdit;
  edit(item('A')); edit(item('A')); await h.flush();
  assert.equal(h.find('CardsView').onEdit, edit);
  edit(item('B')); edit(item('A')); await h.flush();
  assert.deepEqual(reads.map(read => read.id), ['A', 'B', 'A']);
  reads[0].resolve(item('A')); reads[1].reject(Error('late B')); await h.flush();
  assert.equal(h.find('ItemEditorModal'), undefined);
  assert.equal(h.find('CardsView').editingItemId, 'A');
  assert.equal(h.find('toast'), undefined);
  reads[2].resolve({ ...item('A'), title: 'latest' }); await h.flush();
  assert.equal(h.find('ItemEditorModal').item.title, 'latest');
  assert.equal(h.find('CardsView').editingItemId, undefined);
});

for (const action of ['close', 'mobile-hero-close', 'backdrop', 'escape']) {
  test('a pending move to trash allows exit via ' + action + ' without starting another write', async () => {
    const pending = deferred(), timers = new Map();
    let calls = 0, closed = 0;
    const h = await mount(detail, {}, {
      onDelete: () => { calls++; return pending.promise; },
      onClose: () => { closed++; },
    }, { timers });
    // Disabling the focused button can redirect the next key to document.body.
    let focusInside = false;
    h.find('polished-modal').ref.current = { focus: () => { focusInside = true; } };
    const deletion = h.find('detail-delete-button').onClick(); await h.flush();
    h.find('detail-delete-button').onClick();
    assert.equal(calls, 1);
    assert.ok(h.all('edit-button').every(button => button.disabled));
    assert.ok(h.all('detail-delete-button').every(button => button.disabled));
    const backdrop = h.find('modal-backdrop');
    if (action === 'escape') {
      assert.equal(focusInside, true, 'Escape must still reach the dialog after the delete button loses focus');
      backdrop.onKeyDown({ key: 'Escape', preventDefault() {} });
    } else if (action === 'backdrop') backdrop.onClick();
    else {
      assert.ok(!h.find(action).disabled);
      h.find(action).onClick();
    }
    for (const timer of [...timers.values()]) timer();
    assert.equal(closed, 1);
    h.unmount(); pending.resolve(); await deletion;
    assert.equal(closed, 1);
  });
}

test('a close animation cannot dismiss the next detail after the pending delete succeeds', async () => {
  const timers = new Map(), pending = deferred();
  let closed = 0;
  const h = await mount(detail, {}, { onDelete: () => pending.promise, onClose: () => { closed++; } }, { timers });
  const deletion = h.find('detail-delete-button').onClick(); await h.flush();
  h.find('modal-backdrop').onClick();
  pending.resolve(); await deletion; h.unmount();
  for (const timer of [...timers.values()]) timer();
  assert.equal(closed, 0);
});

for (const next of ['same visit', 'other item', 'reopened', 'editor']) {
  test('late trash receipt affects only the original detail visit: ' + next, async () => {
    const pending = deferred(), requests = [];
    const h = await mount(app, { deleteItem: id => { requests.push(id); return pending.promise; } }, {}, { confirm: () => true });
    const open = h.find('CardsView').onOpen;
    open('A'); await h.flush();
    const modal = h.find('ItemDetailModal');
    const deletion = modal.onDelete(item('A'));
    if (next !== 'same visit') {
      modal.onClose(); await h.flush();
      open(next === 'reopened' ? 'A' : 'B'); await h.flush();
      if (next === 'editor') { h.find('ItemDetailModal').onEdit(item('B')); await h.flush(); }
      if (next === 'reopened') await h.find('ItemDetailModal').onDelete(item('A'));
    }
    assert.deepEqual(requests, ['A']);
    pending.resolve(item('A')); await deletion; await h.flush();
    assert.equal(h.find('gallery/GalleryWorkspace').refreshKey, 1);
    if (next === 'editor') assert.equal(h.find('ItemEditorModal').item.id, 'B');
    else if (next === 'same visit') assert.equal(h.find('ItemDetailModal'), undefined);
    else assert.equal(h.find('ItemDetailModal').id, next === 'reopened' ? 'A' : 'B');
  });
}

test('a lost trash receipt is reported as unconfirmed and never replayed', async () => {
  let count = 0;
  const h = await mount(app, {
    deleteItem: async () => { count++; throw new TypeError('network interrupted'); },
  }, {}, { confirm: () => true });
  h.find('CardsView').onOpen('A'); await h.flush();
  await h.find('ItemDetailModal').onDelete(item('A')); await h.flush();
  assert.equal(count, 1);
  assert.equal(h.find('toast-title').children, 'trashUnconfirmed');
  assert.equal(h.find('ItemDetailModal').id, 'A');
  h.find('ItemDetailModal').onClose(); await h.flush();
  assert.equal(h.find('ItemDetailModal'), undefined);
  assert.equal(count, 1);
});

test('a favorite write cannot overlap an edit or erase previously saved tags', async () => {
  const save = deferred(), writes = [], opened = [];
  let favorites = 0;
  const h = await mount(detail, {
    favorite: () => { favorites++; return save.promise; },
    updateItem: async (id, payload) => {
      writes.push(payload);
      return { ...item(id), favorite: true, tags: payload.tags.map(name => ({ id: name, name })) };
    },
  }, { onEdit: record => opened.push(record), onDelete() {}, canGenerate: true });
  const favorite = h.find('favorite-button').onClick;
  favorite(); favorite(); h.find('edit-button').onClick(); await h.flush();
  assert.deepEqual(opened, []);
  assert.equal(favorites, 1);
  for (const name of ['favorite-button', 'edit-button', 'detail-delete-button', 'tag-unlink-button', 'add-tag-chip', 'generate-variant-button', 'mobile-generate-variant-button']) {
    assert.ok(h.all(name).length > 0 && h.all(name).every(button => button.disabled), name);
  }
  save.resolve({ ...item('B'), favorite: true }); await h.flush();
  for (const value of ['first', 'second']) {
    h.find('add-tag-chip').onClick(); await h.flush();
    h.find('tag-add-input').onChange({ target: { value } }); await h.flush();
    h.find('tag-add-input').onKeyDown({ key: 'Enter' }); await h.flush();
  }
  assert.deepEqual(writes, [{ tags: ['base', 'first'] }, { tags: ['base', 'first', 'second'] }]);
  h.find('edit-button').onClick();
  assert.deepEqual(opened[0].tags.map(tag => tag.name), ['base', 'first', 'second']);
});

test('tag save failure preserves input and retry hands the full editor the acknowledged snapshot', async () => {
  const save = deferred(), opened = [], writes = [];
  let changed = 0;
  const h = await mount(detail, {
    updateItem: (id, payload) => {
      writes.push(payload);
      return writes.length === 1 ? save.promise : Promise.resolve({ ...item(id), tags: payload.tags.map(name => ({ name })) });
    },
  }, { onChanged: () => changed++, onEdit: record => opened.push(record) });
  h.find('add-tag-chip').onClick(); await h.flush();
  h.find('tag-add-input').onChange({ target: { value: 'kept' } }); await h.flush();
  const submit = h.find('tag-add-input').onKeyDown;
  submit({ key: 'Enter' }); submit({ key: 'Enter' }); await h.flush();
  assert.equal(writes.length, 1);
  assert.ok(h.all('edit-button').every(button => button.disabled));
  save.reject(Error('offline')); await h.flush();
  assert.equal(changed, 0);
  assert.equal(h.find('tag-add-input').value, 'kept');
  assert.ok(h.all('p').some(p => p.role === 'alert'));
  h.find('tag-add-input').onKeyDown({ key: 'Enter' }); await h.flush();
  assert.equal(changed, 1);
  assert.equal(h.find('tag-add-input'), undefined);
  assert.deepEqual(writes[1], writes[0]);
  h.find('edit-button').onClick();
  assert.deepEqual(opened[0].tags.map(tag => tag.name), ['base', 'kept']);
});

test('failed prompt writes keep the draft and retry with exactly that text', async () => {
  const writes = [], opened = [];
  const h = await mount(detail, { updateItem: async (id, payload) => {
    writes.push(payload);
    if (writes.length === 1) throw Error('offline');
    return { ...item(id), ...payload };
  } }, { onEdit: record => opened.push(record) });
  h.find('prompt-edit-icon').onClick(); await h.flush();
  const value = 'a draft that must survive';
  h.find('prompt-edit-textarea').onChange({ target: { value } }); await h.flush();
  await h.find('inline-edit-confirm').onClick(); await h.flush();
  assert.equal(h.find('prompt-edit-textarea').value, value);
  assert.ok(h.all('p').some(p => p.role === 'alert'));
  await h.find('inline-edit-confirm').onClick(); await h.flush();
  assert.equal(h.find('prompt-edit-textarea'), undefined);
  assert.deepEqual(writes[0], writes[1]);
  h.find('edit-button').onClick();
  assert.equal(opened[0].prompts[0].text, value);
});

test('a failed favorite releases the detail controls and a retry refreshes exactly once', async () => {
  let attempts = 0, changed = 0;
  const h = await mount(detail, { favorite: async id => {
    if (!attempts++) throw Error('offline');
    return { ...item(id), favorite: true };
  } }, { onChanged: () => changed++ });
  await h.find('favorite-button').onClick(); await h.flush();
  assert.equal(changed, 0);
  assert.ok(h.all('p').some(p => p.role === 'alert'));
  assert.equal(h.find('favorite-button').disabled, false);
  await h.find('favorite-button').onClick(); await h.flush();
  assert.equal(changed, 1);
  assert.equal(h.find('favorite-button')['aria-label'], 'saved');
  assert.equal(h.all('p').some(p => p.role === 'alert'), false);
});

test('a confirmed title edit owns the title while a favorite update respects a naming refresh', async () => {
  for (const edit of [false, true]) {
    let reads = 0;
    const naming = deferred(), save = deferred(), opened = [];
    const h = await mount(detail, {
      item: async id => ++reads === 1 ? item(id) : naming.promise,
      updateItem: (id, payload) => { assert.deepEqual(payload, { title: 'B' }); return save.promise; },
      favorite: () => save.promise,
    }, { titleRefreshKey: 1, onEdit: record => opened.push(record) });
    const pending = edit ? h.find('title-inline-edit').onCommit('B') : h.find('favorite-button').onClick();
    await h.flush();
    naming.resolve({ ...item('B'), title: 'Auto' }); await h.flush();
    assert.equal(h.find('title-inline-edit').value, 'Auto');
    save.resolve({ ...item('B'), favorite: !edit });
    await pending; await h.flush();
    h.find('edit-button').onClick();
    assert.equal(opened[0].title, edit ? 'B' : 'Auto');
    h.unmount();
  }
});

test('an unmounted detail cannot replace another item when its write finishes', async () => {
  const save = deferred(), opened = [];
  let changed = 0;
  const a = await mount(detail, { favorite: () => save.promise }, { id: 'A', onChanged: () => changed++ });
  a.find('favorite-button').onClick(); await a.flush(); a.unmount();
  const b = await mount(detail, {}, { onEdit: record => opened.push(record) });
  save.resolve({ ...item('A'), favorite: true }); await b.flush();
  b.find('edit-button').onClick();
  assert.equal(changed, 1, 'the completed write still refreshes the list');
  assert.equal(opened[0].id, 'B');
});
