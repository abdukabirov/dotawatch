const fs = require("node:fs");
const path = require("node:path");

function updateReadmeVersion(readme, version) {
  if (!/^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(version || "")) {
    throw new Error(`Invalid semantic version: ${version}`);
  }

  const versionLine = /^([ \t]*<strong>Version )[^<\r\n]+(<\/strong>[ \t]*)$/m;
  const matches = readme.match(new RegExp(versionLine.source, "gm")) || [];
  if (matches.length !== 1) {
    throw new Error("README.md must contain exactly one version marker.");
  }
  return readme.replace(versionLine, (_line, prefix, suffix) => `${prefix}${version}${suffix}`);
}

if (require.main === module) {
  const version = process.argv[2];
  if (!version) {
    throw new Error("Pass the release version as the first argument.");
  }
  const readmePath = path.resolve("README.md");
  fs.writeFileSync(
    readmePath,
    updateReadmeVersion(fs.readFileSync(readmePath, "utf8"), version),
  );
}

module.exports = { updateReadmeVersion };
