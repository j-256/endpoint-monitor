import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import test from "node:test"

import {
  contentIssues,
  deploymentScriptIssues,
  isPrivateArtifact,
  usage,
} from "../scripts/check-publication.mjs"

test("publication keeps operator deployment and example validation separate", () => {
  const { scripts } = JSON.parse(readFileSync(new URL("../package.json", import.meta.url)))
  assert.deepEqual(deploymentScriptIssues(scripts), [])
  for (const changes of [
    { deploy: scripts["deploy:dry-run"] },
    { "deploy:dry-run": scripts["check:example"] },
    { "check:example": scripts["deploy:dry-run"] },
    { "check:example": "wrangler deploy --dry-run --config wrangler.example.jsonc" },
    { check: "npm run deploy:dry-run" },
    { check: "npm run check:example && npm run deploy:dry-run" },
    { check: "npm test" },
  ]) {
    assert.ok(deploymentScriptIssues({ ...scripts, ...changes }).length > 0)
  }
})

test("publication checker documents its interface", () => {
  assert.match(usage(), /private deployment artifacts/)
})

test("publication checker detects private paths, keys, tokens, and routes", () => {
  assert.equal(contentIssues("safe.mjs", "https://example.com/").length, 0)
  assert.match(
    contentIssues("path.md", "/" + "x/private/file")[0],
    /machine-local/,
  )
  assert.match(
    contentIssues("key.txt", "-----BEGIN " + "PRIVATE KEY-----")[0],
    /private-key/,
  )
  assert.match(
    contentIssues("token.txt", "github" + "_pat_abcdefghijklmnopqrstuvwxyz")[0],
    /token-shaped/,
  )
  assert.match(
    contentIssues(
      "route.txt",
      "https://hooks.production.invalid/hook/" + "cloudevents/abcdefghijklmnopqrstuv",
    )[0],
    /Hookrelay route/,
  )
})

test("publication checker recognizes private deployment filenames", () => {
  for (const filename of [
    ".dev.vars",
    ".dev.vars.production",
    ".env",
    ".env.local",
    "endpoint-monitor.json",
    "wrangler.jsonc",
  ]) {
    assert.equal(isPrivateArtifact(filename), true)
  }
  assert.equal(isPrivateArtifact("wrangler.example.jsonc"), false)
})
