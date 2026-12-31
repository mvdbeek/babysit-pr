/* The browser libraries in assets/dashboard/vendor/, from the packages package-lock.json
   pins. The dashboard is served from a checkout without a build step, so they are checked
   in: `npm run vendor` writes them after an update, and `npm run vendor:check` (in the
   frontend checks) fails when a file is not what the locked packages give. */
import { mkdir, readdir, readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const ROOT = fileURLToPath(new URL("..", import.meta.url));
const OUT = `${ROOT}assets/dashboard/vendor/`;
const PACKAGES = `${ROOT}node_modules/`;

const read = (path) => readFile(path, "utf8");

async function header(names) {
  const parts = [];
  for (const name of names) {
    const { version, license } = JSON.parse(await read(`${PACKAGES}${name}/package.json`));
    const file = (await readdir(PACKAGES + name)).find((entry) => /^licen[cs]e/i.test(entry));
    if (!file) throw new Error(`${name} has no license file to include`);
    const text = await read(`${PACKAGES}${name}/${file}`);
    parts.push(`${name} ${version} (${license})\n\n${text.trim()}`);
  }
  const text = parts.join("\n\n----\n\n").replaceAll("*/", "* /");
  return `/* Built by scripts/vendor.mjs; do not edit.\n\n${text}\n*/\n`;
}
// A package's own browser build. Its source map is not served, so nothing names it.
async function copied(name, path) {
  const code = await read(`${PACKAGES}${name}/${path}`);
  return (await header([name])) + code.replace(/\n?\/\/# sourceMappingURL=.*\s*$/, "\n");
}
// The host side of MCP Apps, which has no browser build of its own.
async function mcpApps() {
  const result = await build({
    stdin: {
      contents: `export { AppBridge, PostMessageTransport }
        from "@modelcontextprotocol/ext-apps/app-bridge";`,
      resolveDir: ROOT,
    },
    bundle: true,
    format: "iife",
    globalName: "McpApps",
    legalComments: "none",
    logLevel: "warning",
    metafile: true,
    minify: true,
    target: ["es2022"],
    write: false,
  });
  const bundled = Object.keys(result.metafile.inputs)
    .map((path) => /^node_modules\/((?:@[^/]+\/)?[^/]+)\//.exec(path)?.[1])
    .filter(Boolean);
  return (await header([...new Set(bundled)].sort())) + result.outputFiles[0].text;
}

const files = {
  "markdown-it.js": await copied("markdown-it", "dist/browser/markdown-it.umd.min.js"),
  "purify.js": await copied("dompurify", "dist/purify.min.js"),
  "mcp-apps.js": await mcpApps(),
};
if (process.argv.includes("--check")) {
  const stale = [];
  for (const [name, text] of Object.entries(files))
    if ((await read(OUT + name).catch(() => null)) !== text) stale.push(name);
  if (stale.length) {
    console.error(`Not what the locked packages give: ${stale.join(", ")}; run npm run vendor`);
    process.exit(1);
  }
} else {
  await mkdir(OUT, { recursive: true });
  for (const [name, text] of Object.entries(files)) await writeFile(OUT + name, text);
}
