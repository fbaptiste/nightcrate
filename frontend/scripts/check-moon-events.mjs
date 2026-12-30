// The Tonight page's Moon times, and what it says when there isn't one.
import assert from "node:assert/strict";
import { moonEvents } from "../src/lib/moonEvents.ts";

const night = { sunset: "17:30", sunrise: "07:32", moonrise: null, moonset: null, moon_up_at_sunset: false };
const text = (moon) => Object.values(moonEvents({ ...night, ...moon }));

assert.deepEqual(text({ moonrise: "01:10" }), ["01:10", "Doesn't set before sunrise"]);
assert.deepEqual(text({ moonset: "21:05", moon_up_at_sunset: true }), ["Already up at sunset", "21:05"]);
assert.deepEqual(text({ moonrise: "06:50", moonset: "17:55", moon_up_at_sunset: true }), ["06:50", "17:55"]);
assert.deepEqual(text({ moon_up_at_sunset: true }), ["Already up at sunset", "Doesn't set before sunrise"]);
assert.deepEqual(text({}), ["Doesn't rise before sunrise", "Not up that night"]);
assert.deepEqual(text({ sunset: null, sunrise: null }), ["Doesn't rise before the next noon", "Not up that night"]);
console.log("moon events: ok");
