import assert from "node:assert/strict";
import { computeGuidingMetrics, principalAngle } from "../src/lib/phd2GuidingMetrics.ts";
assert.ok(Math.abs(principalAngle(1, 4, 2) - Math.atan(2)) < 1e-12);
assert.equal(principalAngle(1, 4, 0), Math.PI / 2);
const samples = [0,1,100,200,202].map((v,i) => ({
  time_seconds: i*60, ra_raw_px:v, dec_raw_px:2*v, ra_duration_ms:0, dec_duration_ms:0,
  star_mass:null, snr:null, error_code:0,
}));
const exclusions = [[90,150]];
const result = computeGuidingMetrics(samples, [], 1, { exclusions, declinationDeg:0 });
assert.equal(result.drift_ra_px_per_min, 1.5);
assert.equal(result.drift_dec_px_per_min, 3);
assert.equal(result.polar_alignment_error_arcmin, 3*3.8197);
assert.equal(result.duration_included_seconds, 120);
assert.equal(result.frame_count_total, 4);
assert.ok(Math.abs(result.elongation - 1) < 1e-9);
const sparse = [samples[0], samples[1], samples[3], samples[4]];
const separated = computeGuidingMetrics(sparse, [], 1, {
  selections: [[0, 60], [180, 240]],
});
assert.equal(separated.drift_ra_px_per_min, 1.5);
assert.equal(separated.duration_included_seconds, 120);
const singletons = computeGuidingMetrics(samples, [], 1, { selections:[[0,0],[240,240]] });
assert.equal(singletons.drift_ra_px_per_min, null);
assert.equal(singletons.polar_alignment_error_arcmin, null);

// A star lost at the end of a selection must not add weight to its rate:
// one minute at 1 px/min and one at 3 px/min average to 2.
const lost = [0, 1, null, 0, 3].map((v, i) => ({
  ...samples[0], time_seconds: [0, 60, 120, 240, 300][i], ra_raw_px: v, dec_raw_px: v,
}));
const uneven = computeGuidingMetrics(lost, [], 1, { selections: [[0, 120], [240, 300]] });
assert.equal(uneven.drift_ra_px_per_min, 2);
assert.equal(uneven.drift_dec_px_per_min, 2);

// Dec leaves out the position after a guide pulse, so it adds no weight either.
const pulsed = [0, 1, 9, 0, 3].map((v, i) => ({
  ...samples[0], time_seconds: [0, 60, 120, 240, 300][i], ra_raw_px: v, dec_raw_px: v,
  dec_duration_ms: i === 1 ? 50 : 0,
}));
const afterPulse = computeGuidingMetrics(pulsed, [], 1, { selections: [[0, 120], [240, 300]] });
assert.equal(afterPulse.drift_dec_px_per_min, 2);
const guided = pulsed.map((s) => ({ ...s, dec_duration_ms: 50 }));
assert.equal(computeGuidingMetrics(guided, [], 1, {}).drift_dec_px_per_min, 0);
