import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');
  return {
    // 这份树在 163 上只构建**主站**：素材站走独立源码树 frontend-asset/（.env 第 178 行
    // ASSET_FRONTEND_CONTEXT=./frontend-asset，那棵树第 9 行自己钉了 /asset-static/）。
    // 所以这里硬钉 base 不会修好素材站，只会把 clip-frontend 的 html 指到 /asset-static/
    // 而根 nginx 把该前缀转给素材容器 → 主站整站白屏（11-29 实证，现网 clip-frontend
    // html 至今是 src="/assets/index-*.js"）。单树两用（本地默认 ASSET_FRONTEND_CONTEXT
    // 未设＝./frontend）时由 compose 传 VITE_PUBLIC_BASE=/asset-static/ 显式覆盖。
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
