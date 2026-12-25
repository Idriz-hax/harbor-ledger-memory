# vendor/

`npm-12.2.3-patched.tgz` — the npm@12.2.3 registry tarball with vulnerable
**bundled** dependencies replaced in place. npm's `overrides` do not reach
`inBundle` packages, so the only way to patch them is to rewrite the tarball
(the same remedy as commit `babf5a7`, which vendored npm 12.2.1 for undici /
ip-address; that archive was reverted in `755ab34` once openclaw moved to a
registry npm, which re-exposed the alerts).

Replacements applied to the stock npm@12.2.3 bundle (2026-12-12, dependabot
remediation — GHSA alerts for tar, glob, minimatch plus npm-audit extras;
2026-12-25 — postcss-selector-parser for GHSA-67xj-gfww-g738):

| package | stock | patched |
|---|---|---|
| tar | 7.5.22 | 8.0.2 |
| glob | 13.0.6 | 14.0.6 |
| minimatch | 10.2.5 | 11.0.12 |
| tuf-js | 6.0.0 | 6.0.3 |
| @tufjs/models | 5.0.0 | 5.0.3 |
| ignore-walk | 9.0.0 | 9.0.1 |
| path-scurry | 2.0.2 | 3.0.3 |
| @isaacs/nonrecursive-glob-match | (absent) | 1.1.0 (new dep of minimatch 11) |
| postcss-selector-parser | 7.1.6 | 7.1.8 |

Everything the patched versions require (minipass 7.1.3, lru-cache 11.5.2,
brace-expansion 5.0.12, debug 4.4.3, @gar/promise-retry 1.0.3,
@tufjs/canonical-json 2.0.0) was already present in the npm bundle, so no
other additions were needed. npm@12.2.3 itself already bundles the patched
undici 6.29.1 and ip-address 10.7.5 upstream.

The vendored npm's own package.json also had its declared ranges rewritten
(tar ^8.0.2, glob ^14.0.6, minimatch ^11.0.12) so `npm ci`'s declared-range
validation matches the bundled versions.

Rebuild recipe: `npm pack` each patched version, extract each over
`package/node_modules/<name>` inside the extracted npm tarball, add
`@isaacs/nonrecursive-glob-match`, repack with the `package/` prefix, and
point the `openclaw → npm` override at the result.

sha256: f20b79c8290a03c58801f95d7251fb58d5484a20af413dad31bd5eca54090f39