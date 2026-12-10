<template>
  <section class="card" data-testid="home-view">
    <h2>BookSource Studio — 静态入口与本地工作台引导</h2>
    <p>
      本入口支持 GitHub Pages 根路径、仓库子路径（Hash 路由）及本地 FastAPI 同源工作台部署。
      即使本地引擎未启动，仍可浏览静态社区目录与本地启用引导。
    </p>
    <ul>
      <li><RouterLink to="/community">浏览静态书源社区目录（搜索 / 校验 / 下载 / 导入）</RouterLink></li>
      <li><RouterLink to="/workbench">进入本地同源工作台（规则调试 / 修复 / 投稿打包）</RouterLink></li>
      <li><RouterLink to="/cloud">登录云端工作台并管理项目</RouterLink></li>
      <li><RouterLink to="/diagnostics">测试 Pages 跨源配对诊断</RouterLink></li>
    </ul>

    <div class="card" data-testid="local-workbench-guide">
      <h3>如何启动本地工作台（Windows PowerShell）</h3>
      <p>当前主工作台优先通过本机 FastAPI 同源入口运行：</p>
      <pre>powershell -ExecutionPolicy Bypass -File .\scripts\start_local_engine.ps1</pre>
      <p>
        启动后访问
        <a href="http://127.0.0.1:18420/#/workbench" data-testid="local-workbench-guide-link">
          http://127.0.0.1:18420/#/workbench
        </a>
        即可创建小说项目、采集四段样本、调试规则、保存不可变版本并导出 Legado <code>3.26101819</code> JSON。
      </p>
    </div>
  </section>
</template>

<script setup lang="ts">
import { RouterLink } from 'vue-router';
</script>
