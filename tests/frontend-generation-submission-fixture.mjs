import { readFile } from 'node:fs/promises';
import ts from 'typescript';

const compile = source => ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
export const clientCode = compile((await readFile(new URL('../frontend/src/api/client.ts', import.meta.url), 'utf8')).replaceAll('import.meta.env', 'testEnv'));
const submissionCode = compile(await readFile(new URL('../frontend/src/api/generationSubmission.ts', import.meta.url), 'utf8'));
const storage = map => ({
  get length() { return map.size; },
  key: index => [...map.keys()][index] ?? null,
  getItem: key => map.get(key) ?? null,
  setItem: (key, value) => map.set(key, value),
  removeItem: key => map.delete(key),
});

export function setReceipt(count, job = index => ({id: 'job-' + index})) {
  const generation_group_id = 'gen-group_0123456789abcdef';
  return {
    generation_group_id, total: count,
    jobs: Array.from({length: count}, (_, index) => ({
      ...job(index), generation_group_id, generation_group_index: index + 1, generation_group_size: count,
    })),
  };
}

// Reload both JS modules. Tabs share localStorage but have independent sessionStorage.
export function submissionClient(fetch, shared, tab = new Map()) {
  const actions = {}, exports = {};
  const window = { localStorage: storage(shared), sessionStorage: storage(tab) };
  new Function('exports', 'fetch', 'window', submissionCode)(actions, fetch, window);
  new Function('exports', 'require', 'testEnv', clientCode)(exports,
    name => name === './generationSubmission' ? actions : {}, { VITE_DEMO_MODE: 'false', BASE_URL: '/' });
  return exports.api;
}
