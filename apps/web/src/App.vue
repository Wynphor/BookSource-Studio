<template>
  <div class="app-shell">
    <header class="app-header">
      <RouterLink to="/" class="app-brand"><span class="app-mark" aria-hidden="true">书</span>BookSource Studio</RouterLink>
      <nav class="app-nav" aria-label="主导航">
        <RouterLink to="/">概览</RouterLink>
        <RouterLink to="/community">社区目录</RouterLink>
        <RouterLink to="/workbench">本地工作台</RouterLink>
        <RouterLink to="/cloud" data-testid="cloud-nav-link">云端工作台</RouterLink>
        <RouterLink to="/diagnostics">连接诊断</RouterLink>
      </nav>
    </header>
    <main class="app-main">
      <RouterView />
    </main>
  </div>
</template>

<script setup lang="ts">
import { RouterLink, RouterView } from 'vue-router';
</script>

<style>
body {
  font-family: system-ui, -apple-system, "Microsoft YaHei UI", "PingFang SC", sans-serif;
  margin: 0;
  color: #1e293b;
  background: #f5f7fb;
  line-height: 1.55;
}
.app-shell {
  max-width: 1120px;
  margin: 0 auto;
  padding: 20px clamp(14px, 3vw, 30px);
}
.app-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  border-bottom: 1px solid #dbe3ef;
  padding-bottom: 14px;
  margin-bottom: 24px;
}
.app-brand { display: inline-flex; align-items: center; gap: 9px; font-size: 1.15rem; font-weight: 750; letter-spacing: -.03em; color: #17253b; text-decoration: none; }
.app-mark { display: grid; width: 29px; height: 29px; place-items: center; border-radius: 7px; background: #2357b4; color: #fff; font-size: .9rem; }
.app-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 3px;
}
.app-nav a {
  text-decoration: none;
  color: #3c4c66;
  font-weight: 500;
  font-size: .9rem;
  padding: 5px 8px;
  border-radius: 7px;
}
.app-nav a:hover, .app-nav a.router-link-exact-active {
  color: #173f84;
  background: #e7effc;
}
.app-nav a:focus-visible, .app-brand:focus-visible { outline: 3px solid #7eaaed; outline-offset: 2px; }
.card {
  background: #ffffff;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
  padding: 16px;
  margin-bottom: 16px;
}
@media (max-width: 480px) {
  .app-shell { padding-top: 14px; }
  .app-header { padding-bottom: 8px; margin-bottom: 16px; }
  .app-nav { gap: 2px; }
  .app-nav a { font-size: .82rem; padding: 6px 5px; }
}
</style>
