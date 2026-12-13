import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import { fileURLToPath } from 'node:url'

const BACKEND = process.env.GHOSTWRITER_BACKEND_ORIGIN ?? 'http://localhost:8004'

export default defineConfig({
  plugins: [react()],
  base: '/ghostwriter/',
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  build: {
    // Vite inlines an asset under 4 kB as a data URL, and one of KaTeX's fonts
    // is that small. The CSP loads fonts only from the app (font-src 'self').
    assetsInlineLimit: 0,
  },
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      // SPA emits /ghostwriter/api/... ; backend serves /api/... — strip here in dev
      // (in prod the app's own nginx strips it).
      '/ghostwriter/api': {
        target: BACKEND,
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/ghostwriter/, ''),
      },
    },
  },
  test: {
    environment: 'happy-dom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    // Vitest serves BASE_URL as '/'; the tests run under the sub-path the SPA
    // is served from, so every request they check goes where production's does.
    env: { BASE_URL: '/ghostwriter/' },
  },
})
