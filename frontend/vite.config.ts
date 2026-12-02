import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');
  return {
    // 单树双入口（2026-12-02 方案 B）：同一份源码分别构建主站与素材站。
    // 主站 base='/'；素材站由 compose 传 VITE_PUBLIC_BASE=/asset-static/ 覆盖，
    // 且 BrowserRouter 的 basename 取自同一变量（frontend/src/main.tsx），两者必须一致。
    // 正文硬钉 base 会把主站 html 指到 /asset-static/ → 主站白屏（11-29 实证）。
    base: env.VITE_PUBLIC_BASE || '/',
    plugins: [react()],
    server: {
      port: 3000,
      proxy: {
        '/api': {
          target: 'http://localhost:8080',
          changeOrigin: true,
        },
      },
    },
    build: {
      outDir: 'dist',
      sourcemap: false,
    },
  };
});
