/** The dashboard's types stay in step with the API's contracts. */

import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

import { queryString } from "./api";
import { EVENT_FIELDS, eventsUrl, parseEnvelope } from "./events";

const dashboard = path.resolve(import.meta.dirname, "../..");
const repo = path.resolve(dashboard, "..");

describe("generated API types", () => {
  it("match docs/api/openapi.json (run `npm run types` if this fails)", () => {
    const cli = path.join(dashboard, "node_modules/openapi-typescript/bin/cli.js");
    const generated = execFileSync(process.execPath, [cli, "../docs/api/openapi.json"], {
      cwd: dashboard,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    });
    const committed = readFileSync(path.join(dashboard, "src/lib/api-types.ts"), "utf8");
    expect(committed).toBe(generated);
  });
});

describe("event payload types", () => {
  for (const [schema, fields] of Object.entries(EVENT_FIELDS)) {
    it(`${schema} has the same fields as docs/events/${schema}.json`, () => {
      const json = JSON.parse(
        readFileSync(path.join(repo, "docs/events", `${schema}.json`), "utf8"),
      ) as { properties: Record<string, unknown> };
      expect([...fields].sort()).toEqual(Object.keys(json.properties).sort());
    });
  }
});

describe("helpers", () => {
  it("builds query strings with repeated keys and no empties", () => {
    expect(queryString({ status: ["submitted", "resting"], limit: 5, market: undefined })).toBe(
      "?status=submitted&status=resting&limit=5",
    );
    expect(queryString({})).toBe("");
  });

  it("derives the WebSocket URL from the page location", () => {
    expect(eventsUrl({ protocol: "http:", hostname: "localhost" }, ["exec.fills"], {})).toBe(
      "ws://localhost:8000/ws/events?stream=exec.fills",
    );
    expect(eventsUrl({ protocol: "https:", hostname: "bot.example" }, [], { port: "443" })).toBe(
      "wss://bot.example:443/ws/events",
    );
    expect(eventsUrl({ protocol: "http:", hostname: "x" }, [], { url: "ws://api/ws/events" })).toBe(
      "ws://api/ws/events",
    );
  });

  it("parses envelopes and ignores junk", () => {
    const envelope = { id: "1", type: "fill", ts: "t", payload: { fill_id: "f" } };
    expect(parseEnvelope(JSON.stringify(envelope))?.type).toBe("fill");
    expect(parseEnvelope("not json")).toBeNull();
    expect(parseEnvelope(JSON.stringify({ hello: 1 }))).toBeNull();
    expect(parseEnvelope(42)).toBeNull();
  });
});
