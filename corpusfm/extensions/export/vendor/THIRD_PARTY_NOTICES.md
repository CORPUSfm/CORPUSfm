# Third-party notices — bundled browser libraries

These files are copied unmodified from the official npm registry tarballs named below. The same
Alpine.js build is also served by the web application as `corpusfm/app/web/static/alpine.min.js`.

## Alpine.js 3.17.5

- Files: `alpine.min.js` (here) and `corpusfm/app/web/static/alpine.min.js` — both are
  `package/dist/cdn.min.js` from <https://registry.npmjs.org/alpinejs/-/alpinejs-3.17.5.tgz>
  (npm integrity `sha512-XewMqRC6zjy8iaUPn86dxjvooAsNai3hUtQbdn0A5H2w7Jt10xHGZ1SczN5+Dvp3UKkuSEt9moy/UaUWOwKdnQ==`).
- License: MIT (the npm tarball ships no license file; the text below is `LICENSE.md` at the
  upstream `v3.17.5` tag, <https://github.com/alpinejs/alpine>).

```
MIT License

Copyright © 2019-2025 Caleb Porzio and contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Fuse.js 7.5.0

- File: `fuse.min.cjs` — `package/dist/fuse.min.cjs` from
  <https://registry.npmjs.org/fuse.js/-/fuse.js-7.5.0.tgz>
  (npm integrity `sha512-sQtrEfA+ez/3G0cCZecF70oqpCRttCexYUG4mUrtWL49ULUzUyxokt5kyqwtKzj1270RaKih+hcP3qLcumccow==`;
  file SHA-256 `544ef125b4c80b83bd6dc9ac11ed35d7b9b38a189fad261f0871db2294969164`).
  The package ships no browser-global build, so the Explorer template inlines this unmodified
  CommonJS file inside a function that supplies `module` and assigns `window.Fuse`.
- Copyright (c) 2026 Kiro Risk (http://kiro.me) — retained in the file's own header. The license's
  appendix line reads `Copyright 2017 Kirollos Risk`.
- License: Apache License, Version 2.0. `LICENSE-fuse.js.txt` beside this file is the tarball's
  `package/LICENSE`, byte for byte. The package ships no `NOTICE` file.
