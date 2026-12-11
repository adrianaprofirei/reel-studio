// The app loads Inter and JetBrains Mono from Google Fonts, but the check runs
// with no network. Without this the pages fall back to the system font
// (Ubuntu) and every width and wrap measured is a little wrong. The files in
// fonts/ are the ones Google serves for the app's exact URL; refresh them with
// the snippet in run.sh's header if that URL ever changes.
const fs = require('fs');
const DIR = __dirname + '/fonts';
module.exports = async function localFonts(ctx) {
  if (!fs.existsSync(DIR + '/google.css')) return;
  await ctx.route(/^https:\/\/fonts\.googleapis\.com\//,
    (r) => r.fulfill({ path: DIR + '/google.css', contentType: 'text/css' }));
  await ctx.route(/^https:\/\/fonts\.gstatic\.com\//, (r) => {
    const f = DIR + '/' + new URL(r.request().url()).pathname.split('/').pop();
    return fs.existsSync(f) ? r.fulfill({ path: f, contentType: 'font/woff2' }) : r.abort();
  });
};
