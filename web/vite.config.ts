import {defineConfig} from 'vite';
import react from '@vitejs/plugin-react';
import {fileURLToPath} from 'node:url';
const entry=(name:string)=>fileURLToPath(new URL(name,import.meta.url));
export default defineConfig({plugins:[react()],server:{proxy:{'/api':'http://127.0.0.1:8766'}},
  build:{rollupOptions:{input:{main:entry('index.html'),admin:entry('admin.html')}}}});
