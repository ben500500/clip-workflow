import React from 'react';
import ReactDOM from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import App from './App';

// Vite base：主站为 '/'，素材站构建时由 compose 传 VITE_PUBLIC_BASE=/asset-static/。
// 路由 basename 必须与 base 一致，否则站内跳转会脱离 /asset-static/ 前缀，
// 刷新后又落回主站（主站上没有素材站的外部数据模式）。
// 主站 base='/' → ROUTER_BASE='' → 不设 basename，行为与原样一致。
const ROUTER_BASE = import.meta.env.BASE_URL.replace(/\/+$/, '');

const rootElement = document.getElementById('root');

if (!rootElement) {
  throw new Error('Root element not found');
}

ReactDOM.createRoot(rootElement).render(
  <React.StrictMode>
    <ConfigProvider
      locale={zhCN}
      theme={{
        token: {
          colorPrimary: '#1677ff',
          borderRadius: 6,
          colorBgLayout: '#f5f5f5',
        },
      }}
    >
      <BrowserRouter basename={ROUTER_BASE || undefined}>
        <App />
      </BrowserRouter>
    </ConfigProvider>
  </React.StrictMode>
);