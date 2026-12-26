import { fileURLToPath } from 'node:url';
import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

const backendHost = process.env.BACKEND_HOST || '127.0.0.1';
const backendPort = process.env.BACKEND_PORT || '8000';
const frontendPort = Number(process.env.FRONTEND_PORT || '5177');
const backendProxyTarget = `http://${backendHost}:${backendPort}`;
const basePath = process.env.VITE_BASE_PATH || '/';
const frontend = fileURLToPath(new URL('./frontend', import.meta.url));

export default defineConfig(({ mode }) => ({
  resolve: {
    // App only renders Agent in the local app. Skip its Markdown and math
    // side effects for the read-only demo without lazy-loading the live chat.
    alias: loadEnv(mode, frontend, 'VITE_DEMO_MODE').VITE_DEMO_MODE === 'true' ? [
      {
        find: /^\.\/components\/agent\/AgentWorkspace$/,
        replacement: fileURLToPath(new URL('./frontend/src/components/agent/AgentWorkspace.demo.tsx', import.meta.url)),
      },
    ] : [],
  },
  root: 'frontend',
  base: basePath,
  plugins: [react()],
  server: {
    port: frontendPort,
    proxy: {
      '/api': backendProxyTarget,
      '/media': backendProxyTarget,
    },
  },
  build: { outDir: 'dist', emptyOutDir: true },
}));
