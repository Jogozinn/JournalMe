// Shared application defaults; explicit CLI/env overrides remain supported.
const config = require('../../backend/app/local-services.json');
const args = process.argv.slice(2);
if (['dev', 'start'].includes(args[0])) {
  if (!args.includes('--hostname') && !args.includes('-H')) args.push('--hostname', config.webHost);
  if (!args.includes('--port') && !args.includes('-p')) args.push('--port', process.env.PORT || String(config.webPort));
}
process.argv = [process.execPath, require.resolve('next/dist/bin/next'), ...args];
require('next/dist/bin/next');
