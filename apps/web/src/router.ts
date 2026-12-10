import { createRouter, createWebHashHistory } from 'vue-router';
import HomeView from './views/HomeView.vue';
import CommunityView from './views/CommunityView.vue';
import WorkbenchView from './views/WorkbenchView.vue';
import DiagnosticsView from './views/DiagnosticsView.vue';
import CloudLoginView from './views/CloudLoginView.vue';
import CloudWorkbenchView from './views/CloudWorkbenchView.vue';
import { cloudSession } from './cloudSession';

export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', name: 'home', component: HomeView },
    { path: '/community', name: 'community', component: CommunityView },
    { path: '/workbench', name: 'workbench', component: WorkbenchView },
    { path: '/cloud/login', name: 'cloud-login', component: CloudLoginView },
    { path: '/cloud', name: 'cloud-workbench', component: CloudWorkbenchView },
    { path: '/diagnostics', name: 'diagnostics', component: DiagnosticsView },
  ],
});

router.beforeEach((to) => {
  if (to.name === 'cloud-workbench' && !cloudSession.value) return { name: 'cloud-login' };
  if (to.name === 'cloud-login' && cloudSession.value) return { name: 'cloud-workbench' };
});
