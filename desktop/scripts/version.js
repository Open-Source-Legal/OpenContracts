"use strict";

/**
 * Prints a release tag as the semantic version npm and the installers need:
 * v3.1.1 is 3.1.1, and the repository's older v3.0.0.b4 style is 3.0.0-b4.
 */

function versionFromTag(tag) {
  const match = /^v?(\d+\.\d+\.\d+)(?:[.-]([0-9A-Za-z.-]+))?$/.exec(tag);
  if (!match) throw new Error(`Not a release tag: ${tag}`);
  return match[2] ? `${match[1]}-${match[2]}` : match[1];
}

if (require.main === module) console.log(versionFromTag(process.argv[2]));

module.exports = { versionFromTag };
