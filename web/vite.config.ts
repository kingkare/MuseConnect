import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const backend = "http://127.0.0.1:8080";
const proxy = {
  "/api": { target: backend, ws: true },
  "/healthz": { target: backend },
  "/onebot": { target: backend, ws: true },
};

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: { alias: { "@": path.resolve(__dirname, "./src") } },
  build: {
    outDir: "../src/muse_connect/web/static",
    emptyOutDir: true,
    rollupOptions: { output: { manualChunks: { "react-runtime": ["react", "react-dom/client"] } } },
  },
  server: { proxy },
  preview: { proxy },
});
