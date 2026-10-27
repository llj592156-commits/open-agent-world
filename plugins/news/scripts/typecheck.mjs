import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
const requireHost = createRequire(new URL('../../../frontend/package.json', import.meta.url));
const ts = requireHost('typescript');
const root = fileURLToPath(new URL('../', import.meta.url));
const host = path.resolve(root, '../../frontend');
const config = ts.readConfigFile(path.join(host, 'tsconfig.app.json'), ts.sys.readFile);
const parsed = ts.parseJsonConfigFileContent(config.config, ts.sys, host);
const program = ts.createProgram([path.join(root, 'frontend/index.tsx'), path.join(host, 'src/vite-env.d.ts')], { ...parsed.options, noEmit: true });
const errors = ts.getPreEmitDiagnostics(program).filter(d => d.category === ts.DiagnosticCategory.Error && (!d.file || path.resolve(d.file.fileName).startsWith(path.join(root, 'frontend') + path.sep)));
if (errors.length) { process.stderr.write(ts.formatDiagnosticsWithColorAndContext(errors, { getCanonicalFileName: f => f, getCurrentDirectory: () => root, getNewLine: () => '\n' })); process.exitCode = 1; }
else console.log('PASS strict plugin TypeScript against actual public SDK');
