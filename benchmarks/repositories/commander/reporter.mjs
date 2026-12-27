// Read the built-in test event stream. No exception messages or stack traces leave the worker.
import { relative, sep } from 'node:path';

export default async function* reporter(source) {
  const [major, minor] = process.versions.node.split('.').map(Number);
  if (major < 22 || (major === 22 && minor < 12)) {
    throw new Error('Commander requires Node.js 22.12 or newer');
  }
  const rows = Object.create(null);
  for await (const { type, data } of source) {
    if (type !== 'test:pass' && type !== 'test:fail') continue;
    if (data.details?.type === 'suite') continue;
    if (data.details?.type !== 'test' || !Number.isSafeInteger(data.line)) {
      throw new Error('Incomplete test metadata');
    }
    const path = relative(process.cwd(), data.file).split(sep).join('/');
    const key = `${path}:${data.line}::${data.name}`;
    if (Object.hasOwn(rows, key)) throw new Error('Duplicate test');
    rows[key] = data.skip || data.todo ? 'skipped' : type === 'test:pass' ? 'passed' : 'failed';
  }
  yield JSON.stringify({ node: process.version, rows });
}
