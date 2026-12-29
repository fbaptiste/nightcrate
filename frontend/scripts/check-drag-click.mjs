import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import ts from "typescript";

const root = process.cwd();
const cache = path.join(root, "node_modules/.cache/drag-click-check");
await mkdir(cache, { recursive: true });
const source = await readFile(path.join(root, "src/lib/dragClickGuard.ts"), "utf8");
const compiled = path.join(cache, "dragClickGuard.mjs");
await writeFile(compiled, ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText);
globalThis.window = globalThis;
const { createDragClickGuard } = await import(pathToFileURL(compiled));

// Browsers accept a boolean capture flag here; Node's EventTarget ignores it
// when removing, so the listener would stay.
class BrowserEventTarget extends EventTarget {
  removeEventListener(type, listener, options) {
    super.removeEventListener(type, listener, typeof options === "boolean" ? { capture: options } : options);
  }
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
function setup() {
  const target = new BrowserEventTarget();
  const send = (type, props = {}) => {
    const event = Object.assign(new Event(type, { cancelable: true }), props);
    target.dispatchEvent(event);
    return event.defaultPrevented;
  };
  return { guard: createDragClickGuard(target), send };
}

// Normal drag: the click that ends it is cancelled, later ones are not.
{
  const { guard, send } = setup();
  assert.equal(send("click"), false);
  guard.start();
  send("pointerup", { isPrimary: true });
  guard.stop();
  assert.equal(send("click"), true);
  await wait(90);
  assert.equal(send("click"), false);
}

// dnd-kit can skip both onDragEnd and onDragCancel: stop() is never called.
for (const ending of ["pointercancel", "pointerup"]) {
  const { guard, send } = setup();
  guard.start();
  send(ending, { isPrimary: true });
  await wait(90);
  assert.equal(send("click"), false, `clicks must work again after ${ending}`);
}

// A new press ends the previous guard at once, even inside the grace period.
{
  const { guard, send } = setup();
  guard.start();
  send("pointercancel", { isPrimary: true });
  send("pointerdown", { isPrimary: true });
  assert.equal(send("click"), false);
}

// A second finger during a drag doesn't end it.
{
  const { guard, send } = setup();
  guard.start();
  send("pointerdown", { isPrimary: false });
  send("pointerup", { isPrimary: false });
  send("pointercancel", { isPrimary: false });
  await wait(90);
  assert.equal(send("click"), true);
}

// An old drag's timer doesn't end a new drag's guard.
{
  const { guard, send } = setup();
  guard.start();
  send("pointerup", { isPrimary: true });
  send("pointerdown", { isPrimary: true });
  guard.start();
  await wait(90);
  assert.equal(send("click"), true);
}

console.log("Drag click guard checks passed.");
