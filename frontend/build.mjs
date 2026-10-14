import {build} from 'esbuild';
import {readFileSync, writeFileSync, existsSync} from 'node:fs';

await build({entryPoints: ['editor.js'], bundle: true, format: 'esm', minify: true,
  outfile: '../papre/static/vendor/codemirror.js', legalComments: 'eof'});
const lock = JSON.parse(readFileSync('package-lock.json', 'utf8'));
const licenses = [];
for (const [location, item] of Object.entries(lock.packages)) {
  if (!location || location.startsWith('node_modules/@esbuild') || location.endsWith('/esbuild')) continue;
  const name = ['LICENSE', 'LICENSE.txt', 'LICENSE.md', 'license', 'LICENSE-MIT'].find(name => existsSync(`${location}/${name}`));
  if (!name) throw new Error(`Missing license for ${location}`);
  licenses.push(`${location.replace('node_modules/', '')} ${item.version}\n${readFileSync(`${location}/${name}`, 'utf8')}`);
}
writeFileSync('../papre/static/vendor/LICENSES.txt', licenses.join('\n\n') + '\n');
