import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
const host = createRequire(new URL('../../../frontend/package.json', import.meta.url));
const { createServer } = await import(pathToFileURL(host.resolve('vite')).href);
const root = fileURLToPath(new URL('../../../frontend', import.meta.url));
const cacheDir = fileURLToPath(new URL('../.cache/preview/vite', import.meta.url));
process.env.OAW_DEV_BACKEND_HTTP_URL = 'http://127.0.0.1:18261';
process.env.OAW_DEV_BACKEND_WS_URL = 'ws://127.0.0.1:18261';
// Node 24 can load the existing TS config without writing a Vite config bundle
// into the host's node_modules. Preserve its security proxy and source aliases.
const config = (await import(new URL('../../../frontend/vite.config.ts', import.meta.url))).default;
const server = await createServer({ ...config, configFile: false, root, cacheDir,
  server: { ...config.server, host: '127.0.0.1', port: 18262, strictPort: true,
    fs: { allow: [fileURLToPath(new URL('../../../', import.meta.url))] } },
});
await server.listen(); server.printUrls();
