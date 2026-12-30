import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile("src/lib/updateStatus.ts", "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { updateStatusInterval } = await import("data:text/javascript," + encodeURIComponent(compiled));

const hook = await readFile("src/components/notices/useNotices.ts", "utf8");
assert.match(hook, /refetchInterval: updateStatusInterval/);

const { QueryClient, QueryObserver, environmentManager, focusManager } = await import("@tanstack/react-query");
environmentManager.setIsServer(() => false);
const client = new QueryClient();
client.mount();
const day = 24 * 60 * 60 * 1000;
let elapsed = 0;
let interval;
let poll;
globalThis.setInterval = (callback, ms) => {
  poll = callback;
  interval = ms;
  return 1;
};
globalThis.clearInterval = () => { poll = undefined; };
const observer = new QueryObserver(client, {
  queryKey: ["updates"],
  queryFn: async () => ({ check_automatically: true, check_due: elapsed >= day }),
  refetchInterval: updateStatusInterval,
});
const unsubscribe = observer.subscribe(() => {});
const settle = () => new Promise(resolve => setImmediate(resolve));
await settle();
assert.equal(observer.getCurrentResult().data.check_due, false);
assert.ok(interval > 0 && interval <= 60_000);
while (elapsed < day) {
  elapsed += interval;
  poll();
  await settle();
}
assert.equal(observer.getCurrentResult().data.check_due, true);

focusManager.setFocused(false);
elapsed = 0;
poll();
await settle();
assert.equal(observer.getCurrentResult().data.check_due, true);
focusManager.setFocused(true);
await settle();
assert.equal(observer.getCurrentResult().data.check_due, false);
client.setQueryData(["updates"], { check_automatically: false, check_due: false });
assert.equal(poll, undefined);
unsubscribe();
client.unmount();
client.clear();
console.log("automatic update status: ok");
