import { defineConfig } from 'vite';
import vue from '@vitejs/plugin-vue';
import path from 'node:path';

export default defineConfig({
  plugins: [vue()],
  base: process.env.VITE_BASE_PATH ?? './',
  resolve: {
    alias: {
      '@contracts': path.resolve(__dirname, '../../packages/api-contracts/src'),
    },
  },
});
