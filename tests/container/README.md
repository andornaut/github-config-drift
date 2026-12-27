# Container tooling

Upstream markdownlint 0.42.2 resolves re2js 2.9.1, outside the `>= 2.2.0, < 2.8.7`
range in [GHSA-gg6h-894w-4m9c](https://github.com/advisories/GHSA-gg6h-894w-4m9c).
No re2js override is present.

WORKAROUND: The scoped npm override keeps KaTeX at 0.19.1, outside the
`>= 0.11.0, < 0.18.2` range in
[GHSA-238p-pmpm-9mq7](https://github.com/advisories/GHSA-238p-pmpm-9mq7).
Remove the KaTeX override when the upstream CLI dependency graph resolves a
patched KaTeX version without it.
