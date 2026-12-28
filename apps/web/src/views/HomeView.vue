<template>
  <section class="home-page" data-testid="home-view">
    <div class="card home-intro">
      <h1>制作自己的小说书源</h1>
      <p>采集网页样本、生成规则，再导出到你的阅读器。</p>
      <RouterLink class="home-primary" to="/workbench">打开本地工作台 <span aria-hidden="true">→</span></RouterLink>
    </div>
    <div class="home-entries">
      <RouterLink class="card home-entry" to="/community"><strong>浏览社区书源</strong><span>查找现有书源并下载。</span></RouterLink>
      <RouterLink class="card home-entry" to="/cloud"><strong>进入云端工作台</strong><span>登录并管理云端项目。</span></RouterLink>
    </div>

    <div class="card" data-testid="local-workbench-guide">
      <h2>第一次使用本地工作台</h2>
      <p>在项目目录打开 Windows PowerShell，运行下面的命令。</p>
      <pre>powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1</pre>
      <p>
        启动后访问
        <a href="http://127.0.0.1:18420/#/workbench" data-testid="local-workbench-guide-link">
          http://127.0.0.1:18420/#/workbench
        </a>
        就可以开始创建项目。
      </p>
      <RouterLink to="/diagnostics">检查本地连接</RouterLink>
    </div>
  </section>
</template>

<script setup lang="ts">
import { RouterLink } from 'vue-router';
</script>

<style scoped>
.home-intro { padding: clamp(24px, 5vw, 50px); background: linear-gradient(125deg, #eaf2ff, #fff 80%); border-color: #d1e0f6; }
.home-intro h1 { font-size: clamp(1.95rem, 4vw, 3rem); line-height: 1.25; letter-spacing: -.05em; margin: 0; color: #17253b; }
.home-intro p, .home-entry span { color: #4c5e78; }
.home-primary { display: inline-flex; gap: 12px; align-items: center; color: #fff; background: #2357b4; border-radius: 8px; padding: 8px 16px; text-decoration: none; font-weight: 650; }
.home-primary:hover { background: #1a4594; }
.home-entries { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.home-entry { display: grid; gap: 4px; color: #163b7a; text-decoration: none; }
.home-entry:hover { border-color: #87abe9; }
.home-page h2 { margin-top: 0; font-size: 1.08rem; }
.home-page pre { padding: 12px; background: #f1f5fb; overflow: auto; border-radius: 7px; }
.home-page a:focus-visible { outline: 3px solid #7eaaed; outline-offset: 2px; }
@media (max-width: 520px) { .home-entries { grid-template-columns: minmax(0, 1fr); } }
</style>
