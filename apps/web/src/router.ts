import { createRouter, createWebHashHistory } from 'vue-router';
import HomeView from './views/HomeView.vue';
import CommunityView from './views/CommunityView.vue';
import WorkbenchView from './views/WorkbenchView.vue';
import DiagnosticsView from './views/DiagnosticsView.vue';

export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', name: 'home', component: HomeView },
    { path: '/community', name: 'community', component: CommunityView },
    { path: '/workbench', name: 'workbench', component: WorkbenchView },
    { path: '/diagnostics', name: 'diagnostics', component: DiagnosticsView },
  ],
});
