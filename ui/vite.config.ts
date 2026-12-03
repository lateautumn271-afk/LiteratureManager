import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Relative base: the build runs inside a WebView2 app window served from
// http://127.0.0.1:<random>/, so assets must never assume a fixed root path.
export default defineConfig({
  plugins: [react()],
  base: "./",
  build: {
    outDir: "dist",
    emptyOutDir: true,
    target: "es2020",
    assetsInlineLimit: 2048,
    rollupOptions: {
      output: {
        manualChunks: {
          xterm: ["@xterm/xterm", "@xterm/addon-fit"],
        },
      },
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5273,
    strictPort: false,
  },
});
