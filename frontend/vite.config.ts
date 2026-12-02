import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');
  return {
    // 素材专线钉死 /asset-static/（163 的共享 nginx 按 ^~ /asset-static/ 分流到本前端；
    // 构建参数透传在 163 上不稳定，2026-11-29 实测三次 base 退化为 /——别改回 env 读法）
    base: '/asset-static/',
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
