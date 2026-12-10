<template>
  <div class="app-shell">
    <header class="app-header">
      <h1>BookSource Studio</h1>
      <nav class="app-nav">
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
  font-family: system-ui, -apple-system, sans-serif;
  margin: 0;
  color: #1e293b;
  background: #f8fafc;
}
.app-shell {
  max-width: 1120px;
  margin: 0 auto;
  padding: 20px;
}
.app-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  border-bottom: 1px solid #cbd5e1;
  padding-bottom: 12px;
  margin-bottom: 20px;
}
.app-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
}
.app-nav a {
  text-decoration: none;
  color: #0f172a;
  font-weight: 500;
}
.app-nav a.router-link-active {
  color: #2563eb;
  text-decoration: underline;
}
.card {
  background: #ffffff;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
  padding: 16px;
  margin-bottom: 16px;
}
</style>
