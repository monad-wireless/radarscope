# Vendored files

| File | Version | Source |
|---|---|---|
| `plotly.min.js` | 2.35.2 (MIT) | https://cdn.plot.ly/plotly-2.35.2.min.js, copied from `monad_knowledge/web/static/vendor/` |
| `three.module.min.js` | 0.160.1 (MIT) | https://cdn.jsdelivr.net/npm/three@0.160.1/build/three.module.min.js |
| `OrbitControls.js` | 0.160.1 (MIT) | https://cdn.jsdelivr.net/npm/three@0.160.1/examples/jsm/controls/OrbitControls.js |

`OrbitControls.js` imports `three` by name. The import map in `index.html` points that name at the file here.

The viewer loads no file from another origin.
