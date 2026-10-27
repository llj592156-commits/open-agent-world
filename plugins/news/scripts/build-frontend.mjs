import { buildPackFrontend } from '../../../frontend/pack-sdk/build.mjs';
import { fileURLToPath } from 'node:url';
// Public SDK build entry, no runtime imports from host source.
const result = await buildPackFrontend({ entryPoint: fileURLToPath(new URL('../frontend/index.tsx', import.meta.url)), outfile: fileURLToPath(new URL('../dist/frontend/index.js', import.meta.url)) });
if (Object.keys(result.metafile.inputs).some(p => /node_modules[\\/]react(?:-dom)?[\\/]/.test(p))) throw new Error('Unexpected bundled React');
console.log('Built Pack frontend with shared host React');
