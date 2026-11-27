import { createRouter, createWebHistory } from 'vue-router'

import Overview from '@/views/Overview.vue'
import WorkbenchView from '@/views/WorkbenchView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'overview', component: Overview },
    // 「分片进度页」即分片水位模块；额外暴露语义化别名，避免直接访问别名时空白。
    { path: '/shard_progress', name: 'shard-progress-alias', component: WorkbenchView, props: { moduleKey: 'shard_watermark' } },
    { path: '/shard-progress', redirect: '/shard_progress' },
    { path: '/:moduleKey', name: 'module', component: WorkbenchView, props: true },
  ],
})

export default router
